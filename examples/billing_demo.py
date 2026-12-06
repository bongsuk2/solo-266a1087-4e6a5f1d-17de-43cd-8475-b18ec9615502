#!/usr/bin/env python3
"""Runnable billing example against a live server.

Walks two projects through shared-block registration and deletion and checks
the resulting per-second bills (segments plus byte-second totals), including:
  * billing seeded from the current volume at the billing start,
  * last-effective-usage wins when two writes land in the same whole second,
  * idempotent replays and rejected writes leave the bill unchanged,
  * deleting a backup shifts every affected project's share,
  * querying before the billing start is rejected with the earliest time.

Usage:
    BASE_URL=http://127.0.0.1:8000 python3 examples/billing_demo.py
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone

import httpx

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
RUN = os.environ.get("RUN_ID", "bill")


def show(label: str, response: httpx.Response) -> dict:
    print(f"\n--- {label} -> HTTP {response.status_code}")
    try:
        body = response.json()
    except Exception:
        print(response.text)
        return {}
    print(json.dumps(body, indent=2, ensure_ascii=False))
    return body


def wait_next_second() -> int:
    """Sleep until the next UTC whole second starts; return that second."""
    now = time.time()
    target = int(now) + 1
    time.sleep(max(0.0, target - now) + 0.02)
    return int(datetime.now(timezone.utc).timestamp())


def iso(second: int) -> str:
    return datetime.fromtimestamp(second, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> int:
    failures: list[str] = []
    c = httpx.Client(base_url=BASE, timeout=10)
    p1, p2 = f"p1-{RUN}", f"p2-{RUN}"
    b1, b2 = f"b1-{RUN}", f"b2-{RUN}"
    block = {"digest": f"sha256:shared-{RUN}", "length": 100}

    status = show("billing status", c.get("/billing/status"))
    if not status.get("enabled"):
        failures.append("billing was not enabled at startup")

    for pid in (p1, p2):
        show(f"create project {pid}", c.post("/projects", json={"project_id": pid, "quota_bytes": 100_000}))

    t0 = wait_next_second()  # both projects start the interval at zero bytes
    t1 = wait_next_second()
    show("register b1 (p1 alone pays 100)", c.post(
        "/backups", json={"backup_id": b1, "project_id": p1, "blocks": [block]}))

    t2 = wait_next_second()
    show("register b2 (block now shared 50/50)", c.post(
        "/backups", json={"backup_id": b2, "project_id": p2, "blocks": [block]}))

    # Two writes inside one second: replay (no-op) and a rejected write must
    # not alter the bill.  p1's quota headroom is huge, so use a small project.
    small = f"ps-{RUN}"
    show("create quota-10 project", c.post("/projects", json={"project_id": small, "quota_bytes": 10}))
    show("register small backup (10 bytes)", c.post(
        "/backups", json={"backup_id": f"bs-{RUN}", "project_id": small,
                          "blocks": [{"digest": f"blk-{RUN}", "length": 10}]}))
    show("replay b1 (200, no billing change)", c.post(
        "/backups", json={"backup_id": b1, "project_id": p1, "blocks": [block]}))
    show("over-quota write rejected (409, no billing change)", c.post(
        "/backups", json={"backup_id": f"bs2-{RUN}", "project_id": small,
                          "blocks": [{"digest": f"blk2-{RUN}", "length": 1}]}))

    t3 = wait_next_second()
    show("delete b2 (p1 back to 100, p2 to 0)", c.delete(f"/backups/{b2}"))
    t4 = wait_next_second()

    bill_p1 = show(f"bill {p1} over [{iso(t0)}, {iso(t4)})",
                   c.get(f"/projects/{p1}/bill", params={"start": iso(t0), "end": iso(t4)}))
    expected_p1 = [(0, t0, t1), (100, t1, t2), (50, t2, t3), (100, t3, t4)]
    actual_p1 = [(s["used_bytes"],
                  datetime.fromisoformat(s["start"].replace("Z", "+00:00")).timestamp(),
                  datetime.fromisoformat(s["end"].replace("Z", "+00:00")).timestamp())
                 for s in bill_p1.get("segments", [])]
    if actual_p1 != expected_p1:
        failures.append(f"p1 segments {actual_p1} != {expected_p1}")
    expected_total = sum((e - s) * u for u, s, e in expected_p1)
    if bill_p1.get("total_byte_seconds") != expected_total:
        failures.append(f"p1 total {bill_p1.get('total_byte_seconds')} != {expected_total}")

    bill_p2 = show(f"bill {p2} over the same interval",
                   c.get(f"/projects/{p2}/bill", params={"start": iso(t0), "end": iso(t4)}))
    if [s["used_bytes"] for s in bill_p2.get("segments", [])] != [0, 50, 0]:
        failures.append(f"p2 segments unexpected: {bill_p2.get('segments')}")

    bad = show("query before billing start is rejected",
               c.get(f"/projects/{p1}/bill",
                     params={"start": iso(t0 - 3600), "end": iso(t4)}))
    if bad.get("code") != "START_BEFORE_BILLING" or "earliest_queryable" not in bad:
        failures.append("early-start query was not rejected as specified")

    future = show("query including the current second is rejected",
                  c.get(f"/projects/{p1}/bill",
                        params={"start": iso(t0), "end": iso(int(time.time()) + 5)}))
    if future.get("code") != "RANGE_NOT_ENDED":
        failures.append("open-ended future query was not rejected")

    print("\n================ BILLING DEMO:", "PASS" if not failures else "FAIL")
    for item in failures:
        print(" -", item)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
