#!/usr/bin/env python3
"""Fire N concurrent registrations at a live server and verify the quota holds.

Usage:
    BASE_URL=http://127.0.0.1:8000 python3 examples/concurrency_check.py
"""

from __future__ import annotations

import concurrent.futures
import os
import sys

import httpx

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
RUN = os.environ.get("RUN_ID", "conc")
WORKERS = int(os.environ.get("WORKERS", "20"))
QUOTA = 50  # 5 blocks of 10 bytes fit, 15 must be rejected
BLOCK = 10


def main() -> int:
    pid = f"p-{RUN}"
    with httpx.Client(base_url=BASE, timeout=30) as c:
        c.post("/projects", json={"project_id": pid, "quota_bytes": QUOTA})

    def attempt(i: int) -> int:
        with httpx.Client(base_url=BASE, timeout=30) as c:
            r = c.post(
                "/backups",
                json={
                    "backup_id": f"b-{RUN}-{i}",
                    "project_id": pid,
                    "blocks": [{"digest": f"blk-{RUN}-{i}", "length": BLOCK}],
                },
            )
            return r.status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        codes = list(pool.map(attempt, range(WORKERS)))

    accepted = codes.count(201)
    rejected = codes.count(409)
    with httpx.Client(base_url=BASE, timeout=30) as c:
        usage = c.get(f"/projects/{pid}/usage").json()

    print(f"accepted={accepted} rejected={rejected} used={usage['used_bytes']} quota={usage['quota_bytes']}")
    ok = (
        accepted == QUOTA // BLOCK
        and rejected == WORKERS - accepted
        and usage["used_bytes"] <= QUOTA
        and usage["used_bytes"] == accepted * BLOCK
    )
    print("CONCURRENCY CHECK:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
