"""Files against a real Apache Tika server (skipped without ``TIKA_URL``).

Run before changing :mod:`mcp_app.extract`, e.g.::

    docker run -d --name tika-it -p 127.0.0.1:9998:9998 apache/tika:3.2.3.0
    cd src && TIKA_URL=http://127.0.0.1:9998 uv run pytest -q ../tests/test_extract_tika.py
"""
from __future__ import annotations

import base64
import os

import pytest
from conftest import make_settings
from fakes.files import BUILDERS, docx, pdf

from mcp_app import extract
from mcp_app.extract import DOCX, ODT, PDF

TIKA_URL = os.environ.get("TIKA_URL", "")
pytestmark = pytest.mark.skipif(not TIKA_URL, reason="TIKA_URL not set")
LINE = "Quarterly invoice of the holiday recipe"


def _file(data: bytes, media_type: str) -> dict[str, str]:
    return {"name": "sample", "content_base64": base64.b64encode(data).decode(),
            "media_type": media_type}


@pytest.mark.parametrize("media_type", [PDF, DOCX, ODT])
async def test_tika_returns_the_text_of_each_type(media_type: str) -> None:
    settings = make_settings(rbac_extract_url=TIKA_URL)
    read = await extract.file_text(_file(BUILDERS[media_type](LINE), media_type), settings)
    assert LINE in " ".join(read.text.split())
    assert read.media_type == media_type


async def test_tika_refuses_a_damaged_file() -> None:
    settings = make_settings(rbac_extract_url=TIKA_URL)
    # Right magic bytes, broken body: the extraction service cannot parse it.
    damaged = pdf(LINE)[:40]
    with pytest.raises(extract.FileRefusedError) as refused:
        await extract.file_text(_file(damaged, PDF), settings)
    assert refused.value.code in ("unsupported_file", "no_text")
    broken_docx = docx(LINE).replace(b"word/document.xml", b"word/documenX.xml")
    with pytest.raises(extract.FileRefusedError) as mismatch:
        await extract.file_text(_file(broken_docx, DOCX), settings)
    assert mismatch.value.code == "unsupported_file"
