"""End-to-end tests.  Run with: pytest -q"""

from __future__ import annotations

import concurrent.futures
import threading

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    app = create_app(str(db_path))
    with TestClient(app) as c:
        yield c


def make_project(client, pid, quota):
    r = client.post("/projects", json={"project_id": pid, "quota_bytes": quota})
    assert r.status_code == 201, r.text


def register(client, bid, pid, blocks):
    r = client.post(
        "/backups",
        json={
            "backup_id": bid,
            "project_id": pid,
            "blocks": [{"digest": d, "length": n} for d, n in blocks],
        },
    )
    return r


def test_share_apportionment_and_duplicate_refs(client):
    make_project(client, "p1", 10_000)
    make_project(client, "p2", 10_000)
    make_project(client, "p3", 10_000)

    assert register(client, "b1", "p1", [("a", 100), ("a", 100), ("b", 50)]).status_code == 201
    assert register(client, "b2", "p2", [("a", 100), ("b", 50)]).status_code == 201
    assert register(client, "b3", "p3", [("a", 100)]).status_code == 201

    # a: 100 bytes among p1,p2,p3 -> 34/33/33 (p1 first gets remainder)
    # b:  50 bytes among p1,p2     -> 25/25
    u1 = client.get("/projects/p1/usage").json()
    u2 = client.get("/projects/p2/usage").json()
    u3 = client.get("/projects/p3/usage").json()
    assert u1["used_bytes"] == 34 + 25
    assert u2["used_bytes"] == 33 + 25
    assert u3["used_bytes"] == 33
    assert u1["remaining_bytes"] == 10_000 - 59
    assert u1["referenced_blocks"] == 2  # duplicate "a" counted once


def test_idempotent_replay_and_conflicts(client):
    make_project(client, "p1", 10_000)
    first = register(client, "b1", "p1", [("a", 10)])
    assert first.status_code == 201
    again = register(client, "b1", "p1", [("a", 10)])
    assert again.status_code == 200
    assert again.json()["idempotent_replay"] is True

    different = register(client, "b1", "p1", [("a", 11)])
    assert different.status_code == 409
    assert different.json()["code"] == "BACKUP_CONFLICT"

    # same digest, different length, different backup id
    other = register(client, "b2", "p1", [("a", 11)])
    assert other.status_code == 409
    assert other.json()["code"] == "DIGEST_LENGTH_CONFLICT"


def test_quota_rejection_is_all_or_nothing(client):
    make_project(client, "p1", 100)
    ok = register(client, "b1", "p1", [("a", 60)])
    assert ok.status_code == 201
    over = register(client, "b2", "p1", [("b", 50)])
    assert over.status_code == 409
    assert over.json()["code"] == "QUOTA_EXCEEDED"
    assert client.get("/backups/b2").status_code == 404
    u = client.get("/projects/p1/usage").json()
    assert u["used_bytes"] == 60
    assert client.get("/backups/b1").json()["blocks"] == [{"digest": "a", "length": 60}]


def test_quota_uses_post_registration_shares(client):
    """New backup may lower per-block cost for the project via extra sharers."""
    make_project(client, "p1", 100)
    make_project(client, "p2", 100)
    # p1 references block "a" (100 bytes) alone: needs 100 -> accepted.
    assert register(client, "b1", "p1", [("a", 100)]).status_code == 201
    # p1 now references new 90-byte block "c" alone: projected 190 > 100 -> rejected.
    assert register(client, "b2", "p1", [("c", 90)]).status_code == 409
    # p2 referencing the *same* block "a" is charged 50, not 100: accepted.
    assert register(client, "b3", "p2", [("a", 100)]).status_code == 201
    # Now p2 needs a second 100-byte block alone: used=50 +100 -> 150 > 100.
    assert register(client, "b4", "p2", [("d", 100)]).status_code == 409


def test_delete_effects(client):
    make_project(client, "p1", 10_000)
    make_project(client, "p2", 10_000)
    assert register(client, "b1", "p1", [("a", 100)]).status_code == 201
    assert register(client, "b2", "p2", [("a", 100)]).status_code == 201
    assert client.get("/projects/p1/usage").json()["used_bytes"] == 50

    d = client.delete("/backups/b2")
    assert d.status_code == 200
    assert d.json()["released_bytes"] == 50
    # p1 alone now pays the full block.
    assert client.get("/projects/p1/usage").json()["used_bytes"] == 100
    # p2's usage after deletion is still queryable; deleting is accepted despite the shift.
    assert client.get("/projects/p2/usage").json()["used_bytes"] == 0
    assert client.delete("/backups/b1").status_code == 200
    assert client.get("/projects/p1/usage").json()["used_bytes"] == 0


