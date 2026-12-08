"""Trial-send orchestration: EHLO -> SIZE -> preflight -> pack -> stream."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .mimebuild import Attachment, MessageSpec, iter_message, message_size
from .packing import OversizedFile, find_oversized, plan_messages
from .smtpclient import SMTPError, SMTPSession


class TrialError(Exception):
    """Raised when the trial cannot even start (connect/EHLO/SIZE problems)."""


@dataclass
class SentMessage:
    part_index: int
    part_count: int
    encoded_size: int
    reply: str
    attachments: List[Attachment] = field(default_factory=list)


@dataclass
class BatchResult:
    batch_id: str
    size_limit: int
    ehlo_extensions: Dict[str, str]
    rejected: bool = False
    oversized: List[OversizedFile] = field(default_factory=list)
    sent: List[SentMessage] = field(default_factory=list)
    error: Optional[str] = None          # SMTP failure after sending started
    failed_part: Optional[int] = None


async def trial_send(
    spec: MessageSpec,
    atts: List[Attachment],
    smtp_host: str,
    smtp_port: int,
    timeout: float = 30.0,
) -> BatchResult:
    """Send the batch, splitting to fit the relay's EHLO-advertised SIZE.

    Raises TrialError if the limit cannot be learned.  Returns a BatchResult;
    when any single screenshot exceeds the limit the batch is rejected before
    the first MAIL FROM (rejected=True, oversized lists the files).
    """
    try:
        session = await SMTPSession.connect(smtp_host, smtp_port, timeout=timeout)
    except (OSError, SMTPError) as exc:
        raise TrialError(f"无法连接中继 {smtp_host}:{smtp_port}: {exc}") from exc

    try:
        exts = await session.ehlo()
    except SMTPError as exc:
        await session.quit()
        raise TrialError(f"EHLO 失败: {exc}") from exc

    limit = session.size_limit
    if limit is None:
        await session.quit()
        raise TrialError("中继未在 EHLO 中宣告 SIZE 上限，无法试投")

    result = BatchResult(batch_id=spec.batch_id, size_limit=limit,
                         ehlo_extensions=exts)

    # --- preflight: every file must fit alone; otherwise abort the whole
    # --- batch before issuing a single MAIL FROM.
    oversized = find_oversized(spec, atts, limit)
    if oversized:
        result.rejected = True
        result.oversized = oversized
        await session.quit()
        return result

    groups = plan_messages(spec, atts, limit)
    total = len(groups)
    for idx, group in enumerate(groups, 1):
        encoded = message_size(spec, idx, total, group)
        try:
            await session.mail_from(spec.sender, size=encoded)
            await session.rcpt_to(spec.recipient)
            chunks = iter_message(spec, idx, total, group)
            reply = await session.data_stream(chunks)
        except SMTPError as exc:
            result.error = str(exc)
            result.failed_part = idx
            await session.quit()
            return result
        result.sent.append(
            SentMessage(part_index=idx, part_count=total, encoded_size=encoded,
                        reply=reply, attachments=list(group))
        )

    await session.quit()
    return result
