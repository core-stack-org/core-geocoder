"""Command-line interface for core-geocoder."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .artifact import download_gazetteer, package_gazetteer
from .engine import Geocoder


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="core-geocoder",
        description="Offline Pan-India administrative geocoder for CoRE Stack.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    q = sub.add_parser("query", help="Geocode a single structured or free-text location.")
    q.add_argument("--state", default=None)
    q.add_argument("--district", default=None)
    q.add_argument("--block-or-tehsil", "--tehsil", "--block", dest="block_or_tehsil", default=None)
    q.add_argument("--panchayat", default=None)
    q.add_argument("--village", default=None)
    q.add_argument("--query", "-q", default=None, help="Free-text fallback query")
    q.add_argument("--limit", type=int, default=5)
    q.add_argument("--db", type=Path, default=None, help="Path to gazetteer.sqlite")

    st = sub.add_parser("stats", help="Print gazetteer statistics and dataset provenance.")
    st.add_argument("--db", type=Path, default=None, help="Path to gazetteer.sqlite")

    b = sub.add_parser("build", help="Build gazetteer.sqlite from local SOI, village & LGD data.")
    b.add_argument("--seed-json", type=Path, required=True)
    b.add_argument("--soi-geojson", type=Path, required=True)
    b.add_argument("--villages-dir", type=Path, required=True)
    b.add_argument("--lgd-csv", type=Path, required=True)
    b.add_argument("--output-db", type=Path, default=Path("data/gazetteer.sqlite"))
    b.add_argument("--version", default="2026.12")
    b.add_argument("--workers", type=int, default=None)

    pkg = sub.add_parser(
        "package",
        help="Compress gazetteer.sqlite (.sqlite.gz) and write SHA-256 checksum for release upload.",
    )
    pkg.add_argument("--db", type=Path, default=Path("data/gazetteer.sqlite"))
    pkg.add_argument("--output-dir", type=Path, default=None)
    pkg.add_argument("--version", default=None)
    pkg.add_argument("--compresslevel", type=int, default=6)

    dl = sub.add_parser(
        "download",
        help="Download gazetteer.sqlite.gz (GitHub Releases, HTTPS URL, or Google Drive) into local cache.",
    )
    dl.add_argument("--url", default=None, help="Direct HTTPS URL (GitHub Release / S3 / GCS)")
    dl.add_argument("--gdrive-id", default=None, help="Google Drive file ID (public/link-shared)")
    dl.add_argument("--sha256", default=None, help="Expected SHA-256 hex digest of downloaded file")
    dl.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Destination path (default ~/.cache/core-geocoder/gazetteer.sqlite)",
    )
    dl.add_argument("--force", action="store_true", help="Overwrite existing database if present")

    args = parser.parse_args(argv)

    if args.command == "build":
        from builder.build_gazetteer import build_gazetteer

        manifest = build_gazetteer(
            seed_json=args.seed_json,
            soi_geojson=args.soi_geojson,
            villages_dir=args.villages_dir,
            lgd_csv=args.lgd_csv,
            output_db=args.output_db,
            gazetteer_version=args.version,
            workers=args.workers,
        )
        print(json.dumps(manifest, indent=2))
        return 0

    if args.command == "package":
        info = package_gazetteer(
            args.db,
            output_dir=args.output_dir,
            version=args.version,
            compresslevel=args.compresslevel,
        )
        print(json.dumps(info, indent=2))
        return 0

    if args.command == "download":
        dest = download_gazetteer(
            url=args.url,
            gdrive_id=args.gdrive_id,
            output_path=args.output,
            expected_sha256=args.sha256,
            force=args.force,
        )
        print(json.dumps({"downloaded_to": str(dest)}, indent=2))
        return 0

    with Geocoder(db_path=args.db) as gc:
        if args.command == "stats":
            print(json.dumps(gc.stats(), indent=2))
            return 0
        if args.command == "query":
            res = gc.geocode(
                state=args.state,
                district=args.district,
                block_or_tehsil=args.block_or_tehsil,
                panchayat=args.panchayat,
                village=args.village,
                query=args.query,
                limit=args.limit,
            )
            print(json.dumps(res.to_dict(), indent=2))
            return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