def test_delete_drives_other_project_over_quota(client):
    make_project(client, "p1", 10_000)
    make_project(client, "p2", 100)
    # 100-byte block shared 4 ways among p1,p2,x1,x2 -> p2 pays 25.
    for pid in ("x1", "x2"):
        make_project(client, pid, 10_000)
    assert register(client, "b1", "p1", [("a", 100)]).status_code == 201
    assert register(client, "b2", "p2", [("a", 100)]).status_code == 201
    assert register(client, "b3", "x1", [("a", 100)]).status_code == 201
    assert register(client, "b4", "x2", [("a", 100)]).status_code == 201
    assert client.get("/projects/p2/usage").json()["used_bytes"] == 25
    # p2 also stores a 70-byte block alone -> 95 total, within 100.
    assert register(client, "b5", "p2", [("z", 70)]).status_code == 201
    assert client.get("/projects/p2/usage").json()["used_bytes"] == 95

    # x2 leaves; p2's share of "a" grows 25 -> 33 -> 103 > 100.
    assert client.delete("/backups/b4").status_code == 200
    u = client.get("/projects/p2/usage").json()
    assert u["used_bytes"] == 33 + 70
    assert u["remaining_bytes"] == -3  # overshoot tolerated
    # Further registration is still judged against remaining (negative) headroom.
    assert register(client, "b6", "p2", [("z2", 0)]).status_code == 409
    assert register(client, "b7", "p2", [("z3", 1)]).status_code == 409


def test_concurrent_registration_respects_quota(client):
    make_project(client, "p1", 50)
    barrier = threading.Barrier(8)

    def attempt(i):
        barrier.wait()
        return client.post(
            "/backups",
            json={
                "backup_id": f"c{i}",
                "project_id": "p1",
                "blocks": [{"digest": f"unique-{i}", "length": 10}],
            },
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))

    accepted = [r for r in results if r.status_code == 201]
    rejected = [r for r in results if r.status_code == 409]
    assert len(rejected) == 3, [r.text for r in results]
    assert len(accepted) == 5
    usage = client.get("/projects/p1/usage").json()
    assert usage["used_bytes"] == 50
    assert usage["remaining_bytes"] == 0
    # Every accepted backup exists, every rejected one does not.
    for i, r in enumerate(results):
        got = client.get(f"/backups/c{i}")
        assert got.status_code == (200 if r.status_code == 201 else 404)


def test_concurrent_same_backup_id_is_idempotent(client):
    make_project(client, "p1", 10_000)
    barrier = threading.Barrier(4)
    payload = {
        "backup_id": "same",
        "project_id": "p1",
        "blocks": [{"digest": "a", "length": 10}],
    }

    def attempt(_):
        barrier.wait()
        return client.post("/backups", json=payload)

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(attempt, range(4)))
    codes = sorted(r.status_code for r in results)
    assert codes[0] == 200  # replays after the first creation
    assert 201 in codes
    assert client.get("/projects/p1/usage").json()["used_bytes"] == 10


def test_replay_is_not_rechecked_against_quota(client):
    make_project(client, "p1", 10_000)
    make_project(client, "p2", 100)
    # p2 alone owns a 100-byte block.
    assert register(client, "b1", "p2", [("a", 100)]).status_code == 201
    assert client.get("/projects/p2/usage").json()["remaining_bytes"] == 0
    # p1 shares it, halving p2's cost to 50.
    assert register(client, "b2", "p1", [("a", 100)]).status_code == 201
    # p2 still fits; now delete p1, p2 pays 100 again -> exactly at quota.
    assert client.delete("/backups/b2").status_code == 200
    assert client.get("/projects/p2/usage").json()["used_bytes"] == 100
    # A replay of an existing backup must not be rejected by quota.
    replay = register(client, "b1", "p2", [("a", 100)])
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True


def test_same_backup_id_other_project_is_conflict(client):
    make_project(client, "p1", 1000)
    make_project(client, "p2", 1000)
    assert register(client, "b1", "p1", [("a", 10)]).status_code == 201
    other = register(client, "b1", "p2", [("a", 10)])
    assert other.status_code == 409
    assert other.json()["code"] == "BACKUP_CONFLICT"


def test_conflicting_digest_length_leaves_no_trace(client):
    make_project(client, "p1", 1000)
    make_project(client, "p2", 1000)
    assert register(client, "b1", "p1", [("a", 10)]).status_code == 201
    bad = register(client, "b2", "p2", [("a", 11)])
    assert bad.status_code == 409
    assert client.get("/backups/b2").status_code == 404
    assert client.get("/projects/p2/usage").json()["used_bytes"] == 0
