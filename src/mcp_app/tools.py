"""MCP tool definitions backed by Qdrant operations.

Every tool is an operation of the catalog entry ``qdrant.collections``
(:mod:`mcp_app.operations`): its input schema is the declared one and is
checked before the tool runs. The standard operations ``describe_access`` and
``check_access`` answer with the caller's own rights (:mod:`mcp_app.access`).

Every read of stored content checks the collection's data class against the
route class of the request (:mod:`auth.data_class`), hands the content over
fenced (:mod:`mcp_app.fence`) and leaves a ``papaia.audit/1`` row
(:mod:`mcp_app.audit`), as do refusals for the class and changes of grants
and data classes.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Annotated, Any, cast

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from pydantic import Field, ValidationError
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from qdrant_client.models import FieldCondition, Filter, MatchValue, PointStruct

from auth.acl import ACL_SCROLL_PAGE_SIZE, AclResolver, acl_point_id, make_acl_point
from auth.data_class import (
    CLASS_EXCEEDED,
    EMBEDDING_CLASS_HEADER,
    ROUTE_CLASS_HEADER,
    collection_class,
    exceeds,
    route_class,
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
from config import Settings, split_list
from qdrant import collections as qcoll
from qdrant import meta as qmeta
from qdrant.client import qdrant_client

from . import access
from .audit import AuditLog, Effect, Result, build_row, correlation_id, object_ref
from .fence import DESCRIPTION_NOTE, Fence
from .middleware import STATE_CLAIMS, STATE_QDRANT_TOKEN
from .operations import OPERATIONS, declared_tool

logger = logging.getLogger(__name__)

# Timeout for outbound calls to the embedding endpoint. Generous enough to
# tolerate a cold start on a self-hosted model, but bounded so a hung
# provider can't pin a tool call indefinitely.
_EMBEDDING_HTTP_TIMEOUT = httpx.Timeout(30.0, connect=5.0)
_CORRELATION_HEADER = "x-papaia-correlation-id"
# Tools that return stored text and therefore hand it over fenced.
FENCED_TOOLS = frozenset(
    {"search_collection", "search_collection_by_text", "scroll_collection"}
)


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
    default_route_class = settings.rbac_default_route_class
    max_route_class = settings.rbac_max_route_class
    fence_on = settings.rbac_fence_results
    fence_fields = split_list(settings.rbac_fence_fields)
    audit_log = audit or AuditLog(settings)

    # -------------------------- data tools --------------------------

    async def list_collections() -> dict[str, Any]:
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
        return {
            "collections": listed,
            "data_classes": await _classes_of(listed),
            "route_class": _route_class(),
        }

    async def get_collection_info(collection: str) -> dict[str, Any]:
        """Return metadata for a single collection, with its data class. Requires
        read access."""
        token = _require_access(collection, "r")
        async with qdrant_client(qdrant_url, token.token) as client:
            info = await qcoll.get_info(client, collection=collection)
        return {**info, "data_class": collection_class(await _read_meta(collection))}

    async def search_collection(
        collection: str,
        vector: list[float],
        limit: int = 10,
        query_filter: dict[str, Any] | None = None,
        with_payload: bool = True,
    ) -> dict[str, Any]:
        """Run a vector similarity search. Requires read access, and a data class
        of the collection at most the route class of the request."""
        token = await _require_read(collection, "search_collection")
        data_class = await _guard_class(collection, "search_collection")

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

        return await _audited_read("search_collection", collection, data_class, run)

    async def search_collection_by_text(
        collection: str,
        query: str,
        limit: int = 10,
        query_filter: dict[str, Any] | None = None,
        with_payload: bool = True,
    ) -> dict[str, Any]:
        """Search a collection using a natural-language text query.

        The query is embedded via the server's configured OpenAI-compatible
        embeddings endpoint using the model that was used to vectorize this
        collection (looked up in the meta collection). Requires read access,
        and a data class of the collection at most the route class of the
        request.
        """
        if not query.strip():
            raise ToolError("query must be a non-empty string")
        token = await _require_read(collection, "search_collection_by_text")
        data_class = await _guard_class(collection, "search_collection_by_text")

        async def run() -> tuple[dict[str, Any], int]:
            meta = await _fetch_collection_meta(collection)
            model_name = meta.get("embedding_model")
            if not isinstance(model_name, str) or not model_name:
                raise ToolError(
                    f"collection '{collection}' has no embedding_model recorded in "
                    f"'{meta_collection}' — re-run bootstrap to populate it"
                )

            vector = await _embed_text(query, model=model_name, data_class=data_class)
            expected_dim = meta.get("vector_dimension")
            if isinstance(expected_dim, int) and expected_dim != len(vector):
                raise ToolError(
                    f"embedding endpoint returned a vector of size {len(vector)} but "
                    f"collection '{collection}' was indexed with size {expected_dim}; "
                    f"check that EMBEDDING_API_URL serves model '{model_name}'"
                )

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

        return await _audited_read("search_collection_by_text", collection, data_class, run)

    async def scroll_collection(
        collection: str,
        limit: int = 50,
        offset: str | int | None = None,
        query_filter: dict[str, Any] | None = None,
        with_payload: bool = True,
    ) -> dict[str, Any]:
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
        data_class = await _guard_class(collection, "scroll_collection")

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

        return await _audited_read("scroll_collection", collection, data_class, run)

    async def list_documents(
        collection: str,
        limit: int = 1000,
        query_filter: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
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
        data_class = await _guard_class(collection, "list_documents")

        async def run() -> tuple[dict[str, Any], int]:
            effective_filter, deny_all, _ = await _read_filter(token, collection, query_filter)
            if deny_all:
                return {"documents": [], "count": 0}, 0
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
            return {"documents": documents, "count": len(documents)}, len(documents)

        return await _audited_read("list_documents", collection, data_class, run)

    async def upsert_points(
        collection: str,
        points: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Insert or update points. Requires read-write access.

        Each point must contain ``id``, ``vector``, and optionally ``payload``.
        """
        if collection in system_collections:
            raise ToolError(
                f"the system collection '{collection}' must not be modified "
                "through this tool"
            )
        try:
            structs = [PointStruct(**p) for p in points]
        except (ValidationError, TypeError) as exc:
            logger.info("Rejected upsert with invalid points: %s", exc.__class__.__name__)
            raise ToolError(
                "invalid point format: each point requires 'id' and 'vector', "
                "optionally 'payload'"
            ) from None
        token = _require_access(collection, "rw")
        _refuse_identity_write(token, collection)
        async with qdrant_client(qdrant_url, token.token) as client:
            return await qcoll.upsert(client, collection=collection, points=structs)

    async def delete_points(
        collection: str,
        point_ids: list[str | int],
    ) -> dict[str, Any]:
        """Delete points by id. Requires read-write access."""
        if collection in system_collections:
            raise ToolError(
                f"the system collection '{collection}' must not be modified "
                "through this tool"
            )
        token = _require_access(collection, "rw")
        _refuse_identity_write(token, collection)
        async with qdrant_client(qdrant_url, token.token) as client:
            return await qcoll.delete(
                client, collection=collection, point_ids=point_ids
            )

    # --------------------------- ACL tools --------------------------

    async def list_acl(role: str | None = None) -> dict[str, Any]:
        """List the grants stored in the ACL collection. Admin only.

        Optionally filter by ``role``, the holder exactly as granted: a role
        name, ``group:<path>`` or ``user:<sub>``. Every entry names its
        ``holder_type`` (``role``, ``group`` or ``user``).
        """
        token = _require_admin()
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
    ) -> dict[str, Any]:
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
        return {"granted": {**entry.model_dump(), "holder_type": kind}}

    async def revoke_access(role: str, collection: str) -> dict[str, Any]:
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
                    return {"removed": False}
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
        return {"removed": True}

    async def set_collection_class(collection: str, data_class: str) -> dict[str, Any]:
        """Set the data class of ``collection``. Admin only.

        The class is stored as ``data_class`` in the collection's entry of the
        metadata collection; the other fields of the entry are kept. Content of
        the collection then reaches a request only while its route class is at
        least this class. A collection without a class is ``internal``.
        """
        token = await _require_admin_audited("set_collection_class", "write", None, collection)
        if collection in system_collections:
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
            ref=object_ref("collection", collection),
            data_class=data_class,
        )
        return {"collection": collection, "data_class": data_class, "previous": previous}

    async def refresh_acl() -> dict[str, Any]:
        """Force a reload of the in-memory ACL cache. Admin only."""
        _require_admin()
        await resolver.invalidate()
        return {"status": "invalidated"}

    # ------------- standard operations: the caller's own rights -------------

    async def describe_access() -> dict[str, Any]:
        """Describe your own rights on this server: the collections you may read,
        write (upsert points) or delete in (delete points), grouped by rights, and,
        with global manage, the grants of every holder (``acl_grant``, pattern ``*``).
        Collection names and rights only, never points or payloads.
        """
        token = _require_qdrant_token()
        return await access.describe_access(
            token, _existing_collections, partial(_identity_applies, token)
        )

    async def check_access(
        resources: Annotated[
            list[access.AccessResource], Field(min_length=1, max_length=access.CHECK_MAX)
        ],
        right: access.Right,
    ) -> dict[str, Any]:
        """Check one right (read, write or delete) on up to 100 resources, each
        ``{type, id}`` with type ``collection`` (id = collection name) or
        ``acl_grant`` (id = role, ``group:<path>`` or ``user:<sub>``): allowed or
        not for each, in the asked order. A
        collection you hold no grant on and one that does not exist are both not
        allowed.
        """
        token = _require_qdrant_token()
        return await access.check_access(
            token, resources, right, _existing_collections, partial(_identity_applies, token)
        )

    # --------------------- helpers (scoped to closure) --------------------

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
        """``_require_access(collection, "r")`` that leaves a row when it refuses."""
        try:
            return _require_access(collection, "r")
        except ToolError:
            await _audit(operation, "read", "denied", ref=object_ref("collection", collection),
                         error_code="forbidden")  # fmt: skip
            raise

    def _grant_ref(role: str, collection: str) -> dict[str, str] | None:
        """The grant as ``<role>/<collection>``; the role alone for a global grant."""
        return object_ref("acl_grant", f"{role}/{collection}") or object_ref("acl_grant", role)

    async def _require_admin_audited(
        operation: str, effect: Effect, role: str | None, collection: str
    ) -> QdrantToken:
        """``_require_admin`` that leaves a row when it refuses.

        ``role`` names the grant asked for; without it the object is the collection.
        """
        try:
            return _require_admin()
        except ToolError:
            ref = (
                _grant_ref(role, collection)
                if role is not None
                else object_ref("collection", collection)
            )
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
        return {name: collection_class(found.get(name)) for name in collections}

    async def _guard_class(collection: str, operation: str) -> str:
        """The class of ``collection``; refused when above the route class."""
        data_class = collection_class(await _read_meta(collection))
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
                ref=object_ref("collection", collection),
                data_class=data_class,
                error_code=CLASS_EXCEEDED,
            )
            raise ToolError(
                f"{CLASS_EXCEEDED}: collection '{collection}' holds data of class "
                f"'{data_class}', above the route class '{route}' of this request"
            )
        return data_class

    async def _audited_read(
        operation: str,
        collection: str,
        data_class: str,
        run: Callable[[], Awaitable[tuple[dict[str, Any], int]]],
    ) -> dict[str, Any]:
        """Run a read and leave its row: the hit count, never a query or content."""
        ref = object_ref("collection", collection)
        try:
            answer, count = await run()
        except Exception as exc:
            code = "invalid_input" if str(exc).startswith("invalid_input") else "read_failed"
            await _audit(operation, "read", "error", ref=ref, data_class=data_class,
                         error_code=code)  # fmt: skip
            raise
        await _audit(operation, "read", "allowed", ref=ref, data_class=data_class, count=count)
        return answer

    def _fenced(results: list[dict[str, Any]]) -> dict[str, Any]:
        """``{results}`` with every hit fenced, and the marker in ``fence``."""
        if not fence_on:
            return {"results": results}
        fence = Fence(fence_fields)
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

    def _refuse_identity_write(token: QdrantToken, collection: str) -> None:
        if _identity_applies(token, collection):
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

    # ------------------------- registration -------------------------

    tools: list[Callable[..., Any]] = [
        list_collections,
        get_collection_info,
        search_collection,
        search_collection_by_text,
        scroll_collection,
        list_documents,
        upsert_points,
        delete_points,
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
    for fn in tools:
        tool = declared_tool(fn)
        if fence_on and fn.__name__ in FENCED_TOOLS:
            tool.description = (tool.description or "") + DESCRIPTION_NOTE
        mcp.add_tool(tool)


# ---------------------------- helpers ----------------------------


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
