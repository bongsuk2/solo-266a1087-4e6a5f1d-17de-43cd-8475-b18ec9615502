"""Reference-based cost apportionment for deduplicated blocks.

A block is stored once.  Every project that references it (counted once per
project, no matter how many manifests or duplicate entries mention it) pays an
equal share.  The indivisible remainder (``length % sharer_count`` bytes) goes
to the projects with the smallest project ids, one extra byte each, in
ascending project-id order.  Shares of a block therefore always sum exactly to
the block length.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable, Mapping


@dataclass(frozen=True)
class BlockShare:
    digest: str
    length: int
    sharer_count: int
    share_bytes: int


def apportion(
    references: Iterable[tuple[str, str]],
    block_lengths: Mapping[str, int],
) -> dict[str, list[BlockShare]]:
    """Return per-project shares.

    ``references`` is an iterable of ``(digest, project_id)``.  Duplicates are
    collapsed, which implements "duplicate references in the same project only
    count once".  Projects that share no blocks are absent from the result.
    """
    sharers: dict[str, set[str]] = defaultdict(set)
    for digest, project_id in references:
        sharers[digest].add(project_id)

    shares: dict[str, list[BlockShare]] = defaultdict(list)
    for digest in sorted(sharers):
        projects = sorted(sharers[digest])
        count = len(projects)
        if count == 0:
            continue
        length = int(block_lengths[digest])
        base, remainder = divmod(length, count)
        for index, project_id in enumerate(projects):
            extra = 1 if index < remainder else 0
            shares[project_id].append(
                BlockShare(
                    digest=digest,
                    length=length,
                    sharer_count=count,
                    share_bytes=base + extra,
                )
            )
    return dict(shares)


def usage_by_project(
    references: Iterable[tuple[str, str]],
    block_lengths: Mapping[str, int],
) -> dict[str, int]:
    shares = apportion(references, block_lengths)
    return {project: sum(block.share_bytes for block in blocks) for project, blocks in shares.items()}
