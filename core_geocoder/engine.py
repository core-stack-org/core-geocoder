"""Scoped hierarchical geocoding engine backed by SQLite FTS5 and RapidFuzz."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rapidfuzz import fuzz
from rapidfuzz.distance import JaroWinkler

from .db import ThreadLocalSQLitePool, resolve_db_path
from .models import (
    AdminLevel,
    BatchGeocodeItem,
    BatchGeocodeResult,
    Candidate,
    DatasetProvenance,
    GeocodeResult,
    LocationCodes,
    LocationNames,
    LocationQuery,
    RepresentativePoint,
    ResolutionStatus,
)
from .normalize import canonicalize_state_norm, normalize_name, phonetic_key

MAX_BATCH_SIZE = 500
DEFAULT_LIMIT = 5
MAX_LIMIT = 50

_PIN_RE = re.compile(r"\b\d{6}\b")
_FTS_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _combined_text_score(
    q_norm: str,
    q_phon: str,
    cand_norm: str,
    cand_phon: str,
) -> float:
    """Compute a normalized [0.0, 1.0] fuzzy + phonetic similarity score."""
    if not q_norm or not cand_norm:
        return 0.0
    if q_norm == cand_norm:
        return 1.0

    wratio = fuzz.WRatio(q_norm, cand_norm) / 100.0
    jw = JaroWinkler.normalized_similarity(q_norm, cand_norm)
    phon = 1.0 if (q_phon and q_phon == cand_phon) else (fuzz.WRatio(q_phon, cand_phon) / 100.0)

    # Blend lexical similarity with phonetic similarity
    score = 0.50 * wratio + 0.30 * jw + 0.20 * phon
    if q_phon and q_phon == cand_phon:
        score = max(score, 0.93)
    return min(score, 0.995)


def _escape_fts_token(token: str) -> str:
    clean = "".join(_FTS_TOKEN_RE.findall(token.lower()))
    return f'"{clean}"*' if clean else ""


def _build_unicode_fts_query(norm_text: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(norm_text.lower())
    if not tokens:
        return ""
    if len(tokens) == 1:
        return f'"{tokens[0]}"*'
    return " AND ".join(f'"{t}"*' for t in tokens[:4])


def _build_trigram_fts_query(norm_text: str) -> str:
    # SQLite trigram tokenizer requires >= 3 characters
    s = norm_text.strip()
    if len(s) < 3:
        return ""
    escaped = s.replace('"', "")
    return f'"{escaped}"'


class Geocoder:
    """Offline Pan-India administrative geocoder.

    Resolves structured `(state, district, block_or_tehsil, panchayat, village)`
    tuples (or free-text fallback queries) top-down against CoRE Stack's SOI,
    Census 2011, and LGD gazetteer SQLite database.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = resolve_db_path(db_path)
        self._pool = ThreadLocalSQLitePool(self.db_path)

        # In-memory tables for State (39), District (743), Tehsil (4,661) & aliases
        self._states: dict[int, dict[str, Any]] = {}
        self._districts: dict[int, dict[str, Any]] = {}
        self._tehsils: dict[int, dict[str, Any]] = {}

        self._state_by_norm: dict[str, list[int]] = defaultdict(list)
        self._state_aliases: dict[int, list[str]] = defaultdict(list)

        self._districts_by_state: dict[int, list[int]] = defaultdict(list)
        self._district_aliases: dict[int, list[str]] = defaultdict(list)

        self._tehsils_by_district: dict[int, list[int]] = defaultdict(list)
        self._tehsils_by_state: dict[int, list[int]] = defaultdict(list)
        self._tehsil_aliases: dict[int, list[str]] = defaultdict(list)

        self.provenance = self._load_admin_memory()

    def close(self) -> None:
        self._pool.close_all()

    def __enter__(self) -> Geocoder:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _conn(self) -> sqlite3.Connection:
        return self._pool.get()

    def _load_admin_memory(self) -> DatasetProvenance:
        conn = self._conn()
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM metadata")}

        for r in conn.execute("SELECT * FROM states"):
            d = dict(r)
            sid = int(d["state_soi_id"])
            self._states[sid] = d
            self._state_by_norm[d["norm_name"]].append(sid)

        for r in conn.execute("SELECT * FROM districts"):
            d = dict(r)
            did = int(d["district_soi_id"])
            self._districts[did] = d
            self._districts_by_state[int(d["state_soi_id"])].append(did)

        for r in conn.execute("SELECT * FROM tehsils"):
            d = dict(r)
            tid = int(d["tehsil_soi_id"])
            self._tehsils[tid] = d
            self._tehsils_by_district[int(d["district_soi_id"])].append(tid)
            self._tehsils_by_state[int(d["state_soi_id"])].append(tid)

        for r in conn.execute("SELECT entity_type, entity_id, alias_norm FROM aliases"):
            etype = r["entity_type"]
            eid = int(r["entity_id"])
            anorm = r["alias_norm"]
            if etype == "state" and eid in self._states:
                self._state_aliases[eid].append(anorm)
                self._state_by_norm[anorm].append(eid)
            elif etype == "district" and eid in self._districts:
                self._district_aliases[eid].append(anorm)
            elif etype == "tehsil" and eid in self._tehsils:
                self._tehsil_aliases[eid].append(anorm)

        return DatasetProvenance(
            admin_hierarchy=meta.get("admin_hierarchy", "Survey of India"),
            villages_census=meta.get("villages_census", "Census of India 2011"),
            panchayats_and_village_lgd=meta.get("panchayats_and_village_lgd", "LGD"),
            gazetteer_version=meta.get("gazetteer_version", "unknown"),
            built_at=meta.get("built_at", "unknown"),
        )

    def stats(self) -> dict[str, Any]:
        """Return row counts and dataset provenance for the loaded gazetteer."""
        conn = self._conn()
        counts = {}
        for tbl in ("states", "districts", "tehsils", "panchayats", "villages", "aliases"):
            counts[tbl] = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
        return {
            "db_path": str(self.db_path),
            "counts": counts,
            "dataset_provenance": self.provenance.to_dict(),
        }

    # ------------------------------------------------------------------
    # Admin-level resolvers (in-memory)
    # ------------------------------------------------------------------

    def _resolve_states(self, raw_state: str) -> list[tuple[int, float, str]]:
        norm = canonicalize_state_norm(raw_state)
        if not norm:
            return []

        exact_ids = self._state_by_norm.get(norm)
        if exact_ids:
            # Prefer non-disputed entries first
            dedup = sorted(
                set(exact_ids),
                key=lambda sid: (
                    1 if "disputed" in self._states[sid]["state_name"].lower() else 0,
                    sid,
                ),
            )
            return [(sid, 1.0, "exact") for sid in dedup[:3]]

        q_phon = phonetic_key(norm)
        scored: list[tuple[int, float, str]] = []
        for sid, st in self._states.items():
            best = _combined_text_score(norm, q_phon, st["norm_name"], st["phonetic_key"])
            mtype = "fuzzy"
            for alias in self._state_aliases.get(sid, ()):
                sc = _combined_text_score(norm, q_phon, alias, phonetic_key(alias))
                if sc > best:
                    best = sc
                    mtype = "alias_fuzzy"
            if best >= 0.76:
                if "disputed" in st["state_name"].lower():
                    best -= 0.05
                scored.append((sid, best, mtype))

        scored.sort(key=lambda x: (-x[1], x[0]))
        if not scored:
            return []
        top_score = scored[0][1]
        return [item for item in scored[:5] if item[1] >= max(0.76, top_score - 0.08)]

    def _resolve_districts(
        self, raw_district: str, state_ids: list[int] | None
    ) -> list[tuple[int, float, str]]:
        norm = normalize_name(raw_district, role="district")
        if not norm:
            return []
        q_phon = phonetic_key(norm)

        if state_ids:
            pool_ids = [did for sid in state_ids for did in self._districts_by_state.get(sid, ())]
        else:
            pool_ids = list(self._districts.keys())

        scored: list[tuple[int, float, str]] = []
        for did in pool_ids:
            d = self._districts[did]
            if d["norm_name"] == norm:
                scored.append((did, 1.0, "exact"))
                continue
            best = _combined_text_score(norm, q_phon, d["norm_name"], d["phonetic_key"])
            mtype = "fuzzy"
            for alias in self._district_aliases.get(did, ()):
                if alias == norm:
                    best = 0.99
                    mtype = "alias_exact"
                    break
                sc = _combined_text_score(norm, q_phon, alias, phonetic_key(alias)) * 0.98
                if sc > best:
                    best = sc
                    mtype = "alias_fuzzy"
            if best >= 0.76:
                scored.append((did, best, mtype))

        scored.sort(key=lambda x: (-x[1], x[0]))
        if not scored:
            return []
        top_score = scored[0][1]
        return [item for item in scored[:10] if item[1] >= max(0.76, top_score - 0.10)]

    def _resolve_tehsils(
        self,
        raw_tehsil: str,
        district_ids: list[int] | None,
        state_ids: list[int] | None,
    ) -> list[tuple[int, float, str]]:
        norm = normalize_name(raw_tehsil, role="tehsil")
        if not norm:
            return []
        q_phon = phonetic_key(norm)

        if district_ids:
            pool_ids = [
                tid for did in district_ids for tid in self._tehsils_by_district.get(did, ())
            ]
        elif state_ids:
            pool_ids = [tid for sid in state_ids for tid in self._tehsils_by_state.get(sid, ())]
        else:
            pool_ids = list(self._tehsils.keys())

        scored: list[tuple[int, float, str]] = []
        for tid in pool_ids:
            t = self._tehsils[tid]
            if t["norm_name"] == norm:
                scored.append((tid, 1.0, "exact"))
                continue
            best = _combined_text_score(norm, q_phon, t["norm_name"], t["phonetic_key"])
            mtype = "fuzzy"
            for alias in self._tehsil_aliases.get(tid, ()):
                if alias == norm:
                    best = 0.985
                    mtype = "alias_exact"
                    break
                sc = _combined_text_score(norm, q_phon, alias, phonetic_key(alias)) * 0.97
                if sc > best:
                    best = sc
                    mtype = "alias_fuzzy"
            if best >= 0.74:
                scored.append((tid, best, mtype))

        scored.sort(key=lambda x: (-x[1], x[0]))
        if not scored:
            return []
        top_score = scored[0][1]
        return [item for item in scored[:15] if item[1] >= max(0.74, top_score - 0.10)]

    # ------------------------------------------------------------------
    # SQLite-backed panchayat & village retrieval
    # ------------------------------------------------------------------

    def _scope_clause(
        self,
        *,
        panchayat_codes: list[int] | None = None,
        tehsil_ids: list[int] | None = None,
        district_ids: list[int] | None = None,
        state_ids: list[int] | None = None,
        alias: str = "",
    ) -> tuple[str, list[Any]]:
        pfx = f"{alias}." if alias else ""
        if panchayat_codes:
            ph = ",".join("?" for _ in panchayat_codes)
            return f"{pfx}panchayat_lgd_code IN ({ph})", list(panchayat_codes)
        if tehsil_ids:
            ph = ",".join("?" for _ in tehsil_ids)
            return f"{pfx}tehsil_soi_id IN ({ph})", list(tehsil_ids)
        if district_ids:
            ph = ",".join("?" for _ in district_ids)
            return f"{pfx}district_soi_id IN ({ph})", list(district_ids)
        if state_ids:
            ph = ",".join("?" for _ in state_ids)
            return f"{pfx}state_soi_id IN ({ph})", list(state_ids)
        return "1=1", []

    def _fetch_panchayat_candidates(
        self,
        raw_panchayat: str,
        *,
        tehsil_ids: list[int] | None,
        district_ids: list[int] | None,
        state_ids: list[int] | None,
    ) -> list[tuple[sqlite3.Row, float, str]]:
        norm = normalize_name(raw_panchayat, role="panchayat")
        if not norm:
            return []
        q_phon = phonetic_key(norm)
        conn = self._conn()
        where_sql, params = self._scope_clause(
            tehsil_ids=tehsil_ids, district_ids=district_ids, state_ids=state_ids, alias="p"
        )

        rows_by_id: dict[int, sqlite3.Row] = {}

        # 1. Exact norm_name within scope
        for r in conn.execute(
            f"SELECT p.* FROM panchayats p WHERE {where_sql} AND p.norm_name = ? LIMIT 50",
            [*params, norm],
        ):
            rows_by_id[int(r["panchayat_lgd_code"])] = r

        # 2. If scope is tight (tehsil or single district), scan scoped rows for high-recall typo tolerance
        if len(rows_by_id) < 5 and (
            (tehsil_ids and len(tehsil_ids) <= 5) or (district_ids and len(district_ids) == 1)
        ):
            for r in conn.execute(
                f"SELECT p.* FROM panchayats p WHERE {where_sql} LIMIT 1500",
                params,
            ):
                rows_by_id[int(r["panchayat_lgd_code"])] = r
        else:
            # 3. Phonetic match via FTS5 within scope (no extra B-tree index needed)
            if len(rows_by_id) < 20 and q_phon:
                phon_q = " AND ".join(
                    f'phonetic_key:"{t}"' for t in _FTS_TOKEN_RE.findall(q_phon)[:4]
                )
                if phon_q:
                    try:
                        for r in conn.execute(
                            f"""
                            SELECT p.* FROM panchayats_fts f
                            JOIN panchayats p ON p.panchayat_lgd_code = f.rowid
                            WHERE panchayats_fts MATCH ? AND {where_sql}
                            LIMIT 80
                            """,
                            [phon_q, *params],
                        ):
                            rows_by_id[int(r["panchayat_lgd_code"])] = r
                    except sqlite3.OperationalError:
                        pass

            # 4. FTS5 unicode61 token/prefix query
            fts_q = _build_unicode_fts_query(norm)
            if fts_q and len(rows_by_id) < 50:
                try:
                    for r in conn.execute(
                        f"""
                        SELECT p.* FROM panchayats_fts f
                        JOIN panchayats p ON p.panchayat_lgd_code = f.rowid
                        WHERE panchayats_fts MATCH ? AND {where_sql}
                        LIMIT 150
                        """,
                        [fts_q, *params],
                    ):
                        rows_by_id[int(r["panchayat_lgd_code"])] = r
                except sqlite3.OperationalError:
                    pass

            # 5. FTS5 trigram query for substring / typo recovery
            tri_q = _build_trigram_fts_query(norm)
            if tri_q and len(rows_by_id) < 50:
                try:
                    for r in conn.execute(
                        f"""
                        SELECT p.* FROM panchayats_trigram_fts f
                        JOIN panchayats p ON p.panchayat_lgd_code = f.rowid
                        WHERE panchayats_trigram_fts MATCH ? AND {where_sql}
                        LIMIT 150
                        """,
                        [tri_q, *params],
                    ):
                        rows_by_id[int(r["panchayat_lgd_code"])] = r
                except sqlite3.OperationalError:
                    pass

        scored: list[tuple[sqlite3.Row, float, str]] = []
        for r in rows_by_id.values():
            if r["norm_name"] == norm:
                scored.append((r, 1.0, "exact"))
            else:
                sc = _combined_text_score(norm, q_phon, r["norm_name"], r["phonetic_key"])
                if sc >= 0.72:
                    scored.append((r, sc, "fuzzy"))

        scored.sort(key=lambda x: (-x[1], int(x[0]["panchayat_lgd_code"])))
        return scored[:50]

    def _fetch_village_candidates(
        self,
        raw_village: str,
        *,
        panchayat_codes: list[int] | None,
        tehsil_ids: list[int] | None,
        district_ids: list[int] | None,
        state_ids: list[int] | None,
    ) -> list[tuple[sqlite3.Row, float, str]]:
        norm = normalize_name(raw_village, role="village")
        if not norm:
            return []
        q_phon = phonetic_key(norm)
        conn = self._conn()
        where_sql, params = self._scope_clause(
            panchayat_codes=panchayat_codes,
            tehsil_ids=tehsil_ids,
            district_ids=district_ids,
            state_ids=state_ids,
            alias="v",
        )

        rows_by_id: dict[int, sqlite3.Row] = {}

        # 1. Fast B-tree exact norm_name & alt_norm_name lookup (Census 2011 + LGD variants)
        for r in conn.execute(
            f"SELECT v.* FROM villages v WHERE {where_sql} AND v.norm_name = ? LIMIT 100",
            [*params, norm],
        ):
            rows_by_id[int(r["id"])] = r
        for r in conn.execute(
            f"SELECT v.* FROM villages v WHERE v.alt_norm_name = ? AND {where_sql} LIMIT 100",
            [norm, *params],
        ):
            rows_by_id[int(r["id"])] = r

        # 2. Tight scope (panchayat or <= 3 tehsils): scan all rows in scope for 100% fuzzy recall
        if len(rows_by_id) < 10 and (panchayat_codes or (tehsil_ids and len(tehsil_ids) <= 3)):
            for r in conn.execute(
                f"SELECT v.* FROM villages v WHERE {where_sql} LIMIT 2000",
                params,
            ):
                rows_by_id[int(r["id"])] = r
        else:
            # 3. Phonetic match via FTS5 within scope (no extra B-tree index needed)
            if len(rows_by_id) < 40 and q_phon:
                phon_q = " AND ".join(
                    f'phonetic_key:"{t}"' for t in _FTS_TOKEN_RE.findall(q_phon)[:4]
                )
                if phon_q:
                    try:
                        for r in conn.execute(
                            f"""
                            SELECT v.* FROM villages_fts f
                            JOIN villages v ON v.id = f.rowid
                            WHERE villages_fts MATCH ? AND {where_sql}
                            LIMIT 100
                            """,
                            [phon_q, *params],
                        ):
                            rows_by_id[int(r["id"])] = r
                    except sqlite3.OperationalError:
                        pass

            # 4. FTS5 unicode61 token/prefix lookup
            fts_q = _build_unicode_fts_query(norm)
            if fts_q and len(rows_by_id) < 100:
                try:
                    for r in conn.execute(
                        f"""
                        SELECT v.* FROM villages_fts f
                        JOIN villages v ON v.id = f.rowid
                        WHERE villages_fts MATCH ? AND {where_sql}
                        LIMIT 250
                        """,
                        [fts_q, *params],
                    ):
                        rows_by_id[int(r["id"])] = r
                except sqlite3.OperationalError:
                    pass

            # 5. FTS5 trigram lookup (substring & edit-distance typos)
            tri_q = _build_trigram_fts_query(norm)
            if tri_q and len(rows_by_id) < 100:
                try:
                    for r in conn.execute(
                        f"""
                        SELECT v.* FROM villages_trigram_fts f
                        JOIN villages v ON v.id = f.rowid
                        WHERE villages_trigram_fts MATCH ? AND {where_sql}
                        LIMIT 250
                        """,
                        [tri_q, *params],
                    ):
                        rows_by_id[int(r["id"])] = r
                except sqlite3.OperationalError:
                    pass

            # 6. Substring trigram fallback on first/last chunk if full trigram missed due to 1-char typo
            if not rows_by_id and len(norm) >= 6:
                mid = len(norm) // 2
                for piece in (norm[: max(3, mid)], norm[mid:]):
                    pq = _build_trigram_fts_query(piece)
                    if not pq:
                        continue
                    try:
                        for r in conn.execute(
                            f"""
                            SELECT v.* FROM villages_trigram_fts f
                            JOIN villages v ON v.id = f.rowid
                            WHERE villages_trigram_fts MATCH ? AND {where_sql}
                            LIMIT 200
                            """,
                            [pq, *params],
                        ):
                            rows_by_id[int(r["id"])] = r
                    except sqlite3.OperationalError:
                        pass

        scored: list[tuple[sqlite3.Row, float, str]] = []
        for r in rows_by_id.values():
            alt_norm = r["alt_norm_name"]
            if r["norm_name"] == norm:
                scored.append((r, 1.0, "exact"))
            elif alt_norm and alt_norm == norm:
                scored.append((r, 1.0, "exact_alt_spelling"))
            else:
                sc = _combined_text_score(
                    norm, q_phon, r["norm_name"], phonetic_key(r["norm_name"])
                )
                if alt_norm:
                    alt_sc = _combined_text_score(norm, q_phon, alt_norm, phonetic_key(alt_norm))
                    if alt_sc > sc:
                        sc = alt_sc
                if sc >= 0.72:
                    scored.append((r, sc, "fuzzy"))

        # Tie-breaking preference: polygon+lgd > polygon_only > lgd_only; village > urban_town
        def _tie_key(item: tuple[sqlite3.Row, float, str]) -> tuple:
            r, sc, _ = item
            src_rank = (
                0 if r["source"] == "polygon+lgd" else (1 if r["source"] == "polygon_only" else 2)
            )
            ft_rank = 0 if r["feature_type"] == "village" else 1
            return (-round(sc, 4), ft_rank, src_rank, int(r["id"]))

        scored.sort(key=_tie_key)
        return scored[:80]

    # ------------------------------------------------------------------
    # Candidate builders
    # ------------------------------------------------------------------

    def _panchayat_name_lookup(self, gp_codes: set[int]) -> dict[int, str]:
        if not gp_codes:
            return {}
        conn = self._conn()
        ph = ",".join("?" for _ in gp_codes)
        return {
            int(r["panchayat_lgd_code"]): r["panchayat_name"]
            for r in conn.execute(
                f"SELECT panchayat_lgd_code, panchayat_name FROM panchayats WHERE panchayat_lgd_code IN ({ph})",
                list(gp_codes),
            )
        }

    def _make_state_candidate(self, sid: int, score: float, mtype: str) -> Candidate:
        s = self._states[sid]
        pt = (
            RepresentativePoint(s["rep_lat"], s["rep_lon"], "state_medoid")
            if s["rep_lat"] is not None and s["rep_lon"] is not None
            else None
        )
        return Candidate(
            score=score,
            match_type=mtype,
            level="state",
            feature_type="state",
            codes=LocationCodes(
                state_soi_id=sid,
                state_lgd_code=s["state_lgd_code"],
                state_census_2011_code=s["state_census_2011_code"],
            ),
            names=LocationNames(state=s["state_name"]),
            representative_point=pt,
            field_scores={"state": score},
        )

    def _make_district_candidate(
        self, did: int, d_score: float, mtype: str, state_scores: dict[int, float]
    ) -> Candidate:
        d = self._districts[did]
        sid = int(d["state_soi_id"])
        s = self._states[sid]
        s_score = state_scores.get(sid)
        comp = d_score if s_score is None else (0.25 * s_score + 0.75 * d_score)
        field_scores = {"district": d_score}
        if s_score is not None:
            field_scores["state"] = s_score
        pt = (
            RepresentativePoint(d["rep_lat"], d["rep_lon"], "district_medoid")
            if d["rep_lat"] is not None and d["rep_lon"] is not None
            else None
        )
        return Candidate(
            score=comp,
            match_type=mtype,
            level="district",
            feature_type="district",
            codes=LocationCodes(
                state_soi_id=sid,
                district_soi_id=did,
                state_lgd_code=s["state_lgd_code"],
                district_lgd_code=d["district_lgd_code"],
                state_census_2011_code=s["state_census_2011_code"],
                district_census_2011_code=d["district_census_2011_code"],
            ),
            names=LocationNames(state=s["state_name"], district=d["district_name"]),
            representative_point=pt,
            field_scores=field_scores,
        )

    def _make_tehsil_candidate(
        self,
        tid: int,
        t_score: float,
        mtype: str,
        state_scores: dict[int, float],
        dist_scores: dict[int, float],
    ) -> Candidate:
        t = self._tehsils[tid]
        did = int(t["district_soi_id"])
        sid = int(t["state_soi_id"])
        d = self._districts[did]
        s = self._states[sid]
        field_scores: dict[str, float] = {"block_or_tehsil": t_score}
        weights = [(0.65, t_score)]
        if did in dist_scores:
            field_scores["district"] = dist_scores[did]
            weights.append((0.20, dist_scores[did]))
        if sid in state_scores:
            field_scores["state"] = state_scores[sid]
            weights.append((0.15, state_scores[sid]))
        comp = sum(w * v for w, v in weights) / sum(w for w, _ in weights)
        pt = (
            RepresentativePoint(t["rep_lat"], t["rep_lon"], "tehsil_polygon")
            if t["rep_lat"] is not None and t["rep_lon"] is not None
            else None
        )
        return Candidate(
            score=comp,
            match_type=mtype,
            level="tehsil",
            feature_type="tehsil",
            codes=LocationCodes(
                state_soi_id=sid,
                district_soi_id=did,
                tehsil_soi_id=tid,
                state_lgd_code=s["state_lgd_code"],
                district_lgd_code=d["district_lgd_code"],
                subdistrict_lgd_code=t["subdistrict_lgd_code"],
                state_census_2011_code=s["state_census_2011_code"],
                district_census_2011_code=d["district_census_2011_code"],
                subdistrict_census_2011_code=t["subdistrict_census_2011_code"],
            ),
            names=LocationNames(
                state=s["state_name"], district=d["district_name"], tehsil=t["tehsil_name"]
            ),
            representative_point=pt,
            field_scores=field_scores,
        )

    def _make_panchayat_candidate(
        self,
        row: sqlite3.Row,
        p_score: float,
        mtype: str,
        state_scores: dict[int, float],
        dist_scores: dict[int, float],
        teh_scores: dict[int, float],
    ) -> Candidate:
        sid = row["state_soi_id"]
        did = row["district_soi_id"]
        tid = row["tehsil_soi_id"]
        s = self._states.get(sid) if sid is not None else None
        d = self._districts.get(did) if did is not None else None
        t = self._tehsils.get(tid) if tid is not None else None

        field_scores: dict[str, float] = {"panchayat": p_score}
        weights = [(0.60, p_score)]
        if tid in teh_scores:
            field_scores["block_or_tehsil"] = teh_scores[tid]
            weights.append((0.15, teh_scores[tid]))
        if did in dist_scores:
            field_scores["district"] = dist_scores[did]
            weights.append((0.15, dist_scores[did]))
        if sid in state_scores:
            field_scores["state"] = state_scores[sid]
            weights.append((0.10, state_scores[sid]))
        comp = sum(w * v for w, v in weights) / sum(w for w, _ in weights)

        pt = (
            RepresentativePoint(
                row["rep_lat"], row["rep_lon"], row["point_source"] or "panchayat_villages_medoid"
            )
            if row["rep_lat"] is not None and row["rep_lon"] is not None
            else None
        )
        return Candidate(
            score=comp,
            match_type=mtype,
            level="panchayat",
            feature_type="panchayat",
            codes=LocationCodes(
                state_soi_id=sid,
                district_soi_id=did,
                tehsil_soi_id=tid,
                state_lgd_code=row["state_lgd_code"] or (s["state_lgd_code"] if s else None),
                district_lgd_code=row["district_lgd_code"]
                or (d["district_lgd_code"] if d else None),
                subdistrict_lgd_code=row["subdistrict_lgd_code"]
                or (t["subdistrict_lgd_code"] if t else None),
                panchayat_lgd_code=int(row["panchayat_lgd_code"]),
                state_census_2011_code=s["state_census_2011_code"] if s else None,
                district_census_2011_code=d["district_census_2011_code"] if d else None,
                subdistrict_census_2011_code=t["subdistrict_census_2011_code"] if t else None,
            ),
            names=LocationNames(
                state=s["state_name"] if s else None,
                district=d["district_name"] if d else None,
                tehsil=t["tehsil_name"] if t else None,
                panchayat=row["panchayat_name"],
            ),
            representative_point=pt,
            field_scores=field_scores,
        )

    def _make_village_candidate(
        self,
        row: sqlite3.Row,
        v_score: float,
        mtype: str,
        gp_names: dict[int, str],
        state_scores: dict[int, float],
        dist_scores: dict[int, float],
        teh_scores: dict[int, float],
        gp_scores: dict[int, float],
    ) -> Candidate:
        sid = row["state_soi_id"]
        did = row["district_soi_id"]
        tid = row["tehsil_soi_id"]
        gpc = row["panchayat_lgd_code"]
        s = self._states.get(sid) if sid is not None else None
        d = self._districts.get(did) if did is not None else None
        t = self._tehsils.get(tid) if tid is not None else None

        field_scores: dict[str, float] = {"village": v_score}
        weights = [(0.55, v_score)]
        if gpc in gp_scores:
            field_scores["panchayat"] = gp_scores[gpc]
            weights.append((0.15, gp_scores[gpc]))
        if tid in teh_scores:
            field_scores["block_or_tehsil"] = teh_scores[tid]
            weights.append((0.12, teh_scores[tid]))
        if did in dist_scores:
            field_scores["district"] = dist_scores[did]
            weights.append((0.10, dist_scores[did]))
        if sid in state_scores:
            field_scores["state"] = state_scores[sid]
            weights.append((0.08, state_scores[sid]))
        comp = sum(w * v for w, v in weights) / sum(w for w, _ in weights)

        pt = (
            RepresentativePoint(
                row["rep_lat"], row["rep_lon"], row["point_source"] or "village_polygon"
            )
            if row["rep_lat"] is not None and row["rep_lon"] is not None
            else None
        )
        return Candidate(
            score=comp,
            match_type=mtype,
            level="village",
            feature_type=row["feature_type"] or "village",
            codes=LocationCodes(
                state_soi_id=sid,
                district_soi_id=did,
                tehsil_soi_id=tid,
                state_lgd_code=row["state_lgd_code"] or (s["state_lgd_code"] if s else None),
                district_lgd_code=row["district_lgd_code"]
                or (d["district_lgd_code"] if d else None),
                subdistrict_lgd_code=row["subdistrict_lgd_code"]
                or (t["subdistrict_lgd_code"] if t else None),
                panchayat_lgd_code=int(gpc) if gpc is not None else None,
                village_lgd_code=int(row["village_lgd_code"])
                if row["village_lgd_code"] is not None
                else None,
                state_census_2011_code=row["state_census_2011_code"]
                or (s["state_census_2011_code"] if s else None),
                district_census_2011_code=row["district_census_2011_code"]
                or (d["district_census_2011_code"] if d else None),
                subdistrict_census_2011_code=row["subdistrict_census_2011_code"]
                or (t["subdistrict_census_2011_code"] if t else None),
                village_census_2011_code=row["village_census_2011_code"],
            ),
            names=LocationNames(
                state=s["state_name"] if s else None,
                district=d["district_name"] if d else None,
                tehsil=t["tehsil_name"] if t else None,
                panchayat=gp_names.get(int(gpc)) if gpc is not None else None,
                village=row["village_name"],
            ),
            representative_point=pt,
            field_scores=field_scores,
        )

    # ------------------------------------------------------------------
    # Free-text parser fallback
    # ------------------------------------------------------------------

    def _parse_free_text(self, text: str) -> dict[str, str | None]:
        cleaned = _PIN_RE.sub(" ", text).strip()
        parts = [p.strip() for p in re.split(r"[,;\n]+", cleaned) if p.strip()]
        # Strip trailing "India"
        while parts and parts[-1].lower() in {"india", "bharat"}:
            parts.pop()

        parsed: dict[str, str | None] = {
            "state": None,
            "district": None,
            "block_or_tehsil": None,
            "panchayat": None,
            "village": None,
        }
        if not parts:
            return parsed

        # Peel off administrative hierarchy from right to left
        state_ids: list[int] | None = None
        if parts:
            st_hits = self._resolve_states(parts[-1])
            if st_hits and st_hits[0][1] >= 0.90:
                parsed["state"] = parts.pop()
                state_ids = [h[0] for h in st_hits]

        dist_ids: list[int] | None = None
        if parts:
            d_hits = self._resolve_districts(parts[-1], state_ids)
            if d_hits and d_hits[0][1] >= 0.90:
                parsed["district"] = parts.pop()
                dist_ids = [h[0] for h in d_hits]

        if parts:
            t_hits = self._resolve_tehsils(parts[-1], dist_ids, state_ids)
            if t_hits and t_hits[0][1] >= 0.90:
                parsed["block_or_tehsil"] = parts.pop()

        if len(parts) == 1:
            parsed["village"] = parts[0]
        elif len(parts) >= 2:
            parsed["village"] = parts[0]
            parsed["panchayat"] = parts[1]

        return parsed

    # ------------------------------------------------------------------
    # Public geocoding entrypoints
    # ------------------------------------------------------------------

    def _classify_status(
        self,
        candidates: list[Candidate],
        requested_level: AdminLevel,
        matched_level: AdminLevel | None,
        warnings: list[str],
    ) -> ResolutionStatus:
        if not candidates or matched_level is None:
            return "not_found"
        if matched_level != requested_level:
            return "partial_match"

        top = candidates[0].score
        second = candidates[1].score if len(candidates) > 1 else 0.0
        gap = top - second
        has_degraded_scope = any(
            w.startswith(
                (
                    "state_unresolved",
                    "district_unresolved",
                    "tehsil_unresolved",
                    "tehsil_widened",
                    "panchayat_unresolved",
                    "panchayat_widened",
                    "village_widened",
                )
            )
            for w in warnings
        )

        if top >= 0.985 and (len(candidates) == 1 or gap >= 0.04) and not has_degraded_scope:
            return "exact"
        if top >= 0.85 and (len(candidates) == 1 or gap >= 0.06):
            return "confident"
        if top >= 0.72:
            return "ambiguous"
        return "not_found"

    def geocode(
        self,
        *,
        state: str | None = None,
        district: str | None = None,
        block_or_tehsil: str | None = None,
        panchayat: str | None = None,
        village: str | None = None,
        query: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> GeocodeResult:
        """Resolve a structured location tuple (or free-text fallback) to CoRE Stack codes."""
        limit = max(1, min(int(limit), MAX_LIMIT))
        orig_input = {
            "state": state,
            "district": district,
            "block_or_tehsil": block_or_tehsil,
            "panchayat": panchayat,
            "village": village,
            "query": query,
        }
        warnings: list[str] = []

        # Clean whitespace-only inputs to None
        state = state.strip() if isinstance(state, str) and state.strip() else None
        district = district.strip() if isinstance(district, str) and district.strip() else None
        block_or_tehsil = (
            block_or_tehsil.strip()
            if isinstance(block_or_tehsil, str) and block_or_tehsil.strip()
            else None
        )
        panchayat = panchayat.strip() if isinstance(panchayat, str) and panchayat.strip() else None
        village = village.strip() if isinstance(village, str) and village.strip() else None
        query = query.strip() if isinstance(query, str) and query.strip() else None

        if not any((state, district, block_or_tehsil, panchayat, village)):
            if not query:
                return GeocodeResult(
                    status="not_found",
                    requested_level=None,
                    matched_level=None,
                    input=orig_input,
                    warnings=["empty_query"],
                    candidates=[],
                    dataset_provenance=self.provenance,
                )
            parsed = self._parse_free_text(query)
            state = parsed["state"]
            district = parsed["district"]
            block_or_tehsil = parsed["block_or_tehsil"]
            panchayat = parsed["panchayat"]
            village = parsed["village"]
            if not any((state, district, block_or_tehsil, panchayat, village)):
                return GeocodeResult(
                    status="not_found",
                    requested_level=None,
                    matched_level=None,
                    input=orig_input,
                    warnings=["unparseable_query"],
                    candidates=[],
                    dataset_provenance=self.provenance,
                )

        # Determine requested target granularity
        if village:
            requested_level: AdminLevel = "village"
        elif panchayat:
            requested_level = "panchayat"
        elif block_or_tehsil:
            requested_level = "tehsil"
        elif district:
            requested_level = "district"
        else:
            requested_level = "state"

        # 1. Resolve state
        state_hits: list[tuple[int, float, str]] = []
        state_ids: list[int] | None = None
        state_scores: dict[int, float] = {}
        if state:
            state_hits = self._resolve_states(state)
            if state_hits:
                state_ids = [h[0] for h in state_hits]
                state_scores = {h[0]: h[1] for h in state_hits}
            else:
                warnings.append(f"state_unresolved: '{state}' did not match any SOI state")

        if requested_level == "state":
            cands = [self._make_state_candidate(sid, sc, mt) for sid, sc, mt in state_hits[:limit]]
            status = self._classify_status(cands, "state", "state" if cands else None, warnings)
            return GeocodeResult(
                status=status,
                requested_level="state",
                matched_level="state" if cands else None,
                input=orig_input,
                warnings=warnings,
                candidates=cands,
                dataset_provenance=self.provenance,
            )

        # 2. Resolve district
        dist_hits: list[tuple[int, float, str]] = []
        dist_ids: list[int] | None = None
        dist_scores: dict[int, float] = {}
        if district:
            dist_hits = self._resolve_districts(district, state_ids)
            if dist_hits:
                dist_ids = [h[0] for h in dist_hits]
                dist_scores = {h[0]: h[1] for h in dist_hits}
            else:
                warnings.append(
                    f"district_unresolved: '{district}' not found in SOI hierarchy "
                    "(may be a newly formed post-2020 district); widening search scope"
                )

        if requested_level == "district":
            if dist_hits:
                cands = [
                    self._make_district_candidate(did, sc, mt, state_scores)
                    for did, sc, mt in dist_hits
                ]
                cands.sort(key=lambda c: -c.score)
                cands = cands[:limit]
                status = self._classify_status(cands, "district", "district", warnings)
                return GeocodeResult(
                    status=status,
                    requested_level="district",
                    matched_level="district",
                    input=orig_input,
                    warnings=warnings,
                    candidates=cands,
                    dataset_provenance=self.provenance,
                )
            # Partial fallback to resolved state
            if state_hits:
                cands = [
                    self._make_state_candidate(sid, sc, mt) for sid, sc, mt in state_hits[:limit]
                ]
                return GeocodeResult(
                    status="partial_match",
                    requested_level="district",
                    matched_level="state",
                    input=orig_input,
                    warnings=warnings,
                    candidates=cands,
                    dataset_provenance=self.provenance,
                )
            return GeocodeResult(
                status="not_found",
                requested_level="district",
                matched_level=None,
                input=orig_input,
                warnings=warnings,
                candidates=[],
                dataset_provenance=self.provenance,
            )

        # 3. Resolve tehsil / block
        teh_hits: list[tuple[int, float, str]] = []
        teh_ids: list[int] | None = None
        teh_scores: dict[int, float] = {}
        if block_or_tehsil:
            teh_hits = self._resolve_tehsils(block_or_tehsil, dist_ids, state_ids)
            if not teh_hits and dist_ids and state_ids:
                # Retry across the whole state in case the district boundary changed
                teh_hits = self._resolve_tehsils(block_or_tehsil, None, state_ids)
                if teh_hits:
                    warnings.append(
                        f"tehsil_widened_to_state: '{block_or_tehsil}' not found in matched district; matched within state"
                    )
            if teh_hits:
                teh_ids = [h[0] for h in teh_hits]
                teh_scores = {h[0]: h[1] for h in teh_hits}
            else:
                warnings.append(
                    f"tehsil_unresolved: '{block_or_tehsil}' not found in SOI tehsils/LGD aliases"
                )

        if requested_level == "tehsil":
            if teh_hits:
                cands = [
                    self._make_tehsil_candidate(tid, sc, mt, state_scores, dist_scores)
                    for tid, sc, mt in teh_hits
                ]
                cands.sort(key=lambda c: -c.score)
                cands = cands[:limit]
                status = self._classify_status(cands, "tehsil", "tehsil", warnings)
                return GeocodeResult(
                    status=status,
                    requested_level="tehsil",
                    matched_level="tehsil",
                    input=orig_input,
                    warnings=warnings,
                    candidates=cands,
                    dataset_provenance=self.provenance,
                )
            # Partial fallback: district -> state
            if dist_hits:
                cands = [
                    self._make_district_candidate(did, sc, mt, state_scores)
                    for did, sc, mt in dist_hits[:limit]
                ]
                return GeocodeResult(
                    status="partial_match",
                    requested_level="tehsil",
                    matched_level="district",
                    input=orig_input,
                    warnings=warnings,
                    candidates=cands,
                    dataset_provenance=self.provenance,
                )
            if state_hits:
                cands = [
                    self._make_state_candidate(sid, sc, mt) for sid, sc, mt in state_hits[:limit]
                ]
                return GeocodeResult(
                    status="partial_match",
                    requested_level="tehsil",
                    matched_level="state",
                    input=orig_input,
                    warnings=warnings,
                    candidates=cands,
                    dataset_provenance=self.provenance,
                )
            return GeocodeResult(
                status="not_found",
                requested_level="tehsil",
                matched_level=None,
                input=orig_input,
                warnings=warnings,
                candidates=[],
                dataset_provenance=self.provenance,
            )

        # 4. Resolve panchayat (if provided)
        gp_hits: list[tuple[sqlite3.Row, float, str]] = []
        gp_codes: list[int] | None = None
        gp_scores: dict[int, float] = {}
        if panchayat:
            gp_hits = self._fetch_panchayat_candidates(
                panchayat, tehsil_ids=teh_ids, district_ids=dist_ids, state_ids=state_ids
            )
            if not gp_hits and teh_ids and dist_ids:
                gp_hits = self._fetch_panchayat_candidates(
                    panchayat, tehsil_ids=None, district_ids=dist_ids, state_ids=state_ids
                )
                if gp_hits:
                    warnings.append("panchayat_widened_to_district")
            if not gp_hits and dist_ids and state_ids:
                gp_hits = self._fetch_panchayat_candidates(
                    panchayat, tehsil_ids=None, district_ids=None, state_ids=state_ids
                )
                if gp_hits:
                    warnings.append("panchayat_widened_to_state")
            if gp_hits:
                top_gp = gp_hits[0][1]
                narrow = [h for h in gp_hits[:10] if h[1] >= max(0.75, top_gp - 0.10)]
                gp_codes = [int(h[0]["panchayat_lgd_code"]) for h in narrow]
                gp_scores = {int(h[0]["panchayat_lgd_code"]): h[1] for h in narrow}
            else:
                warnings.append(f"panchayat_unresolved: '{panchayat}' not found in LGD panchayats")

        if requested_level == "panchayat":
            if gp_hits:
                cands = [
                    self._make_panchayat_candidate(r, sc, mt, state_scores, dist_scores, teh_scores)
                    for r, sc, mt in gp_hits
                ]
                cands.sort(key=lambda c: -c.score)
                cands = cands[:limit]
                status = self._classify_status(cands, "panchayat", "panchayat", warnings)
                return GeocodeResult(
                    status=status,
                    requested_level="panchayat",
                    matched_level="panchayat",
                    input=orig_input,
                    warnings=warnings,
                    candidates=cands,
                    dataset_provenance=self.provenance,
                )
            return self._partial_fallback(
                requested_level="panchayat",
                orig_input=orig_input,
                warnings=warnings,
                limit=limit,
                state_hits=state_hits,
                dist_hits=dist_hits,
                teh_hits=teh_hits,
                gp_hits=[],
                state_scores=state_scores,
                dist_scores=dist_scores,
                teh_scores=teh_scores,
            )

        # 5. Resolve village (narrowest scope -> progressive widening on miss)
        assert village is not None
        vill_hits = self._fetch_village_candidates(
            village,
            panchayat_codes=gp_codes,
            tehsil_ids=teh_ids,
            district_ids=dist_ids,
            state_ids=state_ids,
        )
        if not vill_hits and gp_codes and (teh_ids or dist_ids or state_ids):
            vill_hits = self._fetch_village_candidates(
                village,
                panchayat_codes=None,
                tehsil_ids=teh_ids,
                district_ids=dist_ids,
                state_ids=state_ids,
            )
            if vill_hits:
                warnings.append("village_widened_past_panchayat")
        if not vill_hits and teh_ids and (dist_ids or state_ids):
            vill_hits = self._fetch_village_candidates(
                village,
                panchayat_codes=None,
                tehsil_ids=None,
                district_ids=dist_ids,
                state_ids=state_ids,
            )
            if vill_hits:
                warnings.append("village_widened_to_district")
        if not vill_hits and dist_ids and state_ids:
            vill_hits = self._fetch_village_candidates(
                village,
                panchayat_codes=None,
                tehsil_ids=None,
                district_ids=None,
                state_ids=state_ids,
            )
            if vill_hits:
                warnings.append("village_widened_to_state")

        if vill_hits:
            gp_lookup = self._panchayat_name_lookup(
                {
                    int(r["panchayat_lgd_code"])
                    for r, _, _ in vill_hits
                    if r["panchayat_lgd_code"] is not None
                }
            )
            cands = [
                self._make_village_candidate(
                    r, sc, mt, gp_lookup, state_scores, dist_scores, teh_scores, gp_scores
                )
                for r, sc, mt in vill_hits
            ]
            cands.sort(key=lambda c: (-round(c.score, 4), 0 if c.feature_type == "village" else 1))
            # Deduplicate identical (tehsil_soi_id, village_census_2011_code, village_lgd_code)
            deduped: list[Candidate] = []
            seen_keys: set[tuple] = set()
            for c in cands:
                key = (
                    c.codes.tehsil_soi_id,
                    c.codes.village_census_2011_code,
                    c.codes.village_lgd_code,
                    c.names.village,
                )
                if key not in seen_keys:
                    seen_keys.add(key)
                    deduped.append(c)
                if len(deduped) >= limit:
                    break

            status = self._classify_status(deduped, "village", "village", warnings)
            return GeocodeResult(
                status=status,
                requested_level="village",
                matched_level="village",
                input=orig_input,
                warnings=warnings,
                candidates=deduped,
                dataset_provenance=self.provenance,
            )

        warnings.append(f"village_unresolved: '{village}' not found within scope")
        return self._partial_fallback(
            requested_level="village",
            orig_input=orig_input,
            warnings=warnings,
            limit=limit,
            state_hits=state_hits,
            dist_hits=dist_hits,
            teh_hits=teh_hits,
            gp_hits=gp_hits,
            state_scores=state_scores,
            dist_scores=dist_scores,
            teh_scores=teh_scores,
        )

    def _partial_fallback(
        self,
        *,
        requested_level: AdminLevel,
        orig_input: dict[str, Any],
        warnings: list[str],
        limit: int,
        state_hits: list[tuple[int, float, str]],
        dist_hits: list[tuple[int, float, str]],
        teh_hits: list[tuple[int, float, str]],
        gp_hits: list[tuple[sqlite3.Row, float, str]],
        state_scores: dict[int, float],
        dist_scores: dict[int, float],
        teh_scores: dict[int, float],
    ) -> GeocodeResult:
        if gp_hits:
            cands = [
                self._make_panchayat_candidate(r, sc, mt, state_scores, dist_scores, teh_scores)
                for r, sc, mt in gp_hits[:limit]
            ]
            return GeocodeResult(
                status="partial_match",
                requested_level=requested_level,
                matched_level="panchayat",
                input=orig_input,
                warnings=warnings,
                candidates=cands,
                dataset_provenance=self.provenance,
            )
        if teh_hits:
            cands = [
                self._make_tehsil_candidate(tid, sc, mt, state_scores, dist_scores)
                for tid, sc, mt in teh_hits[:limit]
            ]
            return GeocodeResult(
                status="partial_match",
                requested_level=requested_level,
                matched_level="tehsil",
                input=orig_input,
                warnings=warnings,
                candidates=cands,
                dataset_provenance=self.provenance,
            )
        if dist_hits:
            cands = [
                self._make_district_candidate(did, sc, mt, state_scores)
                for did, sc, mt in dist_hits[:limit]
            ]
            return GeocodeResult(
                status="partial_match",
                requested_level=requested_level,
                matched_level="district",
                input=orig_input,
                warnings=warnings,
                candidates=cands,
                dataset_provenance=self.provenance,
            )
        if state_hits:
            cands = [self._make_state_candidate(sid, sc, mt) for sid, sc, mt in state_hits[:limit]]
            return GeocodeResult(
                status="partial_match",
                requested_level=requested_level,
                matched_level="state",
                input=orig_input,
                warnings=warnings,
                candidates=cands,
                dataset_provenance=self.provenance,
            )
        return GeocodeResult(
            status="not_found",
            requested_level=requested_level,
            matched_level=None,
            input=orig_input,
            warnings=warnings,
            candidates=[],
            dataset_provenance=self.provenance,
        )

    def geocode_batch(
        self,
        items: Sequence[LocationQuery | dict[str, Any]],
        *,
        default_limit: int = DEFAULT_LIMIT,
    ) -> BatchGeocodeResult:
        """Batch geocode up to 500 locations with per-item error isolation."""
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
            raise ValueError("'items' must be a non-empty list of location objects.")
        if len(items) == 0:
            raise ValueError("'items' must contain at least 1 location.")
        if len(items) > MAX_BATCH_SIZE:
            raise ValueError(
                f"Too many locations ({len(items)}). Maximum allowed per batch is "
                f"{MAX_BATCH_SIZE}; split larger inputs into chunks of {MAX_BATCH_SIZE}."
            )

        out: list[BatchGeocodeItem] = []
        resolved = 0
        ambiguous = 0
        partial = 0
        not_found = 0
        errors = 0

        for idx, raw in enumerate(items):
            if isinstance(raw, LocationQuery):
                item_id = raw.id if raw.id is not None else str(idx)
                res = self.geocode(
                    state=raw.state,
                    district=raw.district,
                    block_or_tehsil=raw.block_or_tehsil,
                    panchayat=raw.panchayat,
                    village=raw.village,
                    query=raw.query,
                    limit=raw.limit,
                )
            elif isinstance(raw, dict):
                raw_id = raw.get("id")
                item_id = str(idx) if raw_id is None or str(raw_id).strip() == "" else str(raw_id)
                try:
                    lim = int(raw.get("limit", default_limit))
                except (TypeError, ValueError):
                    errors += 1
                    out.append(
                        BatchGeocodeItem(
                            id=item_id,
                            error="'limit' must be an integer.",
                            code="INVALID_LIMIT",
                        )
                    )
                    continue
                res = self.geocode(
                    state=raw.get("state"),
                    district=raw.get("district"),
                    block_or_tehsil=raw.get("block_or_tehsil")
                    or raw.get("tehsil")
                    or raw.get("block"),
                    panchayat=raw.get("panchayat") or raw.get("gram_panchayat"),
                    village=raw.get("village"),
                    query=raw.get("query"),
                    limit=lim,
                )
            else:
                errors += 1
                out.append(
                    BatchGeocodeItem(
                        id=str(idx),
                        error="Each batch entry must be a LocationQuery or JSON object.",
                        code="INVALID_INPUT",
                    )
                )
                continue

            if res.status in ("exact", "confident"):
                resolved += 1
            elif res.status == "ambiguous":
                ambiguous += 1
            elif res.status == "partial_match":
                partial += 1
            else:
                not_found += 1

            out.append(BatchGeocodeItem(id=item_id, result=res))

        return BatchGeocodeResult(
            total=len(items),
            resolved=resolved,
            ambiguous=ambiguous,
            partial=partial,
            not_found=not_found,
            errors=errors,
            results=out,
            dataset_provenance=self.provenance,
        )
