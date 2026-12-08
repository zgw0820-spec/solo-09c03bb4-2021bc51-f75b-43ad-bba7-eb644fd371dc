import asyncio
import hashlib
import random
import socket
import threading
from pathlib import Path

import pytest
from aiosmtpd.controller import Controller

from app.mimebuild import Attachment, MessageSpec
from app.sender import trial_send
from relay.relay import SpoolHandler, _stats, _read_records


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def relay(tmp_path, monkeypatch):
    """Real SMTP relay (aiosmtpd) with a small SIZE limit, spooling to tmp."""
    monkeypatch.setattr("relay.relay.SPOOL", tmp_path / "spool")
    for key in _stats:
        _stats[key] = 0
    port = free_port()
    controller = Controller(SpoolHandler(), hostname="127.0.0.1", port=port,
                            data_size_limit=200_000)
    controller.start()
    yield port
    controller.stop()


def make_att(tmp_path: Path, name: str, size: int, seed: int) -> Attachment:
    rnd = random.Random(seed)
    p = tmp_path / name
    p.write_bytes(rnd.randbytes(size))
    return Attachment(filename=name, path=str(p), size=size,
                      sha256=hashlib.sha256(p.read_bytes()).hexdigest())


def run(coro):
    return asyncio.run(coro)


def test_split_send_end_to_end(relay, tmp_path):
    atts = [make_att(tmp_path, f"shot{i}.png", 90_000, i) for i in range(4)]
    spec = MessageSpec(alert_id="AL-9", summary="接口超时", recipient="r@x.local")
    result = run(trial_send(spec, atts, "127.0.0.1", relay))

    assert not result.rejected and result.error is None
    assert result.size_limit == 200_000
    # 90 KiB base64 -> ~120 KiB each: only one fits per 200_000 limit... check
    counts = [len(m.attachments) for m in result.sent]
    assert sum(counts) == 4
    assert all(m.encoded_size <= 200_000 for m in result.sent)

    records = [r for r in _read_records() if r["batch_id"] == spec.batch_id]
    assert len(records) == len(result.sent)
    records.sort(key=lambda r: r["part_index"])
    # every screenshot arrived exactly once, in upload order, content intact
    got_names = [a["filename"] for r in records for a in r["attachments"]]
    assert got_names == [a.filename for a in atts]
    got_hashes = [a["sha256"] for r in records for a in r["attachments"]]
    assert got_hashes == [a.sha256 for a in atts]
    assert all(r["data_bytes"] <= 200_000 for r in records)
    assert all(r["alert_id"] == "AL-9" for r in records)


def test_oversize_batch_rejected_before_mail_from(relay, tmp_path):
    ok = make_att(tmp_path, "ok.png", 10_000, 1)
    huge = make_att(tmp_path, "huge.png", 500_000, 2)
    spec = MessageSpec(alert_id="AL-10", summary="磁盘告警", recipient="r@x.local")
    before = dict(_stats)

    result = run(trial_send(spec, [ok, huge], "127.0.0.1", relay))

    assert result.rejected
    assert [o.attachment.filename for o in result.oversized] == ["huge.png"]
    assert result.sent == []
    # the whole batch was turned back before MAIL FROM
    assert _stats["mail_from"] == before["mail_from"]
    assert _stats["data_ok"] == before["data_ok"]
    assert _read_records() == []
