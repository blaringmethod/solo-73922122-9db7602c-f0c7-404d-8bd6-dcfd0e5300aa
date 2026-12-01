"""SQLite persistence for the single stored race.

Every request opens its own connection.  Writes take ``BEGIN IMMEDIATE`` so
that sync-point correction and publication serialise against each other: a
publish always evaluates whatever evidence is committed at the moment it
writes, never a snapshot read before a concurrent correction.

Sync-point ordering
-------------------
A point's place in the submitted group is its *position*, returned to clients
as a zero-based index.  Positions are never stored per row: they are computed
at query time with ``ROW_NUMBER()`` over a sparse integer ordering key
(``seq``).  Inserting or removing one point therefore only writes that one
row -- neighbouring points keep their ``seq`` and are never rewritten just to
renumber positions.  The stable row ``id`` is the flash number the referee
writes into the video notes; a correction keeps the id of every point that
pairs with an old one (see ``service.replace_sync_points``).

Legacy databases created before the ``seq`` column existed are migrated in
``init`` by rebuilding the table in one transaction, preserving every id.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

RACE_ID = 1
RACE_NAME = "接力赛"

# Sparse gap between ordering keys after a full re-key.  Ordinary inserts take
# a midpoint between neighbouring keys, so groups can absorb many corrections
# before the integer space needs rebalancing.
SEQ_GAP = 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS race (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_point (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    race_id     INTEGER NOT NULL REFERENCES race(id),
    seq         INTEGER NOT NULL,
    a_from_ms   INTEGER NOT NULL,
    a_to_ms     INTEGER NOT NULL CHECK (a_from_ms <= a_to_ms),
    b_ms        INTEGER NOT NULL,
    UNIQUE (race_id, seq)
);

CREATE TABLE IF NOT EXISTS handover (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    race_id          INTEGER NOT NULL REFERENCES race(id),
    label            TEXT NOT NULL DEFAULT '',
    zone_a_from_ms   INTEGER NOT NULL,
    zone_a_to_ms     INTEGER NOT NULL CHECK (zone_a_from_ms <= zone_a_to_ms),
    handover_b_ms    INTEGER NOT NULL,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publication (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    handover_id             INTEGER NOT NULL REFERENCES handover(id),
    revision                INTEGER NOT NULL,
    status                  TEXT NOT NULL
                                CHECK (status IN ('active', 'retracted')),
    verdict                 TEXT NOT NULL
                                CHECK (verdict IN ('in_zone', 'out_of_zone')),
    evidence_json           TEXT NOT NULL,
    possible_from_ms        INTEGER NOT NULL,
    possible_to_ms          INTEGER NOT NULL,
    signed_at               TEXT NOT NULL,
    closed_at               TEXT,
    close_reason            TEXT,
    UNIQUE (handover_id, revision)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_publication_per_handover
    ON publication(handover_id) WHERE status = 'active';

CREATE INDEX IF NOT EXISTS publication_by_handover
    ON publication(handover_id, revision DESC);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path,
            timeout=10.0,
            isolation_level=None,  # explicit transactions only
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @contextmanager
    def read_tx(self) -> Iterator[sqlite3.Connection]:
        """A single consistent committed snapshot for a read request."""
        conn = self.connect()
        try:
            conn.execute("BEGIN DEFERRED")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """Serialised writer; acquires SQLite's write lock before reading."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def init(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
            conn.execute(
                "INSERT OR IGNORE INTO race (id, name, created_at) VALUES (?, ?, ?)",
                (RACE_ID, RACE_NAME, utc_now()),
            )
            self._migrate_sync_points(conn)
            # Created only after the legacy rebuild, which replaces the table.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS sync_point_by_race_seq "
                "ON sync_point(race_id, seq)"
            )
        finally:
            conn.close()

    def _migrate_sync_points(self, conn: sqlite3.Connection) -> None:
        """Rebuild legacy sync_point tables that still store ``position``.

        The rebuild runs in one transaction and keeps every original row id,
        turning the old dense position into a sparse ``seq``
        (``seq = (position + 1) * SEQ_GAP``).  Fresh databases already have
        the ``seq`` column and are left untouched.
        """

        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(sync_point)").fetchall()
        }
        if "seq" in cols:
            return

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("ALTER TABLE sync_point RENAME TO sync_point_legacy")
            conn.execute(
                "CREATE TABLE sync_point ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "race_id INTEGER NOT NULL REFERENCES race(id), "
                "seq INTEGER NOT NULL, "
                "a_from_ms INTEGER NOT NULL, "
                "a_to_ms INTEGER NOT NULL CHECK (a_from_ms <= a_to_ms), "
                "b_ms INTEGER NOT NULL, "
                "UNIQUE (race_id, seq))"
            )
            conn.execute(
                "INSERT INTO sync_point "
                "(id, race_id, seq, a_from_ms, a_to_ms, b_ms) "
                "SELECT id, race_id, (position + 1) * ?, "
                "a_from_ms, a_to_ms, b_ms FROM sync_point_legacy "
                "ORDER BY race_id, position, id",
                (SEQ_GAP,),
            )
            conn.execute("DROP TABLE sync_point_legacy")
            # Keep AUTOINCREMENT above the largest preserved id so new points
            # always receive fresh numbers.
            conn.execute(
                "INSERT OR REPLACE INTO sqlite_sequence(name, seq) "
                "VALUES ('sync_point', COALESCE((SELECT MAX(id) FROM sync_point), 0))"
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
