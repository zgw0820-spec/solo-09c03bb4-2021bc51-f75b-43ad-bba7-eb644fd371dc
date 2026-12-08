"""Regression tests for the relay receipt storage recovery and durability.

Covers the incident described in the task:
- index.jsonl left with a torn fragment; a complete receipt is glued onto the
  same physical line right after the fragment; complete receipts exist before
  and after the tear;
- batch queries must keep working and return exactly the complete receipts;
- startup compaction recovers the old volume, keeps the raw backup, and is
  idempotent across "restarts" (each receipt appears once);
- SMTP 250 is sent only after email + receipt are durable; a storage failure
  yields a 4xx temporary reply, the message is not counted, existing receipts
  stay queryable, and sending again after the fault is cleared succeeds.
"""

import asyncio
import errno
import hashlib
import json
import socket
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from aiosmtpd.controller import Controller
from fastapi.testclient import TestClient

import relay.relay as relay
from app.mimebuild import Attachment, MessageSpec
from app.sender import trial_send
from relay.relay import (
    SpoolHandler,
    _read_records,
    _stats,
    api,
    recover_records_text,
    repair_index_on_startup,
    scan_index_text,
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run(coro):
    return asyncio.run(coro)


def make_record(rid: str, batch: str, part: int,
                names: Optional[List[str]] = None) -> Dict[str, Any]:
    names = names or ["shot.png"]
    return {
        "id": rid,
        "received_at": "2026-12-08T01:00:00Z",
        "mail_from": "trial-sender@example.local",
        "rcpt_tos": ["alert-inbox@example.local"],
        "data_bytes": 4096 + part,
        "subject": f"[告警 AL-OLD] 旧批次截图 (第 {part}/3 封)",
        "message_id": f"<{batch}-{part}@trial-mail.local>",
        "batch_id": batch,
        "alert_id": "AL-OLD",
        "part_index": part,
        "part_count": 3,
        "text": "旧批次",
        "attachments": [
            {"filename": n, "content_type": "image/png",
             "size": 1234 + i,
             "sha256": hashlib.sha256(n.encode()).hexdigest()}
            for i, n in enumerate(names)
        ],
        "eml": f"{rid}.eml",
    }


def build_corrupt_index() -> bytes:
    """The exact post-incident shape: good lines, torn fragment, and a
    complete record appended directly after the fragment with no newline."""
    before = json.dumps(make_record("id-before", "BATCH-OLD", 1),
                        ensure_ascii=False) + "\n"
    fragment_full = json.dumps(
        make_record("id-fragment", "BATCH-OLD", 2,
                    ["残片截图-02.png", "another.png"]),
        ensure_ascii=False)
    # Truncate mid-record (inside the attachment array), no trailing newline.
    fragment = fragment_full[: len(fragment_full) // 2]
    glued = json.dumps(make_record("id-glued-sameline", "BATCH-OLD", 3,
                                  ["紧接残片的截图.png"]),
                       ensure_ascii=False) + "\n"
    after = json.dumps(make_record("id-after", "BATCH-NEW", 1),
                       ensure_ascii=False) + "\n"
    return (before + fragment + glued + after).encode("utf-8")


@pytest.fixture()
def spool(tmp_path, monkeypatch) -> Path:
    sp = tmp_path / "spool"
    sp.mkdir()
    monkeypatch.setattr(relay, "SPOOL", sp)
    for key in _stats:
        _stats[key] = 0
    return sp


@pytest.fixture()
def relay_port(spool):
    port = free_port()
    controller = Controller(SpoolHandler(), hostname="127.0.0.1", port=port,
                            data_size_limit=500_000)
    controller.start()
    yield port
    controller.stop()


def make_att(tmp_path: Path, name: str, size: int, seed: int) -> Attachment:
    import random
    rnd = random.Random(seed)
    p = tmp_path / name
    p.write_bytes(rnd.randbytes(size))
    return Attachment(filename=name, path=str(p), size=size,
                      sha256=hashlib.sha256(p.read_bytes()).hexdigest())


# ---------------------------------------------------------------------------
# recovery scanner
# ---------------------------------------------------------------------------

def test_scanner_recovers_records_around_fragment_and_same_line_glue():
    blob = build_corrupt_index().decode("utf-8")
    records, resyncs = scan_index_text(blob)

    ids = [r["id"] for r in records]
    assert ids == ["id-before", "id-glued-sameline", "id-after"]
    # the torn fragment itself is never counted as a receipt
    assert "id-fragment" not in ids
    assert resyncs >= 1
    # the record glued on the same line kept its full attachment summary
    glued = records[1]
    assert glued["batch_id"] == "BATCH-OLD"
    assert glued["part_index"] == 3
    assert glued["attachments"][0]["filename"] == "紧接残片的截图.png"
    assert len(glued["attachments"][0]["sha256"]) == 64


def test_read_records_survives_corrupt_index_and_filters_by_batch(spool):
    (spool / "index.jsonl").write_bytes(build_corrupt_index())

    records = _read_records()
    assert {r["id"] for r in records} == {
        "id-before", "id-glued-sameline", "id-after"}

    old_batch = [r for r in records if r["batch_id"] == "BATCH-OLD"]
    old_batch.sort(key=lambda r: r["part_index"])
    assert [r["id"] for r in old_batch] == ["id-before", "id-glued-sameline"]


def test_batch_api_returns_200_and_recovered_records_on_corrupt_volume(spool):
    (spool / "index.jsonl").write_bytes(build_corrupt_index())

    with TestClient(api) as client:
        resp = client.get("/api/messages", params={"batch_id": "BATCH-OLD"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 2
    assert [m["id"] for m in data["messages"]] == [
        "id-before", "id-glued-sameline"]
    assert all(m["attachments"] for m in data["messages"])


def test_startup_repair_compacts_and_is_idempotent_across_restarts(spool):
    corrupt = build_corrupt_index()
    idx = spool / "index.jsonl"
    idx.write_bytes(corrupt)

    info = repair_index_on_startup()
    assert info["compacted"] is True
    assert info["recovered"] == 3
    backup = Path(info["backup"])
    assert backup.exists()
    assert backup.read_bytes() == corrupt  # original damage preserved

    clean_lines = idx.read_text(encoding="utf-8").splitlines()
    assert len(clean_lines) == 3
    for line in clean_lines:
        json.loads(line)  # strict clean JSONL

    # Simulate a restart: repair again must leave the clean index untouched
    # and every complete receipt must still appear exactly once.
    info2 = repair_index_on_startup()
    assert info2["compacted"] is False
    assert info2["recovered"] == 3

    records = _read_records()
    assert len(records) == 3
    assert len({r["id"] for r in records}) == 3

    # Another "restart" via the tolerant reader only: still no duplicates.
    assert len(_read_records()) == 3
    assert list(spool.glob("index.jsonl.corrupt-*")) == [backup]


def test_recovery_dedups_duplicate_physical_records(spool):
    rec = make_record("dup-id", "BATCH-DUP", 1)
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    (spool / "index.jsonl").write_text(line + line, encoding="utf-8")
    records = _read_records()
    assert len(records) == 1
    assert records[0]["id"] == "dup-id"


# ---------------------------------------------------------------------------
# SMTP acceptance ordering and write-failure behaviour
# ---------------------------------------------------------------------------

def test_accepted_message_stores_eml_and_receipt_then_250(relay_port, spool, tmp_path):
    att = make_att(tmp_path, "ok.png", 12_000, 1)
    spec = MessageSpec(alert_id="AL-201", summary="恢复验证",
                       recipient="r@x.local")
    result = run(trial_send(spec, [att], "127.0.0.1", relay_port))

    assert result.error is None and len(result.sent) == 1
    assert result.sent[0].reply.startswith("OK")

    records = _read_records()
    assert len(records) == 1
    rec = records[0]
    assert rec["batch_id"] == spec.batch_id
    assert rec["attachments"][0]["sha256"] == att.sha256
    eml = spool / rec["eml"]
    assert eml.exists()
    assert hashlib.sha256(eml.read_bytes()).digest()  # file non-empty
    assert _stats["data_ok"] == 1


def test_index_write_failure_returns_4xx_not_counted_then_retry_succeeds(
        relay_port, spool, tmp_path, monkeypatch):
    # First, one healthy accepted message so "existing receipts" exist.
    att0 = make_att(tmp_path, "before.png", 8_000, 10)
    spec0 = MessageSpec(alert_id="AL-301", summary="故障前",
                        recipient="r@x.local")
    ok0 = run(trial_send(spec0, [att0], "127.0.0.1", relay_port))
    assert ok0.error is None
    assert len(_read_records()) == 1
    emls_before = sorted(p.name for p in spool.glob("*.eml"))

    # --- inject ENOSPC on the receipt append: the email is stored first,
    # --- then the index write fails -> handler must answer a temporary 4xx.
    real_append = relay._append_record

    def failing_append(record):
        raise OSError(errno.ENOSPC, "simulated no space left on device")

    monkeypatch.setattr(relay, "_append_record", failing_append)

    att1 = make_att(tmp_path, "during.png", 8_000, 11)
    spec1 = MessageSpec(alert_id="AL-302", summary="磁盘写满",
                        recipient="r@x.local")
    failed = run(trial_send(spec1, [att1], "127.0.0.1", relay_port))

    assert failed.error is not None
    assert "4" in failed.error and ("451" in failed.error or "452" in failed.error)
    assert failed.failed_part == 1
    assert failed.sent == []
    # failed mail is not counted and its staged .eml is cleaned up
    assert _stats["data_ok"] == 1
    records = _read_records()
    assert len(records) == 1
    assert records[0]["batch_id"] == spec0.batch_id
    assert sorted(p.name for p in spool.glob("*.eml")) == emls_before
    assert _stats["storage_errors"] >= 1

    # Existing receipts remain queryable through the HTTP API.
    with TestClient(api) as client:
        resp = client.get("/api/messages")
    assert resp.status_code == 200
    assert resp.json()["count"] == 1

    # --- space freed / fault cleared: a new trial is accepted with 250 and
    # --- its receipt becomes visible exactly once.
    monkeypatch.setattr(relay, "_append_record", real_append)

    att2 = make_att(tmp_path, "after.png", 8_000, 12)
    spec2 = MessageSpec(alert_id="AL-303", summary="腾出空间后",
                        recipient="r@x.local")
    ok2 = run(trial_send(spec2, [att2], "127.0.0.1", relay_port))
    assert ok2.error is None and len(ok2.sent) == 1
    assert ok2.sent[0].reply.startswith("OK")

    records = _read_records()
    assert len(records) == 2
    assert {r["batch_id"] for r in records} == {spec0.batch_id, spec2.batch_id}
    rec2 = next(r for r in records if r["batch_id"] == spec2.batch_id)
    assert (spool / rec2["eml"]).exists()
    assert rec2["attachments"][0]["filename"] == "after.png"
    assert rec2["attachments"][0]["sha256"] == att2.sha256


def test_eml_write_failure_returns_temporary_error_and_no_receipt(
        relay_port, spool, tmp_path):
    # Make the spool directory non-writable (real EACCES from the OS).
    spool.chmod(0o555)
    try:
        att = make_att(tmp_path, "readonly.png", 4_000, 21)
        spec = MessageSpec(alert_id="AL-304", summary="只读卷",
                           recipient="r@x.local")
        result = run(trial_send(spec, [att], "127.0.0.1", relay_port))
        assert result.error is not None
        assert "451" in result.error
        assert result.sent == []
        assert _read_records() == []
        assert list(spool.glob("*.eml")) == []
    finally:
        spool.chmod(0o755)

    # Writable again -> reception continues.
    att2 = make_att(tmp_path, "writable.png", 4_000, 22)
    spec2 = MessageSpec(alert_id="AL-305", summary="恢复可写",
                        recipient="r@x.local")
    ok = run(trial_send(spec2, [att2], "127.0.0.1", relay_port))
    assert ok.error is None
    assert len(_read_records()) == 1


def test_enospc_maps_to_452_temporary_reply():
    exc = relay._os_to_storage_error(OSError(errno.ENOSPC, "No space left"))
    assert exc.smtp_code == 452
    assert exc.enhanced == "4.3.1"
    assert exc.smtp_reply().startswith("452 4.3.1")
    exc2 = relay._os_to_storage_error(PermissionError(errno.EACCES, "denied"))
    assert exc2.smtp_code == 451


# ---------------------------------------------------------------------------
# web page batch query route
# ---------------------------------------------------------------------------

def test_web_page_batch_query_renders_recovered_summaries(monkeypatch):
    import app.main as web

    sample = [make_record("web-rec-1", "BATCH-WEB", 1, ["网页查询.png"])]

    async def fake_fetch(batch_id: str):
        assert batch_id == "BATCH-WEB"
        return sample

    monkeypatch.setattr(web, "fetch_batch_records", fake_fetch)

    from fastapi.testclient import TestClient as TC
    with TC(web.app) as client:
        resp = client.get("/", params={"batch_id": "BATCH-WEB"})
    assert resp.status_code == 200
    html = resp.text
    assert "按批次号查询中继实收附件摘要" in html
    assert "BATCH-WEB" in html
    assert "网页查询.png" in html
    assert sample[0]["attachments"][0]["sha256"] in html


def test_web_page_batch_query_shows_error_when_api_unreachable(monkeypatch):
    import app.main as web

    async def fake_fetch_none(batch_id: str):
        return None

    monkeypatch.setattr(web, "fetch_batch_records", fake_fetch_none)
    from fastapi.testclient import TestClient as TC
    with TC(web.app) as client:
        resp = client.get("/", params={"batch_id": "BATCH-MISSING"})
    assert resp.status_code == 200
    assert "批次查询失败" in resp.text
