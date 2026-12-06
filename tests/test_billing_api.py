"""End-to-end tests for the billing API.  Run with: pytest -q"""

from __future__ import annotations

import concurrent.futures
import threading

import pytest
from fastapi.testclient import TestClient

from app import billing as billing_mod
from app import service
from app.db import Database
from app.main import create_app


@pytest.fixture()
def clock(monkeypatch):
    """Deterministic UTC whole-second clock shared by service and query code."""
    state = {"now": 1_790_000_000}  # a fixed point in the past
    monkeypatch.setattr(service, "utc_now_second", lambda: state["now"])
    monkeypatch.setattr(billing_mod, "utc_now_second", lambda: state["now"])
    return state


@pytest.fixture()
def client(tmp_path, clock):
    db_path = tmp_path / "test.db"
    app = create_app(str(db_path))
    with TestClient(app) as c:
        c.db_path = str(db_path)
        yield c


def iso(second: int) -> str:
    return billing_mod.second_to_iso(second)


def make_project(client, pid, quota=1_000_000):
    r = client.post("/projects", json={"project_id": pid, "quota_bytes": quota})
    assert r.status_code == 201, r.text


def register(client, bid, pid, blocks):
    return client.post(
        "/backups",
        json={
            "backup_id": bid,
            "project_id": pid,
            "blocks": [{"digest": d, "length": n} for d, n in blocks],
        },
    )


def bill(client, pid, start, end):
    return client.get(f"/projects/{pid}/bill", params={"start": iso(start), "end": iso(end)})


def test_billing_status_reports_persisted_start(client, clock):
    r = client.get("/billing/status")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True
    assert body["billing_start"] == iso(clock["now"])
    assert body["billing_start_second"] == clock["now"]


