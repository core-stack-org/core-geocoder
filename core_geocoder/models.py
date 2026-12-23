"""Data models for core-geocoder queries, candidates, and responses."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

ResolutionStatus = Literal["exact", "confident", "ambiguous", "partial_match", "not_found"]
AdminLevel = Literal["state", "district", "tehsil", "panchayat", "village"]


@dataclass(slots=True)
class LocationQuery:
    """Structured location query, optionally with a free-text fallback."""

    state: str | None = None
    district: str | None = None
    block_or_tehsil: str | None = None
    panchayat: str | None = None
    village: str | None = None
    query: str | None = None
    limit: int = 5
    id: str | None = None

    def to_input_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "district": self.district,
            "block_or_tehsil": self.block_or_tehsil,
            "panchayat": self.panchayat,
            "village": self.village,
            "query": self.query,
        }


@dataclass(slots=True)
class RepresentativePoint:
    """Guaranteed-interior (or parent-fallback) WGS84 coordinate for a matched entity."""

    latitude: float
    longitude: float
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "latitude": round(self.latitude, 6),
            "longitude": round(self.longitude, 6),
            "source": self.source,
        }


@dataclass(slots=True)
class LocationCodes:
    """Canonical SOI, Census 2011, and LGD identifiers for a resolved location."""

    state_soi_id: int | None = None
    district_soi_id: int | None = None
    tehsil_soi_id: int | None = None
    state_lgd_code: int | None = None
    district_lgd_code: int | None = None
    subdistrict_lgd_code: int | None = None
    panchayat_lgd_code: int | None = None
    village_lgd_code: int | None = None
    state_census_2011_code: str | None = None
    district_census_2011_code: str | None = None
    subdistrict_census_2011_code: str | None = None
    village_census_2011_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class LocationNames:
    """Canonical administrative names matching CoRE Stack conventions."""

    state: str | None = None
    district: str | None = None
    tehsil: str | None = None
    panchayat: str | None = None
    village: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class Candidate:
    """A single ranked geocoding candidate."""

    score: float
    match_type: str
    level: AdminLevel
    codes: LocationCodes
    names: LocationNames
    representative_point: RepresentativePoint | None = None
    field_scores: dict[str, float] = field(default_factory=dict)
    feature_type: str = "admin"

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.score, 4),
            "match_type": self.match_type,
            "level": self.level,
            "feature_type": self.feature_type,
            "codes": self.codes.to_dict(),
            "names": self.names.to_dict(),
            "representative_point": (
                self.representative_point.to_dict() if self.representative_point else None
            ),
            "field_scores": {k: round(v, 4) for k, v in self.field_scores.items()},
        }


@dataclass(slots=True)
class DatasetProvenance:
    """Metadata identifying the exact source datasets compiled into the gazetteer."""

    admin_hierarchy: str
    villages_census: str
    panchayats_and_village_lgd: str
    gazetteer_version: str
    built_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class GeocodeResult:
    """Response for a single geocoding lookup."""

    status: ResolutionStatus
    requested_level: AdminLevel | None
    matched_level: AdminLevel | None
    input: dict[str, Any]
    candidates: list[Candidate] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    dataset_provenance: DatasetProvenance | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "requested_level": self.requested_level,
            "matched_level": self.matched_level,
            "input": self.input,
            "warnings": self.warnings,
            "candidates": [c.to_dict() for c in self.candidates],
            "dataset_provenance": (
                self.dataset_provenance.to_dict() if self.dataset_provenance else None
            ),
        }


@dataclass(slots=True)
class BatchGeocodeItem:
    """Single item result inside a batch geocoding response."""

    id: str
    result: GeocodeResult | None = None
    error: str | None = None
    code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        if self.error is not None:
            return {
                "id": self.id,
                "status": "error",
                "code": self.code or "INVALID_INPUT",
                "error": self.error,
            }
        assert self.result is not None
        payload = self.result.to_dict()
        payload.pop("dataset_provenance", None)
        return {"id": self.id, **payload}


@dataclass(slots=True)
class BatchGeocodeResult:
    """Response for a batch geocoding request (up to 500 items)."""

    total: int
    resolved: int
    ambiguous: int
    partial: int
    not_found: int
    errors: int
    results: list[BatchGeocodeItem]
    dataset_provenance: DatasetProvenance | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "resolved": self.resolved,
            "ambiguous": self.ambiguous,
            "partial": self.partial,
            "not_found": self.not_found,
            "errors": self.errors,
            "results": [r.to_dict() for r in self.results],
            "dataset_provenance": (
                self.dataset_provenance.to_dict() if self.dataset_provenance else None
            ),
        }
