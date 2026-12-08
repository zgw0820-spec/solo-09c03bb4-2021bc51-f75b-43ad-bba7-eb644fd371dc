"""Streaming MIME message builder with exact byte-size accounting.

The same helper functions produce the bytes and compute the sizes, so the
size reported for a candidate message is *exactly* the number of bytes the
streaming builder will emit (verified by tests).  Files are read in fixed
chunks whose size is a multiple of 57 bytes, so base64 output always wraps
on 76-column lines and memory use stays bounded regardless of file size.
"""

from __future__ import annotations

import base64
import mimetypes
import uuid
from dataclasses import dataclass, field
from email.utils import formatdate
from typing import Iterator, List

CRLF = b"\r\n"
# 57 raw bytes -> 76 base64 chars (one full line).  57*1024 keeps chunks ~57 KiB.
CHUNK = 57 * 1024
B64_LINE = 76

TEXT_PART_TYPE = 'text/plain; charset="utf-8"'
PREAMBLE = b"This is a multi-part message in MIME format.\r\n"


@dataclass
class Attachment:
    """A screenshot to send: content lives on disk, never fully in memory."""

    filename: str          # original name, used inside MIME headers
    path: str              # spool location on disk
    size: int              # bytes on disk
    sha256: str = ""
    content_type: str = "application/octet-stream"

    def __post_init__(self) -> None:
        if not self.content_type or self.content_type == "application/octet-stream":
            guessed, _ = mimetypes.guess_type(self.filename)
            if guessed:
                self.content_type = guessed


@dataclass
class MessageSpec:
    """Everything about a batch that is shared by all of its messages."""

    alert_id: str
    summary: str
    recipient: str
    batch_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    sender: str = "trial-sender@example.local"
    date: str = field(default_factory=lambda: formatdate(usegmt=True))

    def boundary(self, part_index: int) -> str:
        # Fixed length for any part index < 100, so size math is stable.
        return f"==============={self.batch_id}{part_index:02d}=="

    def message_id(self, part_index: int) -> str:
        return f"<{self.batch_id}-{part_index}@trial-mail.local>"


# ---------------------------------------------------------------------------
# low-level size math


