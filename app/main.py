"""FastAPI trial-send page.

Flow: upload alert id + summary + up to 6 screenshots -> spool to disk in
chunks -> read the relay's EHLO SIZE limit over a real SMTP session ->
preflight (reject the whole batch before MAIL FROM if any single screenshot
exceeds the limit) -> split into consecutive MIME messages and stream them
-> show what the relay actually received (queried from the relay's API).

The same page also has a "query received attachments by batch id" form
(GET /?batch_id=...), so receipts recovered from an old damaged relay index
or from an earlier trial can be looked up after a restart.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from .mimebuild import Attachment, MessageSpec
from .sender import BatchResult, TrialError, trial_send

MAX_FILES = 6
MAX_ALERT_ID = 64
MAX_SUMMARY = 300
COPY_CHUNK = 1 << 16

SMTP_HOST = os.environ.get("SMTP_HOST", "127.0.0.1")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "8025"))
RELAY_API = os.environ.get("RELAY_API", "http://127.0.0.1:8026")
RECIPIENT = os.environ.get("TRIAL_RECIPIENT", "alert-inbox@example.local")
UPLOAD_SPOOL = Path(os.environ.get(
    "UPLOAD_SPOOL", os.path.join(tempfile.gettempdir(), "trial_uploads")))

app = FastAPI(title="告警邮件试投")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


class FormError(Exception):
    pass


async def spool_uploads(batch_id: str, files: List[UploadFile]) -> List[Attachment]:
    """Save uploads to disk in chunks, computing size/sha256 on the way."""
    batch_dir = UPLOAD_SPOOL / batch_id
    batch_dir.mkdir(parents=True, exist_ok=True)
    atts: List[Attachment] = []
    for i, up in enumerate(files):
        digest = hashlib.sha256()
        size = 0
        dest = batch_dir / f"{i:02d}.bin"
        with dest.open("wb") as fh:
            while True:
                chunk = await up.read(COPY_CHUNK)
                if not chunk:
                    break
                fh.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        atts.append(Attachment(
            filename=up.filename or f"screenshot-{i + 1}.bin",
            path=str(dest),
            size=size,
            sha256=digest.hexdigest(),
            content_type=up.content_type or "application/octet-stream",
        ))
    return atts


async def get_batch_messages(batch_id: str) -> Optional[dict]:
    """Fetch the relay's raw /api/messages payload for one batch.

    Returns None when the relay API is unreachable or answers with an error;
    callers render a friendly "cannot fetch" state instead of crashing.
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{RELAY_API}/api/messages",
                                    params={"batch_id": batch_id})
            resp.raise_for_status()
            return resp.json()
    except Exception:
        return None


async def fetch_received(batch_id: str) -> Optional[Dict[int, dict]]:
    """Ask the relay what it actually accepted for this batch, keyed by part."""
    data = await get_batch_messages(batch_id)
    if data is None:
        return None
    return {m["part_index"]: m for m in data.get("messages", [])}


async def fetch_batch_records(batch_id: str) -> Optional[List[dict]]:
    """Return the full receipt records for a batch (newest/part ordered by relay)."""
    data = await get_batch_messages(batch_id)
    if data is None:
        return None
    return list(data.get("messages", []))


def validate_form(alert_id: str, summary: str, files: List[UploadFile]) -> None:
    if not alert_id or not alert_id.strip():
        raise FormError("请填写告警号")
    if len(alert_id.strip()) > MAX_ALERT_ID:
        raise FormError(f"告警号过长（>{MAX_ALERT_ID} 字符）")
    if not summary or not summary.strip():
        raise FormError("请填写简述")
    if len(summary.strip()) > MAX_SUMMARY:
        raise FormError(f"简述过长（>{MAX_SUMMARY} 字符）")
    real = [f for f in files if f.filename]
    if not real:
        raise FormError("请至少上传 1 张截图")
    if len(real) > MAX_FILES:
        raise FormError(f"最多上传 {MAX_FILES} 张截图（本次 {len(real)} 张）")


@app.get("/", response_class=HTMLResponse)
async def index(request: Request, batch_id: str = ""):
    ctx: Dict[str, Any] = {"request": request,
                           "form": {"alert_id": "", "summary": ""},
                           "query_batch": ""}
    batch_id = batch_id.strip()
    if batch_id:
        ctx["query_batch"] = batch_id
        records = await fetch_batch_records(batch_id)
        if records is None:
            ctx["query_error"] = (
                f"无法从中继查询 API（{RELAY_API}）取回批次 {batch_id} 的回执，"
                "请确认中继已启动且索引可读。")
            ctx["query_records"] = None
        else:
            ctx["query_records"] = records
    return templates.TemplateResponse(request, "index.html", ctx)


@app.post("/trial", response_class=HTMLResponse)
async def trial(
    request: Request,
    alert_id: str = Form(""),
    summary: str = Form(""),
    files: List[UploadFile] = File(default=[]),
):
    ctx = {"request": request,
           "form": {"alert_id": alert_id, "summary": summary}}
    files = [f for f in files if f.filename]
    try:
        validate_form(alert_id, summary, files)
    except FormError as exc:
        ctx["form_error"] = str(exc)
        return templates.TemplateResponse(request, "index.html", ctx)

    spec = MessageSpec(alert_id=alert_id.strip(), summary=summary.strip(),
                       recipient=RECIPIENT)
    atts = await spool_uploads(spec.batch_id, files)
    try:
        result: BatchResult = await trial_send(spec, atts, SMTP_HOST, SMTP_PORT)
    except TrialError as exc:
        ctx["trial_error"] = str(exc)
        return templates.TemplateResponse(request, "index.html", ctx)
    finally:
        shutil.rmtree(UPLOAD_SPOOL / spec.batch_id, ignore_errors=True)

    received = await fetch_received(spec.batch_id)
    ctx.update({
        "result": result,
        "received": received,
        "relay_api": RELAY_API,
    })
    return templates.TemplateResponse(request, "index.html", ctx)


@app.get("/healthz")
async def healthz():
    return {"ok": True}
