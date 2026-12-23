"""Artifact packaging and download helpers for gazetteer.sqlite (GitHub Releases / HTTP / GDrive)."""

from __future__ import annotations

import gzip
import hashlib
import http.cookiejar
import json
import os
import re
import shutil
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .db import DEFAULT_CACHE_DIR, DEFAULT_DB_FILENAME

ENV_DOWNLOAD_URL = "CORE_GEOCODER_DOWNLOAD_URL"
DEFAULT_GITHUB_REPO = "core-stack-org/core-geocoder"
DEFAULT_RELEASE_TAG = "v2026.12"
DEFAULT_RELEASE_ASSET = "gazetteer-v2026.12.sqlite.gz"
DEFAULT_RELEASE_SHA256 = "de8099eea9533a3717e36c5dd87e76981cfc93f4d9abc2d2afd849ce77704eb3"
DEFAULT_ASSET_TEMPLATE = "https://github.com/{repo}/releases/download/{tag}/{asset}"

_CHUNK_SIZE = 1024 * 1024  # 1 MB


def sha256_file(path: Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            h.update(chunk)
    return h.hexdigest()


def package_gazetteer(
    db_path: Path,
    *,
    output_dir: Path | None = None,
    version: str | None = None,
    compresslevel: int = 6,
) -> dict[str, Any]:
    """Compress gazetteer.sqlite -> .sqlite.gz and write SHA-256 checksums for release upload."""
    db_path = db_path.expanduser().resolve()
    if not db_path.exists():
        raise FileNotFoundError(f"SQLite database not found: {db_path}")

    out_dir = (output_dir or db_path.parent).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = db_path.with_name("manifest.json")
    manifest: dict[str, Any] = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if version is None:
            version = manifest.get("gazetteer_version")

    gz_name = f"gazetteer-v{version}.sqlite.gz" if version else f"{db_path.name}.gz"
    gz_path = out_dir / gz_name

    sqlite_sha = sha256_file(db_path)
    tmp_gz = gz_path.with_suffix(".gz.tmp")
    with open(db_path, "rb") as src, gzip.open(tmp_gz, "wb", compresslevel=compresslevel) as dst:
        shutil.copyfileobj(src, dst, length=_CHUNK_SIZE)
    os.replace(tmp_gz, gz_path)

    gz_sha = sha256_file(gz_path)
    sha_file = gz_path.with_name(f"{gz_path.name}.sha256")
    sha_file.write_text(f"{gz_sha}  {gz_path.name}\n", encoding="utf-8")

    raw_mb = round(db_path.stat().st_size / (1024 * 1024), 2)
    gz_mb = round(gz_path.stat().st_size / (1024 * 1024), 2)

    artifact_info = {
        "db_file": db_path.name,
        "db_size_mb": raw_mb,
        "db_sha256": sqlite_sha,
        "compressed_file": gz_path.name,
        "compressed_size_mb": gz_mb,
        "compressed_sha256": gz_sha,
        "sha256_file": sha_file.name,
    }

    if manifest:
        manifest.update(
            {
                "db_size_mb": raw_mb,
                "db_sha256": sqlite_sha,
                "compressed_file": gz_path.name,
                "compressed_size_mb": gz_mb,
                "compressed_sha256": gz_sha,
            }
        )
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    return artifact_info


def _build_gdrive_download_request(opener: urllib.request.OpenerDirector, file_id: str) -> Any:
    """Open a Google Drive download stream, handling large-file virus-scan confirmation pages."""
    base_url = f"https://drive.usercontent.google.com/download?id={urllib.parse.quote(file_id)}&export=download&confirm=t"
    resp = opener.open(base_url, timeout=60)
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "text/html" not in ctype:
        return resp

    # Parse hidden form fields if Google Drive still presents a confirmation form
    html = resp.read().decode("utf-8", errors="ignore")
    resp.close()
    action_m = re.search(r'action="([^"]+)"', html)
    if not action_m:
        raise RuntimeError(
            "Google Drive returned an HTML page instead of the file. "
            "Ensure the file sharing setting is 'Anyone with the link'."
        )
    params = dict(
        re.findall(r'<input[^>]+type="hidden"[^>]+name="([^"]+)"[^>]+value="([^"]*)"', html)
    )
    if not params:
        params = {"id": file_id, "export": "download", "confirm": "t"}
    action_url = action_m.group(1).replace("&amp;", "&")
    qs = urllib.parse.urlencode(params)
    sep = "&" if "?" in action_url else "?"
    return opener.open(f"{action_url}{sep}{qs}", timeout=60)


def download_gazetteer(
    *,
    url: str | None = None,
    gdrive_id: str | None = None,
    output_path: Path | None = None,
    expected_sha256: str | None = None,
    force: bool = False,
) -> Path:
    """Download a compressed (.sqlite.gz) or raw (.sqlite) gazetteer into the local cache.

    Supports:
      - Direct HTTPS URLs (GitHub Releases, S3, GCS, etc.) via `url` or `CORE_GEOCODER_DOWNLOAD_URL`
      - Google Drive file IDs via `gdrive_id`
    Verifies SHA-256 checksum (against the downloaded file) before atomically installing.
    """
    dest = (output_path or (DEFAULT_CACHE_DIR / DEFAULT_DB_FILENAME)).expanduser().resolve()
    if dest.exists() and not force:
        return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    if not url and not gdrive_id:
        env_url = os.environ.get(ENV_DOWNLOAD_URL)
        if env_url:
            url = env_url
        else:
            url = DEFAULT_ASSET_TEMPLATE.format(
                repo=DEFAULT_GITHUB_REPO,
                tag=DEFAULT_RELEASE_TAG,
                asset=DEFAULT_RELEASE_ASSET,
            )
            if expected_sha256 is None:
                expected_sha256 = DEFAULT_RELEASE_SHA256

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [("User-Agent", "core-geocoder/0.1")]

    if gdrive_id:
        resp = _build_gdrive_download_request(opener, gdrive_id)
        source_label = f"gdrive://{gdrive_id}"
    else:
        assert url is not None
        resp = opener.open(url, timeout=60)
        source_label = url

    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".core_geocoder_dl_") as tmp_dir:
        tmp_dl = Path(tmp_dir) / "download.bin"
        h = hashlib.sha256()
        try:
            with resp, open(tmp_dl, "wb") as out_fh:
                while chunk := resp.read(_CHUNK_SIZE):
                    out_fh.write(chunk)
                    h.update(chunk)
        except Exception as exc:
            raise RuntimeError(f"Failed downloading gazetteer from {source_label}: {exc}") from exc

        actual_sha = h.hexdigest()
        if expected_sha256 and actual_sha.lower() != expected_sha256.strip().lower():
            raise ValueError(
                f"SHA-256 mismatch for {source_label}: expected {expected_sha256}, got {actual_sha}"
            )

        # Detect gzip magic bytes (0x1f 0x8b) regardless of URL filename (important for GDrive)
        with open(tmp_dl, "rb") as fh:
            magic = fh.read(2)

        tmp_sqlite = Path(tmp_dir) / "gazetteer.sqlite"
        if magic == b"\x1f\x8b":
            with gzip.open(tmp_dl, "rb") as gz_in, open(tmp_sqlite, "wb") as raw_out:
                shutil.copyfileobj(gz_in, raw_out, length=_CHUNK_SIZE)
        else:
            os.replace(tmp_dl, tmp_sqlite)

        # Verify SQLite header magic before installing
        with open(tmp_sqlite, "rb") as fh:
            header = fh.read(16)
        if header != b"SQLite format 3\x00":
            raise ValueError(
                f"Downloaded artifact from {source_label} is not a valid SQLite 3 database."
            )

        os.replace(tmp_sqlite, dest)

    return dest
