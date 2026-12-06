"""Unit tests for the pure billing segmentation logic."""

from __future__ import annotations

import pytest

from app.billing import (
    BillingQueryError,
    UsagePoint,
    build_segments,
    parse_whole_second,
    second_to_iso,
    total_byte_seconds,
)


def test_parse_and_render_whole_seconds():
    from datetime import datetime, timezone

    expected = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
    assert parse_whole_second("2026-12-01T00:00:00Z", "start") == expected
    assert second_to_iso(expected) == "2026-12-01T00:00:00Z"
    # Offset timestamps are normalised to UTC.
    assert parse_whole_second("2026-12-01T02:00:00+02:00", "start") == expected


def test_parse_rejects_fractional_and_naive_timestamps():
    with pytest.raises(BillingQueryError) as exc:
        parse_whole_second("2026-12-01T00:00:00.5Z", "start")
    assert exc.value.code == "INVALID_TIME_RANGE"
    with pytest.raises(BillingQueryError):
        parse_whole_second("2026-12-01T00:00:00", "start")
    with pytest.raises(BillingQueryError):
        parse_whole_second("not-a-timestamp", "start")


def test_segments_with_no_points_bill_zero():
    segs = build_segments([], 100, 110, billing_start=100)
    assert len(segs) == 1
    assert (segs[0].start_second, segs[0].end_second, segs[0].used_bytes) == (100, 110, 0)
    assert total_byte_seconds(segs) == 0


def test_segments_split_at_effective_seconds_and_sum_byte_seconds():
    # usage 10 from second 100, then 30 from second 105.
    points = [UsagePoint(100, 10), UsagePoint(105, 30)]
    segs = build_segments(points, 100, 110, billing_start=100)
    assert [(s.start_second, s.end_second, s.used_bytes) for s in segs] == [
        (100, 105, 10),
        (105, 110, 30),
    ]
    # 5s * 10 + 5s * 30
    assert total_byte_seconds(segs) == 200


def test_value_active_before_query_start_is_carried_in():
    points = [UsagePoint(90, 7), UsagePoint(105, 3)]
    segs = build_segments(points, 100, 110, billing_start=90)
    assert [(s.start_second, s.end_second, s.used_bytes) for s in segs] == [
        (100, 105, 7),
        (105, 110, 3),
    ]


def test_equal_consecutive_values_are_merged():
    points = [UsagePoint(100, 5), UsagePoint(103, 5), UsagePoint(106, 9)]
    segs = build_segments(points, 100, 110, billing_start=100)
    assert [(s.start_second, s.end_second, s.used_bytes) for s in segs] == [
        (100, 106, 5),
        (106, 110, 9),
    ]


def test_points_sharing_a_second_collapse_last_write_wins():
    points = [UsagePoint(105, 9), UsagePoint(105, 7)]
    segs = build_segments(points, 100, 110, billing_start=100)
    assert [(s.start_second, s.end_second, s.used_bytes) for s in segs] == [
        (100, 105, 0),
        (105, 110, 7),
    ]


def test_point_at_end_second_does_not_enter_the_interval():
    points = [UsagePoint(100, 5), UsagePoint(110, 99)]
    segs = build_segments(points, 100, 110, billing_start=100)
    assert len(segs) == 1
    assert (segs[0].start_second, segs[0].end_second, segs[0].used_bytes) == (100, 110, 5)


def test_start_before_billing_start_is_rejected_with_earliest_time():
    with pytest.raises(BillingQueryError) as exc:
        build_segments([], 99, 110, billing_start=100)
    assert exc.value.code == "START_BEFORE_BILLING"
    assert exc.value.extra["earliest_queryable"] == second_to_iso(100)


def test_invalid_ranges():
    with pytest.raises(BillingQueryError):
        build_segments([], 100, 100, billing_start=100)
    with pytest.raises(BillingQueryError):
        build_segments([], 110, 100, billing_start=100)
