"""Retrieval beyond a single vector query: documents in order and page citations.

The functions here run on a Qdrant client the tool has already scoped to the
caller and take the rights filter the tool built (document policy, identity
filter); they never widen it. Rights checks, data classes, fencing and audit
rows stay with the tools (:mod:`mcp_app.tools`).

Payload contract of the ingest (fields this module reads when present):

* ``source``: the document a chunk belongs to;
* ``chunk_index``: position of the chunk in its document, from 0;
* ``page_start`` / ``page_end``: first and last page of the chunk, counted from
  1, both inclusive, for paged formats such as PDF.
"""
from __future__ import annotations

from typing import Any, cast

from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Filter

SOURCE_FIELD = "source"
CHUNK_INDEX_FIELD = "chunk_index"
PAGE_FIELDS = ("page_start", "page_end")
# Points fetched per scroll page while collecting the chunks of a document.
_SCROLL_PAGE = 256


def lift_pages(hit: dict[str, Any]) -> dict[str, Any]:
    """``hit`` with ``page_start``/``page_end`` of its payload on the top level.

    Only whole numbers are lifted, so a citation never carries document text.
    """
    payload = hit.get("payload")
    if not isinstance(payload, dict):
        return hit
    pages = {
        field: payload[field]
        for field in PAGE_FIELDS
        if isinstance(payload.get(field), int) and not isinstance(payload.get(field), bool)
    }
    return {**hit, **pages} if pages else hit


def shape_hits(hits: list[dict[str, Any]], *, with_payload: bool) -> list[dict[str, Any]]:
    """Lift the page range, then drop the payload when the caller asked for none."""
    shaped = [lift_pages(hit) for hit in hits]
    if with_payload:
        return shaped
    return [{**hit, "payload": None} for hit in shaped]


def _and(*parts: dict[str, Any] | None) -> dict[str, Any]:
    return {"must": [part for part in parts if part]}


def _document_filter(
    source: str, rights: dict[str, Any] | None, *, gte: int, lt: int | None = None
) -> dict[str, Any]:
    chunk_range: dict[str, int] = {"gte": gte}
    if lt is not None:
        chunk_range["lt"] = lt
    return _and(
        {"key": SOURCE_FIELD, "match": {"value": source}},
        {"key": CHUNK_INDEX_FIELD, "range": chunk_range},
        rights,
    )


async def _count(client: AsyncQdrantClient, collection: str, flt: dict[str, Any]) -> int:
    response = await client.count(
        collection_name=collection, count_filter=Filter(**flt), exact=True
    )
    return int(response.count)


async def read_chunks(
    client: AsyncQdrantClient,
    *,
    collection: str,
    source: str,
    offset: int,
    limit: int,
    rights: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], int, int | None]:
    """The readable chunks ``offset`` to ``offset + limit - 1`` of ``source``, in order.

    Returns ``(chunks, total, next_offset)``: ``total`` counts the readable
    chunks of the document, ``next_offset`` is the offset of the next page or
    ``None`` after the last one. Chunks without ``chunk_index`` are not part of
    a paged read. Paging is a range on ``chunk_index`` rather than an ordered
    scroll, which would need a range index on the field.
    """
    total = await _count(client, collection, _document_filter(source, rights, gte=0))
    if total == 0:
        return [], 0, None
    page_filter = Filter(**_document_filter(source, rights, gte=offset, lt=offset + limit))
    chunks: list[dict[str, Any]] = []
    next_page: Any = None
    # The same source may come from more than one ingest run; collect every
    # point in the range, bounded, and order them afterwards.
    while len(chunks) < 4 * limit:
        points, next_page = await client.scroll(
            collection_name=collection,
            scroll_filter=page_filter,
            limit=_SCROLL_PAGE,
            offset=next_page,
            with_payload=True,
            with_vectors=False,
        )
        chunks.extend({"id": p.id, "payload": p.payload} for p in points)
        if next_page is None:
            break
    chunks.sort(key=lambda c: (_chunk_index(c), str(c["id"])))
    rest = await _count(client, collection, _document_filter(source, rights, gte=offset + limit))
    return [lift_pages(c) for c in chunks], total, (offset + limit if rest else None)


def _chunk_index(chunk: dict[str, Any]) -> int:
    payload = cast("dict[str, Any]", chunk.get("payload") or {})
    value = payload.get(CHUNK_INDEX_FIELD)
    return value if isinstance(value, int) else 0
