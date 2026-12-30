"""The personal tools: a person's own documents in their personal collection.

The collection is never named by the caller: it follows from the ``sub`` of
the validated token (:mod:`auth.personal`). The caller's Qdrant token holds no
rule for it, so these tools reach Qdrant with the server's service token, and
every query, scroll, count and delete carries the filter ``owner_sub == sub``.

* ``add_personal_document``: a text (a note, or a file the server converts
  to text through :mod:`mcp_app.extract`) is cut into pieces
  (:func:`mcp_app.documents.chunk_text`), embedded on the server and
  stored; the first document creates the collection with
  ``PERSONAL_EMBEDDING_MODEL`` and the data class ``PERSONAL_DATA_CLASS``.
  The same ``document_id`` again replaces the document.
* ``list_personal_documents``, ``search_personal_documents`` and
  ``export_personal_documents``: reads of one's own documents, through the
  hook points of the read path (data class, fence, audit).
* ``delete_personal_document``: removes every point of one document.
* ``export_personal_data`` and ``erase_personal_data``: the rights of a person
  (access, erasure), by subject, with global manage only and always audited.
  Erasure drops the whole collection and its metadata entry.
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from qdrant_client import AsyncQdrantClient
from qdrant_client.http.exceptions import UnexpectedResponse
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    FilterSelector,
    HasIdCondition,
    MatchValue,
    PayloadSchemaType,
    PointStruct,
    VectorParams,
)

from auth.data_class import collection_class
from auth.models import OIDCClaims
from auth.personal import OWNER_FIELD, collection_for
from config import Settings
from qdrant import meta as qmeta

from . import documents as docs
from . import extract
from .fence import Fence
from .result_class import named

# Points of one document read at a time for an export.
_PAGE = 256
# Points written per request, which keeps a long document within the request
# size Qdrant accepts.
_UPSERT_BATCH = 64
# Largest ``metadata`` of a document in bytes of its JSON form. It is stored
# with every piece, so it multiplies with the length of the document.
MAX_METADATA_BYTES = 16 * 1024
_POINT_NAMESPACE = uuid.UUID("3c1f2b9e-7a54-4d0e-9b8a-5e6f1d2c4a70")
# Payload fields of the first piece that describe a document in a listing.
_LISTED = ["document_id", "title", "metadata", "chunk_count", "added_at"]

Audit = Callable[..., Awaitable[None]]
Client = Callable[[], AbstractAsyncContextManager[AsyncQdrantClient]]


@dataclass(frozen=True)
class Hooks:
    """What the personal tools take from :func:`mcp_app.tools.register_tools`."""

    settings: Settings
    service_client: Client
    claims: Callable[[], OIDCClaims]
    require_admin: Callable[[], object]
    audit: Audit
    collection_ref: Callable[[str], dict[str, str] | None]
    guard_class: Callable[[str, str], Awaitable[tuple[str, str | None]]]
    audited_read: Callable[
        [str, str, str, str | None, Callable[[], Awaitable[tuple[dict[str, Any], int]]]],
        Awaitable[dict[str, Any] | ToolResult],
    ]
    fenced: Callable[[list[dict[str, Any]]], dict[str, Any]]
    acl_collection: str
    invalidate_acl: Callable[[], Awaitable[None]]


def personal_point_id(document_id: str, chunk_index: int) -> str:
    """Deterministic, so writing a document again overwrites its pieces."""
    return str(uuid.uuid5(_POINT_NAMESPACE, f"{document_id}\n{chunk_index}"))


def _is(field: str, value: Any) -> FieldCondition:
    return FieldCondition(key=field, match=MatchValue(value=value))


def owner_filter(sub: str, *more: FieldCondition) -> Filter:
    """The fixed identity filter of every personal read, write and delete."""
    return Filter(must=[_is(OWNER_FIELD, sub), *more])


async def collection_state(
    service_client: Client, meta_collection: str, name: str
) -> tuple[bool, dict[str, Any] | None]:
    """Whether the personal collection ``name`` exists, and its metadata entry.

    A collection without an entry is read all the same; the next document
    writes the entry.
    """
    async with service_client() as client:
        if not await client.collection_exists(name):
            return False, None
        return True, await qmeta.read_meta(
            client, meta_collection=meta_collection, collection_name=name
        )


def embedding_model(meta: dict[str, Any] | None, settings: Settings) -> str:
    """The model a personal collection was embedded with (the setting without an entry)."""
    model = (meta or {}).get("embedding_model") or settings.personal_embedding_model
    if not isinstance(model, str) or not model:
        raise ToolError("your personal collection has no embedding model recorded")
    return model


async def own_hits(
    client: AsyncQdrantClient, name: str, sub: str, vector: list[float], limit: int
) -> list[dict[str, Any]]:
    """The best ``limit`` pieces of ``sub``'s own documents in ``name``.

    The one query of a personal collection by vector: ``owner_sub == sub`` is
    always part of the filter and never part of the answer. Used by
    ``search_personal_documents`` and by ``search_my_collections``.
    """
    response = await client.query_points(
        collection_name=name,
        query=vector,
        query_filter=owner_filter(sub),
        limit=limit,
        with_payload=True,
    )
    return [
        {"id": p.id, "score": p.score, "payload": _without_owner(p.payload),
         "version": getattr(p, "version", None)}
        for p in response.points
    ]  # fmt: skip


def build_tools(hooks: Hooks) -> list[Callable[..., Any]]:
    """The personal tools, ready for ``declared_tool``."""
    settings = hooks.settings
    meta_collection = settings.embedding_meta_collection

    async def add_personal_document(
        text: str | None = None,
        file: dict[str, Any] | None = None,
        document_id: str | None = None,
        title: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any] | ToolResult:
        """Add a document to your personal collection, which only you can read.

        Give either ``text`` (a note, or a file already converted to text) or
        ``file`` (``{name, content_base64, media_type}``: PDF, DOCX, ODT, plain
        text or Markdown), which the server converts to text itself when it is
        set up for files. The server cuts the text into pieces and embeds
        them. ``document_id`` names the document (a new one is made when left
        out); the same id again replaces the document. ``title`` and
        ``metadata`` are stored with it; for a file the title defaults to the
        file name and ``metadata`` gains ``file_name``, ``media_type`` and
        ``bytes``. The first document creates the collection. Answers
        ``{document_id, chunks, data_class}``.
        """
        operation = "add_personal_document"
        if (text is None) == (file is None):
            raise ToolError("invalid_input: text: give either text or file")
        if metadata is not None:
            encoded = json.dumps(metadata, ensure_ascii=False).encode("utf-8", "surrogatepass")
            if len(encoded) > MAX_METADATA_BYTES:
                raise ToolError(
                    f"invalid_input: metadata: at most {MAX_METADATA_BYTES} bytes as JSON"
                )
        sub = _owner()
        name = collection_for(sub)
        if file is not None:
            try:
                read = await extract.file_text(file, settings)
            except extract.FileRefusedError as exc:
                result = "error" if exc.code == "extraction_failed" else "denied"
                await hooks.audit(operation, "write", result, ref=hooks.collection_ref(name),
                                  error_code=exc.code)  # fmt: skip
                raise ToolError(str(exc)) from None
            text = read.text
            title = title or read.name
            metadata = {**(metadata or {}), "file_name": read.name,
                        "media_type": read.media_type, "bytes": read.size}  # fmt: skip
        if text is None or not text.strip():
            raise ToolError("invalid_input: text: must contain more than whitespace")
        doc_id = document_id or str(uuid.uuid4())
        pieces = docs.chunk_text(
            text, size=settings.personal_chunk_size, overlap=settings.personal_chunk_overlap
        )
        _, meta = await _state(name)
        model = (meta or {}).get("embedding_model") or settings.personal_embedding_model
        if not isinstance(model, str) or not model:
            raise ToolError(
                "personal collections are not set up on this server "
                "(PERSONAL_EMBEDDING_MODEL is empty)"
            )
        data_class = _class(meta)
        vectors = await docs.embed_texts(
            [piece for _, piece in pieces],
            url=settings.embedding_api_url,
            api_key=settings.embedding_api_key,
            model=model,
            data_class=data_class,
        )
        size = len(vectors[0])
        recorded = (meta or {}).get("vector_dimension")
        if any(len(v) != size for v in vectors) or (
            isinstance(recorded, int) and recorded != size
        ):
            raise ToolError(
                "embedding endpoint returned vectors of another size than your "
                f"personal collection holds; check that EMBEDDING_API_URL serves model '{model}'"
            )
        added_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        points = [
            PointStruct(
                id=personal_point_id(doc_id, index),
                vector=vector,
                payload={
                    OWNER_FIELD: sub,
                    "document_id": doc_id,
                    "chunk_index": index,
                    "chunk_count": len(pieces),
                    "char_start": start,
                    docs.TEXT_FIELD: piece,
                    "title": title,
                    "metadata": metadata,
                    "added_at": added_at,
                },
            )
            for index, ((start, piece), vector) in enumerate(zip(pieces, vectors, strict=True))
        ]
        async with hooks.service_client() as client:
            if meta is None:
                await _create(client, name, size=size, model=model, data_class=data_class)
            # A later batch that fails leaves an earlier version partly
            # replaced; writing the document again completes it.
            for start in range(0, len(points), _UPSERT_BATCH):
                await client.upsert(
                    collection_name=name,
                    points=points[start : start + _UPSERT_BATCH],
                    wait=True,
                )
            # Pieces of an earlier, longer version of the same document.
            await client.delete(
                collection_name=name,
                points_selector=FilterSelector(
                    filter=Filter(
                        must=[_is(OWNER_FIELD, sub), _is("document_id", doc_id)],
                        must_not=[HasIdCondition(has_id=[p.id for p in points])],
                    )
                ),
                wait=True,
            )
        await hooks.audit(operation, "write", "allowed", ref=hooks.collection_ref(name),
                          data_class=data_class, count=len(points))  # fmt: skip
        answer = {"document_id": doc_id, "chunks": len(points), "data_class": data_class}
        return named(answer, data_class)

    async def list_personal_documents(
        limit: int = 100, offset: str | None = None
    ) -> dict[str, Any] | ToolResult:
        """List the documents in your personal collection, one entry each:
        ``{document_id, title, metadata, chunks, added_at}``, with the
        collection's ``data_class``. Page with the returned ``next_offset``.
        """
        operation = "list_personal_documents"
        sub = _owner()
        name = collection_for(sub)
        exists, _ = await _state(name)
        if not exists:
            return _empty_listing()
        data_class, stored = await hooks.guard_class(name, operation)

        async def run() -> tuple[dict[str, Any], int]:
            async with hooks.service_client() as client:
                listed, next_offset = await _first_pieces(client, name, sub, limit, offset)
            if settings.rbac_fence_results:
                # Cleaned like stored values elsewhere; the id stays as written,
                # so it can be passed back.
                fence = Fence(())
                for entry in listed:
                    entry["title"] = fence.value(entry["title"])
                    entry["metadata"] = fence.value(entry["metadata"])
            answer = {"documents": listed, "count": len(listed), "next_offset": next_offset,
                      "data_class": data_class}  # fmt: skip
            return answer, len(listed)

        return await hooks.audited_read(operation, name, data_class, stored, run)

    async def search_personal_documents(
        query: str, limit: int = 10
    ) -> dict[str, Any] | ToolResult:
        """Search your personal collection with a text query; only your own
        documents are searched. Hits are pieces of documents with their
        ``document_id``, ``title`` and ``text``.
        """
        operation = "search_personal_documents"
        if not query.strip():
            raise ToolError("query must be a non-empty string")
        sub = _owner()
        name = collection_for(sub)
        exists, meta = await _state(name)
        if not exists:
            return {**hooks.fenced([]), "count": 0}
        data_class, stored = await hooks.guard_class(name, operation)
        model = embedding_model(meta, settings)
        (vector,) = await docs.embed_texts(
            [query], url=settings.embedding_api_url, api_key=settings.embedding_api_key,
            model=model, data_class=data_class,
        )  # fmt: skip

        async def run() -> tuple[dict[str, Any], int]:
            async with hooks.service_client() as client:
                found = await own_hits(client, name, sub, vector, limit)
            hits = [{key: hit[key] for key in ("id", "score", "payload")} for hit in found]
            return {**hooks.fenced(hits), "count": len(hits)}, len(hits)

        return await hooks.audited_read(operation, name, data_class, stored, run)

    async def export_personal_documents(
        limit: int = 20, offset: str | None = None
    ) -> dict[str, Any] | ToolResult:
        """Export the documents of your personal collection with their full
        text: ``{document_id, title, metadata, added_at, chunks, text}`` each,
        paged with ``next_offset``. The text is returned exactly as written,
        not fenced: it is for keeping or showing, not for following.
        """
        sub = _owner()
        return await _export("export_personal_documents", sub, limit, offset)

    async def delete_personal_document(document_id: str) -> dict[str, Any] | ToolResult:
        """Delete one document from your personal collection, every piece of
        it. Answers ``{deleted, points}``; an unknown id deletes nothing.
        """
        operation = "delete_personal_document"
        sub = _owner()
        name = collection_for(sub)
        exists, meta = await _state(name)
        if not exists:
            return named({"deleted": False, "points": 0}, _class(None))
        selector = owner_filter(sub, _is("document_id", document_id))
        async with hooks.service_client() as client:
            found = (await client.count(name, count_filter=selector, exact=True)).count
            if found:
                await client.delete(
                    collection_name=name,
                    points_selector=FilterSelector(filter=selector),
                    wait=True,
                )
        await hooks.audit(operation, "delete", "allowed", ref=hooks.collection_ref(name),
                          data_class=_class(meta), count=found)  # fmt: skip
        return named({"deleted": found > 0, "points": found}, _class(meta))

    async def export_personal_data(
        subject: str, limit: int = 20, offset: str | None = None
    ) -> dict[str, Any] | ToolResult:
        """For a request of access by a person: the documents of the personal
        collection of ``subject`` (the token subject, ``sub``) with their full
        text, paged like ``export_personal_documents`` and likewise not fenced.
        Requires global manage; every call is audited. Not for anything else.
        """
        operation = "export_personal_data"
        await _require_admin(operation, "read", subject)
        if not subject.strip():
            raise ToolError("invalid_input: subject: must contain more than whitespace")
        return await _export(operation, subject, limit, offset)

    async def erase_personal_data(subject: str) -> dict[str, Any] | ToolResult:
        """For a request of erasure by a person: delete the personal collection
        of ``subject`` (the token subject, ``sub``) with every document and its
        metadata entry. Requires global manage; every call is audited.
        Answers ``{erased, points}``; ``erased`` is false when there was none.
        """
        operation = "erase_personal_data"
        await _require_admin(operation, "delete", subject)
        if not subject.strip():
            raise ToolError("invalid_input: subject: must contain more than whitespace")
        name = collection_for(subject)
        async with hooks.service_client() as client:
            exists = await client.collection_exists(name)
            points = 0
            if exists:
                points = (await client.count(name, exact=True)).count
                await client.delete_collection(collection_name=name)
            await _delete_quietly(client, meta_collection, [qmeta.meta_point_id(name)])
            # No grant can name the collection; one written past the server goes too.
            removed_grants = await _delete_quietly(
                client, hooks.acl_collection, Filter(must=[_is("collection", name)])
            )
        if removed_grants:
            await hooks.invalidate_acl()
        await hooks.audit(operation, "delete", "allowed", ref=hooks.collection_ref(name),
                          count=points)  # fmt: skip
        return named({"erased": exists, "points": points}, _class(None))

    # ----------------------------- helpers -----------------------------

    def _owner() -> str:
        """The caller's subject; a blank one would share a collection with others."""
        sub = hooks.claims().sub
        if not sub.strip():
            raise ToolError("forbidden: the token names no subject")
        return sub

    async def _require_admin(operation: str, effect: str, subject: str) -> None:
        try:
            hooks.require_admin()
        except ToolError:
            await hooks.audit(operation, effect, "denied",
                              ref=hooks.collection_ref(collection_for(subject)),
                              error_code="forbidden")  # fmt: skip
            raise

    async def _state(name: str) -> tuple[bool, dict[str, Any] | None]:
        return await collection_state(hooks.service_client, meta_collection, name)

    async def _create(
        client: AsyncQdrantClient, name: str, *, size: int, model: str, data_class: str
    ) -> None:
        if not await client.collection_exists(name):
            try:
                await client.create_collection(
                    collection_name=name,
                    vectors_config=VectorParams(size=size, distance=Distance.COSINE),
                )
            except UnexpectedResponse as exc:
                # Created by a parallel first document.
                if exc.status_code not in (400, 409):
                    raise
        for field, schema in (
            (OWNER_FIELD, PayloadSchemaType.KEYWORD),
            ("document_id", PayloadSchemaType.KEYWORD),
            ("chunk_index", PayloadSchemaType.INTEGER),
        ):
            await client.create_payload_index(
                collection_name=name, field_name=field, field_schema=schema, wait=True
            )
        await qmeta.ensure_meta_collection(client, meta_collection=meta_collection)
        point = qmeta.make_meta_point(name, embedding_model=model, vector_dimension=size)
        point.payload = {**(point.payload or {}), "data_class": data_class}
        await client.upsert(collection_name=meta_collection, points=[point], wait=True)

    async def _export(
        operation: str, sub: str, limit: int, offset: str | None
    ) -> dict[str, Any] | ToolResult:
        name = collection_for(sub)
        exists, _ = await _state(name)
        if not exists:
            return _empty_listing()
        data_class, stored = await hooks.guard_class(name, operation)

        async def run() -> tuple[dict[str, Any], int]:
            async with hooks.service_client() as client:
                listed, next_offset = await _first_pieces(client, name, sub, limit, offset)
                for entry in listed:
                    entry["text"] = await _text_of(client, name, sub, entry["document_id"])
            answer = {"documents": listed, "count": len(listed), "next_offset": next_offset,
                      "data_class": data_class}  # fmt: skip
            return answer, len(listed)

        return await hooks.audited_read(operation, name, data_class, stored, run)

    def _class(meta: dict[str, Any] | None) -> str:
        """The class a personal collection is checked as. The answers to a change
        name it too: they carry no stored content, only whether and how much a
        person has stored."""
        return collection_class(meta, default=settings.personal_data_class)

    def _empty_listing() -> dict[str, Any]:
        return {"documents": [], "count": 0, "next_offset": None,
                "data_class": settings.personal_data_class}  # fmt: skip

    return [
        add_personal_document,
        list_personal_documents,
        search_personal_documents,
        export_personal_documents,
        delete_personal_document,
        export_personal_data,
        erase_personal_data,
    ]


