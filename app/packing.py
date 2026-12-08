"""Greedy consecutive packing of screenshots into size-limited messages."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from .mimebuild import Attachment, MessageSpec, message_size


@dataclass
class OversizedFile:
    attachment: Attachment
    single_size: int   # encoded bytes of a message holding only this file
    limit: int


def single_message_size(spec: MessageSpec, att: Attachment,
                        part_count_hint: int = 1) -> int:
    """Encoded size of a message carrying only this one attachment."""
    return message_size(spec, 1, part_count_hint, [att])


def find_oversized(spec: MessageSpec, atts: List[Attachment],
                   limit: int) -> List[OversizedFile]:
    """Files that cannot fit even alone in one message -> batch must abort."""
    bad: List[OversizedFile] = []
    for att in atts:
        size = single_message_size(spec, att)
        if size > limit:
            bad.append(OversizedFile(attachment=att, single_size=size, limit=limit))
    return bad


def plan_messages(spec: MessageSpec, atts: List[Attachment],
                  limit: int) -> List[List[Attachment]]:
    """Split `atts` (in upload order) into consecutive groups, each group
    filling one message as much as possible without exceeding `limit`.

    Every attachment appears in exactly one group, order is preserved, and
    each group's exact encoded size is <= limit.  Callers must run
    find_oversized() first; a file that does not fit alone raises here.
    """
    groups: List[List[Attachment]] = []
    current: List[Attachment] = []
    # part_count is unknown until packing finishes, but with <= 6 files the
    # index/count strings are always one digit, so sizes are identical for
    # any final count.  We re-verify with real indices at the end.
    for att in atts:
        candidate = current + [att]
        if message_size(spec, 1, 1, candidate) <= limit:
            current = candidate
            continue
        if not current:
            raise ValueError(
                f"attachment {att.filename!r} does not fit in a single message"
            )
        groups.append(current)
        current = [att]
        if message_size(spec, 1, 1, current) > limit:
            raise ValueError(
                f"attachment {att.filename!r} does not fit in a single message"
            )
    if current:
        groups.append(current)

    # Defensive re-check with the real part indices/count now known.
    total = len(groups)
    for idx, group in enumerate(groups, 1):
        assert message_size(spec, idx, total, group) <= limit, "packing bug"
    return groups
