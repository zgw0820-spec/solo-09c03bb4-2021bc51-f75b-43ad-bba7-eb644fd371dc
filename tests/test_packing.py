from pathlib import Path

import pytest

from app.mimebuild import Attachment, MessageSpec, message_size
from app.packing import find_oversized, plan_messages


def spec() -> MessageSpec:
    return MessageSpec(alert_id="AL-1", summary="s",
                       recipient="r@example.local")


def att(tmp_path: Path, name: str, size: int) -> Attachment:
    p = tmp_path / name
    p.write_bytes(b"\0" * size)
    return Attachment(filename=name, path=str(p), size=size)


def test_greedy_packs_consecutive_and_covers_each_once(tmp_path):
    files = [att(tmp_path, f"{i}.png", 1000) for i in range(5)]
    # room for exactly two 1000B files per message (names are all 5 chars,
    # so per-message text part length is identical for any pair)
    limit = message_size(spec(), 1, 1, files[:2])
    assert message_size(spec(), 1, 1, files[:3]) > limit

    groups = plan_messages(spec(), files, limit)

    assert [len(g) for g in groups] == [2, 2, 1]
    # consecutive order preserved, every file exactly once
    flat = [a.filename for g in groups for a in g]
    assert flat == [f"{i}.png" for i in range(5)]
    # every message within limit
    total = len(groups)
    for idx, g in enumerate(groups, 1):
        assert message_size(spec(), idx, total, g) <= limit


def test_big_file_forces_own_message(tmp_path):
    small = att(tmp_path, "s.png", 100)
    big = att(tmp_path, "b.png", 5000)
    limit = message_size(spec(), 1, 1, [big]) + 10  # big fits alone only
    files = [small, big, att(tmp_path, "s2.png", 100)]
    groups = plan_messages(spec(), files, limit)
    assert [[a.filename for a in g] for g in groups] == [["s.png"], ["b.png"], ["s2.png"]]


def test_find_oversized_marks_only_the_too_big(tmp_path):
    ok = att(tmp_path, "ok.png", 100)
    huge = att(tmp_path, "huge.png", 10_000_000)
    limit = message_size(spec(), 1, 1, [ok]) + 50
    bad = find_oversized(spec(), [ok, huge], limit)
    assert [b.attachment.filename for b in bad] == ["huge.png"]
    assert bad[0].single_size > limit


def test_plan_raises_when_single_file_over_limit(tmp_path):
    huge = att(tmp_path, "huge.png", 10_000_000)
    with pytest.raises(ValueError):
        plan_messages(spec(), [huge], limit=1000)
