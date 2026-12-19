"""Files for personal documents: allowed types, magic bytes, size, the extraction
service (a fake Tika here), refusals and their audit rows, the transport limit."""
from __future__ import annotations

import base64
import dataclasses
import io
import json
import sqlite3
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import error_text, make_settings, structured
from fakes.embeddings import Embeddings
from fakes.files import BUILDERS, docx, file_arg, odt, pdf
from fastmcp.exceptions import ToolError
from mcp.server.streamable_http_manager import DEFAULT_MAX_REQUEST_BODY_SIZE
from papaia_kit.audit import validate_event
from test_personal import OWN, PERSONAL_SETTINGS, PersonalQdrant, _hooks, _tool

import mcp_app.tools
from auth.models import OIDCClaims
from mcp_app import extract
from mcp_app.extract import DOCX, MD, ODT, PDF, TXT
from mcp_app.server import request_body_limit

TIKA = "http://tika:9998"
FILES = {**PERSONAL_SETTINGS, "rbac_extract_url": TIKA}
SECRET_NAME = "salary-review-bob.pdf"


class FakeTika:
    """``PUT /tika`` answered from memory; records what it was sent."""

    def __init__(self, text: str = "alpha beta extracted", status: int = 200) -> None:
        self.text = text
        self.status = status
        self.requests: list[httpx.Request] = []
        self.unreachable = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("refused", request=request)
        self.requests.append(request)
        return httpx.Response(self.status, text=self.text,
                              headers={"Content-Type": "text/plain; charset=UTF-8"})

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeTika:
        monkeypatch.setattr(extract, "TRANSPORT", httpx.MockTransport(self.handler))
        return self


@asynccontextmanager
async def personal_mcp(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, **settings: Any
) -> AsyncIterator[tuple[Any, PersonalQdrant, Embeddings]]:
    qdrant = PersonalQdrant([])

    @asynccontextmanager
    async def fake_client(url: str, jwt_token: str) -> AsyncIterator[PersonalQdrant]:
        yield qdrant

    async with mcp_client(["nobody"], {}, settings={**FILES, **settings}) as (mcp, _):
        monkeypatch.setattr(mcp_app.tools, "qdrant_client", fake_client)
        yield mcp, qdrant, Embeddings().install(monkeypatch)


def _stored(qdrant: PersonalQdrant) -> list[dict[str, Any]]:
    return [p.payload for call in qdrant.called("upsert") for p in call["points"]
            if call["collection_name"] == OWN]


# ---------------------------------------------------------------------------
# Magic bytes and decoding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("media_type", [PDF, DOCX, ODT, TXT, MD])
def test_each_type_matches_itself(media_type: str) -> None:
    assert extract.matches(BUILDERS[media_type]("alpha"), media_type)


@pytest.mark.parametrize(("data", "declared"), [
    (pdf("alpha"), DOCX), (pdf("alpha"), ODT), (docx("alpha"), PDF), (docx("alpha"), ODT),
    (odt("alpha"), DOCX), (odt("alpha"), PDF), (b"PK\x03\x04not a zip", DOCX),
    (b"\x00\x01binary", TXT), (b"MZ\x90\x00", PDF),
])
def test_content_of_another_type_is_refused(data: bytes, declared: str) -> None:
    assert not extract.matches(data, declared)


def test_a_zip_without_the_document_part_is_no_docx() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", "<workbook/>")
    assert not extract.matches(buffer.getvalue(), DOCX)


def test_decode_judges_the_size_before_decoding() -> None:
    assert extract.decode(base64.b64encode(b"x" * 1024).decode(), 1024) == b"x" * 1024
    with pytest.raises(extract.FileRefusedError) as too_large:
        extract.decode(base64.b64encode(b"x" * 1025).decode(), 1024)
    assert too_large.value.code == "file_too_large"
    with pytest.raises(extract.FileRefusedError) as invalid:
        extract.decode("not*base64!", 1024)
    assert invalid.value.code == "invalid_input"


