"""Offline reproducible builder for the Pan-India core-geocoder SQLite gazetteer.

Ingests:
  1. CoRE Stack SOI admin hierarchy (`seed_data.json`: StateSOI, DistrictSOI, TehsilSOI)
  2. Survey of India tehsil polygons (`soi_tehsil.geojson`) for guaranteed-interior coordinates
  3. Per-tehsil village polygons (`admin-boundary/output/*/*/*/*.geojson`) with Census 2011 IDs
  4. Official LGD Gram Panchayat & Village mapping CSV (`gp_mapping.*.csv`)

Produces:
  - A compact, read-optimized SQLite database with B-tree + FTS5 (unicode61 & trigram) indexes
  - A companion `manifest.json` documenting exact dataset vintages, counts, and join coverage
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rapidfuzz import fuzz, process
from shapely.geometry import shape

from core_geocoder.db import SCHEMA_SQL
from core_geocoder.normalize import (
    DISTRICT_SYNONYM_GROUPS,
    STATE_ALIASES,
    canonicalize_state_norm,
    classify_village_feature,
    normalize_name,
    phonetic_key,
)


def _clean_int_code(val: Any) -> int | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in {"none", "nan", "null"}:
        return None
    try:
        iv = int(float(s))
        return iv if iv > 0 else None
    except (TypeError, ValueError):
        return None


def _clean_census_code(val: Any) -> str | None:
    iv = _clean_int_code(val)
    return str(iv) if iv is not None else None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def _medoid_point(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    """Pick the point in `points` closest to their arithmetic mean (guaranteed interior)."""
    if not points:
        return None
    if len(points) == 1:
        return points[0]
    mean_lat = sum(p[0] for p in points) / len(points)
    mean_lon = sum(p[1] for p in points) / len(points)
    return min(points, key=lambda p: (p[0] - mean_lat) ** 2 + (p[1] - mean_lon) ** 2)


def _rep_point_and_area(
    geom_dict: dict[str, Any] | None,
) -> tuple[float | None, float | None, float]:
    if not geom_dict:
        return None, None, 0.0
    try:
        geom = shape(geom_dict)
        if geom.is_empty:
            return None, None, 0.0
        pt = geom.representative_point()
        return float(pt.y), float(pt.x), float(geom.area)
    except Exception:
        return None, None, 0.0


def _process_village_geojson(path_str: str) -> dict[str, Any]:
    """Worker function: parse one per-tehsil GeoJSON and return deduplicated village records."""
    p = Path(path_str)
    # Path layout: .../output/<state>/<district>/<tehsil>/<file>.geojson
    parts = p.parts
    folder_tehsil = parts[-2] if len(parts) >= 4 else ""
    folder_district = parts[-3] if len(parts) >= 4 else ""
    folder_state = parts[-4] if len(parts) >= 4 else ""

    with open(p, encoding="utf-8") as fh:
        data = json.load(fh)

    features = data.get("features") or []
    prop_state = ""
    prop_district = ""
    prop_tehsil = ""

    # Deduplicate by census code when present, else by (norm_name, feature_type),
    # keeping the polygon with the largest area for representative_point().
    best_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    skipped_non_village = 0

    for feat in features:
        props = feat.get("properties") or {}
        if not prop_state and props.get("state"):
            prop_state = str(props["state"]).strip()
        if not prop_district and props.get("district"):
            prop_district = str(props["district"]).strip()
        if not prop_tehsil and props.get("tehsil"):
            prop_tehsil = str(props["tehsil"]).strip()

        raw_name = str(props.get("vill_name") or "").strip()
        c2011 = _clean_census_code(props.get("vill_ID"))
        if not raw_name:
            continue

        ftype = classify_village_feature(raw_name, c2011)
        if ftype == "non_village" and c2011 is None:
            skipped_non_village += 1
            continue

        norm = normalize_name(raw_name, role="village")
        if not norm:
            continue

        lat, lon, area = _rep_point_and_area(feat.get("geometry"))
        dedup_key = ("c11", c2011) if c2011 else ("name", f"{ftype}:{norm}")

        existing = best_by_key.get(dedup_key)
        if existing is None or area > existing["area"]:
            best_by_key[dedup_key] = {
                "village_name": raw_name,
                "norm_name": norm,
                "phonetic_key": phonetic_key(norm),
                "feature_type": ftype,
                "village_census_2011_code": c2011,
                "state_census_2011_code": _clean_census_code(props.get("state_cen")),
                "district_census_2011_code": _clean_census_code(props.get("dist_cen")),
                "subdistrict_census_2011_code": _clean_census_code(props.get("block_cen")),
                "rep_lat": lat,
                "rep_lon": lon,
                "area": area,
            }

    return {
        "file": path_str,
        "folder_state": folder_state,
        "folder_district": folder_district,
        "folder_tehsil": folder_tehsil,
        "prop_state": prop_state,
        "prop_district": prop_district,
        "prop_tehsil": prop_tehsil,
        "skipped_non_village": skipped_non_village,
        "villages": list(best_by_key.values()),
    }


def _load_soi_seed(seed_path: Path) -> tuple[dict[int, dict], dict[int, dict], dict[int, dict]]:
    with open(seed_path, encoding="utf-8") as fh:
        data = json.load(fh)

    states: dict[int, dict] = {}
    districts: dict[int, dict] = {}
    tehsils: dict[int, dict] = {}

    for item in data:
        model = item.get("model")
        pk = int(item["pk"])
        fields = item.get("fields") or {}
        if model == "geoadmin.statesoi":
            name = str(fields["state_name"]).strip()
            norm = canonicalize_state_norm(name)
            states[pk] = {
                "state_soi_id": pk,
                "state_name": name,
                "norm_name": norm,
                "phonetic_key": phonetic_key(norm),
                "state_lgd_code": None,
                "state_census_2011_code": None,
                "rep_lat": None,
                "rep_lon": None,
            }
        elif model == "geoadmin.districtsoi":
            name = str(fields["district_name"]).strip()
            norm = normalize_name(name, role="district")
            districts[pk] = {
                "district_soi_id": pk,
                "state_soi_id": int(fields["state"]),
                "district_name": name,
                "norm_name": norm,
                "phonetic_key": phonetic_key(norm),
                "district_lgd_code": None,
                "district_census_2011_code": None,
                "rep_lat": None,
                "rep_lon": None,
            }
        elif model == "geoadmin.tehsilsoi":
            name = str(fields["tehsil_name"]).strip()
            norm = normalize_name(name, role="tehsil")
            tehsils[pk] = {
                "tehsil_soi_id": pk,
                "district_soi_id": int(fields["district"]),
                "state_soi_id": None,  # filled below
                "tehsil_name": name,
                "norm_name": norm,
                "phonetic_key": phonetic_key(norm),
                "subdistrict_lgd_code": None,
                "subdistrict_census_2011_code": None,
                "rep_lat": None,
                "rep_lon": None,
            }

    for t in tehsils.values():
        d = districts.get(t["district_soi_id"])
        if d is not None:
            t["state_soi_id"] = d["state_soi_id"]

    return states, districts, tehsils


class _SOILookup:
    """Fast deterministic + fallback matcher from raw (state, district, tehsil) -> SOI IDs."""

    def __init__(
        self,
        states: dict[int, dict],
        districts: dict[int, dict],
        tehsils: dict[int, dict],
    ) -> None:
        self.states = states
        self.districts = districts
        self.tehsils = tehsils

        self.state_by_norm: dict[str, int] = {}
        self.state_by_slug: dict[str, int] = {}
        for sid, s in states.items():
            # Prefer non-disputed states on collision
            if (
                s["norm_name"] not in self.state_by_norm
                or "disputed" not in s["state_name"].lower()
            ):
                self.state_by_norm[s["norm_name"]] = sid
            self.state_by_slug[_slug(s["state_name"])] = sid

        self.dist_by_state_norm: dict[tuple[int, str], int] = {}
        self.dist_by_state_slug: dict[tuple[int, str], int] = {}
        self.dists_in_state: dict[int, list[int]] = defaultdict(list)
        for did, d in districts.items():
            sid = d["state_soi_id"]
            self.dists_in_state[sid].append(did)
            self.dist_by_state_norm[(sid, d["norm_name"])] = did
            self.dist_by_state_slug[(sid, _slug(d["district_name"]))] = did

        # Register district synonym lookup
        for grp in DISTRICT_SYNONYM_GROUPS:
            for sid in states:
                matched_did = None
                for term in grp:
                    did = self.dist_by_state_norm.get((sid, term))
                    if did is not None:
                        matched_did = did
                        break
                if matched_did is not None:
                    for term in grp:
                        self.dist_by_state_norm.setdefault((sid, term), matched_did)

        self.teh_by_dist_norm: dict[tuple[int, str], int] = {}
        self.teh_by_dist_slug: dict[tuple[int, str], int] = {}
        self.tehs_in_dist: dict[int, list[int]] = defaultdict(list)
        self.tehs_in_state: dict[int, list[int]] = defaultdict(list)
        for tid, t in tehsils.items():
            did = t["district_soi_id"]
            sid = t["state_soi_id"]
            self.tehs_in_dist[did].append(tid)
            if sid is not None:
                self.tehs_in_state[sid].append(tid)
            self.teh_by_dist_norm[(did, t["norm_name"])] = tid
            self.teh_by_dist_slug[(did, _slug(t["tehsil_name"]))] = tid

    def resolve_state(self, raw: str | None) -> int | None:
        if not raw:
            return None
        cn = canonicalize_state_norm(raw)
        if cn in self.state_by_norm:
            return self.state_by_norm[cn]
        sl = _slug(raw)
        if sl in self.state_by_slug:
            return self.state_by_slug[sl]
        return None

    def resolve_district(self, sid: int | None, raw: str | None) -> int | None:
        if sid is None or not raw:
            return None
        norm = normalize_name(raw, role="district")
        did = self.dist_by_state_norm.get((sid, norm))
        if did is not None:
            return did
        did = self.dist_by_state_slug.get((sid, _slug(raw)))
        if did is not None:
            return did
        # High-threshold fuzzy match within state
        cand_ids = self.dists_in_state.get(sid) or []
        if not cand_ids:
            return None
        choices = {did: self.districts[did]["norm_name"] for did in cand_ids}
        hit = process.extractOne(norm, choices, scorer=fuzz.WRatio, score_cutoff=88)
        if hit is not None:
            return int(hit[2])
        return None

    def resolve_tehsil(self, did: int | None, raw: str | None) -> int | None:
        if did is None or not raw:
            return None
        norm = normalize_name(raw, role="tehsil")
        tid = self.teh_by_dist_norm.get((did, norm))
        if tid is not None:
            return tid
        tid = self.teh_by_dist_slug.get((did, _slug(raw)))
        if tid is not None:
            return tid
        cand_ids = self.tehs_in_dist.get(did) or []
        if not cand_ids:
            return None
        choices = {tid: self.tehsils[tid]["norm_name"] for tid in cand_ids}
        hit = process.extractOne(norm, choices, scorer=fuzz.WRatio, score_cutoff=86)
        if hit is not None:
            return int(hit[2])
        return None


def _attach_soi_coordinates(
    soi_geojson_path: Path,
    lookup: _SOILookup,
    states: dict[int, dict],
    districts: dict[int, dict],
    tehsils: dict[int, dict],
) -> dict[str, int]:
    """Attach guaranteed-interior representative_point() coordinates from soi_tehsil.geojson."""
    with open(soi_geojson_path, encoding="utf-8") as fh:
        soi = json.load(fh)

    best_tehsil_area: dict[int, float] = {}
    matched_features = 0

    for feat in soi.get("features") or []:
        props = feat.get("properties") or {}
        st_raw = props.get("STATE") or props.get("State") or props.get("state")
        dist_raw = props.get("District") or props.get("DISTRICT") or props.get("district")
        teh_raw = props.get("TEHSIL") or props.get("Tehsil") or props.get("tehsil")

        sid = lookup.resolve_state(st_raw)
        did = lookup.resolve_district(sid, dist_raw)
        tid = lookup.resolve_tehsil(did, teh_raw)
        if tid is None:
            continue

        lat, lon, area = _rep_point_and_area(feat.get("geometry"))
        if lat is None or lon is None:
            continue

        matched_features += 1
        if area > best_tehsil_area.get(tid, -1.0):
            best_tehsil_area[tid] = area
            tehsils[tid]["rep_lat"] = lat
            tehsils[tid]["rep_lon"] = lon

    # Compute district & state representative points as medoid of their tehsil points
    dist_pts: dict[int, list[tuple[float, float]]] = defaultdict(list)
    state_pts: dict[int, list[tuple[float, float]]] = defaultdict(list)
    for t in tehsils.values():
        if t["rep_lat"] is not None and t["rep_lon"] is not None:
            pt = (t["rep_lat"], t["rep_lon"])
            dist_pts[t["district_soi_id"]].append(pt)
            if t["state_soi_id"] is not None:
                state_pts[t["state_soi_id"]].append(pt)

    for did, pts in dist_pts.items():
        m = _medoid_point(pts)
        if m:
            districts[did]["rep_lat"], districts[did]["rep_lon"] = m

    for sid, pts in state_pts.items():
        m = _medoid_point(pts)
        if m:
            states[sid]["rep_lat"], states[sid]["rep_lon"] = m

    return {
        "soi_geojson_features": len(soi.get("features") or []),
        "tehsils_with_coords": len(best_tehsil_area),
        "districts_with_coords": len(dist_pts),
        "states_with_coords": len(state_pts),
    }


def _load_lgd_csv(
    lgd_csv_path: Path,
) -> tuple[list[dict[str, Any]], dict[str, list[int]], dict[tuple[str, str, str], list[int]]]:
    """Load LGD village-to-GP CSV and build fast lookup indices."""
    lgd_rows: list[dict[str, Any]] = []
    by_c2011: dict[str, list[int]] = defaultdict(list)
    by_state_dist_name: dict[tuple[str, str, str], list[int]] = defaultdict(list)

    with open(lgd_csv_path, encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for r in reader:
            v_lgd = _clean_int_code(r.get("Village Code"))
            v_name = (r.get("Village Name (In English)") or "").strip()
            if not v_lgd or not v_name:
                continue
            v_norm = normalize_name(v_name, role="village")
            if not v_norm:
                continue

            st_name = (r.get("State Name") or "").strip()
            dist_name = (r.get("District Name (In English)") or "").strip()
            sub_name = (r.get("Subdistrict Name (In English)") or "").strip()
            gp_code = _clean_int_code(r.get("Local Body Code"))
            gp_name = (r.get("Local Body Name (In English)") or "").strip()
            c2011 = _clean_census_code(r.get("Village Census 2011 Code"))

            st_norm = canonicalize_state_norm(st_name)
            dist_norm = normalize_name(dist_name, role="district")
            sub_norm = normalize_name(sub_name, role="tehsil")

            idx = len(lgd_rows)
            row_obj = {
                "state_lgd_code": _clean_int_code(r.get("State Code")),
                "state_name": st_name,
                "state_norm": st_norm,
                "district_lgd_code": _clean_int_code(r.get("District Code")),
                "district_name": dist_name,
                "district_norm": dist_norm,
                "district_census_2011_code": _clean_census_code(r.get("District Census 2011 Code")),
                "subdistrict_lgd_code": _clean_int_code(r.get("Subdistrict Code")),
                "subdistrict_name": sub_name,
                "subdistrict_norm": sub_norm,
                "subdistrict_census_2011_code": _clean_census_code(
                    r.get("Subdistrict Census 2011 Code")
                ),
                "village_lgd_code": v_lgd,
                "village_name": v_name,
                "village_norm": v_norm,
                "village_phonetic": phonetic_key(v_norm),
                "village_census_2011_code": c2011,
                "panchayat_lgd_code": gp_code if (gp_code and gp_name) else None,
                "panchayat_name": gp_name if (gp_code and gp_name) else None,
            }
            lgd_rows.append(row_obj)
            if c2011:
                by_c2011[c2011].append(idx)
            if st_norm and dist_norm:
                by_state_dist_name[(st_norm, dist_norm, v_norm)].append(idx)

    return lgd_rows, by_c2011, by_state_dist_name


def _pick_best_lgd_row(
    candidate_indices: list[int],
    lgd_rows: list[dict[str, Any]],
    state_norm: str,
    dist_norm: str,
    vill_norm: str,
) -> int:
    """When multiple LGD rows share a Census 2011 code, pick the best matching row."""
    if len(candidate_indices) == 1:
        return candidate_indices[0]
    best_idx = candidate_indices[0]
    best_score = -1.0
    for idx in candidate_indices:
        r = lgd_rows[idx]
        score = 0.0
        if r["state_norm"] == state_norm:
            score += 40.0
        if r["district_norm"] == dist_norm:
            score += 20.0
        if r["village_norm"] == vill_norm:
            score += 30.0
        else:
            score += 0.25 * fuzz.WRatio(vill_norm, r["village_norm"])
        if r["panchayat_lgd_code"] is not None:
            score += 5.0
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


def build_gazetteer(
    *,
    seed_json: Path,
    soi_geojson: Path,
    villages_dir: Path,
    lgd_csv: Path,
    output_db: Path,
    gazetteer_version: str = "2026.12",
    soi_vintage_label: str = "Survey of India (~2020, 743 districts / 4,661 tehsils)",
    lgd_snapshot_label: str | None = None,
    workers: int | None = None,
) -> dict[str, Any]:
    """Run the full offline build pipeline and write `output_db` + `manifest.json`."""
    t0 = time.monotonic()
    if lgd_snapshot_label is None:
        m = re.search(r"(\d{2}[A-Za-z]{3}\d{4}|\d{4}-\d{2}-\d{2})", lgd_csv.name)
        lgd_snapshot_label = f"LGD GP Mapping ({m.group(1)})" if m else f"LGD ({lgd_csv.name})"

    print(f"[1/6] Loading SOI seed from {seed_json} ...")
    states, districts, tehsils = _load_soi_seed(seed_json)
    lookup = _SOILookup(states, districts, tehsils)
    print(f"      Loaded {len(states)} states, {len(districts)} districts, {len(tehsils)} tehsils.")

    print(f"[2/6] Extracting SOI representative points from {soi_geojson} ...")
    soi_stats = _attach_soi_coordinates(soi_geojson, lookup, states, districts, tehsils)
    print(f"      SOI coords: {soi_stats}")

    print(f"[3/6] Loading LGD CSV from {lgd_csv} ...")
    lgd_rows, lgd_by_c2011, lgd_by_sdn = _load_lgd_csv(lgd_csv)
    print(
        f"      Loaded {len(lgd_rows):,} LGD village rows "
        f"({len(lgd_by_c2011):,} unique Census 2011 codes)."
    )

    geojson_files = sorted(str(p) for p in villages_dir.glob("*/*/*/*.geojson"))
    num_workers = workers or max(1, min(os.cpu_count() or 4, 8))
    print(
        f"[4/6] Parsing {len(geojson_files):,} per-tehsil village GeoJSONs "
        f"with {num_workers} workers ..."
    )
    t_geo = time.monotonic()
    with ProcessPoolExecutor(max_workers=num_workers) as pool:
        parsed_files = list(pool.map(_process_village_geojson, geojson_files, chunksize=32))
    print(f"      Parsed village GeoJSONs in {time.monotonic() - t_geo:.1f}s.")

    print("[5/6] Joining SOI + Census 2011 polygons + LGD villages & Gram Panchayats ...")
    # Crosswalk vote accumulators (LGD admin code -> SOI admin ID)
    lgd_state_to_soi_votes: dict[int, Counter[int]] = defaultdict(Counter)
    lgd_dist_to_soi_votes: dict[int, Counter[int]] = defaultdict(Counter)
    lgd_sub_to_soi_votes: dict[int, Counter[int]] = defaultdict(Counter)
    soi_state_c11_votes: dict[int, Counter[str]] = defaultdict(Counter)
    soi_dist_c11_votes: dict[int, Counter[str]] = defaultdict(Counter)
    soi_teh_c11_votes: dict[int, Counter[str]] = defaultdict(Counter)
    soi_state_lgd_votes: dict[int, Counter[int]] = defaultdict(Counter)
    soi_dist_lgd_votes: dict[int, Counter[int]] = defaultdict(Counter)
    soi_teh_lgd_votes: dict[int, Counter[int]] = defaultdict(Counter)

    # Track matched LGD row indices so unmatched LGD rows can be added in Pass 3
    matched_lgd_indices: set[int] = set()
    # Keep GP metadata & constituent village points
    gp_records: dict[int, dict[str, Any]] = {}
    gp_tehsil_votes: dict[int, Counter[int]] = defaultdict(Counter)
    gp_district_votes: dict[int, Counter[int]] = defaultdict(Counter)
    gp_state_votes: dict[int, Counter[int]] = defaultdict(Counter)
    gp_points: dict[int, list[tuple[float, float]]] = defaultdict(list)

    village_rows: list[dict[str, Any]] = []
    stats = Counter()

    for pf in parsed_files:
        stats["geojson_files"] += 1
        stats["skipped_non_village"] += pf["skipped_non_village"]

        sid = lookup.resolve_state(pf["prop_state"]) or lookup.resolve_state(pf["folder_state"])
        did = lookup.resolve_district(sid, pf["prop_district"]) or lookup.resolve_district(
            sid, pf["folder_district"]
        )
        tid = lookup.resolve_tehsil(did, pf["prop_tehsil"]) or lookup.resolve_tehsil(
            did, pf["folder_tehsil"]
        )
        if sid is None or did is None or tid is None:
            stats["unmapped_geojson_files"] += 1
            continue

        state_norm = states[sid]["norm_name"]
        dist_norm = districts[did]["norm_name"]

        for v in pf["villages"]:
            c11 = v["village_census_2011_code"]
            lgd_idx: int | None = None

            # Pass 1: exact Census 2011 code join
            if c11 and c11 in lgd_by_c2011:
                lgd_idx = _pick_best_lgd_row(
                    lgd_by_c2011[c11], lgd_rows, state_norm, dist_norm, v["norm_name"]
                )
                stats["polygon_joined_by_c2011"] += 1
            # Pass 2: exact normalized name within (state, district) when c11 missing/unmatched
            elif v["feature_type"] == "village":
                cands = lgd_by_sdn.get((state_norm, dist_norm, v["norm_name"]))
                if cands:
                    lgd_idx = _pick_best_lgd_row(
                        cands, lgd_rows, state_norm, dist_norm, v["norm_name"]
                    )
                    stats["polygon_joined_by_name"] += 1
                else:
                    stats["polygon_only"] += 1
            else:
                stats["polygon_urban_or_other"] += 1

            lgd_r = lgd_rows[lgd_idx] if lgd_idx is not None else None
            if lgd_idx is not None:
                matched_lgd_indices.add(lgd_idx)

            # Collect admin crosswalk votes
            if v["state_census_2011_code"]:
                soi_state_c11_votes[sid][v["state_census_2011_code"]] += 1
            if v["district_census_2011_code"]:
                soi_dist_c11_votes[did][v["district_census_2011_code"]] += 1
            if v["subdistrict_census_2011_code"]:
                soi_teh_c11_votes[tid][v["subdistrict_census_2011_code"]] += 1

            gp_code: int | None = None
            v_lgd_code: int | None = None
            sub_lgd: int | None = None
            dist_lgd: int | None = None
            st_lgd: int | None = None
            if lgd_r is not None:
                v_lgd_code = lgd_r["village_lgd_code"]
                gp_code = lgd_r["panchayat_lgd_code"]
                sub_lgd = lgd_r["subdistrict_lgd_code"]
                dist_lgd = lgd_r["district_lgd_code"]
                st_lgd = lgd_r["state_lgd_code"]
                if not c11 and lgd_r["village_census_2011_code"]:
                    c11 = lgd_r["village_census_2011_code"]

                if st_lgd:
                    lgd_state_to_soi_votes[st_lgd][sid] += 1
                    soi_state_lgd_votes[sid][st_lgd] += 1
                if dist_lgd:
                    lgd_dist_to_soi_votes[dist_lgd][did] += 1
                    soi_dist_lgd_votes[did][dist_lgd] += 1
                if sub_lgd:
                    lgd_sub_to_soi_votes[sub_lgd][tid] += 1
                    soi_teh_lgd_votes[tid][sub_lgd] += 1

                if gp_code is not None and lgd_r["panchayat_name"]:
                    if gp_code not in gp_records:
                        gp_norm = normalize_name(lgd_r["panchayat_name"], role="panchayat")
                        gp_records[gp_code] = {
                            "panchayat_lgd_code": gp_code,
                            "panchayat_name": lgd_r["panchayat_name"],
                            "norm_name": gp_norm,
                            "phonetic_key": phonetic_key(gp_norm),
                            "subdistrict_lgd_code": sub_lgd,
                            "district_lgd_code": dist_lgd,
                            "state_lgd_code": st_lgd,
                            "state_name": lgd_r["state_name"],
                            "district_name": lgd_r["district_name"],
                            "subdistrict_name": lgd_r["subdistrict_name"],
                        }
                    gp_tehsil_votes[gp_code][tid] += 1
                    gp_district_votes[gp_code][did] += 1
                    gp_state_votes[gp_code][sid] += 1
                    if v["rep_lat"] is not None and v["rep_lon"] is not None:
                        gp_points[gp_code].append((v["rep_lat"], v["rep_lon"]))

            # Prefer LGD clean Title Case display name when matched and GeoJSON is ALL CAPS.
            # Keep BOTH spellings indexed (norm_name + alt_norm_name) when Census 2011 and LGD
            # spellings differ (e.g. Census "Baroondni" vs LGD "Barundni") so either gets 1.0.
            poly_norm = v["norm_name"]
            display_name = v["village_name"]
            primary_norm = poly_norm
            alt_norm: str | None = None
            if lgd_r is not None:
                lgd_norm = lgd_r["village_norm"]
                if display_name.isupper():
                    display_name = lgd_r["village_name"]
                    primary_norm = lgd_norm
                    if poly_norm and poly_norm != lgd_norm:
                        alt_norm = poly_norm
                elif lgd_norm and lgd_norm != poly_norm:
                    alt_norm = lgd_norm
            primary_phon = phonetic_key(primary_norm)
            if alt_norm:
                alt_phon = phonetic_key(alt_norm)
                if alt_phon and alt_phon != primary_phon:
                    primary_phon = f"{primary_phon} {alt_phon}"

            rep_lat = v["rep_lat"]
            rep_lon = v["rep_lon"]
            point_source = (
                "village_polygon" if (rep_lat is not None and rep_lon is not None) else None
            )
            if point_source is None and tehsils[tid]["rep_lat"] is not None:
                rep_lat = tehsils[tid]["rep_lat"]
                rep_lon = tehsils[tid]["rep_lon"]
                point_source = "tehsil_fallback"

            village_rows.append(
                {
                    "village_name": display_name,
                    "norm_name": primary_norm,
                    "alt_norm_name": alt_norm,
                    "phonetic_key": primary_phon,
                    "feature_type": v["feature_type"],
                    "village_census_2011_code": c11,
                    "village_lgd_code": v_lgd_code,
                    "panchayat_lgd_code": gp_code,
                    "tehsil_soi_id": tid,
                    "district_soi_id": did,
                    "state_soi_id": sid,
                    "subdistrict_lgd_code": sub_lgd,
                    "district_lgd_code": dist_lgd,
                    "state_lgd_code": st_lgd,
                    "subdistrict_census_2011_code": (
                        v["subdistrict_census_2011_code"]
                        or (lgd_r["subdistrict_census_2011_code"] if lgd_r else None)
                    ),
                    "district_census_2011_code": (
                        v["district_census_2011_code"]
                        or (lgd_r["district_census_2011_code"] if lgd_r else None)
                    ),
                    "state_census_2011_code": v["state_census_2011_code"],
                    "rep_lat": rep_lat,
                    "rep_lon": rep_lon,
                    "point_source": point_source,
                    "source": "polygon+lgd" if lgd_r else "polygon_only",
                }
            )

    # Finalize majority-vote LGD -> SOI crosswalks
    lgd_state_to_soi = {k: c.most_common(1)[0][0] for k, c in lgd_state_to_soi_votes.items() if c}
    lgd_dist_to_soi = {k: c.most_common(1)[0][0] for k, c in lgd_dist_to_soi_votes.items() if c}
    lgd_sub_to_soi = {k: c.most_common(1)[0][0] for k, c in lgd_sub_to_soi_votes.items() if c}

    # Backfill LGD & Census 2011 codes onto SOI states, districts, tehsils
    for sid, c in soi_state_lgd_votes.items():
        states[sid]["state_lgd_code"] = c.most_common(1)[0][0]
    for sid, c in soi_state_c11_votes.items():
        states[sid]["state_census_2011_code"] = c.most_common(1)[0][0]
    for did, c in soi_dist_lgd_votes.items():
        districts[did]["district_lgd_code"] = c.most_common(1)[0][0]
    for did, c in soi_dist_c11_votes.items():
        districts[did]["district_census_2011_code"] = c.most_common(1)[0][0]
    for tid, c in soi_teh_lgd_votes.items():
        tehsils[tid]["subdistrict_lgd_code"] = c.most_common(1)[0][0]
    for tid, c in soi_teh_c11_votes.items():
        tehsils[tid]["subdistrict_census_2011_code"] = c.most_common(1)[0][0]

    # Collect LGD->SOI aliases for districts & tehsils (captures LGD renames / block names)
    extra_dist_aliases: set[tuple[int, str, str]] = set()
    extra_teh_aliases: set[tuple[int, str, str]] = set()

    # Pass 3: add remaining LGD-only villages (e.g. post-2011 villages or states with missing polygons)
    lgd_sub_name_cache: dict[
        tuple[int | None, int | None, int | None], tuple[int | None, int | None, int | None]
    ] = {}

    def _resolve_lgd_admin_to_soi(r: dict[str, Any]) -> tuple[int | None, int | None, int | None]:
        key = (r["state_lgd_code"], r["district_lgd_code"], r["subdistrict_lgd_code"])
        if key in lgd_sub_name_cache:
            return lgd_sub_name_cache[key]

        sid = lgd_state_to_soi.get(r["state_lgd_code"]) or lookup.resolve_state(r["state_name"])
        did = lgd_dist_to_soi.get(r["district_lgd_code"]) or lookup.resolve_district(
            sid, r["district_name"]
        )
        tid = lgd_sub_to_soi.get(r["subdistrict_lgd_code"]) or lookup.resolve_tehsil(
            did, r["subdistrict_name"]
        )
        # Ensure hierarchy consistency if tid was resolved via majority vote
        if tid is not None:
            did = tehsils[tid]["district_soi_id"]
            sid = tehsils[tid]["state_soi_id"]
        elif did is not None:
            sid = districts[did]["state_soi_id"]

        lgd_sub_name_cache[key] = (sid, did, tid)
        return sid, did, tid

    for idx, r in enumerate(lgd_rows):
        sid, did, tid = _resolve_lgd_admin_to_soi(r)

        if (
            did is not None
            and r["district_norm"]
            and r["district_norm"] != districts[did]["norm_name"]
        ):
            extra_dist_aliases.add((did, r["district_norm"], "lgd_name"))
        if (
            tid is not None
            and r["subdistrict_norm"]
            and r["subdistrict_norm"] != tehsils[tid]["norm_name"]
        ):
            extra_teh_aliases.add((tid, r["subdistrict_norm"], "lgd_subdistrict"))

        # Ensure every GP from LGD CSV is registered even if none of its villages matched polygons
        gp_code = r["panchayat_lgd_code"]
        if gp_code is not None and r["panchayat_name"]:
            if gp_code not in gp_records:
                gp_norm = normalize_name(r["panchayat_name"], role="panchayat")
                gp_records[gp_code] = {
                    "panchayat_lgd_code": gp_code,
                    "panchayat_name": r["panchayat_name"],
                    "norm_name": gp_norm,
                    "phonetic_key": phonetic_key(gp_norm),
                    "subdistrict_lgd_code": r["subdistrict_lgd_code"],
                    "district_lgd_code": r["district_lgd_code"],
                    "state_lgd_code": r["state_lgd_code"],
                    "state_name": r["state_name"],
                    "district_name": r["district_name"],
                    "subdistrict_name": r["subdistrict_name"],
                }
            if tid is not None:
                gp_tehsil_votes[gp_code][tid] += 1
            if did is not None:
                gp_district_votes[gp_code][did] += 1
            if sid is not None:
                gp_state_votes[gp_code][sid] += 1

        if idx in matched_lgd_indices:
            continue

        stats["lgd_only_villages"] += 1
        rep_lat = None
        rep_lon = None
        point_source = None
        if tid is not None and tehsils[tid]["rep_lat"] is not None:
            rep_lat, rep_lon = tehsils[tid]["rep_lat"], tehsils[tid]["rep_lon"]
            point_source = "tehsil_fallback"
        elif did is not None and districts[did]["rep_lat"] is not None:
            rep_lat, rep_lon = districts[did]["rep_lat"], districts[did]["rep_lon"]
            point_source = "district_fallback"
        elif sid is not None and states[sid]["rep_lat"] is not None:
            rep_lat, rep_lon = states[sid]["rep_lat"], states[sid]["rep_lon"]
            point_source = "state_fallback"

        village_rows.append(
            {
                "village_name": r["village_name"],
                "norm_name": r["village_norm"],
                "alt_norm_name": None,
                "phonetic_key": r["village_phonetic"],
                "feature_type": "village",
                "village_census_2011_code": r["village_census_2011_code"],
                "village_lgd_code": r["village_lgd_code"],
                "panchayat_lgd_code": gp_code,
                "tehsil_soi_id": tid,
                "district_soi_id": did,
                "state_soi_id": sid,
                "subdistrict_lgd_code": r["subdistrict_lgd_code"],
                "district_lgd_code": r["district_lgd_code"],
                "state_lgd_code": r["state_lgd_code"],
                "subdistrict_census_2011_code": r["subdistrict_census_2011_code"],
                "district_census_2011_code": r["district_census_2011_code"],
                "state_census_2011_code": (
                    states[sid]["state_census_2011_code"] if sid is not None else None
                ),
                "rep_lat": rep_lat,
                "rep_lon": rep_lon,
                "point_source": point_source,
                "source": "lgd_only",
            }
        )

    # Finalize panchayat records with SOI links & coordinates
    final_panchayats: list[dict[str, Any]] = []
    for gp_code, gp in gp_records.items():
        tid = gp_tehsil_votes[gp_code].most_common(1)[0][0] if gp_tehsil_votes[gp_code] else None
        if tid is not None:
            did = tehsils[tid]["district_soi_id"]
            sid = tehsils[tid]["state_soi_id"]
        else:
            did = (
                gp_district_votes[gp_code].most_common(1)[0][0]
                if gp_district_votes[gp_code]
                else None
            )
            sid = (
                districts[did]["state_soi_id"]
                if did is not None
                else (
                    gp_state_votes[gp_code].most_common(1)[0][0]
                    if gp_state_votes[gp_code]
                    else None
                )
            )

        pts = gp_points.get(gp_code)
        if pts:
            m = _medoid_point(pts)
            rep_lat, rep_lon = m if m else (None, None)
            point_source = "panchayat_villages_medoid"
        elif tid is not None and tehsils[tid]["rep_lat"] is not None:
            rep_lat, rep_lon = tehsils[tid]["rep_lat"], tehsils[tid]["rep_lon"]
            point_source = "tehsil_fallback"
        elif did is not None and districts[did]["rep_lat"] is not None:
            rep_lat, rep_lon = districts[did]["rep_lat"], districts[did]["rep_lon"]
            point_source = "district_fallback"
        else:
            rep_lat, rep_lon, point_source = None, None, None

        final_panchayats.append(
            {
                "panchayat_lgd_code": gp_code,
                "panchayat_name": gp["panchayat_name"],
                "norm_name": gp["norm_name"],
                "phonetic_key": gp["phonetic_key"],
                "tehsil_soi_id": tid,
                "district_soi_id": did,
                "state_soi_id": sid,
                "subdistrict_lgd_code": gp["subdistrict_lgd_code"],
                "district_lgd_code": gp["district_lgd_code"],
                "state_lgd_code": gp["state_lgd_code"],
                "rep_lat": rep_lat,
                "rep_lon": rep_lon,
                "point_source": point_source,
            }
        )

    # Build alias rows
    alias_rows: list[tuple[str, int, str, str]] = []
    seen_aliases: set[tuple[str, int, str]] = set()

    def _add_alias(etype: str, eid: int, alias_norm: str, atype: str) -> None:
        if not alias_norm:
            return
        k = (etype, eid, alias_norm)
        if k not in seen_aliases:
            seen_aliases.add(k)
            alias_rows.append((etype, eid, alias_norm, atype))

    for canonical, aliases in STATE_ALIASES.items():
        sid = lookup.state_by_norm.get(canonical)
        if sid is not None:
            for a in aliases:
                _add_alias("state", sid, normalize_name(a, role="generic"), "state_alias")

    for grp in DISTRICT_SYNONYM_GROUPS:
        for sid in states:
            matched_did = None
            for term in grp:
                did = lookup.dist_by_state_norm.get((sid, term))
                if did is not None:
                    matched_did = did
                    break
            if matched_did is not None:
                for term in grp:
                    if term != districts[matched_did]["norm_name"]:
                        _add_alias("district", matched_did, term, "historical_synonym")

    for did, anorm, atype in extra_dist_aliases:
        _add_alias("district", did, anorm, atype)
    for tid, anorm, atype in extra_teh_aliases:
        _add_alias("tehsil", tid, anorm, atype)

    print(
        f"[6/6] Writing SQLite database to {output_db} "
        f"({len(final_panchayats):,} panchayats, {len(village_rows):,} villages, "
        f"{len(alias_rows):,} aliases) ..."
    )
    output_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = output_db.with_suffix(".sqlite.tmp")
    if tmp_db.exists():
        tmp_db.unlink()

    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(tmp_db)
    try:
        conn.execute("PRAGMA journal_mode = OFF;")
        conn.execute("PRAGMA synchronous = OFF;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -128000;")
        conn.executescript(SCHEMA_SQL)

        metadata = {
            "gazetteer_version": gazetteer_version,
            "admin_hierarchy": soi_vintage_label,
            "villages_census": "Census of India 2011",
            "panchayats_and_village_lgd": lgd_snapshot_label,
            "built_at": built_at,
        }
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            list(metadata.items()),
        )

        conn.executemany(
            """
            INSERT INTO states (
                state_soi_id, state_name, norm_name, phonetic_key,
                state_lgd_code, state_census_2011_code, rep_lat, rep_lon
            ) VALUES (
                :state_soi_id, :state_name, :norm_name, :phonetic_key,
                :state_lgd_code, :state_census_2011_code, :rep_lat, :rep_lon
            )
            """,
            list(states.values()),
        )

        conn.executemany(
            """
            INSERT INTO districts (
                district_soi_id, state_soi_id, district_name, norm_name, phonetic_key,
                district_lgd_code, district_census_2011_code, rep_lat, rep_lon
            ) VALUES (
                :district_soi_id, :state_soi_id, :district_name, :norm_name, :phonetic_key,
                :district_lgd_code, :district_census_2011_code, :rep_lat, :rep_lon
            )
            """,
            list(districts.values()),
        )

        conn.executemany(
            """
            INSERT INTO tehsils (
                tehsil_soi_id, district_soi_id, state_soi_id, tehsil_name, norm_name,
                phonetic_key, subdistrict_lgd_code, subdistrict_census_2011_code,
                rep_lat, rep_lon
            ) VALUES (
                :tehsil_soi_id, :district_soi_id, :state_soi_id, :tehsil_name, :norm_name,
                :phonetic_key, :subdistrict_lgd_code, :subdistrict_census_2011_code,
                :rep_lat, :rep_lon
            )
            """,
            list(tehsils.values()),
        )

        conn.executemany(
            """
            INSERT INTO panchayats (
                panchayat_lgd_code, panchayat_name, norm_name, phonetic_key,
                tehsil_soi_id, district_soi_id, state_soi_id,
                subdistrict_lgd_code, district_lgd_code, state_lgd_code,
                rep_lat, rep_lon, point_source
            ) VALUES (
                :panchayat_lgd_code, :panchayat_name, :norm_name, :phonetic_key,
                :tehsil_soi_id, :district_soi_id, :state_soi_id,
                :subdistrict_lgd_code, :district_lgd_code, :state_lgd_code,
                :rep_lat, :rep_lon, :point_source
            )
            """,
            final_panchayats,
        )

        conn.executemany(
            """
            INSERT INTO villages (
                village_name, norm_name, alt_norm_name, phonetic_key, feature_type,
                village_census_2011_code, village_lgd_code, panchayat_lgd_code,
                tehsil_soi_id, district_soi_id, state_soi_id,
                subdistrict_lgd_code, district_lgd_code, state_lgd_code,
                subdistrict_census_2011_code, district_census_2011_code, state_census_2011_code,
                rep_lat, rep_lon, point_source, source
            ) VALUES (
                :village_name, :norm_name, :alt_norm_name, :phonetic_key, :feature_type,
                :village_census_2011_code, :village_lgd_code, :panchayat_lgd_code,
                :tehsil_soi_id, :district_soi_id, :state_soi_id,
                :subdistrict_lgd_code, :district_lgd_code, :state_lgd_code,
                :subdistrict_census_2011_code, :district_census_2011_code, :state_census_2011_code,
                :rep_lat, :rep_lon, :point_source, :source
            )
            """,
            village_rows,
        )

        conn.executemany(
            "INSERT INTO aliases(entity_type, entity_id, alias_norm, alias_type) VALUES (?, ?, ?, ?)",
            alias_rows,
        )

        # Populate and optimize FTS5 external-content indexes
        print("      Building FTS5 unicode61 & trigram indexes ...")
        conn.execute("INSERT INTO villages_fts(villages_fts) VALUES('rebuild');")
        conn.execute("INSERT INTO villages_trigram_fts(villages_trigram_fts) VALUES('rebuild');")
        conn.execute("INSERT INTO panchayats_fts(panchayats_fts) VALUES('rebuild');")
        conn.execute(
            "INSERT INTO panchayats_trigram_fts(panchayats_trigram_fts) VALUES('rebuild');"
        )
        conn.execute("INSERT INTO villages_fts(villages_fts) VALUES('optimize');")
        conn.execute("INSERT INTO villages_trigram_fts(villages_trigram_fts) VALUES('optimize');")
        conn.execute("INSERT INTO panchayats_fts(panchayats_fts) VALUES('optimize');")
        conn.execute(
            "INSERT INTO panchayats_trigram_fts(panchayats_trigram_fts) VALUES('optimize');"
        )
        conn.execute("ANALYZE;")
        conn.commit()
        conn.execute("VACUUM;")
    finally:
        conn.close()

    os.replace(tmp_db, output_db)
    size_mb = output_db.stat().st_size / (1024 * 1024)
    elapsed = time.monotonic() - t0

    manifest = {
        **metadata,
        "db_file": output_db.name,
        "db_size_mb": round(size_mb, 2),
        "build_seconds": round(elapsed, 2),
        "counts": {
            "states": len(states),
            "districts": len(districts),
            "tehsils": len(tehsils),
            "panchayats": len(final_panchayats),
            "villages_total": len(village_rows),
            "villages_with_polygon_point": sum(
                1 for v in village_rows if v["point_source"] == "village_polygon"
            ),
            "villages_with_census_2011": sum(
                1 for v in village_rows if v["village_census_2011_code"] is not None
            ),
            "villages_with_lgd_code": sum(
                1 for v in village_rows if v["village_lgd_code"] is not None
            ),
            "villages_with_panchayat": sum(
                1 for v in village_rows if v["panchayat_lgd_code"] is not None
            ),
            "villages_with_alt_spelling": sum(
                1 for v in village_rows if v["alt_norm_name"] is not None
            ),
            "panchayats_with_tehsil_soi": sum(
                1 for gp in final_panchayats if gp["tehsil_soi_id"] is not None
            ),
            "panchayats_with_medoid_point": sum(
                1 for gp in final_panchayats if gp["point_source"] == "panchayat_villages_medoid"
            ),
            "aliases": len(alias_rows),
        },
        "join_stats": dict(stats),
        "soi_stats": soi_stats,
    }
    manifest_path = output_db.with_name("manifest.json")
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Done in {elapsed:.1f}s -> {output_db} ({size_mb:.1f} MB) + {manifest_path}")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the Pan-India core-geocoder SQLite DB.")
    parser.add_argument("--seed-json", type=Path, required=True)
    parser.add_argument("--soi-geojson", type=Path, required=True)
    parser.add_argument("--villages-dir", type=Path, required=True)
    parser.add_argument("--lgd-csv", type=Path, required=True)
    parser.add_argument("--output-db", type=Path, default=Path("data/gazetteer.sqlite"))
    parser.add_argument("--version", default="2026.12")
    parser.add_argument("--workers", type=int, default=None)
    args = parser.parse_args(argv)

    build_gazetteer(
        seed_json=args.seed_json,
        soi_geojson=args.soi_geojson,
        villages_dir=args.villages_dir,
        lgd_csv=args.lgd_csv,
        output_db=args.output_db,
        gazetteer_version=args.version,
        workers=args.workers,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
