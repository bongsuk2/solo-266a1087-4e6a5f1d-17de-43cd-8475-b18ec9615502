"""Property-style checks for the pure apportionment function."""

from __future__ import annotations

import random

from app.accounting import apportion, usage_by_project


def test_remainder_goes_to_lowest_project_ids():
    # Ordering is lexicographic on the project id, ascending.
    shares = apportion([("a", "p3"), ("a", "p2"), ("a", "p1")], {"a": 101})
    per_project = {p: sum(s.share_bytes for s in blocks) for p, blocks in shares.items()}
    assert per_project == {"p1": 34, "p2": 34, "p3": 33}

    shares = apportion([("a", "p10"), ("a", "p2"), ("a", "p1")], {"a": 101})
    per_project = {p: sum(s.share_bytes for s in blocks) for p, blocks in shares.items()}
    assert per_project == {"p1": 34, "p10": 34, "p2": 33}


def test_shares_always_sum_to_block_length():
    rng = random.Random(7)
    for _ in range(200):
        projects = [f"p{i}" for i in range(rng.randint(1, 6))]
        lengths = {f"d{i}": rng.randint(0, 500) for i in range(rng.randint(1, 5))}
        refs = []
        for digest in lengths:
            for project in projects:
                if rng.random() < 0.7:
                    refs.append((digest, project))
                    if rng.random() < 0.5:
                        refs.append((digest, project))  # duplicate reference
        shares = apportion(refs, lengths)
        by_digest = {}
        for blocks in shares.values():
            for block in blocks:
                by_digest.setdefault(block.digest, []).append(block.share_bytes)
        for digest, parts in by_digest.items():
            assert len(parts) == len(set(p for d, p in refs if d == digest))
            assert sum(parts) == lengths[digest]


def test_result_does_not_depend_on_reference_order():
    refs = [("a", "p1"), ("a", "p2"), ("b", "p1")]
    assert usage_by_project(refs, {"a": 10, "b": 3}) == usage_by_project(
        list(reversed(refs)), {"b": 3, "a": 10}
    )
