"""Tests for packaging (.sqlite.gz + SHA-256) and download verification."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from core_geocoder.artifact import download_gazetteer, package_gazetteer, sha256_file
from core_geocoder.db import SCHEMA_SQL


def _make_mini_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_SQL)
    conn.execute("INSERT INTO metadata VALUES ('gazetteer_version', 'test-0.1')")
    conn.commit()
    conn.close()
    return path


def test_package_and_download_roundtrip(tmp_path: Path):
    src_db = _make_mini_db(tmp_path / "gazetteer.sqlite")
    info = package_gazetteer(src_db, output_dir=tmp_path / "dist", version="0.1")

    gz_path = tmp_path / "dist" / info["compressed_file"]
    sha_path = tmp_path / "dist" / info["sha256_file"]
    assert gz_path.exists()
    assert sha_path.exists()
    assert sha256_file(gz_path) == info["compressed_sha256"]

    # Download from local file:// URL with SHA-256 verification
    dest_db = tmp_path / "cache" / "gazetteer.sqlite"
    installed = download_gazetteer(
        url=gz_path.as_uri(),
        output_path=dest_db,
        expected_sha256=info["compressed_sha256"],
    )
    assert installed == dest_db
    assert dest_db.exists()
    assert sha256_file(dest_db) == info["db_sha256"]

    # Wrong SHA-256 must fail cleanly and not leave a corrupt file
    bad_dest = tmp_path / "cache" / "bad.sqlite"
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        download_gazetteer(
            url=gz_path.as_uri(),
            output_path=bad_dest,
            expected_sha256="0" * 64,
        )
    assert not bad_dest.exists()
