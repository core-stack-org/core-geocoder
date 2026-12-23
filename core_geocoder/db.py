"""SQLite schema definition and thread-safe read connection management."""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

ENV_DB_PATH = "CORE_GEOCODER_DB_PATH"
DEFAULT_DB_FILENAME = "gazetteer.sqlite"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "core-geocoder"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS states (
    state_soi_id INTEGER PRIMARY KEY,
    state_name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    phonetic_key TEXT NOT NULL,
    state_lgd_code INTEGER,
    state_census_2011_code TEXT,
    rep_lat REAL,
    rep_lon REAL
);
CREATE INDEX IF NOT EXISTS idx_states_norm ON states(norm_name);

CREATE TABLE IF NOT EXISTS districts (
    district_soi_id INTEGER PRIMARY KEY,
    state_soi_id INTEGER NOT NULL REFERENCES states(state_soi_id),
    district_name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    phonetic_key TEXT NOT NULL,
    district_lgd_code INTEGER,
    district_census_2011_code TEXT,
    rep_lat REAL,
    rep_lon REAL
);
CREATE INDEX IF NOT EXISTS idx_districts_state ON districts(state_soi_id);

CREATE TABLE IF NOT EXISTS tehsils (
    tehsil_soi_id INTEGER PRIMARY KEY,
    district_soi_id INTEGER NOT NULL REFERENCES districts(district_soi_id),
    state_soi_id INTEGER NOT NULL REFERENCES states(state_soi_id),
    tehsil_name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    phonetic_key TEXT NOT NULL,
    subdistrict_lgd_code INTEGER,
    subdistrict_census_2011_code TEXT,
    rep_lat REAL,
    rep_lon REAL
);
CREATE INDEX IF NOT EXISTS idx_tehsils_district ON tehsils(district_soi_id);

CREATE TABLE IF NOT EXISTS panchayats (
    panchayat_lgd_code INTEGER PRIMARY KEY,
    panchayat_name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    phonetic_key TEXT NOT NULL,
    tehsil_soi_id INTEGER REFERENCES tehsils(tehsil_soi_id),
    district_soi_id INTEGER REFERENCES districts(district_soi_id),
    state_soi_id INTEGER REFERENCES states(state_soi_id),
    subdistrict_lgd_code INTEGER,
    district_lgd_code INTEGER,
    state_lgd_code INTEGER,
    rep_lat REAL,
    rep_lon REAL,
    point_source TEXT
);
-- Composite indexes serve both parent-only scans (leftmost prefix) and (parent, norm_name) exact lookups
CREATE INDEX IF NOT EXISTS idx_panchayats_tehsil_norm ON panchayats(tehsil_soi_id, norm_name);
CREATE INDEX IF NOT EXISTS idx_panchayats_district_norm ON panchayats(district_soi_id, norm_name);
CREATE INDEX IF NOT EXISTS idx_panchayats_state_norm ON panchayats(state_soi_id, norm_name);
CREATE INDEX IF NOT EXISTS idx_panchayats_norm ON panchayats(norm_name);

CREATE TABLE IF NOT EXISTS villages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    village_name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    alt_norm_name TEXT,
    phonetic_key TEXT NOT NULL,
    feature_type TEXT NOT NULL DEFAULT 'village',
    village_census_2011_code TEXT,
    village_lgd_code INTEGER,
    panchayat_lgd_code INTEGER REFERENCES panchayats(panchayat_lgd_code),
    tehsil_soi_id INTEGER REFERENCES tehsils(tehsil_soi_id),
    district_soi_id INTEGER REFERENCES districts(district_soi_id),
    state_soi_id INTEGER REFERENCES states(state_soi_id),
    subdistrict_lgd_code INTEGER,
    district_lgd_code INTEGER,
    state_lgd_code INTEGER,
    subdistrict_census_2011_code TEXT,
    district_census_2011_code TEXT,
    state_census_2011_code TEXT,
    rep_lat REAL,
    rep_lon REAL,
    point_source TEXT,
    source TEXT NOT NULL
);
-- Composite indexes replace redundant single-column parent indexes (leftmost-prefix rule)
CREATE INDEX IF NOT EXISTS idx_villages_panchayat_norm ON villages(panchayat_lgd_code, norm_name)
    WHERE panchayat_lgd_code IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_villages_tehsil_norm ON villages(tehsil_soi_id, norm_name);
