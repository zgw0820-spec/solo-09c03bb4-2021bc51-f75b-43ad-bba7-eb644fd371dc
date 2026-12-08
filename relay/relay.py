"""Sample SMTP relay for the trial-send page.

- Speaks real SMTP (aiosmtpd) and advertises `SIZE <limit>` in EHLO; the
  limit is enforced on MAIL FROM SIZE= and during DATA by aiosmtpd itself.
- Stores every accepted message under the spool dir: the raw email is written
  atomically (temp file + fsync + rename) and a parsed summary (attachments,
  hashes, sizes) is appended durably to index.jsonl.  The SMTP 250 is sent
  ONLY after both the original email and the receipt are on disk and fsynced.
  Any storage failure makes handle_DATA return a 4xx temporary error; the
  message is not counted as received and no receipt is visible.
- The index reader is a tolerant JSON-Lines recovery scanner: a torn/truncated
  fragment (e.g. left by a disk-full write) is discarded, while every complete
  JSON receipt -- including a complete record glued onto the same physical
  line right after a fragment -- is recovered.  Receipts are de-duplicated by
  their stable `id`, so restarting the relay never makes a receipt appear
  twice.  On startup a damaged index is compacted into a clean index.jsonl and
  the original bytes are preserved as index.jsonl.corrupt-<timestamp>.
- Exposes a small HTTP API so the web app can show what was *actually*
  received, plus counters proving nothing was accepted for rejected batches.
"""

from __future__ import annotations

import email
import errno
import hashlib
import json
import os
import threading
import time
import traceback
import uuid
from email import policy
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import MISSING
from fastapi import FastAPI, Query
import uvicorn

SPOOL = Path(os.environ.get("RELAY_SPOOL", "/tmp/trial_relay_spool"))
SIZE_LIMIT = int(os.environ.get("RELAY_SIZE_LIMIT", str(1024 * 1024)))
SMTP_HOST = os.environ.get("RELAY_SMTP_HOST", "0.0.0.0")
SMTP_PORT = int(os.environ.get("RELAY_SMTP_PORT", "8025"))
API_PORT = int(os.environ.get("RELAY_API_PORT", "8026"))

INDEX_NAME = "index.jsonl"
REPAIR_TMP_NAME = "index.jsonl.repair.tmp"

_lock = threading.Lock()
_stats = {"mail_from": 0, "rcpt_to": 0, "data_ok": 0, "storage_errors": 0}

# Populated by repair_index_on_startup() and surfaced via /api/health.
REPAIR_INFO: Dict[str, Any] = {
    "compacted": False,
    "recovered": 0,
    "backup": None,
    "resyncs": 0,
}

_JSON_WHITESPACE = " \t\r\n\f\v"


class StorageError(Exception):
    """A spool write could not be made durable.

    Carries the SMTP temporary-error reply that handle_DATA should return.
    """

    def __init__(self, message: str, smtp_code: int = 451,
                 enhanced: str = "4.3.0") -> None:
        super().__init__(message)
        self.smtp_code = smtp_code
        self.enhanced = enhanced

    def smtp_reply(self) -> str:
        return f"{self.smtp_code} {self.enhanced} {self}"


# ---------------------------------------------------------------------------
# paths and low-level durable I/O
# ---------------------------------------------------------------------------

def _index_path() -> Path:
    return SPOOL / INDEX_NAME


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte of `data` to fd, looping on short writes."""
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except OSError as exc:
            raise _os_to_storage_error(exc) from exc
        if written <= 0:  # pragma: no cover - defensive
            raise StorageError("short write to spool")
        view = view[written:]


def _fsync_fd(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        # Without a durable flush we cannot promise the receipt is stored.
        raise _os_to_storage_error(exc) from exc


def _fsync_dir(path: Path) -> None:
    """Best-effort directory fsync so renames/creates are durable."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _os_to_storage_error(exc: OSError) -> StorageError:
    if exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EFBIG):
        return StorageError(
            f"insufficient storage while writing spool: {exc}",
            smtp_code=452, enhanced="4.3.1")
    if exc.errno in (errno.EACCES, errno.EROFS, errno.EPERM):
        return StorageError(
            f"spool not writable: {exc}", smtp_code=451, enhanced="4.3.0")
    return StorageError(f"spool write failed: {exc}",
                        smtp_code=451, enhanced="4.3.0")


