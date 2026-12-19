"""Documents written as text and embedded on the server.

``upsert_documents`` and the personal collections take text instead of
vectors: the server embeds it with the model recorded for the collection in
``_collection_meta`` and stores the text in the payload field ``text``, next to
what the writer sends. Every embedding request names the data class of the
collection in ``x-papaia-data-class``, so the model gateway can judge it.
"""
from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping
from typing import Any

import httpx
from fastmcp.exceptions import ToolError

from .retrieval import CLASS_HEADER

logger = logging.getLogger(__name__)

# Every embedding request names the data class in CLASS_HEADER, the header
# of the text searches (one constant for both).

# Payload field holding the embedded text, as in the ingest contract.
TEXT_FIELD = "text"
DEFAULT_CLASS = "internal"
# A class value that is no class name counts as the highest class, so a
# misspelt class never lowers what the gateway is told.
HIGHEST_CLASS = "professional_secret"
CLASS_NAME = re.compile(r"[a-z][a-z_]{0,63}")
# Inputs per embedding request; a long document is sent in several requests.
EMBEDDING_BATCH = 32
EMBEDDING_TIMEOUT = httpx.Timeout(30.0, connect=5.0)


def class_of(meta: Mapping[str, Any] | None) -> str:
    """The data class recorded in a metadata entry (``internal`` without one)."""
    value = (meta or {}).get("data_class")
    if value is None:
        return DEFAULT_CLASS
    if isinstance(value, str) and CLASS_NAME.fullmatch(value):
        return value
    return HIGHEST_CLASS


def point_id(value: str | int) -> str | int:
    """A point id as Qdrant takes it: an unsigned integer or a UUID.

    Raises ``ValueError`` for anything else, before Qdrant is asked.
    """
    if isinstance(value, bool):
        raise ValueError("not a point id")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("not a point id")
        return value
    return str(uuid.UUID(value))


async def embed_texts(
    texts: list[str],
    *,
    url: str,
    api_key: str,
    model: str,
    data_class: str,
) -> list[list[float]]:
    """One vector per text, in order, from the OpenAI-compatible endpoint.

    Error messages name the endpoint and the status only, never a text.
    """
    headers = {"Content-Type": "application/json", CLASS_HEADER: data_class}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    endpoint = f"{url.rstrip('/')}/embeddings"
    vectors: list[list[float]] = []
    async with httpx.AsyncClient(timeout=EMBEDDING_TIMEOUT) as client:
        for start in range(0, len(texts), EMBEDDING_BATCH):
            batch = texts[start : start + EMBEDDING_BATCH]
            try:
                response = await client.post(
                    endpoint, json={"model": model, "input": batch}, headers=headers
                )
            except httpx.HTTPError as exc:
                logger.info("Embedding endpoint unreachable: %s", exc.__class__.__name__)
                raise ToolError(
                    f"embedding endpoint {endpoint} unreachable: {exc.__class__.__name__}"
                ) from None
            if response.status_code >= 400:
                logger.info("Embedding endpoint returned %d", response.status_code)
                raise ToolError(f"embedding endpoint returned status {response.status_code}")
            vectors.extend(_vectors(response, len(batch)))
    return vectors


def _vectors(response: httpx.Response, expected: int) -> list[list[float]]:
    """The vectors of one answer, ordered by their ``index``."""
    try:
        items = response.json()["data"]
        ordered = sorted(items, key=lambda item: int(item.get("index", 0)))
        vectors = [[float(x) for x in item["embedding"]] for item in ordered]
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise ToolError("embedding endpoint returned an unexpected payload") from None
    if len(vectors) != expected or any(not v for v in vectors):
        raise ToolError("embedding endpoint returned an unexpected payload")
    return vectors


def chunk_text(text: str, *, size: int, overlap: int) -> list[tuple[int, str]]:
    """``(start, chunk)`` pieces of ``text`` of at most ``size`` characters.

    Pieces end at a paragraph, line or word break where one lies in the second
    half of the window, overlap by about ``overlap`` characters and are cut
    from ``text`` unchanged, so :func:`join_chunks` gives the text back exactly.
    """
    overlap = max(0, min(overlap, size // 2))
    pieces: list[tuple[int, str]] = []
    start, length = 0, len(text)
    while start < length:
        end = min(length, start + size)
        if end < length:
            for separator in ("\n\n", "\n", " "):
                cut = text.rfind(separator, start + size // 2, end)
                if cut != -1:
                    end = cut + len(separator)
                    break
        pieces.append((start, text[start:end]))
        if end >= length:
            break
        following = end - overlap
        space = text.find(" ", following, end)
        start = max(start + 1, space + 1 if space != -1 else following)
    return pieces


def join_chunks(pieces: list[tuple[int, str]]) -> str:
    """The text the pieces of :func:`chunk_text` were cut from."""
    parts: list[str] = []
    covered = 0
    for start, piece in sorted(pieces):
        if start + len(piece) <= covered:
            continue
        parts.append(piece[max(0, covered - start) :])
        covered = start + len(piece)
    return "".join(parts)
