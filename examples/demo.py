#!/usr/bin/env python3
"""Runnable API example against a live server.

Usage:
    BASE_URL=http://127.0.0.1:8000 python3 examples/demo.py
"""

from __future__ import annotations

import json
import os
import sys

import httpx

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
RUN = os.environ.get("RUN_ID", "demo")


def show(label, response):
    print(f"\n--- {label} -> HTTP {response.status_code}")
    try:
        print(json.dumps(response.json(), indent=2, ensure_ascii=False))
    except Exception:
        print(response.text)


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=10)

    for pid, quota in ((f"p1-{RUN}", 1000), (f"p2-{RUN}", 1000), (f"p3-{RUN}", 1000)):
        r = c.post("/projects", json={"project_id": pid, "quota_bytes": quota})
        show(f"create project {pid}", r)

    block = {"digest": "sha256:shared-block", "length": 100}
    show(
        "register backup 1 (p1) sharing the block",
        c.post(
            "/backups",
            json={
                "backup_id": f"b1-{RUN}",
                "project_id": f"p1-{RUN}",
                "blocks": [block, block],  # duplicate ref counts once
            },
        ),
    )
    show(
        "register backup 2 (p2) sharing the same block",
        c.post(
            "/backups",
            json={"backup_id": f"b2-{RUN}", "project_id": f"p2-{RUN}", "blocks": [block]},
        ),
    )
    show(
        "register backup 3 (p3) sharing the same block",
        c.post(
            "/backups",
            json={"backup_id": f"b3-{RUN}", "project_id": f"p3-{RUN}", "blocks": [block]},
        ),
    )

    for pid in (f"p1-{RUN}", f"p2-{RUN}", f"p3-{RUN}"):
        show(f"usage {pid} (100 bytes split 34/33/33)", c.get(f"/projects/{pid}/usage"))

    show(
        "replay same backup (200, idempotent_replay=true)",
        c.post(
            "/backups",
            json={
                "backup_id": f"b1-{RUN}",
                "project_id": f"p1-{RUN}",
                "blocks": [block, block],
            },
        ),
    )
    show(
        "conflict: same backup id, different content (409)",
        c.post(
            "/backups",
            json={"backup_id": f"b1-{RUN}", "project_id": f"p1-{RUN}", "blocks": [{"digest": "sha256:x", "length": 5}]},
        ),
    )

    show("delete backup 3", c.delete(f"/backups/b3-{RUN}"))
    show(
        "usage p1 after p3 left (block now split 50/50)",
        c.get(f"/projects/p1-{RUN}/usage"),
    )
    show(
        "usage p2 after p3 left",
        c.get(f"/projects/p2-{RUN}/usage"),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
