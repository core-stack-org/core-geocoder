"""core-geocoder: Offline Pan-India administrative geocoder for CoRE Stack."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .artifact import download_gazetteer, package_gazetteer
from .engine import DEFAULT_LIMIT, MAX_BATCH_SIZE, Geocoder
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

__version__ = "0.1.0"

_DEFAULT_GEOCODER: Geocoder | None = None


def get_default_geocoder(db_path: str | Path | None = None) -> Geocoder:
    """Return a lazily initialized process-wide Geocoder instance."""
    global _DEFAULT_GEOCODER
    if db_path is not None:
        return Geocoder(db_path=db_path)
    if _DEFAULT_GEOCODER is None:
        _DEFAULT_GEOCODER = Geocoder()
    return _DEFAULT_GEOCODER


def geocode(
    *,
    state: str | None = None,
    district: str | None = None,
    block_or_tehsil: str | None = None,
    panchayat: str | None = None,
    village: str | None = None,
    query: str | None = None,
    limit: int = DEFAULT_LIMIT,
    db_path: str | Path | None = None,
) -> GeocodeResult:
    """Resolve a structured Indian location tuple (or free-text fallback) to CoRE Stack codes."""
    return get_default_geocoder(db_path=db_path).geocode(
        state=state,
        district=district,
        block_or_tehsil=block_or_tehsil,
        panchayat=panchayat,
        village=village,
        query=query,
        limit=limit,
    )


def geocode_batch(
    items: Sequence[LocationQuery | dict[str, Any]],
    *,
    default_limit: int = DEFAULT_LIMIT,
    db_path: str | Path | None = None,
) -> BatchGeocodeResult:
    """Batch geocode up to 500 locations using the default Geocoder."""
    return get_default_geocoder(db_path=db_path).geocode_batch(items, default_limit=default_limit)


__all__ = [
    "AdminLevel",
    "BatchGeocodeItem",
    "BatchGeocodeResult",
    "Candidate",
    "DEFAULT_LIMIT",
    "DatasetProvenance",
    "GeocodeResult",
    "Geocoder",
    "LocationCodes",
    "LocationNames",
    "LocationQuery",
    "MAX_BATCH_SIZE",
    "RepresentativePoint",
    "ResolutionStatus",
    "__version__",
    "download_gazetteer",
    "geocode",
    "geocode_batch",
    "get_default_geocoder",
    "package_gazetteer",
]
