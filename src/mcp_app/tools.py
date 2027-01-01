"""MCP tool definitions backed by Qdrant operations.

Every tool is an operation of the catalog entry ``qdrant.collections``
(:mod:`mcp_app.operations`): its input schema is the declared one and is
checked before the tool runs. The standard operations ``describe_access`` and
``check_access`` answer with the caller's own rights (:mod:`mcp_app.access`).

Every read of stored content checks the collection's data class against the
route class of the request (:mod:`auth.data_class`), names the stored class on
the result (:mod:`mcp_app.result_class`), hands the content over fenced
(:mod:`mcp_app.fence`) and leaves a ``papaia.audit/1`` row
(:mod:`mcp_app.audit`), as do refusals for the class and changes of grants
and data classes.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Annotated, Any, Literal, cast

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from fastmcp.tools import ToolResult
from pydantic import Field, ValidationError
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from qdrant_client.models import Document, FieldCondition, Filter, MatchValue, PointStruct

from auth.acl import ACL_SCROLL_PAGE_SIZE, AclResolver, acl_point_id, make_acl_point
from auth.data_class import (
    CLASS_EXCEEDED,
    DEFAULT_COLLECTION_CLASS,
    EMBEDDING_CLASS_HEADER,
    ROUTE_CLASS_HEADER,
    collection_class,
    exceeds,
    highest_stored,
    route_class,
    stored_class,
)
from auth.doc_filter import DENY_ALL, build_doc_filter, combine_with_user_filter
from auth.holders import holder_error, holder_type
from auth.identity import IDENTITY_MARKER, identity_filter_from_settings
from auth.models import (
    AclEntry,
    CollectionAccess,
    DocPolicy,
    OIDCClaims,
    QdrantAccessLevel,
    QdrantToken,
    access_satisfies,
)
from auth.personal import collection_for, is_personal
from config import Settings, split_list
from qdrant import collections as qcoll
from qdrant import meta as qmeta
from qdrant.client import qdrant_client
from qdrant.names import reaches_qdrant_as_written

from . import access, audit_ref, overview, personal, quoting, retrieval
from . import documents as docs
from .audit import AuditLog, Effect, Result, build_row, correlation_id
from .client_effects import client_effects_from_settings, make_gate
from .fence import DESCRIPTION_NOTE, Fence
from .middleware import STATE_CLAIMS, STATE_QDRANT_TOKEN
from .operations import CLIENT_EFFECT_OF, OPERATIONS, declared_tool
from .result_class import DESCRIPTION_CLASS, named

logger = logging.getLogger(__name__)

# Timeout for outbound calls to the embedding endpoint. Generous enough to
# tolerate a cold start on a self-hosted model, but bounded so a hung
# provider can't pin a tool call indefinitely.
_EMBEDDING_HTTP_TIMEOUT = httpx.Timeout(30.0, connect=5.0)
_CORRELATION_HEADER = "x-papaia-correlation-id"
# How long it is remembered whether a collection has the sparse vector.
_HYBRID_TTL_SECONDS = 60.0
_BAD_NAME = "invalid_input: collection: not a collection name"
# Tools that return stored text and therefore hand it over fenced.
FENCED_TOOLS = frozenset(
    {
        "search_collection",
        "search_collection_by_text",
        "scroll_collection",
        "search_my_collections",
        "search_personal_documents",
        "search_collection_by_keyword",
        "read_document",
        "outline_document",
    }
)
# Chunks of one document that the outline and the check of quotations look at.
_MAX_DOCUMENT_CHUNKS = 5000


def register_tools(
    mcp: FastMCP,
    settings: Settings,
    resolver: AclResolver,
    service_token_factory: Callable[[], str],
    audit: AuditLog | None = None,
) -> None:
    """Attach all Qdrant- and ACL-backed tools to the FastMCP server."""

    qdrant_url = settings.qdrant_url
    acl_collection = resolver.acl_collection
    meta_collection = settings.embedding_meta_collection
    embedding_api_url = settings.embedding_api_url.rstrip("/")
    embedding_api_key = settings.embedding_api_key
    # Collections owned by the server itself — hidden from listings and
    # rejected by the generic mutation tools.
    system_collections = frozenset({acl_collection, meta_collection})
    identity = identity_filter_from_settings(settings)
    # Collections whose rights fields are known to be indexed in this process.
    identity_indexed: set[str] = set()
    hybrid_on = settings.search_hybrid
    text_field = settings.search_text_field
    # collection -> (has the sparse vector, monotonic time of the check)
    hybrid_seen: dict[str, tuple[bool, float]] = {}
    # Collections whose full-text index is known to exist in this process.
    text_indexed: set[str] = set()
    reranker = retrieval.Reranker(
        url=settings.rerank_api_url.strip() or embedding_api_url,
        api_key=settings.rerank_api_key or embedding_api_key,
        model=settings.rerank_model.strip(),
        candidates=settings.rerank_candidates,
        text_field=text_field,
        timeout=settings.rerank_timeout,
    )
    default_route_class = settings.rbac_default_route_class
    max_route_class = settings.rbac_max_route_class
    fence_on = settings.rbac_fence_results
    fence_fields = split_list(settings.rbac_fence_fields)
    audit_log = audit or AuditLog(settings)

    # -------------------------- data tools --------------------------

    async def list_collections() -> dict[str, Any] | ToolResult:
        """List Qdrant collections the caller has at least read access to.

        Internal system collections (ACL grants, embedding metadata) are
        hidden from this listing — they are managed by dedicated tools or
        by the bootstrap process. ``data_classes`` names the data class of
        each listed collection and ``route_class`` the class of this request:
        a collection above it serves no content to this request.
        """
        token = _require_qdrant_token()
        if token.has_global_manage:
            async with qdrant_client(qdrant_url, token.token) as client:
                names = await qcoll.list_collection_names(client)
            listed = [n for n in names if n not in system_collections]
        else:
            listed = sorted(
                {rule.collection for rule in token.access_rules} - system_collections
            )
        answer = {
            "collections": listed,
            "data_classes": await _classes_of(listed),
            "route_class": _route_class(),
        }
        return named(answer, DESCRIPTION_CLASS)

    async def list_my_collections() -> dict[str, Any] | ToolResult:
        """List the collections you may read, for an overview such as a start page.

        ``items`` holds at most ten of them, ordered by title, each with its
        ``title`` (the ``title`` of the collection's metadata entry, else its
        name) and, where the name fits, ``key`` (the name). ``total`` counts all
        of them. A collection above the route class of the request is left out
        and not counted. Your personal collection is not listed, see
        ``list_personal_documents``.
        """
        token = _require_qdrant_token()
        # One refusal for both reads: what Qdrant says about a failure is for
        # the log of the server, not for a start page.
        try:
            readable = await _readable_collections(token)
            # A grant may name a collection that does not exist (any more).
            if readable and not token.has_global_manage:
                existing = set(await _existing_collections())
                readable = [name for name in readable if name in existing]
            metas = await _metas_of(readable)
        except (UnexpectedResponse, ResponseHandlingException, httpx.HTTPError) as exc:
            logger.warning(
                "Could not read the collections or their data classes: %s",
                exc.__class__.__name__,
            )
            raise ToolError(
                "unavailable: the collections or their data classes cannot be read; try again"
            ) from None
        return named(overview.overview(metas, _route_class()), DESCRIPTION_CLASS)

    async def get_collection_info(collection: str) -> dict[str, Any] | ToolResult:
        """Return metadata for a single collection, with its data class. Requires
        read access."""
        token = await _require_read(collection, "get_collection_info")
        async with qdrant_client(qdrant_url, token.token) as client:
            info = await qcoll.get_info(client, collection=collection)
        answer = {**info, "data_class": collection_class(await _read_meta(collection))}
        return named(answer, DESCRIPTION_CLASS)

    async def search_collection(
        collection: str,
        vector: list[float],
        limit: int = 10,
        query_filter: dict[str, Any] | None = None,
        with_payload: bool = True,
    ) -> dict[str, Any] | ToolResult:
        """Run a vector similarity search. Requires read access, and a data class
        of the collection at most the route class of the request."""
        token = await _require_read(collection, "search_collection")
        data_class, stored = await _guard_class(collection, "search_collection")

        async def run() -> tuple[dict[str, Any], int]:
            effective_filter, deny_all, redact = await _read_filter(
                token, collection, query_filter
            )
            if deny_all:
                return {**_fenced([]), "count": 0}, 0
            async with qdrant_client(qdrant_url, token.token) as client:
                results = await qcoll.search(
                    client,
                    collection=collection,
                    vector=vector,
                    limit=limit,
                    query_filter=effective_filter,
                    with_payload=with_payload,
                )
            return {**_fenced(_redacted(results, redact)), "count": len(results)}, len(results)

        return await _audited_read("search_collection", collection, data_class, stored, run)

    async def search_collection_by_text(
        collection: str,
        query: str,
        limit: int = 10,
        query_filter: dict[str, Any] | None = None,
        with_payload: bool = True,
        mode: Literal["hybrid", "dense"] | None = None,
        rerank: bool | None = None,
        max_per_document: int | None = None,
    ) -> dict[str, Any] | ToolResult:
        """Search a collection using a natural-language text query.

        The query is embedded via the server's configured OpenAI-compatible
        embeddings endpoint using the model that was used to vectorize this
        collection (looked up in the meta collection). In a collection that
        also holds keyword (BM25) vectors both rankings are fused, so exact
        terms such as article numbers or names are found as well. Where the
        server reranks, hits come in the reranker's order with their
        ``rerank_score``. Hits carry ``page_start``/``page_end`` when the ingest
        recorded the pages, and ``section`` in the payload names the headings a
        passage stands under.

        ``max_per_document`` limits the hits of one document, so that a long
        document does not crowd out the others; use it for questions across
        many documents. ``mode`` (``hybrid`` or ``dense``) and ``rerank``
        override how the server searches, for comparing the ways; the answer
        names what was used in ``mode`` and ``reranked``. Requires read access,
        and a data class of the collection at most the route class of the request.
        """
        if not query.strip():
            raise ToolError("query must be a non-empty string")
        token = await _require_read(collection, "search_collection_by_text")
        data_class, stored = await _guard_class(collection, "search_collection_by_text")

        async def run() -> tuple[dict[str, Any], int]:
            vector = await _query_vector(collection, query, data_class)
            effective_filter, deny_all, redact = await _read_filter(
                token, collection, query_filter
            )
            if deny_all:
                return {**_fenced([]), "count": 0}, 0
            use_reranker = reranker.enabled and rerank is not False
            hybrid = mode != "dense" and await _is_hybrid(collection)
            depth = reranker.depth(limit) if use_reranker else limit
            if max_per_document is not None:
                depth = max(depth, retrieval.spread_depth(limit))
            hits = await _text_hits(
                token, collection, query, vector, depth, effective_filter, hybrid=hybrid
            )
            if max_per_document is not None and use_reranker:
                # More candidates than the reranker is set up for would only
                # make it slow; the best of each document are enough.
                hits = retrieval.candidates_per_document(
                    hits, max_per_document, reranker.depth(limit)
                )
            extra: dict[str, Any] = {}
            if mode is not None:
                extra["mode"] = "hybrid" if hybrid else "dense"
            if rerank is not None and not use_reranker:
                extra["reranked"] = False
            if use_reranker:
                reranked = await reranker.rerank(
                    query, hits, data_class=data_class,
                    top_k=limit if max_per_document is None else len(hits),
                )  # fmt: skip
                extra["reranked"] = reranked is not None
                hits = reranked if reranked is not None else hits
            if max_per_document is not None:
                hits = retrieval.limit_per_document(hits, max_per_document)
            hits = hits[:limit]
            results = retrieval.shape_hits(_redacted(hits, redact), with_payload=with_payload)
            return {**_fenced(results), "count": len(results), **extra}, len(results)

        return await _audited_read(
            "search_collection_by_text", collection, data_class, stored, run
        )

    async def search_my_collections(
        query: str,
        limit: int = 10,
        collections: list[str] | None = None,
        max_per_document: int | None = None,
    ) -> dict[str, Any] | ToolResult:
        """Search every collection you may read with one natural-language query.

        Searches all collections you hold read access on, or only the ones
        named in ``collections`` (a name you may not read is refused, not
        skipped). Each collection is searched like ``search_collection_by_text``,
        with its own embedding model and its own document rights; the hits are
        merged by rank (or by the reranker's score where the server reranks)
        and each names its ``collection``. ``collections`` in the
        answer lists what was searched, ``skipped`` what was not and why (for
        example ``no_embedding_model``), so an empty result can be explained.
        Without ``collections`` your own personal collection is searched as
        well (only yours, with only your documents); its hits carry
        ``personal: true``. ``max_per_document`` limits the hits of one
        document, so that a long document does not crowd out the others.
        Requires read access on each collection searched.
        """
        operation = "search_my_collections"
        if not query.strip():
            raise ToolError("query must be a non-empty string")
        token = _require_qdrant_token()
        readable = await _readable_collections(token)
        explicit = collections is not None
        targets = list(dict.fromkeys(collections)) if collections is not None else readable
        if explicit:
            for name in targets:
                await _require_read(name, operation)
                if token.has_global_manage and name not in readable:
                    raise ToolError(f"not_found: collection '{name}' does not exist")

        skipped: list[dict[str, Any]] = []

        def skip(name: str, exc: ToolError, default: str) -> None:
            if explicit:
                raise exc
            prefix = str(exc).split(":", 1)[0]
            reason = prefix if re.fullmatch(r"[a-z_]{1,40}", prefix) else default
            skipped.append({"collection": name, "reason": reason})

        # The caller's own personal collection, searched only when no
        # collection is named (it cannot be named: _require_access refuses it).
        own = None if explicit else _own_personal_collection()
        if own is not None:
            try:
                exists, _ = await personal.collection_state(
                    lambda: qdrant_client(qdrant_url, service_token_factory()),
                    meta_collection,
                    own[0],
                )
            except (UnexpectedResponse, ResponseHandlingException, httpx.HTTPError) as exc:
                logger.info("Could not read the personal collection: %s",
                            exc.__class__.__name__)  # fmt: skip
                skipped.append({"collection": own[0], "reason": "unavailable",
                                "personal": True})  # fmt: skip
                exists = False
            if not exists:
                own = None

        depth = reranker.depth(limit)
        if max_per_document is not None:
            depth = max(depth, retrieval.spread_depth(limit))

        # (collection, data class, stored class, embedding model, vector size)
        plans: list[tuple[str, str, str | None, str, int | None]] = []
        if own is not None:
            name = own[0]
            try:
                # Refused here (class_exceeded) when the route class of the
                # request is below the class of the personal collection,
                # before its query is embedded with that class.
                data_class, stored = await _guard_class(name, operation)
                meta = await _read_meta(name)
                model_name = personal.embedding_model(meta, settings)
            except ToolError as exc:
                skip(name, exc, "unavailable")
                skipped[-1]["personal"] = True
                own = None
            else:
                dimension = (meta or {}).get("vector_dimension")
                plans.append((
                    name, data_class, stored, model_name,
                    dimension if isinstance(dimension, int) else None,
                ))  # fmt: skip
        for name in targets:
            try:
                data_class, stored = await _guard_class(name, operation)
                meta = await _read_meta(name)
            except ToolError as exc:
                skip(name, exc, "unavailable")
                continue
            try:
                model_name, dimension = _embedding_of(name, meta or {})
            except ToolError as exc:
                skip(name, ToolError(f"no_embedding_model: {exc}"), "no_embedding_model")
                continue
            plans.append((name, data_class, stored, model_name, dimension))

        # One embedding per model and data class: each request names exactly
        # the class of the collections it serves.
        vectors: dict[tuple[str, str], list[float]] = {}
        failed: dict[tuple[str, str], ToolError] = {}
        for _, data_class, _, model_name, _ in plans:
            key = (model_name, data_class)
            if key not in vectors and key not in failed:
                try:
                    vectors[key] = await _embed_text(
                        query, model=model_name, data_class=data_class
                    )
                except ToolError as exc:
                    failed[key] = exc
        if failed and not vectors:
            # Nothing can be searched: an error says more than an empty result.
            raise next(iter(failed.values()))

        rankings: list[list[dict[str, Any]]] = []
        searched: list[tuple[str, str, str | None]] = []
        redacting: dict[str, bool] = {}
        for name, data_class, stored, model_name, dimension in plans:
            mine = own is not None and name == own[0]
            if (model_name, data_class) in failed:
                skip(name, failed[(model_name, data_class)], "embedding_failed")
                if mine:
                    skipped[-1]["personal"] = True
                continue
            vector = vectors[(model_name, data_class)]
            try:
                _check_dimension(name, model_name, dimension, vector)
            except ToolError as exc:
                skip(name, ToolError(f"vector_size_mismatch: {exc}"), "vector_size_mismatch")
                if mine:
                    skipped[-1]["personal"] = True
                continue
            if mine and own is not None:
                try:
                    async with qdrant_client(qdrant_url, service_token_factory()) as client:
                        own_found = await personal.own_hits(
                            client, name, own[1], vector, depth
                        )
                except (UnexpectedResponse, ResponseHandlingException, httpx.HTTPError) as exc:
                    logger.info("Search of the personal collection failed: %s",
                                exc.__class__.__name__)  # fmt: skip
                    skipped.append({"collection": name, "reason": "unavailable",
                                    "personal": True})  # fmt: skip
                    continue
                rankings.append([
                    {**hit, "collection": name, "personal": True, "_class": data_class}
                    for hit in own_found
                ])  # fmt: skip
                redacting[name] = False
                searched.append((name, data_class, stored))
                continue
            effective_filter, deny_all, redact = await _read_filter(token, name, None)
            hits: list[dict[str, Any]] = []
            if not deny_all:
                try:
                    hits = await _text_hits(
                        token, name, query, vector, depth, effective_filter
                    )
                except (UnexpectedResponse, ResponseHandlingException, httpx.HTTPError) as exc:
                    logger.info(
                        "Search of collection '%s' failed: %s", name, exc.__class__.__name__
                    )
                    skip(name, ToolError(f"unavailable: collection '{name}'"), "unavailable")
                    continue
            rankings.append(
                [{**hit, "collection": name, "_class": data_class} for hit in hits]
            )
            redacting[name] = redact
            searched.append((name, data_class, stored))

        extra: dict[str, Any] = {}
        merged: list[dict[str, Any]] | None = None
        if reranker.enabled:
            merged = await _rerank_by_class(
                query,
                rankings,
                limit if max_per_document is None else reranker.candidates,
                max_per_document,
            )
            extra["reranked"] = merged is not None
        if max_per_document is not None:
            # A document belongs to one collection, so limiting every ranking
            # limits the merged one.
            if merged is None:
                rankings = [retrieval.limit_per_document(r, max_per_document) for r in rankings]
            else:
                merged = retrieval.limit_per_document(merged, max_per_document)[:limit]
        if merged is None:
            merged = retrieval.fuse_ranked([r[:limit] for r in rankings], limit)
        merged = [
            {key: value for key, value in hit.items() if key != "_class"} for hit in merged
        ]
        merged = [
            _redacted([hit], redacting[hit["collection"]])[0] for hit in merged
        ]
        results = retrieval.shape_hits(merged, with_payload=True)
        for name, data_class, _ in searched:
            count = sum(1 for hit in results if hit["collection"] == name)
            await _audit(
                operation,
                "read",
                "allowed",
                ref=_collection_ref(name),
                data_class=data_class,
                count=count,
            )
        answer = {
            **_fenced(results),
            "count": len(results),
            "collections": [name for name, _, _ in searched],
            "skipped": skipped,
            **extra,
        }
        # Over every searched collection, with or without a hit.
        return named(answer, highest_stored(stored for _, _, stored in searched))

    async def search_collection_by_keyword(
        collection: str,
        query: str,
        limit: int = 10,
        offset: str | int | None = None,
        query_filter: dict[str, Any] | None = None,
        with_payload: bool = True,
        phrase: bool = False,
    ) -> dict[str, Any] | ToolResult:
        """Find the chunks whose text contains the words of ``query`` exactly.

        Use it for article numbers, codes, names and other exact terms. With
        the collection's full-text index every word of ``query`` must occur in
        the chunk text, in any order; without that index ``query`` must occur
        as written. ``phrase: true`` finds the words next to each other in this
        order only, and needs a full-text index made for phrases
        (``phrase_not_supported`` otherwise). Hits are not ranked; page through
        them with the returned ``next_offset`` (``null`` on the last page).
        Requires read access.
        """
        if not query.strip():
            raise ToolError("query must be a non-empty string")
        token = await _require_read(collection, "search_collection_by_keyword")
        data_class, stored = await _guard_class(collection, "search_collection_by_keyword")

        async def run() -> tuple[dict[str, Any], int]:
            effective_filter, deny_all, redact = await _read_filter(
                token, collection, query_filter
            )
            if deny_all:
                return {**_fenced([]), "count": 0, "next_offset": None}, 0
            if token.has_global_manage:
                if phrase:
                    # The index may have been dropped to have it made for phrases.
                    text_indexed.discard(collection)
                await _ensure_text_index(token, collection)
            if phrase:
                await _require_phrases(collection)
            async with qdrant_client(qdrant_url, token.token) as client:
                hits, next_offset = await retrieval.keyword(
                    client,
                    collection=collection,
                    text=query,
                    text_field=text_field,
                    limit=limit,
                    offset=offset,
                    query_filter=effective_filter,
                    phrase=phrase,
                )
            results = retrieval.shape_hits(_redacted(hits, redact), with_payload=with_payload)
            answer = {**_fenced(results), "count": len(results), "next_offset": next_offset}
            return answer, len(results)

        return await _audited_read(
            "search_collection_by_keyword", collection, data_class, stored, run
        )

    async def scroll_collection(
        collection: str,
        limit: int = 50,
        offset: str | int | None = None,
        query_filter: dict[str, Any] | None = None,
        with_payload: bool = True,
    ) -> dict[str, Any] | ToolResult:
        """List points in a collection without a query (full inventory).

        Returns up to *limit* points from *collection*, optionally starting
        after *offset*. Use this to enumerate documents — i.e. answer "what /
        which / how many documents are in collection X?" questions where there
        is no search query. Pass the returned ``next_offset`` back in to page
        through the whole collection; a ``null`` ``next_offset`` means the last
        page was reached. Requires read access, and a data class of the
        collection at most the route class of the request.
        """
        token = await _require_read(collection, "scroll_collection")
        data_class, stored = await _guard_class(collection, "scroll_collection")

        async def run() -> tuple[dict[str, Any], int]:
            effective_filter, deny_all, redact = await _read_filter(
                token, collection, query_filter
            )
            if deny_all:
                return {**_fenced([]), "next_offset": None}, 0
            async with qdrant_client(qdrant_url, token.token) as client:
                results, next_offset = await qcoll.scroll(
                    client,
                    collection=collection,
                    limit=limit,
                    offset=offset,
                    query_filter=effective_filter,
                    with_payload=with_payload,
                )
            answer = _fenced(_redacted(results, redact))
            return {**answer, "next_offset": next_offset}, len(results)

        return await _audited_read("scroll_collection", collection, data_class, stored, run)

    async def list_documents(
        collection: str,
        limit: int = 1000,
        query_filter: dict[str, Any] | None = None,
    ) -> dict[str, Any] | ToolResult:
        """List the distinct documents in a collection with their chunk counts.

        Documents are stored as multiple overlapping chunks (points); this tool
        aggregates them by their ``source`` field server-side, so **each
        document appears exactly once**. Use this to answer "which / what / how
        many documents are in collection X?" — unlike ``scroll_collection``
        (which returns individual chunks and must not be deduplicated by hand),
        the result here is already deduplicated. Each entry is
        ``{"source": <file>, "chunks": <number of points>}``. Requires read
        access, and a data class of the collection at most the route class of
        the request.
        """
        token = await _require_read(collection, "list_documents")
        data_class, stored = await _guard_class(collection, "list_documents")

        async def run() -> tuple[dict[str, Any], int]:
            effective_filter, deny_all, _ = await _read_filter(token, collection, query_filter)
            if deny_all:
                return {"documents": [], "count": 0, "truncated": False}, 0
            async with qdrant_client(qdrant_url, token.token) as client:
                try:
                    hits = await qcoll.facet(
                        client,
                        collection=collection,
                        key="source",
                        facet_filter=effective_filter,
                        limit=limit,
                    )
                except UnexpectedResponse as exc:
                    # Faceting needs a payload index on `source`. Create it once
                    # with the server's global-manage service token (the caller
                    # may be read-only) and retry; a non-index 400 resurfaces on
                    # the retry.
                    if exc.status_code != 400 or b"index" not in exc.content:
                        raise
                    await _ensure_facet_index(collection, "source")
                    hits = await qcoll.facet(
                        client,
                        collection=collection,
                        key="source",
                        facet_filter=effective_filter,
                        limit=limit,
                    )
            # A source is a stored value like any payload: it is cleaned of
            # control tokens, but not wrapped, so it can be passed back in a filter.
            fence = Fence(fence_fields) if fence_on else None
            documents = [
                {
                    "source": fence.value(h["value"]) if fence else h["value"],
                    "chunks": h["count"],
                }
                for h in hits
            ]
            # Says that the list may go on: a count equal to the limit is no total.
            return {
                "documents": documents,
                "count": len(documents),
                "truncated": len(documents) >= limit,
            }, len(documents)

        return await _audited_read("list_documents", collection, data_class, stored, run)

    async def read_document(
        collection: str,
        source: str,
        offset: int = 0,
        limit: int = 20,
    ) -> dict[str, Any] | ToolResult:
        """Read one document in order, a page of chunks per call.

        ``source`` names the document as search hits and ``list_documents`` do.
        Returns its chunks ``offset`` to ``offset + limit - 1`` (by
        ``chunk_index``) with their payload, the number of readable chunks in
        ``total_chunks`` and the offset of the next page in ``next_offset``
        (``null`` after the last page). A chunk carries ``page_start`` and
        ``page_end`` (pages counted from 1, inclusive) when the ingest recorded
        them; cite them. The rights of a search apply: chunks your grant or
        identity does not admit are left out, and a document without a
        readable chunk is answered ``not_found``. Requires read access.
        """
        token = await _require_read(collection, "read_document")
        data_class, stored = await _guard_class(collection, "read_document")

        async def run() -> tuple[dict[str, Any], int]:
            effective_filter, deny_all, redact = await _read_filter(token, collection, None)
            chunks: list[dict[str, Any]] = []
            total = 0
            next_offset: int | None = None
            if not deny_all:
                async with qdrant_client(qdrant_url, token.token) as client:
                    chunks, total, next_offset = await retrieval.read_chunks(
                        client,
                        collection=collection,
                        source=source,
                        offset=offset,
                        limit=limit,
                        rights=effective_filter,
                    )
            if total == 0:
                raise ToolError(
                    f"not_found: no readable document of that source in collection "
                    f"'{collection}'"
                )
            results = _redacted(chunks, redact)
            answer = {
                **_fenced(results),
                "count": len(results),
                "total_chunks": total,
                "next_offset": next_offset,
            }
            return answer, len(results)

        return await _audited_read("read_document", collection, data_class, stored, run)

    async def outline_document(
        collection: str, source: str
    ) -> dict[str, Any] | ToolResult:
        """The headings of one document in order, to find the part worth reading.

        ``source`` names the document as search hits and ``list_documents`` do.
        Each entry names the heading path in ``payload.section`` (``null`` for
        text under no heading), the ``chunk_index`` it starts at, its number of
        ``chunks`` and, where recorded, the pages. Read the part with
        ``read_document`` and ``offset`` = ``chunk_index``. Documents without
        recorded headings come back as one entry. The rights of a search apply.
        Requires read access.
        """
        token = await _require_read(collection, "outline_document")
        data_class, stored = await _guard_class(collection, "outline_document")

        async def run() -> tuple[dict[str, Any], int]:
            chunks, truncated, redact = await _whole_document(
                token, collection, source,
                [retrieval.CHUNK_INDEX_FIELD, *retrieval.PAGE_FIELDS, "section"],
            )  # fmt: skip
            entries = quoting.outline(_redacted(chunks, redact), retrieval.PAGE_FIELDS)
            answer = {
                # A heading is document text, and the only text an outline has.
                **_fenced(entries, also=("section",)),
                "count": len(entries),
                "total_chunks": len(chunks),
                "truncated": truncated,
            }
            return answer, len(entries)

        return await _audited_read("outline_document", collection, data_class, stored, run)

    async def check_quotes(
        collection: str, source: str, quotes: list[str]
    ) -> dict[str, Any] | ToolResult:
        """Check that quotations stand in a document word for word.

        Use it before you hand a quotation on. ``source`` names the document as
        search hits do. ``results`` answers for each quotation, in the asked
        order: ``status`` ``found``, ``not_found``, ``too_short`` or
        ``not_checked``; for a found one the ``chunk_index`` and, where recorded,
        the pages to cite. Case, white space, quotation marks and dashes may
        differ; words, numbers and their order may not, and a number counts
        whole. Words left out with
        ``...`` are accepted and reported as ``elided``, at most ten parts to a
        quotation. ``not_found`` means not in the part of the document you may
        read; correct the quotation or leave it out. ``not_checked`` says nothing
        about the quotation: the work of one call was used up before, or the
        document has more text than one call compares; ask again with fewer or
        longer quotations, or read the place with ``read_document``.
        ``complete: false`` says that a document of very many chunks was only
        checked in part, or that a quotation is ``not_checked``.
        Requires read access.
        """
        token = await _require_read(collection, "check_quotes")
        data_class, stored = await _guard_class(collection, "check_quotes")

        async def run() -> tuple[dict[str, Any], int]:
            for number, quote in enumerate(quotes):
                if len(quoting.parts_of(quote)) > quoting.MAX_PARTS:
                    raise ToolError(
                        f"invalid_input: quotes.{number}: more than {quoting.MAX_PARTS} "
                        "parts separated by '...'"
                    )
            chunks, truncated, _ = await _whole_document(
                token, collection, source,
                [retrieval.CHUNK_INDEX_FIELD, *retrieval.PAGE_FIELDS, text_field],
            )  # fmt: skip
            # Comparing is pure computation over up to a few megabytes.
            results = await asyncio.to_thread(quoting.check, chunks, quotes, text_field)
            statuses = [result["status"] for result in results]
            found = statuses.count("found")
            complete = not truncated and "not_checked" not in statuses
            return {"results": results, "found": found, "complete": complete}, found

        return await _audited_read("check_quotes", collection, data_class, stored, run)

    async def upsert_points(
        collection: str,
        points: list[dict[str, Any]],
    ) -> dict[str, Any] | ToolResult:
        """Insert or update points. Requires read-write access.

        Each point must contain ``id``, ``vector``, and optionally ``payload``.
        """
        await _refuse_system_write(collection, "upsert_points", "write")
        try:
            structs = [PointStruct(**p) for p in points]
        except (ValidationError, TypeError) as exc:
            logger.info("Rejected upsert with invalid points: %s", exc.__class__.__name__)
            raise ToolError(
                "invalid point format: each point requires 'id' and 'vector', "
                "optionally 'payload'"
            ) from None
        token = await _require_write(collection, "upsert_points")
        await _refuse_identity_write(token, collection, "upsert_points")
        async with qdrant_client(qdrant_url, token.token) as client:
            answer = await qcoll.upsert(client, collection=collection, points=structs)
        return named(answer, DESCRIPTION_CLASS)

    async def delete_points(
        collection: str,
        point_ids: list[str | int],
    ) -> dict[str, Any] | ToolResult:
        """Delete points by id. Requires read-write access."""
        await _refuse_system_write(collection, "delete_points", "delete")
        token = await _require_write(collection, "delete_points", "delete")
        await _refuse_identity_write(token, collection, "delete_points", "delete")
        async with qdrant_client(qdrant_url, token.token) as client:
            answer = await qcoll.delete(
                client, collection=collection, point_ids=point_ids
            )
        return named(answer, DESCRIPTION_CLASS)

    async def upsert_documents(
        collection: str,
        documents: list[dict[str, Any]],
    ) -> dict[str, Any] | ToolResult:
        """Insert or update documents given as text; the server embeds them.

        Each document is ``{id, text, payload?}`` and becomes one point with
        that id (an unsigned integer or a UUID). The text is embedded with the
        model recorded for the collection and stored in the payload field
        ``text``; ``payload`` is stored next to it. Requires read-write access.
        The rights fields of the identity filter may only be set with global
        manage, and on an identity collection only global manage writes.
        """
        operation = "upsert_documents"
        await _refuse_system_write(collection, operation, "write")
        token = await _require_write(collection, operation)
        await _refuse_identity_write(token, collection, operation)
        structs_input = _document_points(token, collection, documents)
        meta = await _fetch_collection_meta(collection)
        model_name = meta.get("embedding_model")
        if not isinstance(model_name, str) or not model_name:
            raise ToolError(
                f"collection '{collection}' has no embedding_model recorded in "
                f"'{meta_collection}' — re-run bootstrap to populate it"
            )
        data_class = collection_class(meta)
        vectors = await docs.embed_texts(
            [text for _, text, _ in structs_input],
            url=embedding_api_url,
            api_key=embedding_api_key,
            model=model_name,
            data_class=data_class,
        )
        expected_dim = meta.get("vector_dimension")
        if isinstance(expected_dim, int) and any(len(v) != expected_dim for v in vectors):
            raise ToolError(
                f"embedding endpoint returned vectors of another size than the "
                f"{expected_dim} of collection '{collection}'; check that "
                f"EMBEDDING_API_URL serves model '{model_name}'"
            )
        structs = [
            PointStruct(id=pid, vector=vector, payload={**payload, docs.TEXT_FIELD: text})
            for (pid, text, payload), vector in zip(structs_input, vectors, strict=True)
        ]
        async with qdrant_client(qdrant_url, token.token) as client:
            if await retrieval.has_sparse_vector(client, collection):
                # A hybrid collection: without the keyword vector the document
                # would be missing from the BM25 ranking, and an upsert of an
                # existing point would drop the one it has.
                for struct, (_, text, _) in zip(structs, structs_input, strict=True):
                    struct.vector = {
                        "": cast("list[float]", struct.vector),
                        retrieval.SPARSE_VECTOR: Document(
                            text=text, model=retrieval.SPARSE_MODEL
                        ),
                    }
            answer = await qcoll.upsert(client, collection=collection, points=structs)
        await _audit(operation, "write", "allowed", ref=_collection_ref(collection),
                     data_class=data_class, count=len(structs))  # fmt: skip
        return named(
            {**answer, "count": len(structs), "data_class": data_class}, DESCRIPTION_CLASS
        )

    # --------------------------- ACL tools --------------------------

    async def list_acl(role: str | None = None) -> dict[str, Any]:
        """List the grants stored in the ACL collection. Admin only.

        Optionally filter by ``role``, the holder exactly as granted: a role
        name, ``group:<path>`` or ``user:<sub>``. Every entry names its
        ``holder_type`` (``role``, ``group`` or ``user``).
        """
        token = await _require_admin_audited("list_acl", "read", None, None)
        flt: Filter | None = None
        if role is not None:
            flt = Filter(
                must=[FieldCondition(key="role", match=MatchValue(value=role))]
            )
        entries: list[dict[str, Any]] = []
        async with qdrant_client(qdrant_url, token.token) as client:
            try:
                next_offset: str | int | None = None
                while True:
                    points, raw_offset = await client.scroll(
                        collection_name=acl_collection,
                        limit=ACL_SCROLL_PAGE_SIZE,
                        offset=next_offset,
                        scroll_filter=flt,
                        with_payload=True,
                        with_vectors=False,
                    )
                    next_offset = cast("str | int | None", raw_offset)
                    for point in points:
                        if point.payload:
                            entry = dict(point.payload)
                            holder = entry.get("role")
                            if isinstance(holder, str):
                                entry.setdefault("holder_type", holder_type(holder))
                            entries.append(entry)
                    if next_offset is None:
                        break
            except UnexpectedResponse as exc:
                if exc.status_code == 404:
                    return {"entries": [], "count": 0, "note": "acl_collection_missing"}
                raise
        return {"entries": entries, "count": len(entries)}

    async def grant_access(
        role: str,
        collection: str,
        access: QdrantAccessLevel,
        doc_policy: DocPolicy | None = None,
    ) -> dict[str, Any] | ToolResult:
        """Grant ``role`` the given ``access`` on ``collection``. Admin only.

        ``role`` names the holder of the grant:

        * a realm or client role, for example ``finance``;
        * ``group:<path>``, a group exactly as the token's groups claim lists
          it, for example ``group:/finance`` (Keycloak with full group paths);
        * ``user:<sub>``, one person by the token's ``sub``.

        Idempotent — the (holder, collection) pair maps to a deterministic
        point id, so subsequent calls update the existing grant in place.
        For global manage grants pass ``collection='*'`` and ``access='m'``;
        that is allowed for groups and persons as well.

        Optional ``doc_policy`` restricts which documents the role can see in
        ``collection``. The server translates it into a Qdrant payload filter
        injected into every search.

        ``doc_policy`` shape::

            {
              "default": "allow" | "deny",
              "conditions": [
                { "field": "<payload field>", "mode": "allow" | "deny", "values": ["<v1>", ...] }
              ]
            }

        Common patterns:

        * Allow only documents whose ``source`` field matches a filename::

            {"default": "deny", "conditions": [
              {"field": "source", "mode": "allow", "values": ["finance-2025.md"]}
            ]}

        * Hide documents tagged ``confidential`` from a role::

            {"default": "allow", "conditions": [
              {"field": "acl_tags", "mode": "deny", "values": ["confidential"]}
            ]}

        * Allow only documents tagged ``public``::

            {"default": "deny", "conditions": [
              {"field": "acl_tags", "mode": "allow", "values": ["public"]}
            ]}

        Omit ``doc_policy`` (or pass ``null``) to grant access to all documents.

        A manage grant (``'m'``) is global and is refused for any collection
        other than ``'*'``. On an identity collection the stored ``doc_policy``
        carries the marker ``identity_filter`` (see ``auth/identity.py``).
        """
        token = await _require_admin_audited("grant_access", "write", role, collection)
        if is_personal(collection):
            await _audit("grant_access", "write", "denied", ref=_grant_ref(role, collection),
                         error_code="invalid_input")  # fmt: skip
            raise ToolError(
                f"invalid_input: collection: '{collection}' is a personal collection; "
                "no grant can name it"
            )
        if not reaches_qdrant_as_written(collection):
            await _audit("grant_access", "write", "denied", ref=_grant_ref(role, collection),
                         error_code="invalid_input")  # fmt: skip
            raise ToolError(_BAD_NAME)
        problem = holder_error(role)
        if problem is not None:
            raise ToolError(f"invalid_input: role: {problem}")
        kind = holder_type(role)
        if access == "m" and collection != "*":
            # A manage grant is global whatever collection it names; storing
            # it under a collection name would suggest a narrower right.
            raise ToolError(
                "invalid_input: collection: a manage grant ('m') is global; "
                "store it for collection '*'"
            )
        if kind != "role":
            # Releases before this marker read the holder as a role name; with
            # it they refuse the doc_policy and skip the grant. A default-allow
            # policy without conditions admits what no policy admits.
            doc_policy = (doc_policy or DocPolicy(default="allow")).model_copy(
                update={"holder": kind}
            )
        if access != "m" and identity.configured_for(collection):
            # The marker keeps the grant behind the identity filter even if the
            # configuration changes, and makes releases without the filter skip
            # the grant instead of serving the collection unfiltered.
            doc_policy = (doc_policy or DocPolicy(default="allow")).model_copy(
                update={"identity_filter": IDENTITY_MARKER}
            )
        try:
            entry = AclEntry(
                role=role,
                collection=collection,
                access=access,
                doc_policy=doc_policy,
            )
        except ValidationError as exc:
            logger.info("Rejected grant_access with invalid args: %s", exc.__class__.__name__)
            raise ToolError(
                "invalid arguments: role and collection must be non-empty strings, "
                "access must be one of 'r', 'rw', 'm', and doc_policy (if given) "
                "must match the documented schema"
            ) from None
        # Admin path bypasses the lazy bootstrap in AclResolver._load(), so on
        # a fresh install the ACL collection won't exist yet. Ensure it.
        await resolver.ensure_collection()
        async with qdrant_client(qdrant_url, token.token) as client:
            await client.upsert(
                collection_name=acl_collection,
                points=[make_acl_point(entry)],
                wait=True,
            )
        await resolver.invalidate()
        claims = _require_claims()
        logger.warning(
            "ACL.grant sub=%s holder=%s collection=%s access=%s",
            claims.sub,
            role,
            collection,
            access,
        )
        await _audit("grant_access", "write", "allowed", ref=_grant_ref(role, collection))
        # The grant as the caller sent it; nothing is read from the collection.
        return named(
            {"granted": {**entry.model_dump(), "holder_type": kind}}, DESCRIPTION_CLASS
        )

    async def revoke_access(role: str, collection: str) -> dict[str, Any] | ToolResult:
        """Revoke a grant for ``(role, collection)``. Admin only.

        ``role`` is the holder exactly as granted: a role name,
        ``group:<path>`` or ``user:<sub>``.

        Idempotent: returns ``{"removed": true}`` whenever no such grant
        exists after the call, whether or not one existed beforehand.
        If the ACL collection itself doesn't exist, returns
        ``{"removed": false}``.
        """
        token = await _require_admin_audited("revoke_access", "delete", role, collection)
        if not role.strip() or not collection.strip():
            raise ToolError("role and collection must be non-empty strings")
        point_id = acl_point_id(role, collection)
        async with qdrant_client(qdrant_url, token.token) as client:
            try:
                await client.delete(
                    collection_name=acl_collection,
                    points_selector=[point_id],
                    wait=True,
                )
            except UnexpectedResponse as exc:
                if exc.status_code == 404:
                    return named({"removed": False}, DESCRIPTION_CLASS)
                raise
        await resolver.invalidate()
        claims = _require_claims()
        logger.warning(
            "ACL.revoke sub=%s holder=%s collection=%s",
            claims.sub,
            role,
            collection,
        )
        await _audit("revoke_access", "delete", "allowed", ref=_grant_ref(role, collection))
        return named({"removed": True}, DESCRIPTION_CLASS)

    async def set_collection_class(
        collection: str, data_class: str
    ) -> dict[str, Any] | ToolResult:
        """Set the data class of ``collection``. Admin only.

        The class is stored as ``data_class`` in the collection's entry of the
        metadata collection; the other fields of the entry are kept. Content of
        the collection then reaches a request only while its route class is at
        least this class. A collection without a class is ``internal``.
        """
        token = await _require_admin_audited("set_collection_class", "write", None, collection)
        if is_personal(collection):
            # Its class is PERSONAL_DATA_CLASS, set by the server; no tool that
            # names a collection reaches a personal one, global manage included.
            await _audit("set_collection_class", "write", "denied",
                         ref=_collection_ref(collection), error_code="forbidden")  # fmt: skip
            raise ToolError(
                f"forbidden: '{collection}' is a personal collection; its data class "
                "is set by the server"
            )
        if not reaches_qdrant_as_written(collection):
            await _audit("set_collection_class", "write", "denied",
                         ref=_collection_ref(collection), error_code="invalid_input")  # fmt: skip
            raise ToolError(_BAD_NAME)
        if collection in system_collections:
            await _audit("set_collection_class", "write", "denied",
                         ref=_collection_ref(collection), error_code="forbidden")  # fmt: skip
            raise ToolError(f"the system collection '{collection}' has no data class")
        if collection not in await _existing_collections():
            raise ToolError(f"collection '{collection}' does not exist")
        previous = collection_class(await _read_meta(collection))
        async with qdrant_client(qdrant_url, token.token) as client:
            await qmeta.write_data_class(
                client,
                meta_collection=meta_collection,
                collection_name=collection,
                data_class=data_class,
            )
        claims = _require_claims()
        logger.warning(
            "CLASS.set sub=%s collection=%s from=%s to=%s",
            claims.sub,
            collection,
            previous,
            data_class,
        )
        await _audit(
            "set_collection_class",
            "write",
            "allowed",
            ref=_collection_ref(collection),
            data_class=data_class,
        )
        return named(
            {"collection": collection, "data_class": data_class, "previous": previous},
            DESCRIPTION_CLASS,
        )

    async def refresh_acl() -> dict[str, Any] | ToolResult:
        """Force a reload of the in-memory ACL cache. Admin only."""
        await _require_admin_audited("refresh_acl", "read", None, None)
        await resolver.invalidate()
        return named({"status": "invalidated"}, DESCRIPTION_CLASS)

    # ------------- standard operations: the caller's own rights -------------

    async def describe_access() -> dict[str, Any] | ToolResult:
        """Describe your own rights on this server: the collections you may read,
        write (upsert points) or delete in (delete points), grouped by rights, and,
        with global manage, the grants of every holder (``acl_grant``, pattern ``*``).
        Collection names and rights only, never points or payloads.
        """
        token = _require_qdrant_token()
        answer = await access.describe_access(
            token, _existing_collections, partial(_identity_applies, token)
        )
        return named(answer, DESCRIPTION_CLASS)

    async def check_access(
        resources: Annotated[
            list[access.AccessResource], Field(min_length=1, max_length=access.CHECK_MAX)
        ],
        right: access.Right,
    ) -> dict[str, Any] | ToolResult:
        """Check one right (read, write or delete) on up to 100 resources, each
        ``{type, id}`` with type ``collection`` (id = collection name) or
        ``acl_grant`` (id = role, ``group:<path>`` or ``user:<sub>``): allowed or
        not for each, in the asked order. A
        collection you hold no grant on and one that does not exist are both not
        allowed.
        """
        token = _require_qdrant_token()
        answer = await access.check_access(
            token, resources, right, _existing_collections, partial(_identity_applies, token)
        )
        return named(answer, DESCRIPTION_CLASS)

    # --------------------- helpers (scoped to closure) --------------------

    async def _require_write(
        collection: str, operation: str, effect: Effect = "write"
    ) -> QdrantToken:
        """``rw`` on ``collection``; a refusal leaves an audit row."""
        try:
            return _require_access(collection, "rw")
        except ToolError as exc:
            await _audit(operation, effect, "denied", ref=_collection_ref(collection),
                         error_code=_refusal_code(exc))  # fmt: skip
            raise

    async def _refuse_system_write(collection: str, operation: str, effect: Effect) -> None:
        if collection not in system_collections:
            return
        await _audit(operation, effect, "denied", ref=_collection_ref(collection),
                     error_code="forbidden")  # fmt: skip
        raise ToolError(
            f"the system collection '{collection}' must not be modified through this tool"
        )

    def _document_points(
        token: QdrantToken, collection: str, documents: list[dict[str, Any]]
    ) -> list[tuple[str | int, str, dict[str, Any]]]:
        """``(point id, text, payload)`` per document, checked before anything is embedded."""
        points: list[tuple[str | int, str, dict[str, Any]]] = []
        for index, document in enumerate(documents):
            where = f"invalid_input: documents.{index}"
            try:
                pid = docs.point_id(document["id"])
            except (KeyError, TypeError, ValueError):
                raise ToolError(f"{where}.id: an unsigned integer or a UUID") from None
            text = document.get("text")
            if not isinstance(text, str) or not text.strip():
                raise ToolError(f"{where}.text: must be a non-empty string")
            payload = dict(document.get("payload") or {})
            if docs.TEXT_FIELD in payload:
                raise ToolError(
                    f"{where}.payload: '{docs.TEXT_FIELD}' is set by the server from text"
                )
            rights = sorted(identity.fields & set(payload))
            if rights and not token.has_global_manage:
                raise ToolError(
                    f"{where}.payload: {', '.join(rights)} holds the rights of a point "
                    "and is set with global manage only"
                )
            for field in rights:
                value = payload[field]
                if not isinstance(value, list) or not all(
                    isinstance(v, str) and v for v in value
                ):
                    raise ToolError(f"{where}.payload.{field}: a list of non-empty strings")
            if identity.configured_for(collection) and not any(
                payload.get(field) for field in identity.fields
            ):
                # A point without rights fields is visible to nobody there.
                raise ToolError(
                    f"{where}.payload: a document of an identity collection needs "
                    f"{' or '.join(sorted(identity.fields))}"
                )
            points.append((pid, text, payload))
        return points
    async def _rerank_by_class(
        query: str,
        rankings: list[list[dict[str, Any]]],
        limit: int,
        per_document: int | None = None,
    ) -> list[dict[str, Any]] | None:
        """Rerank the candidates of several collections; ``None`` on any failure.

        The N best candidates of all collections (by rank fusion) are
        reranked, not N per collection. One request per data class, so no
        request carries text of a class above the one it names; the scores of
        one reranker are comparable across requests.
        """
        pool = retrieval.fuse_ranked(rankings, sum(len(ranking) for ranking in rankings))
        if per_document is not None:
            pool = retrieval.candidates_per_document(pool, per_document, reranker.candidates)
        by_class: dict[str, list[dict[str, Any]]] = {}
        for hit in pool[: reranker.candidates]:
            by_class.setdefault(hit["_class"], []).append(hit)
        reranked: list[dict[str, Any]] = []
        for data_class, hits in by_class.items():
            best = await reranker.rerank(query, hits, top_k=limit, data_class=data_class)
            if best is None:
                return None
            reranked.extend(best)
        reranked.sort(key=lambda hit: -float(hit["rerank_score"]))
        return reranked[:limit]

    def _own_personal_collection() -> tuple[str, str] | None:
        """``(collection, sub)`` of the caller's own personal collection.

        Only while personal collections are set up (``PERSONAL_EMBEDDING_MODEL``)
        and only for a token with a subject. The name follows from the
        validated ``sub`` alone, never from an argument, so no caller (global
        manage and the admin role included) reaches another person's.
        """
        if not settings.personal_embedding_model:
            return None
        sub = _require_claims().sub
        if not sub.strip():
            return None
        return collection_for(sub), sub

    async def _readable_collections(token: QdrantToken) -> list[str]:
        """The collections the caller may read, without the server's own and
        without names that would not reach Qdrant as written."""
        if token.has_global_manage:
            names = set(await _existing_collections())
        else:
            names = {
                rule.collection
                for rule in token.access_rules
                if access_satisfies(rule.access, "r") and rule.collection != "*"
            } - system_collections
        return sorted(name for name in names if reaches_qdrant_as_written(name))

    def _embedding_of(collection: str, meta: dict[str, Any]) -> tuple[str, int | None]:
        """The embedding model and vector size recorded for ``collection``."""
        model_name = meta.get("embedding_model")
        if not isinstance(model_name, str) or not model_name:
            raise ToolError(
                f"collection '{collection}' has no embedding_model recorded in "
                f"'{meta_collection}' — re-run bootstrap to populate it"
            )
        dimension = meta.get("vector_dimension")
        return model_name, dimension if isinstance(dimension, int) else None

    def _check_dimension(
        collection: str, model_name: str, expected: int | None, vector: list[float]
    ) -> None:
        if expected is not None and expected != len(vector):
            raise ToolError(
                f"embedding endpoint returned a vector of size {len(vector)} but "
                f"collection '{collection}' was indexed with size {expected}; "
                f"check that EMBEDDING_API_URL serves model '{model_name}'"
            )

    async def _query_vector(collection: str, query: str, data_class: str) -> list[float]:
        """``query`` embedded with the model ``collection`` was indexed with."""
        meta = await _fetch_collection_meta(collection)
        model_name, dimension = _embedding_of(collection, meta)
        vector = await _embed_text(query, model=model_name, data_class=data_class)
        _check_dimension(collection, model_name, dimension, vector)
        return vector

    async def _is_hybrid(collection: str) -> bool:
        """Whether ``collection`` holds the sparse vector, remembered for a minute."""
        if not hybrid_on:
            return False
        seen = hybrid_seen.get(collection)
        now = time.monotonic()
        if seen is not None and now - seen[1] < _HYBRID_TTL_SECONDS:
            return seen[0]
        try:
            async with qdrant_client(qdrant_url, service_token_factory()) as client:
                hybrid = await retrieval.has_sparse_vector(client, collection)
        except (UnexpectedResponse, ResponseHandlingException, httpx.HTTPError) as exc:
            # The dense search alone is still correct; the next call checks again.
            logger.info(
                "Could not read the vectors of collection '%s': %s",
                collection,
                exc.__class__.__name__,
            )
            return False
        hybrid_seen[collection] = (hybrid, now)
        return hybrid

    async def _text_hits(
        token: QdrantToken,
        collection: str,
        query: str,
        vector: list[float],
        limit: int,
        effective_filter: dict[str, Any] | None,
        hybrid: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Dense or hybrid hits of ``collection``, with payload; as the collection
        allows, unless ``hybrid`` says which."""
        if hybrid is None:
            hybrid = await _is_hybrid(collection)
        async with qdrant_client(qdrant_url, token.token) as client:
            return await retrieval.query_text(
                client,
                collection=collection,
                vector=vector,
                text=query,
                hybrid=hybrid,
                limit=limit,
                query_filter=effective_filter,
            )

    async def _require_phrases(collection: str) -> None:
        """Refuse a phrase search the index cannot answer: Qdrant would match
        something else, and an empty result would look like an answer."""
        async with qdrant_client(qdrant_url, service_token_factory()) as client:
            if not await retrieval.supports_phrases(client, collection, text_field):
                raise ToolError(
                    f"phrase_not_supported: collection '{collection}' has no full-text index "
                    "made for phrases"
                )

    async def _whole_document(
        token: QdrantToken, collection: str, source: str, fields: list[str]
    ) -> tuple[list[dict[str, Any]], bool, bool]:
        """``(chunks, truncated, redact)`` of a document the caller may read."""
        effective_filter, deny_all, redact = await _read_filter(token, collection, None)
        chunks: list[dict[str, Any]] = []
        truncated = False
        if not deny_all:
            async with qdrant_client(qdrant_url, token.token) as client:
                chunks, truncated = await retrieval.document_chunks(
                    client,
                    collection=collection,
                    source=source,
                    rights=effective_filter,
                    fields=fields,
                    max_chunks=_MAX_DOCUMENT_CHUNKS,
                )
        if not chunks:
            raise ToolError(
                f"not_found: no readable document of that source in collection '{collection}'"
            )
        return chunks, truncated, redact

    async def _ensure_text_index(token: QdrantToken, collection: str) -> None:
        """Create the full-text index on the text field; global manage only.

        Only a caller with global manage gets here, and the index is made with
        that caller's own token: a read by anyone else never changes the
        collection's indexes.
        """
        if collection in text_indexed:
            return
        try:
            async with qdrant_client(qdrant_url, token.token) as client:
                created = await retrieval.ensure_text_index(client, collection, text_field)
        except (UnexpectedResponse, ResponseHandlingException, httpx.HTTPError) as exc:
            # The match works without the index, as a substring match.
            logger.warning(
                "Could not create the full-text index of collection '%s': %s",
                collection,
                exc.__class__.__name__,
            )
            return
        if created:
            claims = _require_claims()
            logger.warning(
                "INDEX.text sub=%s collection=%s field=%s", claims.sub, collection, text_field
            )
        text_indexed.add(collection)

    def _route_class() -> str:
        """The route class of this request (header, default, ceiling)."""
        header = get_http_request().headers.get(ROUTE_CLASS_HEADER)
        return route_class(header, default=default_route_class, ceiling=max_route_class)

    async def _audit(
        operation: str,
        effect: Effect,
        result: Result,
        *,
        ref: dict[str, str] | None = None,
        data_class: str | None = None,
        count: int | None = None,
        error_code: str | None = None,
    ) -> None:
        if not audit_log.enabled:
            return
        request = get_http_request()
        claims = getattr(request.state, STATE_CLAIMS, None)
        if not isinstance(claims, OIDCClaims):
            return
        await audit_log.record(
            build_row(
                writer=audit_log.writer,
                claims=claims,
                correlation=correlation_id(request.headers.get(_CORRELATION_HEADER)),
                operation=operation,
                effect=effect,
                result=result,
                ref=ref,
                data_class=data_class,
                count=count,
                error_code=error_code,
            )
        )

    async def _require_read(collection: str, operation: str) -> QdrantToken:
        """``_require_access(collection, "r")`` that leaves a row when it refuses.

        The server's own collections are refused to everyone: their content is
        reached through the admin tools only.
        """
        try:
            token = _require_access(collection, "r")
            if collection in system_collections:
                raise ToolError(
                    f"forbidden: the system collection '{collection}' cannot be read "
                    "through this tool"
                )
        except ToolError as exc:
            await _audit(operation, "read", "denied", ref=_collection_ref(collection),
                         error_code=_refusal_code(exc))  # fmt: skip
            raise
        return token

    def _collection_ref(collection: str) -> dict[str, str] | None:
        """The audit object of a collection, its name encoded reversibly."""
        return audit_ref.collection_ref(collection)

    def _grant_ref(role: str, collection: str) -> dict[str, str] | None:
        """The audit object of a grant: ``<holder>/<collection>``, encoded reversibly."""
        return audit_ref.grant_ref(role, collection)

    async def _require_admin_audited(
        operation: str, effect: Effect, role: str | None, collection: str | None
    ) -> QdrantToken:
        """``_require_admin`` that leaves a row when it refuses.

        ``role`` names the grant asked for; without it the object is the
        collection, and without either the row has no object.
        """
        try:
            return _require_admin()
        except ToolError:
            ref = None
            if role is not None:
                ref = _grant_ref(role, collection or "*")
            elif collection is not None:
                ref = _collection_ref(collection)
            await _audit(operation, effect, "denied", ref=ref, error_code="forbidden")
            raise

    async def _read_meta(collection: str) -> dict[str, Any] | None:
        """The meta entry of ``collection`` via a service token; ``None`` when absent.

        A metadata collection or entry that does not exist means no class was
        set. Any other failure refuses the call: the class is then unknown.
        """
        try:
            async with qdrant_client(qdrant_url, service_token_factory()) as client:
                return await qmeta.read_meta(
                    client, meta_collection=meta_collection, collection_name=collection
                )
        except (UnexpectedResponse, ResponseHandlingException, httpx.HTTPError) as exc:
            logger.warning(
                "Could not read the data class of collection '%s': %s",
                collection,
                exc.__class__.__name__,
            )
            raise ToolError(
                f"the data class of collection '{collection}' cannot be read; try again"
            ) from None

    async def _classes_of(collections: list[str]) -> dict[str, str]:
        """The data class of each collection, read in one call."""
        metas = await _metas_of(collections)
        return {name: collection_class(meta) for name, meta in metas.items()}

    async def _metas_of(collections: list[str]) -> dict[str, dict[str, Any] | None]:
        """The metadata entry of each collection (``None``: none), read in one call."""
        if not collections:
            return {}
        ids = {qmeta.meta_point_id(name): name for name in collections}
        try:
            async with qdrant_client(qdrant_url, service_token_factory()) as client:
                points = await client.retrieve(
                    collection_name=meta_collection,
                    ids=list(ids),
                    with_payload=True,
                    with_vectors=False,
                )
        except UnexpectedResponse as exc:
            if exc.status_code != 404:
                raise
            points = []
        found = {
            ids[str(point.id)]: dict(point.payload or {})
            for point in points
            if str(point.id) in ids
        }
        return {name: found.get(name) for name in collections}

    async def _guard_class(collection: str, operation: str) -> tuple[str, str | None]:
        """The class of ``collection`` and the class stored with it (``None``:
        none); refused when the class is above the route class."""
        meta = await _read_meta(collection)
        data_class = collection_class(
            meta,
            # A personal collection without an entry or a class keeps its own.
            default=settings.personal_data_class if is_personal(collection)
            else DEFAULT_COLLECTION_CLASS,
        )  # fmt: skip
        route = _route_class()
        if exceeds(data_class, route):
            claims = _require_claims()
            logger.warning(
                "CLASS.deny sub=%s collection=%s class=%s route_class=%s",
                claims.sub,
                collection,
                data_class,
                route,
            )
            await _audit(
                operation,
                "read",
                "denied",
                ref=_collection_ref(collection),
                data_class=data_class,
                error_code=CLASS_EXCEEDED,
            )
            raise ToolError(
                f"{CLASS_EXCEEDED}: collection '{collection}' holds data of class "
                f"'{data_class}', above the route class '{route}' of this request"
            )
        return data_class, stored_class(meta)

    async def _audited_read(
        operation: str,
        collection: str,
        data_class: str,
        stored: str | None,
        run: Callable[[], Awaitable[tuple[dict[str, Any], int]]],
    ) -> dict[str, Any] | ToolResult:
        """Run a read and leave its row: the hit count, never a query or content.
        The result names ``stored``, the class stored with the collection."""
        ref = _collection_ref(collection)
        try:
            answer, count = await run()
        except Exception as exc:
            code = "invalid_input" if str(exc).startswith("invalid_input") else "read_failed"
            await _audit(operation, "read", "error", ref=ref, data_class=data_class,
                         error_code=code)  # fmt: skip
            raise
        await _audit(operation, "read", "allowed", ref=ref, data_class=data_class, count=count)
        return named(answer, stored)

    def _fenced(
        results: list[dict[str, Any]], also: tuple[str, ...] = ()
    ) -> dict[str, Any]:
        """``{results}`` with every hit fenced, and the marker in ``fence``;
        ``also`` names further payload fields to wrap."""
        if not fence_on:
            return {"results": results}
        fence = Fence([*fence_fields, *also])
        return {"results": fence.hits(results), "fence": fence.describe()}

    def _identity_applies(token: QdrantToken, collection: str) -> bool:
        """True when reads of ``collection`` by this caller are identity-filtered."""
        if token.has_global_manage:
            return False
        if identity.configured_for(collection):
            return True
        rule = _find_rule(token.access_rules, collection)
        return rule is not None and rule.identity_required

    async def _read_filter(
        token: QdrantToken,
        collection: str,
        user_filter: dict[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, bool, bool]:
        """The filter for a read: ``(effective_filter, deny_all, redact)``.

        Outside identity collections this is the doc policy combined with the
        caller's filter, as before. On an identity collection the identity
        filter is added as a further ``must`` clause and the rights fields are
        to be removed from the results.
        """
        if not _identity_applies(token, collection):
            effective, deny_all = _apply_doc_policy(token, collection, user_filter)
            return effective, deny_all, False
        referenced = identity.referenced_fields(user_filter)
        if referenced:
            raise ToolError(
                f"invalid_input: query_filter: {', '.join(sorted(referenced))} "
                "holds the rights of a point and cannot be filtered on"
            )
        parts: list[dict[str, Any]] = []
        if user_filter:
            parts.append(user_filter)
        rule = _find_rule(token.access_rules, collection)
        if rule is not None and rule.doc_policy is not None:
            doc_filter = build_doc_filter(rule.doc_policy)
            if doc_filter is DENY_ALL:
                return None, True, True
            if doc_filter is not None:
                parts.append(cast("Filter", doc_filter).model_dump(exclude_none=True))
        identity_part = identity.build(_require_claims())
        if identity_part is DENY_ALL:
            return None, True, True
        parts.append(cast("Filter", identity_part).model_dump(exclude_none=True))
        await _ensure_identity_indexes(collection)
        return {"must": parts}, False, True

    async def _ensure_identity_indexes(collection: str) -> None:
        """Index the rights fields once per process so the filter uses the index."""
        if collection in identity_indexed:
            return
        try:
            for field in sorted(identity.fields):
                await _ensure_facet_index(collection, field)
        except (UnexpectedResponse, ResponseHandlingException, httpx.HTTPError) as exc:
            # The filter is correct without the index, only slower; the next
            # read tries again.
            logger.warning(
                "Could not index the rights fields of collection '%s': %s",
                collection,
                exc.__class__.__name__,
            )
            return
        identity_indexed.add(collection)

    def _redacted(results: list[dict[str, Any]], redact: bool) -> list[dict[str, Any]]:
        if not redact:
            return results
        return [
            {**point, "payload": identity.redact(point.get("payload"))} for point in results
        ]

    async def _refuse_identity_write(
        token: QdrantToken, collection: str, operation: str, effect: Effect = "write"
    ) -> None:
        if _identity_applies(token, collection):
            await _audit(operation, effect, "denied", ref=_collection_ref(collection),
                         error_code="forbidden")  # fmt: skip
            raise ToolError(
                f"forbidden: points of collection '{collection}' carry the rights "
                "of their documents and are written by the ingest only; global "
                "manage is required"
            )

    async def _existing_collections() -> list[str]:
        """The collections Qdrant holds, without the server's own, via a service token."""
        async with qdrant_client(qdrant_url, service_token_factory()) as client:
            names = await qcoll.list_collection_names(client)
        return [name for name in names if name not in system_collections]

    async def _ensure_facet_index(collection: str, field: str) -> None:
        """Ensure ``field`` is indexed so it can be faceted, via a service token.

        Faceting requires a payload index. The calling user may only hold read
        access, so the index is created with the server's global-manage service
        token. Idempotent.
        """
        service = service_token_factory()
        async with qdrant_client(qdrant_url, service) as client:
            await qcoll.ensure_payload_index(
                client, collection=collection, field=field
            )

    async def _fetch_collection_meta(collection: str) -> dict[str, Any]:
        """Look up the meta entry for ``collection`` via a service token."""
        token = service_token_factory()
        try:
            async with qdrant_client(qdrant_url, token) as client:
                meta = await qmeta.read_meta(
                    client,
                    meta_collection=meta_collection,
                    collection_name=collection,
                )
        except UnexpectedResponse as exc:
            if exc.status_code == 404:
                raise ToolError(
                    f"meta collection '{meta_collection}' is missing — "
                    "run bootstrap to populate it"
                ) from None
            raise
        if meta is None:
            raise ToolError(
                f"no embedding metadata for collection '{collection}' in "
                f"'{meta_collection}' — re-run bootstrap to populate it"
            )
        return meta

    async def _embed_text(query: str, *, model: str, data_class: str) -> list[float]:
        """POST to the OpenAI-compatible embeddings endpoint.

        The class of the collection goes along, so the model gateway can judge
        the call against the class of the embedding route.
        """
        headers = {"Content-Type": "application/json", EMBEDDING_CLASS_HEADER: data_class}
        if embedding_api_key:
            headers["Authorization"] = f"Bearer {embedding_api_key}"
        payload = {"model": model, "input": query}
        url = f"{embedding_api_url}/embeddings"
        try:
            async with httpx.AsyncClient(timeout=_EMBEDDING_HTTP_TIMEOUT) as client:
                response = await client.post(url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            logger.info("Embedding endpoint unreachable: %s", exc.__class__.__name__)
            raise ToolError(
                f"embedding endpoint {url} unreachable: {exc.__class__.__name__}"
            ) from None
        if response.status_code >= 400:
            logger.info(
                "Embedding endpoint returned %d: %s",
                response.status_code,
                response.text[:200],
            )
            raise ToolError(
                f"embedding endpoint returned status {response.status_code}"
            )
        try:
            data = response.json()
            embedding = data["data"][0]["embedding"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise ToolError("embedding endpoint returned an unexpected payload") from None
        if not isinstance(embedding, list) or not embedding:
            raise ToolError("embedding endpoint returned an empty vector")
        return [float(x) for x in embedding]

    personal_tools = personal.build_tools(
        personal.Hooks(
            settings=settings,
            service_client=lambda: qdrant_client(qdrant_url, service_token_factory()),
            claims=_require_claims,
            require_admin=_require_admin,
            audit=_audit,
            collection_ref=_collection_ref,
            guard_class=_guard_class,
            audited_read=_audited_read,
            fenced=_fenced,
            acl_collection=acl_collection,
            invalidate_acl=resolver.invalidate,
        )
    )

    # ------------------------- registration -------------------------

    tools: list[Callable[..., Any]] = [
        list_collections,
        list_my_collections,
        get_collection_info,
        search_collection,
        search_collection_by_text,
        scroll_collection,
        list_documents,
        search_my_collections,
        search_collection_by_keyword,
        read_document,
        outline_document,
        check_quotes,
        upsert_points,
        delete_points,
        upsert_documents,
        *personal_tools,
        list_acl,
        grant_access,
        revoke_access,
        refresh_acl,
        set_collection_class,
        describe_access,
        check_access,
    ]
    missing = set(OPERATIONS) - {fn.__name__ for fn in tools}
    if missing:  # pragma: no cover - a declared operation without a tool is a bug
        raise RuntimeError(f"declared operations without a tool: {sorted(missing)}")
    # No tool without a client effect: an unmapped tool would be callable by
    # every client.
    unmapped = {fn.__name__ for fn in tools} - set(CLIENT_EFFECT_OF)
    if unmapped:  # pragma: no cover - load_client_effects already refuses this
        raise RuntimeError(f"tools without a client effect: {sorted(unmapped)}")
    client_gate = make_gate(
        client_effects_from_settings(settings),
        CLIENT_EFFECT_OF,
        _caller,
        {name: op.effect for name, op in OPERATIONS.items()},
        _audit,
    )
    for fn in tools:
        tool = declared_tool(fn, client_gate=client_gate)
        if fence_on and fn.__name__ in FENCED_TOOLS:
            tool.description = (tool.description or "") + DESCRIPTION_NOTE
        mcp.add_tool(tool)


# ---------------------------- helpers ----------------------------


def _caller() -> tuple[str, str | None]:
    """``(sub, azp)`` of the request."""
    claims = _require_claims()
    return claims.sub, claims.azp


def _refusal_code(exc: ToolError) -> str:
    """The error code of the audit row of a refused call."""
    return "invalid_input" if str(exc).startswith("invalid_input") else "forbidden"


def _require_qdrant_token() -> QdrantToken:
    """Fetch the per-request Qdrant token put in place by the auth middleware."""
    request = get_http_request()
    token = getattr(request.state, STATE_QDRANT_TOKEN, None)
    if not isinstance(token, QdrantToken):
        logger.error("Tool invoked without a Qdrant token in scope state")
        raise ToolError("authentication required")
    return token


def _require_claims() -> OIDCClaims:
    request = get_http_request()
    claims = getattr(request.state, STATE_CLAIMS, None)
    if not isinstance(claims, OIDCClaims):
        raise ToolError("authentication required")
    return claims


def _require_access(collection: str, required: QdrantAccessLevel) -> QdrantToken:
    token = _require_qdrant_token()
    if not reaches_qdrant_as_written(collection):
        # Before every comparison of names: Qdrant would be asked for another
        # collection than the one checked (qdrant/names.py).
        claims = _require_claims()
        logger.warning("ACL.deny_name sub=%s required=%s", claims.sub, required)
        raise ToolError(_BAD_NAME)
    if is_personal(collection):
        # Before the global manage shortcut: no grant and no admin role opens
        # a personal collection (auth/personal.py).
        claims = _require_claims()
        logger.warning("ACL.deny_personal sub=%s required=%s", claims.sub, required)
        raise ToolError(
            f"forbidden: '{collection}' is a personal collection; only its owner "
            "reaches it, through the personal tools"
        )
    if token.has_global_manage:
        return token
    rule = _find_rule(token.access_rules, collection)
    if rule is None or not access_satisfies(rule.access, required):
        claims = _require_claims()
        logger.warning(
            "ACL.deny sub=%s collection=%s required=%s granted=%s",
            claims.sub,
            collection,
            required,
            rule.access if rule else None,
        )
        raise ToolError(
            f"forbidden: '{required}' access on collection '{collection}' is required"
        )
    return token


def _require_admin() -> QdrantToken:
    token = _require_qdrant_token()
    if not token.has_global_manage:
        claims = _require_claims()
        logger.warning("ACL.admin_deny sub=%s", claims.sub)
        raise ToolError("forbidden: admin (global manage) access is required")
    return token


def _find_rule(
    rules: list[CollectionAccess], collection: str
) -> CollectionAccess | None:
    for rule in rules:
        if rule.collection == collection:
            return rule
    return None


def _apply_doc_policy(
    token: QdrantToken,
    collection: str,
    user_filter: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, bool]:
    """Combine the caller-supplied filter with the doc policy for ``collection``.

    Returns ``(effective_filter, deny_all)``. When ``deny_all`` is true the
    caller MUST short-circuit and return an empty result set without
    issuing the Qdrant query.
    """
    if token.has_global_manage:
        return user_filter, False
    rule = _find_rule(token.access_rules, collection)
    if rule is None or rule.doc_policy is None:
        return user_filter, False
    doc_filter = build_doc_filter(rule.doc_policy)
    if doc_filter is DENY_ALL:
        return None, True
    # DENY_ALL is excluded above; narrow away the sentinel for the call.
    return combine_with_user_filter(cast("Filter | None", doc_filter), user_filter), False
