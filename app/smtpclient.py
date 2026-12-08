"""Minimal async SMTP client with a streaming DATA phase.

Only what the trial-send page needs: connect, EHLO (parse extensions such as
SIZE), MAIL FROM / RCPT TO, then DATA where the message is written chunk by
chunk with backpressure, so memory stays flat no matter how big the
attachments are.
"""

from __future__ import annotations

import asyncio
from typing import Dict, Iterable, Iterator, List, Optional, Tuple


class SMTPError(Exception):
    def __init__(self, message: str, code: Optional[int] = None):
        super().__init__(message)
        self.code = code


class SMTPSession:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 timeout: float = 30.0):
        self._r = reader
        self._w = writer
        self._timeout = timeout
        self.extensions: Dict[str, str] = {}

    # -- connection ---------------------------------------------------------

    @classmethod
    async def connect(cls, host: str, port: int, timeout: float = 30.0) -> "SMTPSession":
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
        sess = cls(reader, writer, timeout)
        code, lines = await sess._read_reply()
        if code != 220:
            raise SMTPError(f"relay greeting rejected: {lines}", code)
        return sess

    async def close(self) -> None:
        try:
            self._w.close()
            await self._w.wait_closed()
        except Exception:
            pass

    # -- protocol helpers ----------------------------------------------------

    async def _read_reply(self) -> Tuple[int, List[str]]:
        lines: List[str] = []
        code = 0
        while True:
            raw = await asyncio.wait_for(self._r.readline(), timeout=self._timeout)
            if not raw:
                raise SMTPError("relay closed the connection unexpectedly")
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if len(line) < 3 or not line[:3].isdigit():
                raise SMTPError(f"malformed SMTP reply: {line!r}")
            code = int(line[:3])
            lines.append(line[4:] if len(line) > 4 else "")
            if len(line) < 4 or line[3] != "-":
                return code, lines

    async def _cmd(self, data: bytes, expect: Tuple[int, ...]) -> Tuple[int, List[str]]:
        self._w.write(data)
        await self._w.drain()
        code, lines = await self._read_reply()
        if code not in expect:
            raise SMTPError(
                f"SMTP {data.split(None, 1)[0].decode(errors='replace')} "
                f"failed: {code} {'; '.join(lines)}",
                code,
            )
        return code, lines

    # -- SMTP verbs ------------------------------------------------------------

    async def ehlo(self, hostname: str = "trial-mail.local") -> Dict[str, str]:
        code, lines = await self._cmd(f"EHLO {hostname}\r\n".encode(), (250,))
        exts: Dict[str, str] = {}
        for line in lines[1:]:  # first line is the server greeting
            if not line:
                continue
            key, _, value = line.partition(" ")
            exts[key.upper()] = value.strip()
        self.extensions = exts
        return exts

    @property
    def size_limit(self) -> Optional[int]:
        raw = self.extensions.get("SIZE")
        if not raw:
            return None
        try:
            return int(raw.split()[0])
        except ValueError:
            return None

    async def mail_from(self, address: str, size: Optional[int] = None) -> None:
        arg = f"MAIL FROM:<{address}>"
        if size is not None:
            arg += f" SIZE={size}"
        await self._cmd(arg.encode("ascii") + b"\r\n", (250,))

    async def rcpt_to(self, address: str) -> None:
        await self._cmd(f"RCPT TO:<{address}>\r\n".encode("ascii"), (250, 251))

    async def data_stream(self, chunks: Iterator[bytes]) -> str:
        """Stream a message: issues DATA, writes chunks, closes with <CRLF>.<CRLF>.

        `chunks` must end with CRLF (the trial message builder guarantees it),
        so the terminating dot goes on its own line.
        """
        await self._cmd(b"DATA\r\n", (354,))
        for chunk in chunks:
            self._w.write(chunk)
            await self._w.drain()  # backpressure: keep memory bounded
        self._w.write(b".\r\n")
        await self._w.drain()
        code, lines = await self._read_reply()
        if code != 250:
            raise SMTPError(f"DATA rejected: {code} {'; '.join(lines)}", code)
        return lines[-1] if lines else "250 OK"

    async def rset(self) -> None:
        try:
            await self._cmd(b"RSET\r\n", (250,))
        except SMTPError:
            pass

    async def quit(self) -> None:
        try:
            await self._cmd(b"QUIT\r\n", (221,))
        except (SMTPError, asyncio.TimeoutError, ConnectionError):
            pass
        await self.close()
