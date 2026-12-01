"""Tests for correction write minimisation and stable flash numbers.

Covers the correction rules:

* pairing compares the latest committed old group against the submitted group
  on all three timing fields, repeated identical flashes pairing one-to-one in
  occurrence order;
* paired points keep their row id (the flash number in the referee's video
  notes), unpaired new points take fresh ids, unpaired old points leave;
* positions are derived from a sparse ordering key, so inserting or removing a
  point never rewrites the rows after it -- verified by counting actual row
  writes through SQLite triggers;
* publications freeze the ids and positions committed at signing time, and the
  evidence of older versions is still read back verbatim later;
* legacy databases (dense ``position`` column) migrate preserving every id.
"""

import os
import sqlite3
import tempfile

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.service import _pair_points, _plan_sequences

# Every triple below is consistent with the same fixed offset delta = 4000:
# b_ms - a_to_ms <= 4000 <= b_ms - a_from_ms.
A = (1000, 1010, 5000)
B = (2000, 2010, 6000)
C = (3000, 3005, 7000)   # delta in [3995, 4000]
D = (4000, 4004, 8000)   # delta in [3996, 4000]
E = (5000, 5005, 9000)   # delta in [3995, 4000]
F = (6000, 6006, 9100)   # delta in [3094, 3100] -- intentionally inconsistent


@pytest.fixture()
def db_path():
    return os.path.join(tempfile.mkdtemp(), "relay.db")


@pytest.fixture()
def client(db_path):
    app = create_app(db_path)
    with TestClient(app) as c:
        yield c


def put_sync(client, points):
    return client.put(
        "/api/sync-points",
        json={
            "sync_points": [
                {"a_from_ms": a0, "a_to_ms": a1, "b_ms": b}
                for a0, a1, b in points
            ]
        },
    )


def ids_and_positions(client):
    rows = client.get("/api/sync-points").json()["sync_points"]
    return [(row["id"], row["position"]) for row in rows]


def install_write_audit(db_path):
    """Count every row-level write on sync_point via triggers."""

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE sync_write_audit ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, "
            "row_id INTEGER)"
        )
        conn.execute(
            "CREATE TRIGGER sync_audit_ins AFTER INSERT ON sync_point "
            "BEGIN INSERT INTO sync_write_audit(kind, row_id) "
            "VALUES ('insert', NEW.id); END"
        )
        conn.execute(
            "CREATE TRIGGER sync_audit_upd AFTER UPDATE ON sync_point "
            "BEGIN INSERT INTO sync_write_audit(kind, row_id) "
            "VALUES ('update', NEW.id); END"
        )
        conn.execute(
            "CREATE TRIGGER sync_audit_del AFTER DELETE ON sync_point "
            "BEGIN INSERT INTO sync_write_audit(kind, row_id) "
            "VALUES ('delete', OLD.id); END"
        )
        conn.commit()
    finally:
        conn.close()


def write_counts(db_path):
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT kind, COUNT(*) FROM sync_write_audit GROUP BY kind"
        ).fetchall()
        return dict(rows)
    finally:
        conn.close()


# ------------------------------------------------------------- stable ids


def test_paired_points_keep_ids_on_partial_correction(client):
    r = put_sync(client, [A, B, C])
    assert r.status_code == 200
    first = ids_and_positions(client)
    id_a, id_b, id_c = [row_id for row_id, _ in first]
    assert [pos for _, pos in first] == [0, 1, 2]

    # B stays; A is corrected (its triple changes -> no pair), C stays, D is new.
    r = put_sync(client, [(1001, 1011, 5000), B, C, D])
    assert r.status_code == 200
    rows = r.json()["sync_points"]
    triples = [(row["a_from_ms"], row["a_to_ms"], row["b_ms"]) for row in rows]
    assert triples == [(1001, 1011, 5000), B, C, D]

    by_triple = {
        (row["a_from_ms"], row["a_to_ms"], row["b_ms"]): row["id"] for row in rows
    }
    # Unchanged flashes keep their original flash numbers.
    assert by_triple[B] == id_b
    assert by_triple[C] == id_c
    # The corrected A and the brand-new D take fresh, distinct numbers.
    new_a = by_triple[(1001, 1011, 5000)]
    id_d = by_triple[D]
    assert new_a not in (id_a, id_b, id_c)
    assert id_d not in (id_a, id_b, id_c, new_a)
    # Positions are still dense and follow submission order.
    assert [row["position"] for row in rows] == [0, 1, 2, 3]


