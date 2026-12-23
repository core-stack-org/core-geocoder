"""Pan-India integration & performance tests against the built gazetteer.sqlite."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from core_geocoder import Geocoder

DEFAULT_LOCAL_DB = Path(__file__).resolve().parent.parent / "data" / "gazetteer.sqlite"

pytestmark = pytest.mark.skipif(
    not DEFAULT_LOCAL_DB.exists(),
    reason="Pan-India gazetteer.sqlite not built yet.",
)


@pytest.fixture(scope="module")
def gc():
    geocoder = Geocoder(db_path=DEFAULT_LOCAL_DB)
    yield geocoder
    geocoder.close()


def test_pan_india_counts_and_provenance(gc: Geocoder):
    st = gc.stats()
    assert st["counts"]["states"] == 39
    assert st["counts"]["districts"] == 743
    assert st["counts"]["tehsils"] == 4661
    assert st["counts"]["panchayats"] >= 200_000
    assert st["counts"]["villages"] >= 600_000
    assert "Census of India 2011" in st["dataset_provenance"]["villages_census"]


def test_real_pan_india_lookups(gc: Geocoder):
    # 1. Exact Andhra Pradesh village from audit
    r1 = gc.geocode(
        state="Andhra Pradesh",
        district="Anantapur",
        block_or_tehsil="Dharmavaram",
        village="Chigicherla",
    )
    assert r1.status in ("exact", "confident")
    c1 = r1.candidates[0]
    assert c1.codes.village_census_2011_code == "595153"
    assert c1.codes.village_lgd_code is not None
    assert c1.representative_point is not None
    assert 14.0 <= c1.representative_point.latitude <= 15.0

    # 2. Historical district name (Prayagraj -> Allahabad) + state abbreviation
    r2 = gc.geocode(state="UP", district="Prayagraj")
    assert r2.status in ("exact", "confident")
    assert r2.candidates[0].names.state == "Uttar Pradesh"
    assert r2.candidates[0].codes.district_soi_id is not None

    # 3. Karnataka spelling variant + tehsil
    r3 = gc.geocode(state="Karnataka", district="Chikkaballapur", block_or_tehsil="Bagepalli")
    assert r3.status in ("exact", "confident")
    assert r3.candidates[0].codes.tehsil_soi_id is not None

    # 4. Gram Panchayat lookup (Nicobar / Campbell Bay from LGD CSV)
    r4 = gc.geocode(
        state="Andaman & Nicobar",
        district="Nicobar",
        panchayat="Campbell Bay",
    )
    assert r4.status in ("exact", "confident")
    assert r4.candidates[0].codes.panchayat_lgd_code == 234529

    # 5. Free-text query
    r5 = gc.geocode(query="Chigicherla, Dharmavaram, Anantapur, Andhra Pradesh")
    assert r5.status in ("exact", "confident")
    assert r5.candidates[0].codes.village_census_2011_code == "595153"

    # 6. Dual-spelling exact match (LGD "Barundni" vs Census 2011 "Baroondni")
    for spelling in ("Barundni", "Baroondni"):
        r6 = gc.geocode(
            state="Rajasthan",
            district="Bhilwara",
            block_or_tehsil="Mandalgarh",
            village=spelling,
        )
        assert r6.status == "exact", f"Expected exact match for {spelling}, got {r6.status}"
        assert r6.candidates[0].score == 1.0
        assert r6.candidates[0].codes.village_lgd_code == 96173


def test_batch_500_latency(gc: Geocoder):
    sample_queries = [
        {
            "id": f"q{i}",
            "state": "Andhra Pradesh",
            "district": "Anantapur",
            "block_or_tehsil": "Dharmavaram",
            "village": "Chigicherla",
        }
        if i % 3 == 0
        else (
            {
                "id": f"q{i}",
                "state": "Rajasthan",
                "district": "Bhilwara",
                "block_or_tehsil": "Mandalgarh",
            }
            if i % 3 == 1
            else {
                "id": f"q{i}",
                "state": "Karnataka",
                "district": "Chikkaballapur",
                "block_or_tehsil": "Bagepalli",
            }
        )
        for i in range(500)
    ]
    t0 = time.perf_counter()
    res = gc.geocode_batch(sample_queries)
    elapsed = time.perf_counter() - t0
    assert res.total == 500
    assert res.errors == 0
    assert res.resolved == 500
    assert elapsed < 3.0, f"500-item batch took {elapsed:.2f}s (expected < 3.0s)"
