"""SQLite persistence for the backup registry.

Every multi-statement operation runs inside an explicit transaction.  Write
transactions use ``BEGIN IMMEDIATE`` so that quota checks and inserts are
serialised across threads *and* across processes by SQLite's write lock.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id          TEXT PRIMARY KEY,
    quota_bytes INTEGER NOT NULL CHECK (quota_bytes >= 0)
);

CREATE TABLE IF NOT EXISTS blocks (
    digest TEXT PRIMARY KEY,
    length INTEGER NOT NULL CHECK (length >= 0)
);

CREATE TABLE IF NOT EXISTS backups (
    backup_id     TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL REFERENCES projects(id),
    manifest_hash TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS refs (
    backup_id TEXT NOT NULL REFERENCES backups(backup_id) ON DELETE CASCADE,
    digest    TEXT NOT NULL REFERENCES blocks(digest),
    PRIMARY KEY (backup_id, digest)
);
CREATE INDEX IF NOT EXISTS refs_digest_idx ON refs(digest);

-- Billing: the last effective byte usage of each project per UTC whole second.
-- A row at ``effective_second`` applies from that second until the next row.
CREATE TABLE IF NOT EXISTS billing_usage (
    project_id       TEXT NOT NULL REFERENCES projects(id),
    effective_second INTEGER NOT NULL,
    used_bytes       INTEGER NOT NULL CHECK (used_bytes >= 0),
    PRIMARY KEY (project_id, effective_second)
);
CREATE INDEX IF NOT EXISTS billing_usage_project_second_idx
    ON billing_usage(project_id, effective_second);

-- Single-row table holding the UTC whole second at which billing starts.
CREATE TABLE IF NOT EXISTS billing_meta (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    billing_start    INTEGER NOT NULL
);
"""


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path,
            timeout=30.0,
            isolation_level=None,  # autocommit; transactions are explicit
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def initialize(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    @contextmanager
    def transaction(self, write: bool = False):
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
