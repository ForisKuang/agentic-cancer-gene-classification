"""A small ``multipart/form-data`` reader for the upload endpoint.

FastAPI's ``File``/``Form`` need the ``python-multipart`` package, which ACGC
does not install; the module adds no dependencies (see REMOVAL.md). Uploads
are bounded (one file of at most ``EXPRESSION_CONTEXT_SAMPLES_MAX_UPLOAD_BYTES``
plus a few short fields), so the body is read with a hard size cap and split
on the boundary in memory.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import AsyncIterator, Dict, Optional

_PARAM = re.compile(r';\s*([A-Za-z0-9_*-]+)\s*=\s*("(?:[^"\\]|\\.)*"|[^;]*)')


class MultipartError(ValueError):
    pass


class BodyTooLarge(ValueError):
    pass


@dataclass
class FormPart:
    name: str
    content: bytes
    filename: Optional[str] = None
    content_type: Optional[str] = None

    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


def _params(header_value: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for key, raw in _PARAM.findall(";" + header_value.split(";", 1)[1] if ";" in header_value else ""):
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        out[key.lower()] = value
    return out


def boundary_of(content_type: str) -> str:
    media = content_type.split(";", 1)[0].strip().lower()
    if media != "multipart/form-data":
        raise MultipartError("Content-Type must be multipart/form-data.")
    boundary = _params(content_type).get("boundary", "")
    if not boundary or len(boundary) > 200:
        raise MultipartError("multipart boundary missing.")
    return boundary


async def read_body(stream: AsyncIterator[bytes], max_bytes: int) -> bytes:
    body = bytearray()
    async for chunk in stream:
        body += chunk
        if len(body) > max_bytes:
            raise BodyTooLarge(max_bytes)
    return bytes(body)


def parse_multipart(body: bytes, content_type: str) -> Dict[str, FormPart]:
    """Parts by field name (the first part of a repeated name wins)."""
    boundary = boundary_of(content_type).encode("latin-1")
    delimiter = b"--" + boundary
    start = body.find(delimiter)
    if start < 0:
        raise MultipartError("multipart body has no parts.")
    parts: Dict[str, FormPart] = {}
    position = start + len(delimiter)
    while True:
        if body[position:position + 2] == b"--":
            break  # closing delimiter
        if body[position:position + 2] != b"\r\n":
            raise MultipartError("malformed multipart body.")
        position += 2
        end = _delimiter_line(body, delimiter, position)
        raw = body[position:end]
        head, sep, content = raw.partition(b"\r\n\r\n")
        if not sep:
            raise MultipartError("malformed multipart part.")
        headers: Dict[str, str] = {}
        for line in head.decode("utf-8", errors="replace").split("\r\n"):
            key, colon, value = line.partition(":")
            if colon:
                headers[key.strip().lower()] = value.strip()
        disposition = headers.get("content-disposition", "")
        if not disposition.lower().startswith("form-data"):
            raise MultipartError("multipart part is not form-data.")
        params = _params(disposition)
        name = params.get("name")
        if name and name not in parts:
            parts[name] = FormPart(
                name=name,
                content=content,
                filename=params.get("filename"),
                content_type=headers.get("content-type"),
            )
        position = end + 2 + len(delimiter)
        # Transport padding (RFC 2046) between the boundary and its CRLF.
        while body[position:position + 1] in (b" ", b"\t"):
            position += 1
    return parts


def _delimiter_line(body: bytes, delimiter: bytes, position: int) -> int:
    """Index of the next *complete* delimiter line at or after ``position``:
    CRLF + ``--boundary``, optional spaces/tabs, then CRLF (next part) or
    ``--`` (close). Boundary-like bytes inside a part's content that do not
    form such a line are content."""
    marker = b"\r\n" + delimiter
    search = position
    while True:
        end = body.find(marker, search)
        if end < 0:
            raise MultipartError("multipart body is truncated.")
        after = end + len(marker)
        if body[after:after + 2] == b"--":
            return end
        cursor = after
        while body[cursor:cursor + 1] in (b" ", b"\t"):
            cursor += 1
        if body[cursor:cursor + 2] == b"\r\n":
            return end
        search = end + 1