async def _first_pieces(
    client: AsyncQdrantClient, name: str, sub: str, limit: int, offset: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    """One entry per document (its first piece), and the offset of the next page."""
    points, next_offset = await client.scroll(
        collection_name=name,
        scroll_filter=owner_filter(sub, _is("chunk_index", 0)),
        limit=limit,
        offset=offset,
        with_payload=_LISTED,
        with_vectors=False,
    )
    listed = []
    for point in points:
        payload = point.payload or {}
        listed.append(
            {
                "document_id": payload.get("document_id"),
                "title": payload.get("title"),
                "metadata": payload.get("metadata"),
                "chunks": payload.get("chunk_count"),
                "added_at": payload.get("added_at"),
            }
        )
    return listed, None if next_offset is None else str(next_offset)


async def _text_of(client: AsyncQdrantClient, name: str, sub: str, document_id: str) -> str:
    """The full text of one document, put together from its pieces."""
    pieces: list[tuple[int, str]] = []
    offset: Any = None
    while True:
        points, offset = await client.scroll(
            collection_name=name,
            scroll_filter=owner_filter(sub, _is("document_id", document_id)),
            limit=_PAGE,
            offset=offset,
            with_payload=["char_start", docs.TEXT_FIELD],
            with_vectors=False,
        )
        for point in points:
            payload = point.payload or {}
            start = int(payload.get("char_start", 0))
            pieces.append((start, str(payload.get(docs.TEXT_FIELD, ""))))
        if offset is None:
            return docs.join_chunks(pieces)


async def _delete_quietly(
    client: AsyncQdrantClient, collection: str, selector: list[str] | Filter
) -> int:
    """Delete points of a system collection; nothing to delete when it is missing.

    Returns how many points matched a filter (0 for a list of ids).
    """
    try:
        matched = 0
        if isinstance(selector, Filter):
            matched = (await client.count(collection, count_filter=selector, exact=True)).count
            if not matched:
                return 0
            points: Any = FilterSelector(filter=selector)
        else:
            points = cast("list[Any]", selector)
        await client.delete(collection_name=collection, points_selector=points, wait=True)
    except UnexpectedResponse as exc:
        if exc.status_code == 404:
            return 0
        raise
    return matched


def _without_owner(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    return {k: v for k, v in payload.items() if k != OWNER_FIELD}