def test_bill_seeded_zero_for_fresh_projects(client, clock):
    make_project(client, "p1")
    t0 = clock["now"]
    clock["now"] += 5
    r = bill(client, "p1", t0, clock["now"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total_byte_seconds"] == 0
    assert body["segments"] == [
        {"start": iso(t0), "end": iso(clock["now"]), "used_bytes": 0, "byte_seconds": 0}
    ]


def test_shared_apportionment_changes_flow_into_bill(client, clock):
    make_project(client, "p1")
    make_project(client, "p2")
    t0 = clock["now"]

    clock["now"] += 2
    t1 = clock["now"]
    assert register(client, "b1", "p1", [("a", 100)]).status_code == 201  # p1 pays 100

    clock["now"] += 2
    t2 = clock["now"]
    assert register(client, "b2", "p2", [("a", 100)]).status_code == 201  # 50 / 50

    clock["now"] += 2
    t3 = clock["now"]
    assert client.delete("/backups/b2").status_code == 200  # p1 back to 100, p2 -> 0

    clock["now"] += 2
    t4 = clock["now"]

    body = bill(client, "p1", t0, t4).json()
    assert [(s["used_bytes"], s["start"], s["end"]) for s in body["segments"]] == [
        (0, iso(t0), iso(t1)),
        (100, iso(t1), iso(t2)),
        (50, iso(t2), iso(t3)),
        (100, iso(t3), iso(t4)),
    ]
    # 2s*0 + 2s*100 + 2s*50 + 2s*100
    assert body["total_byte_seconds"] == 500
    # Segment durations partition the whole interval without gaps.
    assert body["segments"][0]["start"] == iso(t0)
    assert body["segments"][-1]["end"] == iso(t4)
    assert sum(
        billing_mod.parse_whole_second(s["end"], "end")
        - billing_mod.parse_whole_second(s["start"], "start")
        for s in body["segments"]
    ) == t4 - t0

    p2 = bill(client, "p2", t0, t4).json()
    assert [(s["used_bytes"]) for s in p2["segments"]] == [0, 50, 0]
    assert p2["total_byte_seconds"] == 2 * 50


def test_same_second_charges_last_effective_usage(client, clock):
    make_project(client, "p1")
    make_project(client, "p2")
    t0 = clock["now"]
    clock["now"] += 3
    t_change = clock["now"]
    # Two writes inside the same whole second: only the final usage is billed.
    assert register(client, "b1", "p1", [("a", 100)]).status_code == 201
    assert register(client, "b2", "p2", [("a", 100)]).status_code == 201
    clock["now"] += 2
    t_end = clock["now"]

    body = bill(client, "p1", t0, t_end).json()
    assert [(s["start"], s["end"], s["used_bytes"]) for s in body["segments"]] == [
        (iso(t0), iso(t_change), 0),
        (iso(t_change), iso(t_end), 50),  # last effective value in that second
    ]


def test_failed_write_and_replay_do_not_change_bill(client, clock):
    make_project(client, "p1", quota=10)
    t0 = clock["now"]
    clock["now"] += 2
    assert register(client, "b1", "p1", [("a", 10)]).status_code == 201
    clock["now"] += 2
    # Over quota -> rejected, rolls back including any billing write.
    rejected = register(client, "b2", "p1", [("b", 1)])
    assert rejected.status_code == 409
    # Idempotent replay -> no new billing row.
    replay = register(client, "b1", "p1", [("a", 10)])
    assert replay.status_code == 200 and replay.json()["idempotent_replay"] is True
    clock["now"] += 3
    t_end = clock["now"]

    body = bill(client, "p1", t0, t_end).json()
    assert [s["used_bytes"] for s in body["segments"]] == [0, 10]
    assert body["total_byte_seconds"] == (t_end - (t0 + 2)) * 10


def test_start_before_billing_start_is_rejected_with_earliest_time(client, clock):
    make_project(client, "p1")
    start = clock["now"]
    r = bill(client, "p1", start - 1, start + 1)
    assert r.status_code == 422
    payload = r.json()
    assert payload["code"] == "START_BEFORE_BILLING"
    assert payload["earliest_queryable"] == iso(clock["now"])
    assert payload["billing_start_second"] == clock["now"]


def test_ended_interval_and_shape_validation(client, clock):
    make_project(client, "p1")
    t0 = clock["now"]
    # end in the (fake) future -> not a fully elapsed interval
    r = bill(client, "p1", t0, t0 + 1)
    assert r.status_code == 422
    assert r.json()["code"] == "RANGE_NOT_ENDED"
    # end <= start
    clock["now"] += 5
    r = bill(client, "p1", t0 + 2, t0 + 2)
    assert r.status_code == 422
    assert r.json()["code"] == "INVALID_TIME_RANGE"
    # fractional seconds
    r = client.get(
        "/projects/p1/bill",
        params={"start": iso(t0)[:-1] + ".5Z", "end": iso(t0 + 1)},
    )
    assert r.status_code == 422
    assert r.json()["code"] == "INVALID_TIME_RANGE"


def test_bill_unknown_project_is_404(client, clock):
    r = bill(client, "ghost", clock["now"], clock["now"] + 1)
    assert r.status_code == 404
    assert r.json()["code"] == "PROJECT_NOT_FOUND"


def test_bill_survives_restart_on_same_volume(client, clock):
    make_project(client, "p1")
    make_project(client, "p2")
    t0 = clock["now"]
    clock["now"] += 2
    register(client, "b1", "p1", [("a", 100)])
    clock["now"] += 2
    register(client, "b2", "p2", [("a", 100)])
    clock["now"] += 2
    t_end = clock["now"]

    before = bill(client, "p1", t0, t_end).json()

    # Simulate a process restart against the same persisted volume.
    with TestClient(create_app(client.db_path)) as restarted:
        after = restarted.get(
            "/projects/p1/bill", params={"start": iso(t0), "end": iso(t_end)}
        ).json()
        status = restarted.get("/billing/status").json()

    assert after == before
    assert status["billing_start"] == iso(t0)
    assert after["total_byte_seconds"] == 2 * 100 + 2 * 50


def test_first_enablement_bills_from_usage_already_in_volume(tmp_path, clock):
    # Build a "legacy" volume containing backups but no billing history.
    db_path = tmp_path / "legacy.db"
    db = Database(str(db_path))
    db.initialize()
    with db.transaction(write=True) as conn:
        conn.execute("INSERT INTO projects (id, quota_bytes) VALUES ('p1', 1000)")
        conn.execute("INSERT INTO projects (id, quota_bytes) VALUES ('p2', 1000)")
        conn.execute("INSERT INTO blocks (digest, length) VALUES ('a', 100)")
        conn.execute(
            "INSERT INTO backups (backup_id, project_id, manifest_hash, manifest_json, created_at) "
            "VALUES ('b1', 'p1', 'h1', '{}', '2026-01-01T00:00:00+00:00')"
        )
        conn.execute("INSERT INTO refs (backup_id, digest) VALUES ('b1', 'a')")
        assert conn.execute("SELECT COUNT(*) FROM billing_meta").fetchone()[0] == 0

    with TestClient(create_app(str(db_path))) as c:
        status = c.get("/billing/status").json()
        assert status["enabled"] is True
        start = clock["now"]
        clock["now"] += 4
        body = c.get(
            "/projects/p1/bill",
            params={"start": iso(start), "end": iso(clock["now"])},
        ).json()
        # Existing 100-byte usage is the baseline from the billing start.
        assert body["segments"] == [
            {"start": iso(start), "end": iso(clock["now"]), "used_bytes": 100,
             "byte_seconds": 400}
        ]
        assert body["total_byte_seconds"] == 400
        # p2 existed but had no references: zero baseline.
        p2 = c.get(
            "/projects/p2/bill",
            params={"start": iso(start), "end": iso(clock["now"])},
        ).json()
        assert p2["total_byte_seconds"] == 0


def test_concurrent_writes_leave_a_consistent_bill(client, clock):
    make_project(client, "p1", quota=10_000)
    t0 = clock["now"]
    clock["now"] += 2
    barrier = threading.Barrier(8)

    def attempt(i):
        barrier.wait()
        return register(client, f"c{i}", "p1", [(f"blk-{i}", 10)])

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))
    assert all(r.status_code == 201 for r in results)
    clock["now"] += 3
    t_end = clock["now"]

    first = bill(client, "p1", t0, t_end).json()
    # Repeated reads of the same elapsed interval must be identical.
    for _ in range(5):
        assert bill(client, "p1", t0, t_end).json() == first
    # Final usage 80 bytes charged from the write second onward.
    assert first["segments"][-1]["used_bytes"] == 80
    expected = (clock["now"] - (t0 + 2)) * 80
    assert first["total_byte_seconds"] == expected