# ---------------------------------------------------------------------------
# receipt parsing and tolerant index recovery
# ---------------------------------------------------------------------------

def _is_receipt(obj: Any) -> bool:
    """A decoded JSON value counts as a complete receipt record."""
    return (
        isinstance(obj, dict)
        and isinstance(obj.get("id"), str) and bool(obj["id"])
        and isinstance(obj.get("batch_id"), str)
        and isinstance(obj.get("attachments"), list)
    )


def scan_index_text(text: str) -> Tuple[List[Dict[str, Any]], int]:
    """Extract all complete receipt objects from raw index text.

    The index is JSON Lines in the normal case, but a disk-full crash can
    leave a truncated fragment (a prefix of one record with no closing brace
    and no trailing newline).  Because appends continue at end-of-file, a
    later complete record can be glued onto the fragment's same physical
    line.  This scanner resynchronises at every `{` that starts a
    parseable, schema-valid receipt, so it recovers records both before and
    after the tear -- including the one glued to the fragment.  Torn
    fragments and nested sub-objects that are not receipts are skipped.

    Returns (records in physical order, number of parse resync events).
    Records are de-duplicated by `id` (first occurrence wins).
    """
    decoder = json.JSONDecoder()
    records: List[Dict[str, Any]] = []
    seen: set[str] = set()
    resyncs = 0
    i = 0
    n = len(text)

    while i < n:
        while i < n and text[i] in _JSON_WHITESPACE:
            i += 1
        if i >= n:
            break

        if text[i] != "{":
            nxt = text.find("{", i + 1)
            if nxt == -1:
                break
            i = nxt
            continue

        try:
            obj, end = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            # Current candidate is a torn fragment (or otherwise invalid).
            # Jump to the next object start and try again.  This is what
            # reaches a complete record glued on the same line.
            resyncs += 1
            nxt = text.find("{", i + 1)
            if nxt == -1:
                break
            i = nxt
            continue

        if _is_receipt(obj):
            rid = obj["id"]
            if rid not in seen:
                seen.add(rid)
                records.append(obj)
        i = end

    return records, resyncs


def recover_records_text(text: str) -> List[Dict[str, Any]]:
    return scan_index_text(text)[0]


def _index_is_strict_jsonl(text: str) -> bool:
    """True only when every line is exactly one complete receipt record."""
    if not text:
        return True
    if not text.endswith("\n"):
        return False
    for line in text.split("\n"):
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return False
        if not _is_receipt(obj):
            return False
    return True


