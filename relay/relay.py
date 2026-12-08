"""Sample SMTP relay for the trial-send page.

- Speaks real SMTP (aiosmtpd) and advertises `SIZE <limit>` in EHLO; the
  limit is enforced on MAIL FROM SIZE= and during DATA by aiosmtpd itself.
- Stores every accepted message under the spool dir and appends a parsed
  summary (attachments, hashes, sizes) to index.jsonl.
- Exposes a small HTTP API so the web app can show what was *actually*
  received, plus counters proving nothing was accepted for rejected batches.
"""

from __future__ import annotations

import email
import hashlib
import json
import os
import threading
import time
import uuid
from email import policy
from pathlib import Path
from typing import Any, Dict, List, Optional

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import MISSING
from fastapi import FastAPI, Query
import uvicorn

SPOOL = Path(os.environ.get("RELAY_SPOOL", "/tmp/trial_relay_spool"))
SIZE_LIMIT = int(os.environ.get("RELAY_SIZE_LIMIT", str(1024 * 1024)))
SMTP_HOST = os.environ.get("RELAY_SMTP_HOST", "0.0.0.0")
SMTP_PORT = int(os.environ.get("RELAY_SMTP_PORT", "8025"))
API_PORT = int(os.environ.get("RELAY_API_PORT", "8026"))

_lock = threading.Lock()
_stats = {"mail_from": 0, "rcpt_to": 0, "data_ok": 0}


def _index_path() -> Path:
    SPOOL.mkdir(parents=True, exist_ok=True)
    return SPOOL / "index.jsonl"


def _append_record(record: Dict[str, Any]) -> None:
    with _lock:
        with _index_path().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _read_records() -> List[Dict[str, Any]]:
    path = _index_path()
    if not path.exists():
        return []
    out = []
    with _lock:
        lines = path.read_text(encoding="utf-8").splitlines()
    for line in lines:
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def summarize_message(raw: bytes, mail_from: str, rcpt_tos: List[str]) -> Dict[str, Any]:
    msg = email.message_from_bytes(raw, policy=policy.default)
    attachments = []
    for part in msg.iter_attachments():
        data = part.get_payload(decode=True) or b""
        attachments.append({
            "filename": part.get_filename() or "",
            "content_type": part.get_content_type(),
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    body = msg.get_body(("plain",))
    text = ""
    if body is not None:
        try:
            text = body.get_content()
        except Exception:
            text = ""
    return {
        "id": uuid.uuid4().hex,
        "received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mail_from": mail_from,
        "rcpt_tos": list(rcpt_tos),
        "data_bytes": len(raw),
        "subject": str(msg.get("Subject", "")),
        "message_id": str(msg.get("Message-ID", "")),
        "batch_id": str(msg.get("X-Batch-Id", "")),
        "alert_id": str(msg.get("X-Alert-Id", "")),
        "part_index": int(msg.get("X-Part-Index", "0") or 0),
        "part_count": int(msg.get("X-Part-Count", "0") or 0),
        "text": text,
        "attachments": attachments,
    }


class SpoolHandler:
    async def handle_MAIL(self, server, session, envelope, address, mail_options):
        with _lock:
            _stats["mail_from"] += 1
        return MISSING  # continue default processing

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        with _lock:
            _stats["rcpt_to"] += 1
        return MISSING

    async def handle_DATA(self, server, session, envelope):
        raw = envelope.content
        if isinstance(raw, str):
            raw = raw.encode("utf-8", "surrogateescape")
        record = summarize_message(raw, envelope.mail_from, envelope.rcpt_tos)
        eml = SPOOL / f"{record['id']}.eml"
        SPOOL.mkdir(parents=True, exist_ok=True)
        eml.write_bytes(raw)
        record["eml"] = eml.name
        _append_record(record)
        with _lock:
            _stats["data_ok"] += 1
        return "250 OK, message accepted for delivery"


api = FastAPI(title="trial sample relay")


@api.get("/api/health")
def health() -> Dict[str, Any]:
    return {"ok": True, "size_limit": SIZE_LIMIT}


@api.get("/api/stats")
def stats() -> Dict[str, Any]:
    with _lock:
        return dict(_stats)


@api.get("/api/messages")
def messages(batch_id: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    records = _read_records()
    if batch_id:
        records = [r for r in records if r.get("batch_id") == batch_id]
    records.sort(key=lambda r: (r.get("batch_id", ""), r.get("part_index", 0)))
    return {"size_limit": SIZE_LIMIT, "count": len(records), "messages": records}


@api.delete("/api/messages")
def reset() -> Dict[str, Any]:
    path = _index_path()
    with _lock:
        if path.exists():
            path.unlink()
        for key in _stats:
            _stats[key] = 0
    return {"ok": True}


def main() -> None:
    SPOOL.mkdir(parents=True, exist_ok=True)
    controller = Controller(
        SpoolHandler(),
        hostname=SMTP_HOST,
        port=SMTP_PORT,
        data_size_limit=SIZE_LIMIT,
    )
    controller.start()
    print(f"[relay] SMTP on {SMTP_HOST}:{SMTP_PORT}, EHLO SIZE={SIZE_LIMIT}, "
          f"spool={SPOOL}", flush=True)
    try:
        uvicorn.run(api, host="0.0.0.0", port=API_PORT, log_level="warning")
    finally:
        controller.stop()


if __name__ == "__main__":
    main()
