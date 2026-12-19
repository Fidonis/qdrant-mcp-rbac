"""Text of a file handed to ``add_personal_document``.

A caller may send a file (``{name, content_base64, media_type}``) instead of
text. The server checks it and turns it into text before it is cut into
pieces and embedded:

* Only the types in :data:`MEDIA_TYPES` are taken, and the content must look
  like the declared type (magic bytes; for DOCX and ODT the parts of the ZIP
  container). A PDF named ``.docx`` or a ZIP that is no word processing
  document is refused before anything leaves the server.
* The decoded file may hold at most ``RBAC_EXTRACT_MAX_BYTES`` bytes.
* Plain text and Markdown are read as UTF-8 here. PDF, DOCX and ODT go to the
  platform's extraction service, an Apache Tika server (``PUT /tika`` with
  ``Accept: text/plain``) at ``RBAC_EXTRACT_URL``. Without that setting no
  file is taken; text keeps working.

The file exists only in memory: it is never written to disk, and neither its
name nor its content appears in a log line or an error message.
"""
from __future__ import annotations

import base64
import binascii
import io
import logging
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

import httpx

from config import Settings

logger = logging.getLogger(__name__)

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
ODT = "application/vnd.oasis.opendocument.text"
TXT = "text/plain"
MD = "text/markdown"
MEDIA_TYPES = (PDF, DOCX, ODT, TXT, MD)
# Types read here as UTF-8; the others go to the extraction service.
_TEXT_TYPES = (TXT, MD)
# Most characters a document may have, as for ``text`` (operations.json).
MAX_TEXT = 1_000_000
# Bytes read at most from the extraction service: four per character.
_MAX_ANSWER = 4 * MAX_TEXT
MAX_NAME = 255
# The ODT container names its type in its first part, stored uncompressed.
_ODT_MIMETYPE = ODT.encode("ascii")
_CONTROL = {"Cc", "Cf", "Co", "Cs", "Cn"}
# Tests replace the transport (``httpx.MockTransport``); None is the network.
TRANSPORT: httpx.AsyncBaseTransport | None = None


class FileRefusedError(Exception):
    """A file the server does not take; ``code`` is the stable error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class FileText:
    name: str
    media_type: str
    size: int
    text: str


def file_name(raw: str) -> str:
    """The last part of a name, one line, without control characters; never a path."""
    name = PureWindowsPath(PurePosixPath(raw).name).name
    cleaned = "".join(ch for ch in name if unicodedata.category(ch) not in _CONTROL)
    return " ".join(cleaned.split())[:MAX_NAME]


def decode(content_base64: str, max_bytes: int) -> bytes:
    """The bytes of the file; the size is judged before anything is decoded."""
    encoded = "".join(content_base64.split())
    # Four characters carry three bytes; padding makes the count a multiple of four.
    if (len(encoded) // 4) * 3 - encoded.count("=", -2) > max_bytes:
        raise FileRefusedError("file_too_large", f"the file holds more than {max_bytes} bytes")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise FileRefusedError(
            "invalid_input", "file.content_base64: not valid base64"
        ) from None
    if len(data) > max_bytes:
        raise FileRefusedError("file_too_large", f"the file holds more than {max_bytes} bytes")
    if not data:
        raise FileRefusedError("no_text", "the file is empty")
    return data


def _zip_names(data: bytes) -> tuple[list[str], bytes | None]:
    """Part names of a ZIP container and its ``mimetype`` part, read in memory."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            mimetype = None
            if "mimetype" in names and archive.getinfo("mimetype").file_size <= len(ODT):
                mimetype = archive.read("mimetype")
            return names, mimetype
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, EOFError, KeyError):
        return [], None


def matches(data: bytes, media_type: str) -> bool:
    """Whether the content is of the declared type."""
    if media_type == PDF:
        # A PDF may carry a few bytes before its header; readers search the first KiB.
        return b"%PDF-" in data[:1024]
    if media_type in (DOCX, ODT):
        if not data.startswith(b"PK\x03\x04"):
            return False
        names, mimetype = _zip_names(data)
        if media_type == DOCX:
            return "[Content_Types].xml" in names and "word/document.xml" in names
        return mimetype is not None and mimetype.strip() == _ODT_MIMETYPE
    if media_type in _TEXT_TYPES:
        return b"\x00" not in data
    return False


def _utf8(data: bytes) -> str:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise FileRefusedError(
            "unsupported_file", "a text file must be encoded in UTF-8"
        ) from None
    return text.replace("\r\n", "\n").replace("\r", "\n")


async def _extract(data: bytes, media_type: str, settings: Settings) -> str:
    """The text of the file from the extraction service; only status codes are logged."""
    endpoint = f"{settings.rbac_extract_url.rstrip('/')}/tika"
    headers = {"Content-Type": media_type, "Accept": "text/plain"}
    timeout = httpx.Timeout(settings.rbac_extract_timeout, connect=5.0)
    try:
        async with (
            httpx.AsyncClient(timeout=timeout, transport=TRANSPORT) as client,
            client.stream("PUT", endpoint, content=data, headers=headers) as response,
        ):
            if response.status_code == 422:  # noqa: PLR2004
                # Tika cannot parse it: damaged or encrypted.
                logger.info("Extraction service could not parse a file (422)")
                raise FileRefusedError(
                    "unsupported_file", "the file could not be read (damaged or encrypted)"
                )
            if response.status_code >= 400:  # noqa: PLR2004
                logger.info("Extraction service returned %d", response.status_code)
                raise FileRefusedError(
                    "extraction_failed",
                    f"the extraction service returned status {response.status_code}",
                )
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > _MAX_ANSWER:
                    raise FileRefusedError(
                        "file_too_large",
                        f"the text of the file exceeds {MAX_TEXT} characters",
                    )
    except httpx.HTTPError as exc:
        logger.info("Extraction service unreachable: %s", exc.__class__.__name__)
        raise FileRefusedError(
            "extraction_failed",
            f"the extraction service is unreachable ({exc.__class__.__name__})",
        ) from None
    return bytes(body).decode("utf-8", errors="replace").replace("\r\n", "\n")


async def file_text(file: dict[str, Any], settings: Settings) -> FileText:
    """Check the file and return its text, or raise :class:`FileRefusedError`."""
    if not settings.rbac_extract_url:
        raise FileRefusedError(
            "extraction_unavailable",
            "this server takes no files (RBAC_EXTRACT_URL is not set); send the text instead",
        )
    media_type = str(file.get("media_type", "")).split(";", 1)[0].strip().lower()
    if media_type not in MEDIA_TYPES:
        raise FileRefusedError("unsupported_file", "this media type is not accepted")
    name = file_name(str(file.get("name", "")))
    if not name:
        raise FileRefusedError("invalid_input", "file.name: no file name")
    data = decode(str(file.get("content_base64", "")), settings.rbac_extract_max_bytes)
    if not matches(data, media_type):
        raise FileRefusedError("unsupported_file", f"the content is not of type {media_type}")
    if media_type in _TEXT_TYPES:
        text = _utf8(data)
    else:
        text = await _extract(data, media_type, settings)
    if len(text) > MAX_TEXT:
        raise FileRefusedError(
            "file_too_large", f"the text of the file exceeds {MAX_TEXT} characters"
        )
    if not text.strip():
        raise FileRefusedError(
            "no_text", "no text could be extracted (a scanned document needs text recognition)"
        )
    return FileText(name=name, media_type=media_type, size=len(data), text=text)