CREATE INDEX IF NOT EXISTS idx_villages_district_norm ON villages(district_soi_id, norm_name);
CREATE INDEX IF NOT EXISTS idx_villages_state_norm ON villages(state_soi_id, norm_name);
CREATE INDEX IF NOT EXISTS idx_villages_norm ON villages(norm_name);
-- Partial index only covers rows where Census 2011 & LGD spellings differ
CREATE INDEX IF NOT EXISTS idx_villages_alt_norm ON villages(alt_norm_name)
    WHERE alt_norm_name IS NOT NULL;

CREATE TABLE IF NOT EXISTS aliases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    alias_norm TEXT NOT NULL,
    alias_type TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_aliases_lookup ON aliases(entity_type, alias_norm);

-- FTS5 token index (fast prefix, multi-word, alternate-spelling, and phonetic queries)
CREATE VIRTUAL TABLE IF NOT EXISTS villages_fts USING fts5(
    norm_name,
    alt_norm_name,
    phonetic_key,
    content='villages',
    content_rowid='id',
    tokenize='unicode61'
);

-- FTS5 trigram index (handles substring and edit-distance typos across primary & alternate names)
CREATE VIRTUAL TABLE IF NOT EXISTS villages_trigram_fts USING fts5(
    norm_name,
    alt_norm_name,
    content='villages',
    content_rowid='id',
    tokenize='trigram'
);

CREATE VIRTUAL TABLE IF NOT EXISTS panchayats_fts USING fts5(
    norm_name,
    phonetic_key,
    content='panchayats',
    content_rowid='panchayat_lgd_code',
    tokenize='unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS panchayats_trigram_fts USING fts5(
    norm_name,
    content='panchayats',
    content_rowid='panchayat_lgd_code',
    tokenize='trigram'
);
"""


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    """Resolve gazetteer SQLite path from explicit arg, env var, repo data/, or user cache."""
    if db_path is not None:
        p = Path(db_path).expanduser().resolve()
        if not p.exists():
            raise FileNotFoundError(f"Gazetteer SQLite database not found at: {p}")
        return p

    env_val = os.environ.get(ENV_DB_PATH)
    if env_val:
        p = Path(env_val).expanduser().resolve()
        if not p.exists():
            raise FileNotFoundError(
                f"{ENV_DB_PATH} points to missing gazetteer SQLite database: {p}"
            )
        return p

    pkg_root = Path(__file__).resolve().parent.parent
    candidates = [
        pkg_root / "data" / DEFAULT_DB_FILENAME,
        DEFAULT_CACHE_DIR / DEFAULT_DB_FILENAME,
    ]
    for cand in candidates:
        if cand.exists():
            return cand

    searched = ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(
        f"Gazetteer SQLite database not found. Searched: {searched}. "
        f"Pass db_path=..., set {ENV_DB_PATH}, run `core-geocoder download`, "
        "or build it with `core-geocoder build`."
    )


class ThreadLocalSQLitePool:
    """Manages one read-only SQLite connection per worker thread."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._lock = threading.Lock()

    def get(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        uri = f"file:{self.db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -32000;")  # ~32 MB page cache
        conn.execute("PRAGMA mmap_size = 268435456;")  # 256 MB mmap
        self._local.conn = conn
        with self._lock:
            self._conns.append(conn)
        return conn

    def close_all(self) -> None:
        with self._lock:
            for conn in self._conns:
                try:
                    conn.close()
                except Exception:
                    pass
            self._conns.clear()
        self._local = threading.local()