@pytest.mark.parametrize(("raw", "name"), [
    ("C:\\Users\\bob\\notes.docx", "notes.docx"), ("/etc/../home/x/report.pdf", "report.pdf"),
    ("a\x00b\nc.txt", "abc.txt"), ("a\u00a0 b.txt", "a b.txt"), ("x" * 300 + ".md", "x" * 255),
])
def test_only_the_last_part_of_the_name_is_kept(raw: str, name: str) -> None:
    assert extract.file_name(raw) == name


# ---------------------------------------------------------------------------
# Over MCP: files become text, the rest stays as for text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("media_type", "name"), [
    (PDF, "report.pdf"), (DOCX, "letter.docx"), (ODT, "minutes.odt")])
async def test_a_file_is_extracted_by_the_service_and_stored_as_text(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, media_type: str, name: str,
) -> None:
    tika = FakeTika("alpha beta from the file\r\n").install(monkeypatch)
    data = BUILDERS[media_type]("alpha")
    async with personal_mcp(mcp_client, monkeypatch) as (mcp, qdrant, embeddings):
        added = structured(await mcp.call("add_personal_document", {
            "file": file_arg(name, data, media_type), "document_id": "d1",
            "metadata": {"source": "me"}}))
    assert added == {"document_id": "d1", "chunks": 1, "data_class": "personal"}
    (request,) = tika.requests
    assert request.method == "PUT" and str(request.url) == f"{TIKA}/tika"
    assert request.headers["content-type"] == media_type
    assert request.headers["accept"] == "text/plain"
    assert request.content == data
    (payload,) = _stored(qdrant)
    assert payload["text"] == "alpha beta from the file\n"
    assert payload["title"] == name
    assert payload["metadata"] == {"source": "me", "file_name": name,
                                   "media_type": media_type, "bytes": len(data)}
    assert embeddings.inputs == ["alpha beta from the file\n"]


