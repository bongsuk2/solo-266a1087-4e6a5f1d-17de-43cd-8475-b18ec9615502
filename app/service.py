"""Business logic for project quotas, deduplicated backup accounting and billing."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

import sqlite3

from .accounting import apportion
from .billing import (
    BillingQueryError,
    UsagePoint,
    build_segments,
    parse_whole_second,
    second_to_iso,
    total_byte_seconds,
    utc_now_second,
)
from .db import Database
from .schemas import BackupCreate, BackupOut, BlockSpec


class ServiceError(Exception):
    status_code = 400
    code = "ERROR"

    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        self.extra = extra

    def payload(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


class BillingError(ServiceError):
    status_code = 422

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message, **extra)
        self.code = code


class ProjectExists(ServiceError):
    status_code = 409
    code = "PROJECT_EXISTS"


class ProjectNotFound(ServiceError):
    status_code = 404
    code = "PROJECT_NOT_FOUND"


class BackupNotFound(ServiceError):
    status_code = 404
    code = "BACKUP_NOT_FOUND"


class BackupConflict(ServiceError):
    status_code = 409
    code = "BACKUP_CONFLICT"


class DigestLengthConflict(ServiceError):
    status_code = 409
    code = "DIGEST_LENGTH_CONFLICT"


class QuotaExceeded(ServiceError):
    status_code = 409
    code = "QUOTA_EXCEEDED"


def canonical_manifest(backup: BackupCreate) -> str:
    """Order-preserving canonical form used both for storage and identity."""
    return json.dumps(
        {
            "project_id": backup.project_id,
            "blocks": [{"digest": b.digest, "length": b.length} for b in backup.blocks],
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def manifest_digest(canonical: str) -> str:
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _refs(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT r.digest AS digest, b.project_id AS project_id "
        "FROM refs r JOIN backups b ON b.backup_id = r.backup_id"
    ).fetchall()
    return [(row["digest"], row["project_id"]) for row in rows]


def _lengths(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT digest, length FROM blocks").fetchall()
    return {row["digest"]: row["length"] for row in rows}


def _usage_snapshot(conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    project = conn.execute(
        "SELECT quota_bytes FROM projects WHERE id = ?", (project_id,)
    ).fetchone()
    if project is None:
        raise ProjectNotFound(f"project {project_id!r} is not registered")
    refs = _refs(conn)
    lengths = _lengths(conn)
    shares = apportion(refs, lengths).get(project_id, [])
    used = sum(share.share_bytes for share in shares)
    quota = int(project["quota_bytes"])
    return {
        "project_id": project_id,
        "quota_bytes": quota,
        "used_bytes": used,
        "remaining_bytes": quota - used,
        "referenced_blocks": len(shares),
        "shares": [
            {
                "digest": share.digest,
                "length": share.length,
                "sharer_count": share.sharer_count,
                "share_bytes": share.share_bytes,
            }
            for share in sorted(shares, key=lambda s: s.digest)
        ],
    }


def _blocks_of(canonical: str) -> list[BlockSpec]:
    parsed = json.loads(canonical)
    return [BlockSpec(**block) for block in parsed["blocks"]]


def _all_usage(conn: sqlite3.Connection) -> dict[str, int]:
    """Current per-project byte usage computed from live references."""
    shares = apportion(_refs(conn), _lengths(conn))
    return {
        project_id: sum(share.share_bytes for share in project_shares)
        for project_id, project_shares in shares.items()
    }


def _project_ids(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT id FROM projects").fetchall()
    return {row["id"] for row in rows}


def _upsert_usage(
    conn: sqlite3.Connection, effective_second: int, usage: dict[str, int]
) -> None:
    """Record the last effective usage of each project for a whole second.

    UPSERT implements "within the same second, the last effective usage wins".
    """
    conn.executemany(
        "INSERT INTO billing_usage (project_id, effective_second, used_bytes) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT (project_id, effective_second) "
        "DO UPDATE SET used_bytes = excluded.used_bytes",
        [(project_id, effective_second, used_bytes) for project_id, used_bytes in usage.items()],
    )


def ensure_billing_enabled(db: Database) -> int:
    """Seed billing once, from the usage already present in the volume.

    On first enablement every existing project (including projects with zero
    usage) gets a baseline row at the current UTC whole second, which is then
    persisted as the billing start.  Idempotent: later calls return the stored
    start without rewriting anything.
    """
    with db.transaction(write=True) as conn:
        row = conn.execute("SELECT billing_start FROM billing_meta WHERE id = 1").fetchone()
        if row is not None:
            return int(row["billing_start"])
        effective_second = max(utc_now_second(), 0)
        usage = {project_id: 0 for project_id in _project_ids(conn)}
        usage.update(_all_usage(conn))
        _upsert_usage(conn, effective_second, usage)
        conn.execute(
            "INSERT INTO billing_meta (id, billing_start) VALUES (1, ?)",
            (effective_second,),
        )
        return effective_second


def get_billing_status(db: Database) -> dict[str, Any]:
    with db.transaction() as conn:
        row = conn.execute("SELECT billing_start FROM billing_meta WHERE id = 1").fetchone()
    if row is None:
        return {"enabled": False, "billing_start": None, "billing_start_second": None}
    start = int(row["billing_start"])
    return {
        "enabled": True,
        "billing_start": second_to_iso(start),
        "billing_start_second": start,
    }


def _validate_manifest_blocks(blocks: list[BlockSpec]) -> None:
    seen: dict[str, int] = {}
    for block in blocks:
        if block.digest in seen and seen[block.digest] != block.length:
            raise DigestLengthConflict(
                f"manifest lists digest {block.digest!r} with lengths "
                f"{seen[block.digest]} and {block.length}"
            )
        seen[block.digest] = block.length


def create_project(db: Database, project_id: str, quota_bytes: int) -> dict[str, Any]:
    with db.transaction(write=True) as conn:
        existing = conn.execute(
            "SELECT quota_bytes FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if existing is not None:
            raise ProjectExists(
                f"project {project_id!r} already exists",
                existing_quota_bytes=int(existing["quota_bytes"]),
            )
        conn.execute(
            "INSERT INTO projects (id, quota_bytes) VALUES (?, ?)",
            (project_id, quota_bytes),
        )
    return {"project_id": project_id, "quota_bytes": quota_bytes}


def register_backup(db: Database, backup: BackupCreate) -> tuple[BackupOut, bool]:
    canonical = canonical_manifest(backup)
    hash_ = manifest_digest(canonical)
    _validate_manifest_blocks(backup.blocks)

    with db.transaction(write=True) as conn:
        project = conn.execute(
            "SELECT quota_bytes FROM projects WHERE id = ?", (backup.project_id,)
        ).fetchone()
        if project is None:
            raise ProjectNotFound(f"project {backup.project_id!r} is not registered")

        existing = conn.execute(
            "SELECT project_id, manifest_hash, manifest_json, created_at "
            "FROM backups WHERE backup_id = ?",
            (backup.backup_id,),
        ).fetchone()

        if existing is not None:
            if existing["manifest_hash"] != hash_:
                raise BackupConflict(
                    f"backup id {backup.backup_id!r} is already registered with a different manifest",
                    existing_project_id=existing["project_id"],
                )
            # Idempotent replay: nothing changes, so no billing row is written.
            replay = BackupOut(
                backup_id=backup.backup_id,
                project_id=existing["project_id"],
                blocks=_blocks_of(existing["manifest_json"]),
                created_at=existing["created_at"],
                idempotent_replay=True,
            )
            return replay, True

        # Snapshot before the mutation so only genuinely affected projects get
        # billing rows.  The billing write happens in this same transaction:
        # a quota rejection (or any other failure) rolls both back together.
        before_usage = _all_usage(conn)
        affected = set(before_usage)
        affected.add(backup.project_id)

        lengths = _lengths(conn)
        # Cross-check every manifest digest against the global block registry.
        for block in backup.blocks:
            known = lengths.get(block.digest)
            if known is not None and known != block.length:
                raise DigestLengthConflict(
                    f"digest {block.digest!r} is stored with length {known}, "
                    f"manifest says {block.length}"
                )

        # Projected accounting: existing live references plus this manifest.
        projected_lengths = dict(lengths)
        for block in backup.blocks:
            projected_lengths.setdefault(block.digest, block.length)
        projected_refs = _refs(conn)
        projected_refs.extend((block.digest, backup.project_id) for block in backup.blocks)

        shares = apportion(projected_refs, projected_lengths).get(backup.project_id, [])
        projected_used = sum(share.share_bytes for share in shares)
        quota = int(project["quota_bytes"])
        if projected_used > quota:
            raise QuotaExceeded(
                f"registering {backup.backup_id!r} would use {projected_used} bytes, "
                f"over quota {quota}",
                project_id=backup.project_id,
                quota_bytes=quota,
                projected_used_bytes=projected_used,
                over_by_bytes=projected_used - quota,
            )

        created_at = now_iso()
        for block in dict.fromkeys(b.digest for b in backup.blocks):
            length = projected_lengths[block]
            conn.execute(
                "INSERT OR IGNORE INTO blocks (digest, length) VALUES (?, ?)",
                (block, length),
            )
        conn.execute(
            "INSERT INTO backups (backup_id, project_id, manifest_hash, manifest_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (backup.backup_id, backup.project_id, hash_, canonical, created_at),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO refs (backup_id, digest) VALUES (?, ?)",
            [(backup.backup_id, block.digest) for block in backup.blocks],
        )

        after_usage = _all_usage(conn)
        changes = {
            pid: after_usage.get(pid, 0)
            for pid in affected
            if after_usage.get(pid, 0) != before_usage.get(pid, 0)
        }
        if changes:
            _upsert_usage(conn, utc_now_second(), changes)

    return (
        BackupOut(
            backup_id=backup.backup_id,
            project_id=backup.project_id,
            blocks=backup.blocks,
            created_at=created_at,
            idempotent_replay=False,
        ),
        False,
    )


def get_backup(db: Database, backup_id: str) -> BackupOut:
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT project_id, manifest_json, created_at FROM backups WHERE backup_id = ?",
            (backup_id,),
        ).fetchone()
    if row is None:
        raise BackupNotFound(f"backup {backup_id!r} is not registered")
    return BackupOut(
        backup_id=backup_id,
        project_id=row["project_id"],
        blocks=_blocks_of(row["manifest_json"]),
        created_at=row["created_at"],
    )


def delete_backup(db: Database, backup_id: str) -> dict[str, Any]:
    with db.transaction(write=True) as conn:
        row = conn.execute(
            "SELECT project_id FROM backups WHERE backup_id = ?", (backup_id,)
        ).fetchone()
        if row is None:
            raise BackupNotFound(f"backup {backup_id!r} is not registered")

        project_id = row["project_id"]
        # Every project currently billed may have its share recomputed after
        # the references disappear.
        before_usage = _all_usage(conn)
        before = _usage_snapshot(conn, project_id)
        conn.execute("DELETE FROM refs WHERE backup_id = ?", (backup_id,))
        conn.execute("DELETE FROM backups WHERE backup_id = ?", (backup_id,))
        # Deliberately no quota re-check: remaining projects may exceed quota.
        after = _usage_snapshot(conn, project_id)
        after_usage = _all_usage(conn)
        changes = {
            pid: after_usage.get(pid, 0)
            for pid in set(before_usage) | set(after_usage)
            if after_usage.get(pid, 0) != before_usage.get(pid, 0)
        }
        if changes:
            _upsert_usage(conn, utc_now_second(), changes)

    return {
        "backup_id": backup_id,
        "project_id": project_id,
        "deleted": True,
        "released_bytes": before["used_bytes"] - after["used_bytes"],
        "usage": after,
    }


def get_usage(db: Database, project_id: str) -> dict[str, Any]:
    with db.transaction() as conn:
        return _usage_snapshot(conn, project_id)


def get_bill(db: Database, project_id: str, start_text: str, end_text: str) -> dict[str, Any]:
    try:
        start_second = parse_whole_second(start_text, "start")
        end_second = parse_whole_second(end_text, "end")
    except BillingQueryError as exc:
        raise BillingError(exc.code, exc.message, **exc.extra) from exc

    with db.transaction() as conn:
        project = conn.execute(
            "SELECT 1 FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            raise ProjectNotFound(f"project {project_id!r} is not registered")
        meta = conn.execute(
            "SELECT billing_start FROM billing_meta WHERE id = 1"
        ).fetchone()
        if meta is None:
            # Billing has never been enabled; nothing is queryable yet.
            raise BillingError(
                "BILLING_NOT_ENABLED",
                "billing has not been enabled yet",
            )
        billing_start = int(meta["billing_start"])
        rows = conn.execute(
            "SELECT effective_second, used_bytes FROM billing_usage "
            "WHERE project_id = ? AND effective_second <= ? "
            "ORDER BY effective_second",
            (project_id, end_second),
        ).fetchall()

    points = [UsagePoint(int(row["effective_second"]), int(row["used_bytes"])) for row in rows]
    try:
        segments = build_segments(points, start_second, end_second, billing_start)
    except BillingQueryError as exc:
        raise BillingError(exc.code, exc.message, **exc.extra) from exc

    return {
        "project_id": project_id,
        "start": second_to_iso(start_second),
        "end": second_to_iso(end_second),
        "billing_start": second_to_iso(billing_start),
        "segments": [
            {
                "start": second_to_iso(segment.start_second),
                "end": second_to_iso(segment.end_second),
                "used_bytes": segment.used_bytes,
                "byte_seconds": segment.byte_seconds,
            }
            for segment in segments
        ],
        "total_byte_seconds": total_byte_seconds(segments),
    }
