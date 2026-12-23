"""Deterministic unit tests for the scoped Geocoder engine using a synthetic SQLite DB."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from core_geocoder import Geocoder, LocationQuery
from core_geocoder.db import SCHEMA_SQL
from core_geocoder.normalize import normalize_name, phonetic_key


def _make_synthetic_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "synthetic.sqlite"
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA_SQL)

    conn.executemany(
        "INSERT INTO metadata(key, value) VALUES (?, ?)",
        [
            ("gazetteer_version", "test-1.0"),
            ("admin_hierarchy", "SOI 2020 (test)"),
            ("villages_census", "Census 2011"),
            ("panchayats_and_village_lgd", "LGD 2026-04-01"),
            ("built_at", "2026-12-23T00:00:00Z"),
        ],
    )

    # States
    conn.executemany(
        "INSERT INTO states VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "Rajasthan", "rajasthan", phonetic_key("rajasthan"), 8, "08", 26.5, 73.8),
            (
                2,
                "Uttar Pradesh",
                "uttar pradesh",
                phonetic_key("uttar pradesh"),
                9,
                "09",
                26.8,
                80.9,
            ),
            (3, "Karnataka", "karnataka", phonetic_key("karnataka"), 29, "29", 15.3, 75.7),
        ],
    )

    # Districts
    conn.executemany(
        "INSERT INTO districts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (101, 1, "Bhilwara", "bhilwara", phonetic_key("bhilwara"), 102, "122", 25.35, 74.64),
            (102, 1, "Jaipur", "jaipur", phonetic_key("jaipur"), 110, "110", 26.91, 75.79),
            (201, 2, "Allahabad", "allahabad", phonetic_key("allahabad"), 134, "175", 25.43, 81.84),
            (
                301,
                3,
                "Chikballapur",
                "chikballapur",
                phonetic_key("chikballapur"),
                589,
                "582",
                13.43,
                77.72,
            ),
        ],
    )

    # Tehsils
    conn.executemany(
        "INSERT INTO tehsils VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                1001,
                101,
                1,
                "Mandalgarh",
                "mandalgarh",
                phonetic_key("mandalgarh"),
                560,
                "00560",
                25.20,
                75.10,
            ),
            (
                1002,
                101,
                1,
                "Jahazpur",
                "jahazpur",
                phonetic_key("jahazpur"),
                561,
                "00561",
                25.62,
                75.28,
            ),
            (
                1003,
                102,
                1,
                "Kotputli",
                "kotputli",
                phonetic_key("kotputli"),
                570,
                "00570",
                27.70,
                76.20,
            ),
            (
                2001,
                201,
                2,
                "Phulpur",
                "phulpur",
                phonetic_key("phulpur"),
                880,
                "00880",
                25.55,
                82.09,
            ),
            (
                3001,
                301,
                3,
                "Bagepalli",
                "bagepalli",
                phonetic_key("bagepalli"),
                5598,
                "05598",
                13.78,
                77.79,
            ),
        ],
    )

    # Panchayats
    conn.executemany(
        "INSERT INTO panchayats VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                50001,
                "Barundani",
                "barundani",
                phonetic_key("barundani"),
                1001,
                101,
                1,
                560,
                102,
                8,
                25.21,
                75.11,
                "panchayat_villages_medoid",
            ),
            (
                50002,
                "Rampur GP",
                normalize_name("Rampur GP", "panchayat"),
                phonetic_key("rampur"),
                1001,
                101,
                1,
                560,
                102,
                8,
                25.22,
                75.12,
                "panchayat_villages_medoid",
            ),
            (
                50003,
                "Rampur GP",
                normalize_name("Rampur GP", "panchayat"),
                phonetic_key("rampur"),
                1002,
                101,
                1,
                561,
                102,
                8,
                25.63,
                75.29,
                "panchayat_villages_medoid",
            ),
        ],
    )

    # Villages (including duplicate name "Rampur" across two tehsils in same district to test ambiguity)
    conn.executemany(
        """
        INSERT INTO villages (
            village_name, norm_name, phonetic_key, feature_type,
            village_census_2011_code, village_lgd_code, panchayat_lgd_code,
            tehsil_soi_id, district_soi_id, state_soi_id,
            subdistrict_lgd_code, district_lgd_code, state_lgd_code,
            subdistrict_census_2011_code, district_census_2011_code, state_census_2011_code,
            rep_lat, rep_lon, point_source, source
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                "Barundani",
                "barundani",
                phonetic_key("barundani"),
                "village",
                "096543",
                96543,
                50001,
                1001,
                101,
                1,
                560,
                102,
                8,
                "00560",
                "122",
                "08",
                25.214,
                75.112,
                "village_polygon",
                "polygon+lgd",
            ),
            (
                "Rampur",
                "rampur",
                phonetic_key("rampur"),
                "village",
                "096544",
                96544,
                50002,
                1001,
                101,
                1,
                560,
                102,
                8,
                "00560",
                "122",
                "08",
                25.220,
                75.120,
                "village_polygon",
                "polygon+lgd",
            ),
            (
                "Rampur",
                "rampur",
                phonetic_key("rampur"),
                "village",
                "096901",
                96901,
                50003,
                1002,
                101,
                1,
                561,
                102,
                8,
                "00561",
                "122",
                "08",
                25.630,
                75.290,
                "village_polygon",
                "polygon+lgd",
            ),
            (
                "Kalyanpura",
                "kalyanpura",
                phonetic_key("kalyanpura"),
                "village",
                "097100",
                97100,
                None,
                1003,
                102,
                1,
                570,
                110,
                8,
                "00570",
                "110",
                "08",
                27.710,
                76.210,
                "village_polygon",
                "polygon+lgd",
            ),
            (
                "Phulpur Khas",
                "phulpur khas",
                phonetic_key("phulpur khas"),
                "village",
                "161001",
                161001,
                None,
                2001,
                201,
                2,
                880,
                134,
                9,
                "00880",
                "175",
                "09",
                25.551,
                82.092,
                "village_polygon",
                "polygon+lgd",
            ),
            (
                "Gulamali",
                "gulamali",
                phonetic_key("gulamali"),
                "village",
                "623401",
                623401,
                None,
                3001,
                301,
                3,
                5598,
                589,
                29,
                "05598",
                "582",
                "29",
                13.781,
                77.791,
                "village_polygon",
                "polygon+lgd",
            ),
        ],
    )

    # Aliases
    conn.executemany(
        "INSERT INTO aliases(entity_type, entity_id, alias_norm, alias_type) VALUES (?, ?, ?, ?)",
        [
            ("state", 1, "rj", "state_alias"),
            ("state", 2, "up", "state_alias"),
            ("district", 201, "prayagraj", "historical_synonym"),
            ("district", 301, "chikkaballapura", "historical_synonym"),
        ],
    )

    conn.execute("UPDATE villages SET alt_norm_name = 'baroondni' WHERE village_name = 'Barundani'")
    conn.execute("INSERT INTO villages_fts(villages_fts) VALUES('rebuild');")
    conn.execute("INSERT INTO villages_trigram_fts(villages_trigram_fts) VALUES('rebuild');")
    conn.execute("INSERT INTO panchayats_fts(panchayats_fts) VALUES('rebuild');")
    conn.execute("INSERT INTO panchayats_trigram_fts(panchayats_trigram_fts) VALUES('rebuild');")
    conn.commit()
    conn.close()
    return db_path