async def test_a_given_title_wins_over_the_file_name(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeTika().install(monkeypatch)
    async with personal_mcp(mcp_client, monkeypatch) as (mcp, qdrant, _):
        structured(await mcp.call("add_personal_document", {
            "file": file_arg("r.pdf", pdf("x"), PDF), "title": "Quarterly report"}))
    assert _stored(qdrant)[0]["title"] == "Quarterly report"


@pytest.mark.parametrize("media_type", [TXT, MD])
async def test_text_files_are_read_here_without_the_service(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, media_type: str
) -> None:
    tika = FakeTika().install(monkeypatch)
    data = "\ufeffalpha gamma\r\nbeta".encode()
    async with personal_mcp(mcp_client, monkeypatch) as (mcp, qdrant, _):
        structured(await mcp.call("add_personal_document", {
            "file": file_arg("notes.txt", data, media_type)}))
    assert tika.requests == []
    assert _stored(qdrant)[0]["text"] == "alpha gamma\nbeta"


async def test_text_keeps_working_and_never_reaches_the_service(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tika = FakeTika().install(monkeypatch)
    async with personal_mcp(mcp_client, monkeypatch, rbac_extract_url="") as (mcp, qdrant, _):
        added = structured(await mcp.call("add_personal_document", {"text": "alpha"}))
    assert added["chunks"] == 1 and tika.requests == []
    assert _stored(qdrant)[0]["metadata"] is None


# Refusals: (arguments, settings, answer of the fake service, expected code).
_PDF = pdf("alpha")
REFUSALS: list[tuple[str, dict[str, Any], dict[str, Any], FakeTika, str]] = [
    ("no service", {"file": file_arg(SECRET_NAME, _PDF, PDF)}, {"rbac_extract_url": ""},
     FakeTika(), "extraction_unavailable"),
    ("pdf named docx", {"file": file_arg("a.docx", _PDF, DOCX)}, {}, FakeTika(),
     "unsupported_file"),
    ("too large", {"file": file_arg(SECRET_NAME, _PDF + b" " * 2048, PDF)},
     {"rbac_extract_max_bytes": 1024}, FakeTika(), "file_too_large"),
    ("not base64", {"file": {"name": "a.pdf", "content_base64": "%%%%", "media_type": PDF}},
     {}, FakeTika(), "invalid_input"),
    ("text not utf-8", {"file": file_arg("a.txt", "Grüße".encode("latin-1"), TXT)}, {},
     FakeTika(), "unsupported_file"),
    ("damaged", {"file": file_arg(SECRET_NAME, _PDF, PDF)}, {}, FakeTika(status=422),
     "unsupported_file"),
    ("service fails", {"file": file_arg(SECRET_NAME, _PDF, PDF)}, {}, FakeTika(status=500),
     "extraction_failed"),
    ("scanned", {"file": file_arg(SECRET_NAME, _PDF, PDF)}, {}, FakeTika(text=" \n\n "),
     "no_text"),
    ("text too long", {"file": file_arg(SECRET_NAME, _PDF, PDF)}, {},
     FakeTika(text="a" * 1_000_001), "file_too_large"),
]


@pytest.mark.parametrize(("arguments", "settings", "tika", "code"),
                         [r[1:] for r in REFUSALS], ids=[r[0] for r in REFUSALS])
async def test_refused_files_store_and_embed_nothing(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any],
    settings: dict[str, Any], tika: FakeTika, code: str,
) -> None:
    tika.install(monkeypatch)
    async with personal_mcp(mcp_client, monkeypatch, **settings) as (mcp, qdrant, embeddings):
        result = await mcp.call("add_personal_document", arguments)
    message = error_text(result)
    assert message.startswith(f"{code}: "), message
    # Neither the file name nor any of its content shows in the answer.
    assert SECRET_NAME not in message and "alpha" not in message
    assert embeddings.requests == [] and qdrant.called("upsert") == []


async def test_an_unreachable_service_is_an_error(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tika = FakeTika().install(monkeypatch)
    tika.unreachable = True
    async with personal_mcp(mcp_client, monkeypatch) as (mcp, qdrant, _):
        result = await mcp.call("add_personal_document", {"file": file_arg("a.pdf", _PDF, PDF)})
    assert error_text(result).startswith("extraction_failed: the extraction service is unreach")
    assert qdrant.called("upsert") == []


@pytest.mark.parametrize("arguments", [
    {}, {"text": "alpha", "file": file_arg("a.txt", b"alpha", TXT)}])
async def test_either_text_or_file(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]
) -> None:
    async with personal_mcp(mcp_client, monkeypatch) as (mcp, qdrant, _):
        result = await mcp.call("add_personal_document", arguments)
    assert error_text(result) == "invalid_input: text: give either text or file"
    assert qdrant.calls == []


@pytest.mark.parametrize("file", [
    {"name": "a.exe", "content_base64": "TVo=", "media_type": "application/x-msdownload"},
    {"name": "a.pdf", "content_base64": "JVBERi0=", "media_type": PDF, "path": "/tmp/a"},
    {"name": "a.pdf", "content_base64": "JVBERi0="},
])
async def test_the_declared_schema_refuses_other_types_and_shapes(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, file: dict[str, Any]
) -> None:
    tika = FakeTika().install(monkeypatch)
    async with personal_mcp(mcp_client, monkeypatch) as (mcp, _, _):
        result = await mcp.call("add_personal_document", {"file": file})
    assert error_text(result).startswith("invalid_input: file")
    assert tika.requests == []


# ---------------------------------------------------------------------------
# Audit rows of refusals
# ---------------------------------------------------------------------------


async def test_a_refused_file_leaves_a_row_without_name_or_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: list[dict[str, Any]] = []
    hooks = _hooks(PersonalQdrant([]), rows, admin=False)
    hooks = dataclasses.replace(hooks, claims=lambda: OIDCClaims(sub="sub-test"),
                                settings=make_settings(**FILES))
    add = _tool(hooks, "add_personal_document")
    with pytest.raises(ToolError, match="^unsupported_file"):
        await add(file=file_arg(SECRET_NAME, docx("alpha"), PDF))
    FakeTika(status=503).install(monkeypatch)
    with pytest.raises(ToolError, match="^extraction_failed"):
        await add(file=file_arg(SECRET_NAME, pdf("alpha"), PDF))
    assert [(r["operation"], r["effect"], r["result"], r["error_code"], r["ref"]["id"])
            for r in rows] == [
        ("add_personal_document", "write", "denied", "unsupported_file", OWN),
        ("add_personal_document", "write", "error", "extraction_failed", OWN),
    ]
    assert SECRET_NAME not in repr(rows) and "alpha" not in repr(rows)


async def test_refused_files_are_written_as_valid_audit_rows(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outbox = tmp_path / "outbox.sqlite3"
    FakeTika(status=503).install(monkeypatch)
    async with personal_mcp(mcp_client, monkeypatch,
                            audit_outbox_path=str(outbox)) as (mcp, qdrant, _):
        wrong = await mcp.call("add_personal_document", {
            "file": file_arg(SECRET_NAME, docx("alpha"), PDF)})
        failed = await mcp.call("add_personal_document", {
            "file": file_arg(SECRET_NAME, pdf("alpha"), PDF)})
    assert error_text(wrong).startswith("unsupported_file")
    assert error_text(failed).startswith("extraction_failed")
    assert qdrant.called("upsert") == []
    with sqlite3.connect(outbox) as conn:
        bodies = [json.loads(b) for (b,) in conn.execute(
            "SELECT body FROM audit_outbox ORDER BY source_seq")]
        dump = "\n".join(conn.iterdump())
    for row in bodies:
        validate_event(row)
    assert [(r["result"], r["error_code"], r["object_ref"]) for r in bodies] == [
        ("denied", "unsupported_file", {"type": "collection", "id": OWN}),
        ("error", "extraction_failed", {"type": "collection", "id": OWN}),
    ]
    assert SECRET_NAME not in dump and "alpha" not in dump


# ---------------------------------------------------------------------------
# The transport takes a file of the configured size
# ---------------------------------------------------------------------------


def test_the_body_limit_follows_the_file_size() -> None:
    ten_mib = 10 * 1024 * 1024
    assert request_body_limit(make_settings()) == 4 * -(-ten_mib // 3) + 1024 * 1024
    small = make_settings(rbac_extract_max_bytes=1024)
    assert request_body_limit(small) == DEFAULT_MAX_REQUEST_BODY_SIZE


async def test_a_file_above_the_transport_default_gets_through(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tika = FakeTika().install(monkeypatch)
    data = _PDF + b"\n%" + b"x" * (5 * 1024 * 1024)
    async with personal_mcp(mcp_client, monkeypatch) as (mcp, _, _):
        added = structured(await mcp.call("add_personal_document", {
            "file": file_arg("big.pdf", data, PDF)}))
    assert added["chunks"] == 1
    assert len(tika.requests[0].content) == len(data)


async def test_a_body_above_the_limit_is_refused_by_the_transport(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeTika().install(monkeypatch)
    data = _PDF + b"x" * (5 * 1024 * 1024)
    async with personal_mcp(mcp_client, monkeypatch, rbac_extract_max_bytes=1024) as (
        mcp, qdrant, _,
    ):
        body = {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {
            "name": "add_personal_document",
            "arguments": {"file": file_arg("big.pdf", data, PDF)}}}
        response = await mcp.http.post("/mcp", content=json.dumps(body),
                                       headers=mcp._headers())
    assert response.status_code == 413
    assert qdrant.calls == []
