"""Retrieval beyond a single vector query: hybrid and keyword search, documents
in order and page citations.

The functions here run on a Qdrant client the tool has already scoped to the
caller and take the rights filter the tool built (document policy, identity
filter); they never widen it. Rights checks, data classes, fencing and audit
rows stay with the tools (:mod:`mcp_app.tools`).

Payload contract of the ingest (fields this module reads when present):

* ``source``: the document a chunk belongs to;
* ``chunk_index``: position of the chunk in its document, from 0;
* ``page_start`` / ``page_end``: first and last page of the chunk, counted from
  1, both inclusive, for paged formats such as PDF;
* ``section``: the headings the chunk stands under, joined with `` > ``;
* ``text``: the text of the chunk (``SEARCH_TEXT_FIELD``), matched by the
  keyword search.

Hybrid collections: next to the unnamed dense vector the ingest writes the
named sparse vector ``text-sparse`` (``SPARSE_VECTOR``), created with
``SparseVectorParams(modifier=Modifier.IDF)`` and filled with
``Document(text=<chunk text>, model="qdrant/bm25")``, which Qdrant (1.15.2 or
later) turns into BM25 term weights itself with its default options; the IDF
part is computed by Qdrant at query time. The query side sends the query text
the same way, so both sides tokenise identically. A collection with that sparse
vector is searched with both rankings fused by reciprocal rank fusion; any
other collection by the dense vector alone.

Reranking (optional, ``RERANK_MODEL``): the text searches fetch N candidates
(``RERANK_CANDIDATES``), send their text to the ``/rerank`` route of the gateway
(the request shape of the gateway, e.g. LiteLLM) and return the best ``limit`` in the
reranker's order. A reranker that fails or answers something unusable leaves
the order of the search as it is.
"""
from __future__ import annotations

import logging
from typing import Any, cast

import httpx
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    Document,
    Filter,
    Fusion,
    FusionQuery,
    PayloadSchemaType,
    Prefetch,
    TextIndexParams,
    TextIndexType,
    TokenizerType,
    VectorParams,
)

from auth.data_class import EMBEDDING_CLASS_HEADER

logger = logging.getLogger(__name__)

SPARSE_VECTOR = "text-sparse"
SPARSE_MODEL = "qdrant/bm25"
# Header naming the data class of the collection a request carries content of
# (the one constant of auth.data_class, shared with the embedding requests).
CLASS_HEADER = EMBEDDING_CLASS_HEADER
SOURCE_FIELD = "source"
# What names the document of a chunk in a personal collection.
PERSONAL_SOURCE_FIELD = "document_id"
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


def _hits(points: Any) -> list[dict[str, Any]]:
    return [
        {"id": p.id, "score": p.score, "payload": p.payload, "version": p.version}
        for p in points
    ]


async def has_sparse_vector(client: AsyncQdrantClient, collection: str) -> bool:
    """True when ``collection`` has an unnamed dense vector and ``text-sparse``."""
    info = await client.get_collection(collection_name=collection)
    params = getattr(getattr(info, "config", None), "params", None)
    sparse = getattr(params, "sparse_vectors", None) or {}
    return SPARSE_VECTOR in sparse and isinstance(getattr(params, "vectors", None), VectorParams)


# Constant of the reciprocal rank fusion across collections (the usual 60).
RRF_K = 60