def repair_index_on_startup() -> Dict[str, Any]:
    """Recover a damaged index and compact it into clean JSONL.

    The original damaged bytes are kept as
    ``index.jsonl.corrupt-<UTC timestamp>``.  A healthy index is left
    untouched, so restarts never rewrite or duplicate records.
    """
    global REPAIR_INFO
    path = _index_path()
    SPOOL.mkdir(parents=True, exist_ok=True)

    info: Dict[str, Any] = {
        "index": str(path), "compacted": False, "recovered": 0,
        "backup": None, "resyncs": 0,
    }
    if not path.exists():
        REPAIR_INFO = info
        return info

    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")

    if _index_is_strict_jsonl(text):
        records, resyncs = scan_index_text(text)
        info["recovered"] = len(records)
        info["resyncs"] = resyncs
        REPAIR_INFO = info
        return info

    records, resyncs = scan_index_text(text)
    info["recovered"] = len(records)
    info["resyncs"] = resyncs

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup = SPOOL / f"index.jsonl.corrupt-{stamp}"
    suffix = 1
    while backup.exists():
        backup = SPOOL / f"index.jsonl.corrupt-{stamp}-{suffix}"
        suffix += 1
    os.replace(path, backup)
    info["backup"] = str(backup)

    tmp = SPOOL / REPAIR_TMP_NAME
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            payload = "".join(
                json.dumps(r, ensure_ascii=False) + "\n" for r in records
            ).encode("utf-8")
            _write_all(fd, payload)
            _fsync_fd(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        _fsync_dir(SPOOL)
    except BaseException:
        _unlink_quiet(tmp)
        try:  # never leave the volume without an index if compaction fails
            os.replace(backup, path)
        except OSError:
            pass
        raise

    info["compacted"] = True
    REPAIR_INFO = info
    print(
        f"[relay] index recovery: {len(records)} complete receipt(s) recovered "
        f"(resyncs={resyncs}); damaged original preserved as {backup.name}",
        flush=True,
    )
    return info


# ---------------------------------------------------------------------------
# record building and durable storage
# ---------------------------------------------------------------------------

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


def _store_email(record_id: str, raw: bytes) -> Path:
    """Durably write the raw message as <id>.eml via temp file + rename."""
    SPOOL.mkdir(parents=True, exist_ok=True)
    final = SPOOL / f"{record_id}.eml"
    tmp = SPOOL / f".{record_id}.eml.tmp"
    fd: Optional[int] = None
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        _write_all(fd, raw)
        _fsync_fd(fd)
        os.close(fd)
        fd = None
        os.replace(tmp, final)
        _fsync_dir(SPOOL)
    except OSError as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        _unlink_quiet(tmp)
        raise _os_to_storage_error(exc) from exc
    return final


def _append_record(record: Dict[str, Any]) -> None:
    """Append one receipt line and fsync it (durable JSONL record).

    The lock serialises appends and reads across the SMTP thread and the
    API thread.  A failed write raises StorageError; the caller must not
    send 250 in that case.
    """
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    path = _index_path()
    SPOOL.mkdir(parents=True, exist_ok=True)
    with _lock:
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        except OSError as exc:
            raise _os_to_storage_error(exc) from exc
        try:
            _write_all(fd, line)
            _fsync_fd(fd)
        finally:
            os.close(fd)


def persist_message(raw: bytes, record: Dict[str, Any]) -> None:
    """Persist original email AND receipt; return only when both are durable.

    On failure any email file already written is removed so the failed
    attempt leaves no orphan that could be mistaken for a received mail.
    """
    eml_path = _store_email(record["id"], raw)
    record["eml"] = eml_path.name
    try:
        _append_record(record)
    except BaseException:
        _unlink_quiet(eml_path)
        raise


def _read_records() -> List[Dict[str, Any]]:
    path = _index_path()
    if not path.exists():
        return []
    with _lock:
        raw = path.read_bytes()
    # Tolerant scan: never let a bad/torn line make batch queries fail.
    return recover_records_text(raw.decode("utf-8", errors="replace"))


# ---------------------------------------------------------------------------
# SMTP handler
# ---------------------------------------------------------------------------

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
        try:
            record = summarize_message(raw, envelope.mail_from, envelope.rcpt_tos)
            persist_message(raw, record)
        except StorageError as exc:
            with _lock:
                _stats["storage_errors"] += 1
            print(f"[relay] DATA not accepted (storage): {exc}", flush=True)
            return exc.smtp_reply()
        except Exception as exc:  # parsing / unexpected failure -> 4xx, retryable
            with _lock:
                _stats["storage_errors"] += 1
            traceback.print_exc()
            return f"451 4.3.0 temporary relay processing error: {type(exc).__name__}"

        with _lock:
            _stats["data_ok"] += 1
        return "250 OK, message accepted for delivery"


# ---------------------------------------------------------------------------
# HTTP query API
# ---------------------------------------------------------------------------

api = FastAPI(title="trial sample relay")


@api.get("/api/health")
def health() -> Dict[str, Any]:
    return {"ok": True, "size_limit": SIZE_LIMIT, "repair": REPAIR_INFO}


@api.get("/api/stats")
def stats() -> Dict[str, Any]:
    with _lock:
        return dict(_stats)


@api.get("/api/messages")
def messages(batch_id: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    records = _read_records()
    if batch_id:
        records = [r for r in records if r.get("batch_id") == batch_id]
    records.sort(key=lambda r: (r.get("batch_id", ""), r.get("part_index", 0),
                               r.get("received_at", "")))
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
    # Recover any torn/glued index from a previous disk-full incident before
    # serving traffic, keeping the original volume and all complete receipts.
    repair_index_on_startup()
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
