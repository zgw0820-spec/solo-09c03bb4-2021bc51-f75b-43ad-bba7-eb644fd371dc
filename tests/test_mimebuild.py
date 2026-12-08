import base64
import email
import os
import random
import tracemalloc
from email import policy
from pathlib import Path

import pytest

from app.mimebuild import (
    Attachment,
    MessageSpec,
    b64_wrapped_size,
    iter_file_b64,
    iter_message,
    message_size,
)


def make_file(path: Path, size: int, seed: int = 0) -> Path:
    rnd = random.Random(seed)
    with path.open("wb") as fh:
        remaining = size
        while remaining > 0:
            block = min(remaining, 1 << 16)
            fh.write(rnd.randbytes(block))
            remaining -= block
    return path


def spec(**kw) -> MessageSpec:
    kw.setdefault("alert_id", "AL-20261208-001")
    kw.setdefault("summary", "CPU 使用率连续 5 分钟超过 95%")
    kw.setdefault("recipient", "alert-inbox@example.local")
    return MessageSpec(**kw)


# ---------------------------------------------------------------- size math


def test_b64_wrapped_size_matches_actual():
    for n in [0, 1, 2, 3, 4, 56, 57, 58, 75, 76, 77, 1000, 58368, 58369, 999983]:
        actual = base64.b64encode(b"x" * n)
        lines = (len(actual) + 75) // 76 if actual else 0
        expect = len(actual) + 2 * lines
        assert b64_wrapped_size(n) == expect


def test_message_size_equals_streamed_length(tmp_path):
    rnd = random.Random(42)
    for trial in range(10):
        files = []
        for i in range(rnd.randint(1, 4)):
            p = make_file(tmp_path / f"f{trial}_{i}.png", rnd.randint(0, 20000), i)
            files.append(Attachment(filename=f"截图_{i}.png", path=str(p),
                                    size=p.stat().st_size))
        s = spec(summary="简述" * trial)
        for k in (1, 3):
            blob = b"".join(iter_message(s, k, 3, files))
            assert len(blob) == message_size(s, k, 3, files)


def test_generated_message_is_clean_smtp_payload(tmp_path):
    p = make_file(tmp_path / "a.png", 5000, 1)
    att = Attachment(filename="正常.png", path=str(p), size=5000)
    blob = b"".join(iter_message(spec(), 1, 2, [att]))
    # no bare LF/CR (would break SMTP DATA framing)
    assert b"\n" not in blob.replace(b"\r\n", b"")
    assert b"\r" not in blob.replace(b"\r\n", b"")
    # no line starts with '.' -> relay never needs dot-stuffing, so the byte
    # count we computed is exactly what the relay measures
    for line in blob.split(b"\r\n"):
        assert not line.startswith(b".")
        assert len(line) <= 998
    assert blob.endswith(b"\r\n")


def test_message_roundtrip_through_stdlib_parser(tmp_path):
    p1 = make_file(tmp_path / "x.png", 1234, 7)
    p2 = make_file(tmp_path / "y.png", 777, 8)
    atts = [
        Attachment(filename="现场截图-01.png", path=str(p1), size=1234),
        Attachment(filename="很长的文件名" * 20 + ".jpg", path=str(p2), size=777),
    ]
    s = spec()
    blob = b"".join(iter_message(s, 2, 3, atts))
    msg = email.message_from_bytes(blob, policy=policy.default)

    assert msg["X-Alert-Id"] == "AL-20261208-001"
    assert msg["X-Part-Index"] == "2"
    assert msg["X-Part-Count"] == "3"
    assert "CPU 使用率" in str(msg["Subject"])
    assert "(第 2/3 封)" in str(msg["Subject"])

    got = list(msg.iter_attachments())
    assert len(got) == 2
    assert got[0].get_filename() == "现场截图-01.png"
    assert got[1].get_filename() == "很长的文件名" * 20 + ".jpg"
    assert got[0].get_payload(decode=True) == p1.read_bytes()
    assert got[1].get_payload(decode=True) == p2.read_bytes()

    text = msg.get_body(("plain",)).get_content()
    assert "告警号: AL-20261208-001" in text
    assert "第 2 封 / 共 3 封" in text
    assert "现场截图-01.png" in text


# ------------------------------------------------------------- memory bound


def test_streaming_memory_is_flat(tmp_path):
    big = make_file(tmp_path / "big.png", 40 * 1024 * 1024, 3)
    att = Attachment(filename="big.png", path=str(big), size=big.stat().st_size)
    s = spec()

    tracemalloc.start()
    baseline, _ = tracemalloc.get_traced_memory()
    total = 0
    for chunk in iter_message(s, 1, 1, [att]):
        total += len(chunk)
    peak, _ = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert total == message_size(s, 1, 1, [att])
    # 40 MiB attachment -> peak python-side growth must stay in low MiB
    assert peak - baseline < 8 * 1024 * 1024, f"peak grew {peak - baseline} bytes"