def fuse_ranked(lists: list[list[dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
    """Merge rankings of several collections by reciprocal rank fusion.

    Scores of different collections are not comparable (other embedding
    models, fused or dense scores), their ranks are. Each hit keeps its own
    ``score``; ties go to the higher score.
    """
    scored: list[tuple[float, float, dict[str, Any]]] = []
    for hits in lists:
        for rank, hit in enumerate(hits):
            raw = hit.get("score")
            scored.append((1.0 / (RRF_K + rank + 1), float(raw) if raw is not None else 0.0, hit))
    scored.sort(key=lambda item: (-item[0], -item[1]))
    return [hit for _, _, hit in scored[:limit]]


def limit_per_document(hits: list[dict[str, Any]], per_document: int) -> list[dict[str, Any]]:
    """The first ``per_document`` hits of every document, in the order given.

    A document is named by ``source``, one of a personal collection by
    ``document_id``; a hit without it counts as a document of its own.
    """
    counts: dict[tuple[Any, Any], int] = {}
    kept: list[dict[str, Any]] = []
    for hit in hits:
        payload = hit.get("payload")
        field = PERSONAL_SOURCE_FIELD if hit.get("personal") else SOURCE_FIELD
        source = payload.get(field) if isinstance(payload, dict) else None
        if isinstance(source, str):
            key = (hit.get("collection"), source)
            counts[key] = counts.get(key, 0) + 1
            if counts[key] > per_document:
                continue
        kept.append(hit)
    return kept


def candidates_per_document(
    hits: list[dict[str, Any]], per_document: int, depth: int
) -> list[dict[str, Any]]:
    """``depth`` hits for a reranker to choose from, in the order given.

    ``per_document`` passages of every document come first, so that cutting to
    ``depth`` costs no document its place; further passages, up to three per
    document, take the room that is left.
    """
    first = {id(hit) for hit in limit_per_document(hits, per_document)}
    usable = limit_per_document(hits, max(per_document, 3))
    chosen = {id(hit) for hit in sorted(usable, key=lambda hit: id(hit) not in first)[:depth]}
    return [hit for hit in usable if id(hit) in chosen]


def spread_depth(limit: int) -> int:
    """Candidates to fetch when only some hits per document count: the best
    ones often come from a single long document."""
    return min(max(5 * limit, 50), 1000)


def prefetch_depth(limit: int) -> int:
    """Candidates each ranking contributes to the fusion."""
    return min(max(2 * limit, 20), 1000)


async def query_text(
    client: AsyncQdrantClient,
    *,
    collection: str,
    vector: list[float],
    text: str,
    hybrid: bool,
    limit: int,
    query_filter: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """The best ``limit`` points for a text query, with payload.

    ``query_filter`` (the rights filter combined with the caller's) is set on
    every prefetch as well as on the fused query, so neither ranking ever
    contributes a point the caller may not read.
    """
    flt = Filter(**query_filter) if query_filter else None
    if not hybrid:
        response = await client.query_points(
            collection_name=collection,
            query=vector,
            limit=limit,
            query_filter=flt,
            with_payload=True,
        )
        return _hits(response.points)
    depth = prefetch_depth(limit)
    response = await client.query_points(
        collection_name=collection,
        prefetch=[
            Prefetch(query=vector, filter=flt, limit=depth),
            Prefetch(
                query=Document(text=text, model=SPARSE_MODEL),
                using=SPARSE_VECTOR,
                filter=flt,
                limit=depth,
            ),
        ],
        query=FusionQuery(fusion=Fusion.RRF),
        query_filter=flt,
        limit=limit,
        with_payload=True,
    )
    return _hits(response.points)


async def keyword(
    client: AsyncQdrantClient,
    *,
    collection: str,
    text: str,
    text_field: str,
    limit: int,
    offset: str | int | None,
    query_filter: dict[str, Any] | None,
    phrase: bool = False,
) -> tuple[list[dict[str, Any]], str | int | None]:
    """Points whose ``text_field`` matches ``text``, under ``query_filter``.

    With a full-text index on the field every word of ``text`` must occur in
    it; without one Qdrant matches ``text`` as an exact substring. ``phrase``
    asks for the words next to each other in this order.
    """
    match = {"phrase": text} if phrase else {"text": text}
    flt = _and({"key": text_field, "match": match}, query_filter)
    points, next_offset = await client.scroll(
        collection_name=collection,
        scroll_filter=Filter(**flt),
        limit=limit,
        offset=offset,
        with_payload=True,
        with_vectors=False,
    )
    hits = [{"id": p.id, "payload": p.payload} for p in points]
    return hits, cast("str | int | None", next_offset)


async def ensure_text_index(client: AsyncQdrantClient, collection: str, field: str) -> bool:
    """Create the full-text index on ``field`` when it has none; True when created."""
    info = await client.get_collection(collection_name=collection)
    schema = (getattr(info, "payload_schema", None) or {}).get(field)
    if getattr(schema, "data_type", None) == PayloadSchemaType.TEXT:
        return False
    await client.create_payload_index(
        collection_name=collection,
        field_name=field,
        field_schema=TextIndexParams(
            type=TextIndexType.TEXT,
            tokenizer=TokenizerType.WORD,
            lowercase=True,
            phrase_matching=True,
        ),
        wait=True,
    )
    return True


async def supports_phrases(client: AsyncQdrantClient, collection: str, field: str) -> bool:
    """Whether the full-text index on ``field`` was made for phrases."""
    info = await client.get_collection(collection_name=collection)
    schema = (getattr(info, "payload_schema", None) or {}).get(field)
    return getattr(getattr(schema, "params", None), "phrase_matching", None) is True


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


async def document_chunks(
    client: AsyncQdrantClient,
    *,
    collection: str,
    source: str,
    rights: dict[str, Any] | None,
    fields: list[str],
    max_chunks: int,
) -> tuple[list[dict[str, Any]], bool]:
    """The readable chunks of a document in order, with only ``fields`` of their
    payload; True as well when the document has more than ``max_chunks``."""
    chunks: list[dict[str, Any]] = []
    next_page: Any = None
    while True:
        points, next_page = await client.scroll(
            collection_name=collection,
            scroll_filter=Filter(**_document_filter(source, rights, gte=0, lt=max_chunks)),
            limit=_SCROLL_PAGE,
            offset=next_page,
            with_payload=fields,
            with_vectors=False,
        )
        chunks.extend({"id": p.id, "payload": p.payload} for p in points)
        # The same source may come from more than one ingest run.
        if next_page is None or len(chunks) >= 4 * max_chunks:
            break
    chunks.sort(key=lambda c: (_chunk_index(c), str(c["id"])))
    more = next_page is not None or bool(
        await _count(client, collection, _document_filter(source, rights, gte=max_chunks))
    )
    return chunks, more


def _chunk_index(chunk: dict[str, Any]) -> int:
    payload = cast("dict[str, Any]", chunk.get("payload") or {})
    value = payload.get(CHUNK_INDEX_FIELD)
    return value if isinstance(value, int) else 0


class Reranker:
    """Client of a ``/rerank`` route; off when no model is configured."""

    def __init__(
        self,
        *,
        url: str,
        api_key: str,
        model: str,
        candidates: int,
        text_field: str,
        timeout: float,
    ) -> None:
        self.url = f"{url.rstrip('/')}/rerank"
        self.api_key = api_key
        self.model = model
        self.candidates = candidates
        self.text_field = text_field
        self.timeout = timeout

    @property
    def enabled(self) -> bool:
        return bool(self.model)

    def depth(self, limit: int) -> int:
        """How many candidates a search fetches for ``limit`` hits."""
        return min(max(self.candidates, limit), 1000) if self.enabled else limit

    def _text(self, hit: dict[str, Any]) -> str:
        payload = hit.get("payload")
        value = payload.get(self.text_field) if isinstance(payload, dict) else None
        return value if isinstance(value, str) else ""

    async def rerank(
        self, query: str, hits: list[dict[str, Any]], *, top_k: int, data_class: str
    ) -> list[dict[str, Any]] | None:
        """The best ``top_k`` of ``hits`` in the reranker's order, each with
        ``rerank_score``; ``None`` when the reranker cannot be used.

        The request names the data class of the texts it carries, so the
        gateway can keep them on a route cleared for that class.
        """
        if not hits:
            return []
        headers = {"Content-Type": "application/json", CLASS_HEADER: data_class}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = {
            "model": self.model,
            "query": query,
            "documents": [self._text(hit) for hit in hits],
            "top_n": min(top_k, len(hits)),
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(self.url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Rerank endpoint unreachable: %s", exc.__class__.__name__)
            return None
        if response.status_code >= 400:
            logger.warning("Rerank endpoint returned status %d", response.status_code)
            return None
        try:
            ranked = _ranked(response.json(), len(hits))
        except (ValueError, KeyError, TypeError):
            logger.warning("Rerank endpoint returned an unexpected payload")
            return None
        return [{**hits[index], "rerank_score": score} for index, score in ranked[:top_k]]


def _ranked(data: Any, size: int) -> list[tuple[int, float]]:
    """``(index, score)`` pairs of a rerank answer, best first; refuses a bad one."""
    pairs: list[tuple[int, float]] = []
    for item in data["results"]:
        index, score = item["index"], item["relevance_score"]
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < size:
            raise ValueError("index out of range")
        if not isinstance(score, int | float) or isinstance(score, bool):
            raise ValueError("score is not a number")
        pairs.append((index, float(score)))
    if len({index for index, _ in pairs}) != len(pairs):
        raise ValueError("duplicate index")
    pairs.sort(key=lambda pair: -pair[1])
    return pairs