def test_duplicate_points_pair_in_occurrence_order(client):
    # Two identical flashes A at positions 0 and 2.
    r = put_sync(client, [A, B, A])
    assert r.status_code == 200
    first = ids_and_positions(client)
    id_a1, id_b, id_a2 = [row_id for row_id, _ in first]

    # New group: A, A, C. The two A's pair one-to-one in order with the old
    # A's; B leaves; C is new.
    r = put_sync(client, [A, A, C])
    assert r.status_code == 200
    rows = r.json()["sync_points"]
    assert [row["id"] for row in rows] == [id_a1, id_a2, rows[2]["id"]]
    assert id_b not in [row["id"] for row in rows]
    assert [row["position"] for row in rows] == [0, 1, 2]
    assert rows[2]["id"] not in (id_a1, id_a2, id_b)


def test_removed_ids_are_never_reused(client):
    put_sync(client, [A, B, C])
    ids_before = [row_id for row_id, _ in ids_and_positions(client)]
    put_sync(client, [A, C])  # B leaves the group
    surviving = [row_id for row_id, _ in ids_and_positions(client)]
    assert ids_before[1] not in surviving

    # A fresh point must not reuse B's retired number.
    r = put_sync(client, [A, C, D])
    new_id = r.json()["sync_points"][-1]["id"]
    assert new_id not in ids_before
    assert new_id > max(ids_before)


def test_resubmitting_identical_group_changes_nothing(client, db_path):
    put_sync(client, [A, B, C])
    install_write_audit(db_path)
    r = put_sync(client, [A, B, C])
    assert r.status_code == 200
    assert write_counts(db_path) == {}  # no row touched at all


# --------------------------------------------------------- minimal writes


def test_inserting_one_point_writes_only_that_row(client, db_path):
    put_sync(client, [A, B, C])
    install_write_audit(db_path)

    r = put_sync(client, [A, D, B, C])  # insert D between A and B
    assert r.status_code == 200
    counts = write_counts(db_path)
    assert counts == {"insert": 1}

    # Rows behind the insertion keep their ids and report shifted positions
    # without any position column being rewritten.
    rows = client.get("/api/sync-points").json()["sync_points"]
    assert [row["position"] for row in rows] == [0, 1, 2, 3]
    triples = [(row["a_from_ms"], row["a_to_ms"], row["b_ms"]) for row in rows]
    assert triples == [A, D, B, C]


def test_appending_and_prepending_write_one_row_each(client, db_path):
    put_sync(client, [A, B])
    install_write_audit(db_path)

    assert put_sync(client, [D, A, B]).status_code == 200
    assert write_counts(db_path) == {"insert": 1}

    assert put_sync(client, [D, A, B, C]).status_code == 200
    assert write_counts(db_path) == {"insert": 2}


def test_removing_one_point_writes_only_that_row(client, db_path):
    put_sync(client, [A, B, C])
    install_write_audit(db_path)

    r = put_sync(client, [A, C])  # B leaves
    assert r.status_code == 200
    assert write_counts(db_path) == {"delete": 1}
    assert [row["position"] for row in r.json()["sync_points"]] == [0, 1]


def test_correcting_one_triple_is_one_delete_plus_one_insert(client, db_path):
    put_sync(client, [A, B, C])
    old_ids = [row_id for row_id, _ in ids_and_positions(client)]
    install_write_audit(db_path)

    corrected_a = (1001, 1011, 5000)
    r = put_sync(client, [corrected_a, B, C])
    assert r.status_code == 200
    assert write_counts(db_path) == {"delete": 1, "insert": 1}

    rows = r.json()["sync_points"]
    assert rows[1]["id"] == old_ids[1] and rows[2]["id"] == old_ids[2]
    assert rows[0]["id"] not in old_ids


def test_many_midpoint_inserts_keep_dense_positions_without_rewrites(
    client, db_path
):
    put_sync(client, [A, B])
    install_write_audit(db_path)

    growing = [A]
    for point in [C, D, E, (7000, 7005, 11000)]:  # all consistent with delta 4000
        growing.insert(1, point)
        r = put_sync(client, growing + [B])
        assert r.status_code == 200, r.text
        rows = r.json()["sync_points"]
        assert [row["position"] for row in rows] == list(range(len(rows)))

    # Every correction only inserted rows; the original two were never updated.
    counts = write_counts(db_path)
    assert counts == {"insert": 4}


