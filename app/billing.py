"""Billing time helpers and pure interval-segmentation logic.

Billing granularity is the UTC whole second.  Every project has an effective
``used_bytes`` value per second, stored as sparse rows: a row whose
``effective_second`` is ``s`` applies from second ``s`` up to (but not
including) the next row's second.  Multiple writes landing in the same second
are charged according to the *last* effective usage (UPSERT in the service
layer).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Sequence


class BillingQueryError(ValueError):
    """Raised when a bill query is malformed or outside the billable range."""

    def __init__(self, code: str, message: str, **extra: object) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


def utc_now_second() -> int:
    """Current UTC time truncated to a whole second."""
    now = datetime.now(timezone.utc)
    return int(now.timestamp())


def second_to_iso(second: int) -> str:
    """Render a UTC whole second as an ISO-8601 ``...Z`` timestamp."""
    return datetime.fromtimestamp(second, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_whole_second(value: str, field: str) -> int:
    """Parse an ISO-8601 timestamp into a UTC whole second.

    Sub-second precision and naive (timezone-less) timestamps are rejected.
    """
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BillingQueryError(
            "INVALID_TIME_RANGE",
            f"{field!r} is not a valid ISO-8601 timestamp: {value!r}",
        ) from exc
    if parsed.tzinfo is None:
        raise BillingQueryError(
            "INVALID_TIME_RANGE",
            f"{field!r} must carry a timezone (use UTC, e.g. 2026-12-01T00:00:00Z)",
        )
    if parsed.microsecond != 0:
        raise BillingQueryError(
            "INVALID_TIME_RANGE",
            f"{field!r} must be a UTC whole second (no fractional seconds)",
        )
    return int(parsed.astimezone(timezone.utc).timestamp())


@dataclass(frozen=True)
class UsagePoint:
    """An effective-usage row: ``used_bytes`` applies starting at ``second``."""

    second: int
    used_bytes: int


@dataclass(frozen=True)
class BillSegment:
    start_second: int
    end_second: int
    used_bytes: int

    @property
    def byte_seconds(self) -> int:
        return (self.end_second - self.start_second) * self.used_bytes


def build_segments(
    points: Sequence[UsagePoint],
    start_second: int,
    end_second: int,
    billing_start: int,
) -> list[BillSegment]:
    """Split ``[start_second, end_second)`` into constant-usage segments.

    ``points`` are the project's sparse effective-usage rows (any rows at or
    before ``end_second``; they need not be pre-filtered).  Seconds before the
    first applicable row are billed at zero bytes.  Consecutive points holding
    the same byte value are merged so every returned segment really changes
    the charged amount.
    """
    if start_second < billing_start:
        earliest = second_to_iso(billing_start)
        raise BillingQueryError(
            "START_BEFORE_BILLING",
            "query start is earlier than the billing start",
            earliest_queryable=earliest,
            billing_start=earliest,
            billing_start_second=billing_start,
        )
    if end_second <= start_second:
        raise BillingQueryError(
            "INVALID_TIME_RANGE",
            "end must be a whole second strictly later than start",
        )
    now_second = utc_now_second()
    if end_second > now_second:
        raise BillingQueryError(
            "RANGE_NOT_ENDED",
            "only fully elapsed UTC whole-second intervals are billable; "
            "end must not be later than the current whole second",
            now_second=second_to_iso(now_second),
        )

    # Effective value just before ``start_second``: the last row at or before
    # the start (rows exactly at the start take effect *at* the start).
    active = 0
    timeline: list[UsagePoint] = []
    # Collapse rows sharing a second: last-write-wins, matching the UPSERT
    # guarantee of the storage layer.
    deduped: dict[int, int] = {}
    for point in sorted(points, key=lambda p: p.second):
        deduped[point.second] = point.used_bytes
    for second, used_bytes in deduped.items():
        point = UsagePoint(second, used_bytes)
        if point.second <= start_second:
            active = point.used_bytes
        elif point.second < end_second:
            timeline.append(point)

    segments: list[BillSegment] = []
    cursor = start_second
    current = active
    for point in timeline:
        if point.used_bytes == current:
            continue  # no change in charge: merge into the running segment
        if point.second > cursor:
            segments.append(BillSegment(cursor, point.second, current))
        cursor = point.second
        current = point.used_bytes
    if end_second > cursor:
        segments.append(BillSegment(cursor, end_second, current))
    return segments


def total_byte_seconds(segments: Sequence[BillSegment]) -> int:
    return sum(segment.byte_seconds for segment in segments)