def test_exact_scoped_village_lookup(tmp_path: Path):
    gc = Geocoder(db_path=_make_synthetic_db(tmp_path))
    res = gc.geocode(
        state="Rajasthan",
        district="Bhilwara",
        block_or_tehsil="Mandalgarh",
        village="Barundani",
    )
    assert res.status == "exact"
    assert res.matched_level == "village"
    assert len(res.candidates) == 1
    top = res.candidates[0]
    assert top.codes.state_soi_id == 1
    assert top.codes.district_soi_id == 101
    assert top.codes.tehsil_soi_id == 1001
    assert top.codes.panchayat_lgd_code == 50001
    assert top.codes.village_census_2011_code == "096543"
    assert top.codes.village_lgd_code == 96543
    assert top.representative_point is not None
    assert top.representative_point.latitude == pytest.approx(25.214)

    # Alternate spelling (Census 2011 vs LGD) must also resolve to 1.0 exact match
    res_alt = gc.geocode(
        state="Rajasthan",
        district="Bhilwara",
        block_or_tehsil="Mandalgarh",
        village="Baroondni",
    )
    assert res_alt.status == "exact"
    assert res_alt.candidates[0].score == 1.0
    assert res_alt.candidates[0].names.village == "Barundani"
    gc.close()


def test_ambiguous_village_returns_ranked_candidates(tmp_path: Path):
    gc = Geocoder(db_path=_make_synthetic_db(tmp_path))
    # Two villages named "Rampur" in Bhilwara district (Mandalgarh & Jahazpur tehsils)
    res = gc.geocode(state="Rajasthan", district="Bhilwara", village="Rampur")
    assert res.status == "ambiguous"
    assert len(res.candidates) == 2
    tehsils = {c.names.tehsil for c in res.candidates}
    assert tehsils == {"Mandalgarh", "Jahazpur"}

    # Providing tehsil disambiguates cleanly
    narrow = gc.geocode(
        state="Rajasthan", district="Bhilwara", block_or_tehsil="Jahazpur", village="Rampur"
    )
    assert narrow.status == "exact"
    assert narrow.candidates[0].names.tehsil == "Jahazpur"
    gc.close()