def test_reordering_points_preserves_all_ids(client, db_path):
    put_sync(client, [A, B, C])
    old = ids_and_positions(client)
    install_write_audit(db_path)

    r = put_sync(client, [C, A, B])  # anchors cross -> sparse re-key
    assert r.status_code == 200
    rows = r.json()["sync_points"]
    assert sorted(row["id"] for row in rows) == sorted(
        row_id for row_id, _ in old
    )
    assert [row["position"] for row in rows] == [0, 1, 2]
    # No row was inserted or deleted; only ordering-key updates happened.
    counts = write_counts(db_path)
    assert "insert" not in counts and "delete" not in counts
    assert counts.get("update", 0) > 0


# -------------------------------------------------- pairing / seq planning


class _FakeRow(dict):
    """Minimal stand-in for sqlite3.Row (keyed column access)."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - test helper only
            raise AttributeError(name) from exc

    def __init__(self, row_id, seq, triple):
        super().__init__(
            id=row_id,
            seq=seq,
            a_from_ms=triple[0],
            a_to_ms=triple[1],
            b_ms=triple[2],
        )


def test_pairing_helper_matches_duplicates_in_order():
    old_rows = [_FakeRow(1, 1024, A), _FakeRow(2, 2048, B), _FakeRow(3, 3072, A)]
    from app.domain import SyncPoint

    new_points = [SyncPoint(*A), SyncPoint(*A), SyncPoint(*C)]
    pairs, paired = _pair_points(old_rows, new_points)
    assert pairs == {0: 1, 1: 3}
    assert paired == {1, 3}


def test_seq_planner_keeps_anchor_keys_and_fills_midpoints():
    old_rows = [_FakeRow(1, 1024, A), _FakeRow(2, 2048, B), _FakeRow(3, 3072, C)]
    from app.domain import SyncPoint

    # Insert D between A and B; anchors 1024, 2048, 3072 stay put.
    new_points = [SyncPoint(*A), SyncPoint(*D), SyncPoint(*B), SyncPoint(*C)]
    pairs = {0: 1, 2: 2, 3: 3}
    seqs, rekeyed = _plan_sequences(new_points, pairs, old_rows)
    assert rekeyed is False
    assert seqs[0] == 1024 and seqs[2] == 2048 and seqs[3] == 3072
    assert 1024 < seqs[1] < 2048
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)


def test_seq_planner_rekeys_when_no_midpoint_room():
    old_rows = [_FakeRow(1, 1, A), _FakeRow(2, 2, B)]
    from app.domain import SyncPoint

    new_points = [SyncPoint(*A), SyncPoint(*D), SyncPoint(*B)]
    pairs = {0: 1, 2: 2}
    seqs, rekeyed = _plan_sequences(new_points, pairs, old_rows)
    assert rekeyed is True
    assert seqs == [1024, 2048, 3072]


def test_seq_planner_rekeys_when_anchors_cross():
    old_rows = [_FakeRow(1, 1024, A), _FakeRow(2, 2048, B), _FakeRow(3, 3072, C)]
    from app.domain import SyncPoint

    new_points = [SyncPoint(*C), SyncPoint(*B), SyncPoint(*A)]
    pairs = {0: 3, 1: 2, 2: 1}
    _, rekeyed = _plan_sequences(new_points, pairs, old_rows)
    assert rekeyed is True


# -------------------------------------------------- publication evidence


def _make_handover_and_publish(client):
    r = client.post(
        "/api/handovers",
        json={
            "label": "交接",
            "zone_a_from_ms": 1470,
            "zone_a_to_ms": 1480,
            "handover_b_ms": 5470,
        },
    )
    assert r.status_code == 201
    r = client.post("/api/handovers/1/publication")
    assert r.status_code == 201, r.text
    return r.json()


def test_publication_freezes_ids_and_positions_and_old_evidence_reads_verbatim(
    client,
):
    put_sync(client, [A, B])
    first = _make_handover_and_publish(client)
    signed_evidence = first["evidence"]["sync_points"]
    assert [(row["id"], row["position"]) for row in signed_evidence] == [
        (1, 0),
        (2, 1),
    ]

    # Append a point: existing flash numbers survive, the newcomer is position 2.
    put_sync(client, [A, B, C])
    current = client.get("/api/sync-points").json()["sync_points"]
    assert [(row["id"], row["position"]) for row in current] == [
        (1, 0),
        (2, 1),
        (3, 2),
    ]

    # The old announcement's evidence is read back exactly as signed.
    versions = client.get("/api/handovers/1/publications").json()["publications"]
    assert versions[0]["evidence"]["sync_points"] == signed_evidence
    assert len(versions[0]["evidence"]["sync_points"]) == 2


def test_republish_after_correction_records_current_ids_and_positions(client):
    put_sync(client, [A, B])
    make_handover = lambda: client.post(  # noqa: E731
        "/api/handovers",
        json={
            "label": "交接",
            "zone_a_from_ms": 1400,
            "zone_a_to_ms": 1600,
            "handover_b_ms": 5470,
        },
    )
    make_handover()
    first = client.post("/api/handovers/1/publication").json()
    assert first["revision"] == 1

    # Correction keeps the verdict in-zone but adds a point; auto-retraction is
    # not triggered, so retract manually to allow a fresh signature.
    r = put_sync(client, [A, B, C])
    assert r.json()["retracted_publications"] == []
    client.post("/api/handovers/1/publication/retraction", json={})

    second = client.post("/api/handovers/1/publication").json()
    assert second["revision"] == 2
    assert [(row["id"], row["position"]) for row in second["evidence"]["sync_points"]] == [
        (1, 0),
        (2, 1),
        (3, 2),
    ]
    # Revision 1's frozen evidence is untouched.
    versions = client.get("/api/handovers/1/publications").json()["publications"]
    assert len(versions[0]["evidence"]["sync_points"]) == 2


def test_auto_retraction_still_atomic_with_minimal_write_correction(client):
    put_sync(client, [A, B])  # delta [3990, 4000]
    client.post(
        "/api/handovers",
        json={
            "label": "交接",
            "zone_a_from_ms": 1470,
            "zone_a_to_ms": 1480,
            "handover_b_ms": 5470,
        },
    )
    assert client.post("/api/handovers/1/publication").status_code == 201

    # A correction that flips the verdict triggers the automatic retraction in
    # the same transaction as the point writes (both points change triples, so
    # two rows leave and two fresh rows enter -- no full-group rewrite).
    group_b = [(1035, 1040, 5000), (2035, 2040, 6000)]  # delta [3960, 3965]
    r = put_sync(client, group_b)
    assert r.status_code == 200
    auto = r.json()["retracted_publications"]
    assert len(auto) == 1
    assert auto[0]["close_reason"] == "sync_points_corrected_verdict_changed"
    assert client.get("/api/public/announcements").json()["announcements"] == []
    rows = client.get("/api/sync-points").json()["sync_points"]
    assert [row["position"] for row in rows] == [0, 1]
    # The old flash numbers left the group; the corrected ones take new ids.
    assert {row["id"] for row in rows} == {3, 4}


# ------------------------------------------------------------- legacy DB


def test_legacy_database_migrates_preserving_ids_and_autoincrement(db_path):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE race (id INTEGER PRIMARY KEY CHECK (id = 1), "
            "name TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO race VALUES (1, '接力赛', 'legacy')")
        conn.execute(
            "CREATE TABLE sync_point (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "race_id INTEGER NOT NULL, position INTEGER NOT NULL, "
            "a_from_ms INTEGER NOT NULL, a_to_ms INTEGER NOT NULL, "
            "b_ms INTEGER NOT NULL)"
        )
        conn.executemany(
            "INSERT INTO sync_point "
            "(id, race_id, position, a_from_ms, a_to_ms, b_ms) "
            "VALUES (?, 1, ?, ?, ?, ?)",
            [
                (10, 0, A[0], A[1], A[2]),
                (11, 1, B[0], B[1], B[2]),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    app = create_app(db_path)
    with TestClient(app) as client:
        rows = client.get("/api/sync-points").json()["sync_points"]
        assert [(row["id"], row["position"]) for row in rows] == [
            (10, 0),
            (11, 1),
        ]

        # Correcting on the migrated store keeps old ids and continues the
        # AUTOINCREMENT sequence past the largest preserved id.
        r = put_sync(client, [A, B, C])
        assert r.status_code == 200
        new_rows = r.json()["sync_points"]
        assert [row["id"] for row in new_rows] == [10, 11, 12]
        assert [row["position"] for row in new_rows] == [0, 1, 2]

    # The legacy position column is gone and the sparse key is in place.
    conn = sqlite3.connect(db_path)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(sync_point)")}
        assert "seq" in cols and "position" not in cols
    finally:
        conn.close()