def b64_wrapped_size(n: int) -> int:
    """Exact byte count of n raw bytes after base64 + CRLF every 76 chars."""
    if n <= 0:
        return 0
    chars = 4 * ((n + 2) // 3)
    lines = (chars + B64_LINE - 1) // B64_LINE
    return chars + 2 * lines  # every emitted line ends with CRLF


# ---------------------------------------------------------------------------
# header encoding helpers (RFC 2047 / RFC 2231)


def _encoded_words(value: str) -> List[str]:
    """Encode a possibly non-ASCII value as RFC 2047 B encoded-words."""
    words: List[str] = []
    buf = ""
    # 33 raw bytes -> 44 base64 chars -> word of 12+44 = 56 chars.
    budget = 33
    for ch in value:
        if buf and len(buf.encode("utf-8")) + len(ch.encode("utf-8")) > budget:
            words.append(
                "=?UTF-8?B?" + base64.b64encode(buf.encode("utf-8")).decode() + "?="
            )
            buf = ""
        buf += ch
    if buf or not words:
        words.append("=?UTF-8?B?" + base64.b64encode(buf.encode("utf-8")).decode() + "?=")
    return words


def header_line(name: str, value: str) -> bytes:
    """One header, folded to <=76-col lines, ASCII-safe, CRLF terminated."""
    if value.isascii() and "\r" not in value and "\n" not in value:
        first = f"{name}: {value}"
        if len(first) <= 76:
            return first.encode("ascii") + CRLF
    words = _encoded_words(value)
    lines: List[str] = []
    current = f"{name}: "
    for w in words:
        candidate = current + ("" if current.endswith(" ") else " ") + w
        if len(candidate) > 76 and not current.endswith(": "):
            lines.append(current)
            current = " " + w
        else:
            current = candidate
    lines.append(current)
    return "\r\n".join(lines).encode("ascii") + CRLF


def _pct_encode(value: str) -> str:
    out = []
    for ch in value:
        if ch.isascii() and (ch.isalnum() or ch in "!#$&+-.^_`|~"):
            out.append(ch)
        else:
            out.extend("%%%02X" % b for b in ch.encode("utf-8"))
    return "".join(out)


def _split_pct(s: str, seg_len: int) -> List[str]:
    """Split a percent-encoded string without breaking %XX triplets."""
    segs: List[str] = []
    while s:
        cut = min(seg_len, len(s))
        while cut < len(s) and cut > 0 and (
            s[cut - 1] == "%" or (cut >= 2 and s[cut - 2] == "%")
        ):
            cut -= 1
        if cut <= 0:  # degenerate; avoid infinite loop
            cut = min(3, len(s))
        segs.append(s[:cut])
        s = s[cut:]
    return segs


def sanitize_filename(name: str) -> str:
    name = name.replace("\\", "/").split("/")[-1]
    name = "".join(c for c in name if c >= " " and c != "\x7f")
    name = name.replace('"', "_").strip()
    return name or "screenshot.bin"


def filename_param(filename: str) -> bytes:
    """Content-Disposition filename parameter (RFC 2231 when needed)."""
    filename = sanitize_filename(filename)
    if filename.isascii() and len(filename) <= 50:
        return b'filename="' + filename.encode("ascii") + b'"'
    pct = _pct_encode(filename)
    single = "filename*=utf-8''" + pct
    if len(single) <= 66:
        return single.encode("ascii")
    segs = _split_pct(pct, 48)
    parts = [f"filename*0*=utf-8''{segs[0]}"]
    parts += [f"filename*{i}*={seg}" for i, seg in enumerate(segs[1:], 1)]
    return (";\r\n ".join(parts)).encode("ascii")


# ---------------------------------------------------------------------------
# message pieces (shared by the size calculator and the streaming builder)


def build_headers(spec: MessageSpec, part_index: int, part_count: int) -> bytes:
    subject = f"[告警 {spec.alert_id}] {spec.summary} (第 {part_index}/{part_count} 封)"
    out = [
        header_line("From", spec.sender),
        header_line("To", spec.recipient),
        header_line("Date", spec.date),
        header_line("Message-ID", spec.message_id(part_index)),
        header_line("Subject", subject),
        header_line("MIME-Version", "1.0"),
        header_line("X-Alert-Id", spec.alert_id),
        header_line("X-Batch-Id", spec.batch_id),
        header_line("X-Part-Index", str(part_index)),
        header_line("X-Part-Count", str(part_count)),
        (
            f'Content-Type: multipart/mixed; boundary="{spec.boundary(part_index)}"'
        ).encode("ascii")
        + CRLF,
        CRLF,
    ]
    return b"".join(out)


def build_text(spec: MessageSpec, part_index: int, part_count: int,
               atts: List[Attachment]) -> str:
    lines = [
        f"告警号: {spec.alert_id}",
        f"简述: {spec.summary}",
        f"分封: 第 {part_index} 封 / 共 {part_count} 封",
        f"本封附件 ({len(atts)} 个):",
    ]
    for i, att in enumerate(atts, 1):
        lines.append(f"  {i}. {att.filename} ({att.size} 字节)")
    return "\r\n".join(lines) + "\r\n"


def build_text_part(spec: MessageSpec, part_index: int, part_count: int,
                    atts: List[Attachment]) -> bytes:
    boundary = spec.boundary(part_index)
    body = build_text(spec, part_index, part_count, atts).encode("utf-8")
    b64 = base64.b64encode(body)
    wrapped = CRLF.join(b64[i:i + B64_LINE] for i in range(0, len(b64), B64_LINE))
    return b"".join([
        b"--" + boundary.encode("ascii") + CRLF,
        b"Content-Type: " + TEXT_PART_TYPE.encode("ascii") + CRLF,
        b"Content-Transfer-Encoding: base64" + CRLF,
        CRLF,
        wrapped + CRLF,
    ])


def build_attachment_header(spec: MessageSpec, part_index: int,
                            att: Attachment) -> bytes:
    boundary = spec.boundary(part_index)
    return b"".join([
        b"--" + boundary.encode("ascii") + CRLF,
        b"Content-Type: " + att.content_type.encode("ascii") + CRLF,
        b"Content-Transfer-Encoding: base64" + CRLF,
        b"Content-Disposition: attachment; " + filename_param(att.filename) + CRLF,
        CRLF,
    ])


def build_closing(spec: MessageSpec, part_index: int) -> bytes:
    return b"--" + spec.boundary(part_index).encode("ascii") + b"--" + CRLF


# ---------------------------------------------------------------------------
# exact size + streaming emission


def message_size(spec: MessageSpec, part_index: int, part_count: int,
                 atts: List[Attachment]) -> int:
    """Exact number of bytes iter_message() will emit for these attachments."""
    total = len(PREAMBLE)
    total += len(build_headers(spec, part_index, part_count))
    total += len(build_text_part(spec, part_index, part_count, atts))
    for att in atts:
        total += len(build_attachment_header(spec, part_index, att))
        total += b64_wrapped_size(att.size)
    total += len(build_closing(spec, part_index))
    return total


def iter_file_b64(path: str, chunk: int = CHUNK) -> Iterator[bytes]:
    """Yield base64-wrapped (76-col, CRLF) lines of a file, chunk by chunk."""
    with open(path, "rb") as fh:
        while True:
            data = fh.read(chunk)
            if not data:
                return
            enc = base64.b64encode(data)  # chunk % 3 == 0 -> clean line joins
            for i in range(0, len(enc), B64_LINE):
                yield enc[i:i + B64_LINE] + CRLF


def iter_message(spec: MessageSpec, part_index: int, part_count: int,
                 atts: List[Attachment]) -> Iterator[bytes]:
    """Stream one full MIME message; memory use is O(CHUNK), not O(file)."""
    yield build_headers(spec, part_index, part_count)
    yield PREAMBLE
    yield build_text_part(spec, part_index, part_count, atts)
    for att in atts:
        yield build_attachment_header(spec, part_index, att)
        yield from iter_file_b64(att.path)
    yield build_closing(spec, part_index)