def test_historical_district_alias_and_fuzzy_spelling(tmp_path: Path):
    gc = Geocoder(db_path=_make_synthetic_db(tmp_path))
    # Prayagraj -> Allahabad (SOI)
    res = gc.geocode(
        state="UP", district="Prayagraj", block_or_tehsil="Phulpur", village="Phulpur Khas"
    )
    assert res.status in ("exact", "confident")
    assert res.candidates[0].names.district == "Allahabad"
    assert res.candidates[0].codes.village_lgd_code == 161001

    # Typo in village name inside scoped tehsil
    res2 = gc.geocode(
        state="Rajasthan", district="Bhilwara", block_or_tehsil="Mandalgarh", village="Barundhani"
    )
    assert res2.status == "confident"
    assert res2.candidates[0].names.village == "Barundani"
    gc.close()


def test_new_district_resilience_widens_to_state(tmp_path: Path):
    gc = Geocoder(db_path=_make_synthetic_db(tmp_path))
    # Kotputli-Behror is a newly carved district not in SOI 2020, but tehsil Kotputli & village Kalyanpura exist in Rajasthan
    res = gc.geocode(
        state="Rajasthan",
        district="Kotputli-Behror",
        block_or_tehsil="Kotputli",
        village="Kalyanpura",
    )
    assert res.status in ("confident", "exact")
    assert any(w.startswith("district_unresolved") for w in res.warnings)
    assert res.candidates[0].names.district == "Jaipur"
    assert res.candidates[0].names.tehsil == "Kotputli"
    assert res.candidates[0].names.village == "Kalyanpura"
    gc.close()


def test_free_text_fallback_and_partial_match(tmp_path: Path):
    gc = Geocoder(db_path=_make_synthetic_db(tmp_path))
    res = gc.geocode(query="Barundani, Mandalgarh, Bhilwara, Rajasthan, India")
    assert res.status == "exact"
    assert res.candidates[0].names.village == "Barundani"

    # Non-existent village falls back gracefully to tehsil partial_match
    partial = gc.geocode(
        state="Rajasthan",
        district="Bhilwara",
        block_or_tehsil="Mandalgarh",
        village="ZzzzzzNonexistent",
    )
    assert partial.status == "partial_match"
    assert partial.matched_level == "tehsil"
    assert partial.candidates[0].names.tehsil == "Mandalgarh"
    gc.close()


def test_batch_processing_and_limits(tmp_path: Path):
    gc = Geocoder(db_path=_make_synthetic_db(tmp_path))
    batch = gc.geocode_batch(
        [
            {
                "id": "a",
                "state": "RJ",
                "district": "Bhilwara",
                "tehsil": "Mandalgarh",
                "village": "Barundani",
            },
            LocationQuery(id="b", state="Rajasthan", district="Bhilwara", village="Rampur"),
            "not-a-dict",  # type: ignore[list-item]
        ]
    )
    assert batch.total == 3
    assert batch.resolved == 1
    assert batch.ambiguous == 1
    assert batch.errors == 1
    assert batch.results[2].error is not None

    with pytest.raises(ValueError, match="Maximum allowed per batch is 500"):
        gc.geocode_batch([{"state": "Rajasthan"}] * 501)
    gc.close()
