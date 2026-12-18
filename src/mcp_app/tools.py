"""MCP tool definitions backed by Qdrant operations.

Every tool is an operation of the catalog entry ``qdrant.collections``
(:mod:`mcp_app.operations`): its input schema is the declared one and is
checked before the tool runs. The standard operations ``describe_access`` and
``check_access`` answer with the caller's own rights (:mod:`mcp_app.access`).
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
from auth.doc_filter import DENY_ALL, build_doc_filter, combine_with_user_filter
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
from auth.personal import is_personal
from config import Settings
from qdrant import collections as qcoll
from qdrant import meta as qmeta
from qdrant.client import qdrant_client

from . import access, personal
from . import documents as docs
from .middleware import STATE_CLAIMS, STATE_QDRANT_TOKEN
from .operations import OPERATIONS, declared_tool

logger = logging.getLogger(__name__)

# Timeout for outbound calls to the embedding endpoint. Generous enough to
# tolerate a cold start on a self-hosted model, but bounded so a hung
# provider can't pin a tool call indefinitely.
_EMBEDDING_HTTP_TIMEOUT = httpx.Timeout(30.0, connect=5.0)


def register_tools(
    mcp: FastMCP,
    settings: Settings,
    resolver: AclResolver,
    service_token_factory: Callable[[], str],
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

    # -------------------------- data tools --------------------------

    async def list_collections() -> dict[str, Any]:
        """List Qdrant collections the caller has at least read access to.

        Internal system collections (ACL grants, embedding metadata) are
        hidden from this listing — they are managed by dedicated tools or
        by the bootstrap process.
        """
        token = _require_qdrant_token()
        if token.has_global_manage:
            async with qdrant_client(qdrant_url, token.token) as client:
                names = await qcoll.list_collection_names(client)
            return {"collections": [n for n in names if n not in system_collections]}
        return {
            "collections": sorted(
                {rule.collection for rule in token.access_rules} - system_collections
            )
        }

    async def get_collection_info(collection: str) -> dict[str, Any]:
        """Return metadata for a single collection. Requires read access."""
        token = _require_access(collection, "r")
        async with qdrant_client(qdrant_url, token.token) as client:
            return await qcoll.get_info(client, collection=collection)

    async def search_collection(
        collection: str,
        vector: list[float],
        limit: int = 10,
        query_filter: dict[str, Any] | None = None,
        with_payload: bool = True,
    ) -> dict[str, Any]:
        """Run a vector similarity search. Requires read access."""
        token = _require_access(collection, "r")
        effective_filter, deny_all, redact = await _read_filter(
            token, collection, query_filter
        )
        if deny_all:
            return {"results": [], "count": 0}
        async with qdrant_client(qdrant_url, token.token) as client:
            results = await qcoll.search(
                client,
                collection=collection,
                vector=vector,
                limit=limit,
                query_filter=effective_filter,
                with_payload=with_payload,
            )
        results = _redacted(results, redact)
        return {"results": results, "count": len(results)}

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
        collection (looked up in the meta collection). Requires read access.
        """
        if not query.strip():
            raise ToolError("query must be a non-empty string")
        token = _require_access(collection, "r")

        meta = await _fetch_collection_meta(collection)
        model_name = meta.get("embedding_model")
        if not isinstance(model_name, str) or not model_name:
            raise ToolError(
                f"collection '{collection}' has no embedding_model recorded in "
                f"'{meta_collection}' — re-run bootstrap to populate it"
            )

        vector = await _embed_text(query, model=model_name)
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
            return {"results": [], "count": 0}

        async with qdrant_client(qdrant_url, token.token) as client:
            results = await qcoll.search(
                client,
                collection=collection,
                vector=vector,
                limit=limit,
                query_filter=effective_filter,
                with_payload=with_payload,
            )
        results = _redacted(results, redact)
        return {"results": results, "count": len(results)}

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
        page was reached. Requires read access.
        """
        token = _require_access(collection, "r")
        effective_filter, deny_all, redact = await _read_filter(
            token, collection, query_filter
        )
        if deny_all:
            return {"results": [], "next_offset": None}
        async with qdrant_client(qdrant_url, token.token) as client:
            results, next_offset = await qcoll.scroll(
                client,
                collection=collection,
                limit=limit,
                offset=offset,
                query_filter=effective_filter,
                with_payload=with_payload,
            )
        return {"results": _redacted(results, redact), "next_offset": next_offset}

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
        access.
        """
        token = _require_access(collection, "r")
        effective_filter, deny_all, _ = await _read_filter(token, collection, query_filter)
        if deny_all:
            return {"documents": [], "count": 0}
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
                # Faceting needs a payload index on `source`. Create it once with
                # the server's global-manage service token (the caller may be
                # read-only) and retry; a non-index 400 resurfaces on the retry.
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
        documents = [{"source": h["value"], "chunks": h["count"]} for h in hits]
        return {"documents": documents, "count": len(documents)}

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

    async def upsert_documents(
        collection: str,
        documents: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Insert or update documents given as text; the server embeds them.

        Each document is ``{id, text, payload?}`` and becomes one point with
        that id (an unsigned integer or a UUID). The text is embedded with the
        model recorded for the collection and stored in the payload field
        ``text``; ``payload`` is stored next to it. Requires read-write access.
        The rights fields of the identity filter may only be set with global
        manage, and on an identity collection only global manage writes.
        """
        operation = "upsert_documents"
        if collection in system_collections:
            raise ToolError(
                f"the system collection '{collection}' must not be modified "
                "through this tool"
            )
        token = await _require_write(collection, operation)
        _refuse_identity_write(token, collection)
        structs_input = _document_points(token, collection, documents)
        meta = await _fetch_collection_meta(collection)
        model_name = meta.get("embedding_model")
        if not isinstance(model_name, str) or not model_name:
            raise ToolError(
                f"collection '{collection}' has no embedding_model recorded in "
                f"'{meta_collection}' — re-run bootstrap to populate it"
            )
        data_class = docs.class_of(meta)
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
            answer = await qcoll.upsert(client, collection=collection, points=structs)
        await _audit(operation, "write", "allowed", ref=_collection_ref(collection),
                     data_class=data_class, count=len(structs))  # fmt: skip
        return {**answer, "count": len(structs), "data_class": data_class}

    # --------------------------- ACL tools --------------------------

    async def list_acl(role: str | None = None) -> dict[str, Any]:
        """List role grants stored in the ACL collection. Admin only.

        Optionally filter by ``role``.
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
                            entries.append(dict(point.payload))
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

        Idempotent — the (role, collection) pair maps to a deterministic
        point id, so subsequent calls update the existing grant in place.
        For global manage grants pass ``collection='*'`` and ``access='m'``.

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
        token = _require_admin()
        if is_personal(collection):
            raise ToolError(
                f"invalid_input: collection: '{collection}' is a personal collection; "
                "no grant can name it"
            )
        if access == "m" and collection != "*":
            # A manage grant is global whatever collection it names; storing
            # it under a collection name would suggest a narrower right.
            raise ToolError(
                "invalid_input: collection: a manage grant ('m') is global; "
                "store it for collection '*'"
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
            "ACL.grant sub=%s role=%s collection=%s access=%s",
            claims.sub,
            role,
            collection,
            access,
        )
        return {"granted": entry.model_dump()}

    async def revoke_access(role: str, collection: str) -> dict[str, Any]:
        """Revoke a grant for ``(role, collection)``. Admin only.

        Idempotent: returns ``{"removed": true}`` whenever no such grant
        exists after the call, whether or not one existed beforehand.
        If the ACL collection itself doesn't exist, returns
        ``{"removed": false}``.
        """
        token = _require_admin()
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
            "ACL.revoke sub=%s role=%s collection=%s",
            claims.sub,
            role,
            collection,
        )
        return {"removed": True}

    async def refresh_acl() -> dict[str, Any]:
        """Force a reload of the in-memory ACL cache. Admin only."""
        _require_admin()
        await resolver.invalidate()
        return {"status": "invalidated"}

    # ------------- standard operations: the caller's own rights -------------

    async def describe_access() -> dict[str, Any]:
        """Describe your own rights on this server: the collections you may read,
        write (upsert points) or delete in (delete points), grouped by rights, and,
        with global manage, the grants of every role (``acl_grant``, pattern ``*``).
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
        ``acl_grant`` (id = role): allowed or not for each, in the asked order. A
        collection you hold no grant on and one that does not exist are both not
        allowed.
        """
        token = _require_qdrant_token()
        return await access.check_access(
            token, resources, right, _existing_collections, partial(_identity_applies, token)
        )

    # ---------------- hook points of the read path (seams) ----------------
    # Release 0.6.0 refuses a collection above the route class of the request,
    # fences retrieved text and writes a papaia.audit/1 row per read and per
    # change, through helpers of exactly these names and signatures. Until
    # 0.6.0 is merged forward they pass through. The forward merge keeps the
    # 0.6.0 definitions and drops these; _collection_ref becomes
    # object_ref("collection", ...).

    async def _audit(
        operation: str,
        effect: str,
        result: str,
        *,
        ref: dict[str, str] | None = None,
        data_class: str | None = None,
        count: int | None = None,
        error_code: str | None = None,
    ) -> None:
        """One papaia.audit/1 row (0.6.0); never a query, text or payload."""

    def _collection_ref(collection: str) -> dict[str, str] | None:
        """The audit object of a collection (0.6.0: ``object_ref``)."""
        return {"type": "collection", "id": collection}

    async def _read_meta(collection: str) -> dict[str, Any] | None:
        """The meta entry of ``collection`` via a service token; ``None`` when absent."""
        try:
            async with qdrant_client(qdrant_url, service_token_factory()) as client:
                return await qmeta.read_meta(
                    client, meta_collection=meta_collection, collection_name=collection
                )
        except (UnexpectedResponse, ResponseHandlingException, httpx.HTTPError) as exc:
            logger.warning(
                "Could not read the metadata of collection '%s': %s",
                collection,
                exc.__class__.__name__,
            )
            raise ToolError(
                f"the data class of collection '{collection}' cannot be read; try again"
            ) from None

    async def _guard_class(collection: str, operation: str) -> str:
        """The data class of ``collection``; 0.6.0 refuses it above the route class."""
        return docs.class_of(await _read_meta(collection))

    async def _audited_read(
        operation: str,
        collection: str,
        data_class: str,
        run: Callable[[], Awaitable[tuple[dict[str, Any], int]]],
    ) -> dict[str, Any]:
        """Run a read; 0.6.0 writes its row (hit count, class) here."""
        answer, _count = await run()
        return answer

    def _fenced(results: list[dict[str, Any]]) -> dict[str, Any]:
        """``{results}``; 0.6.0 fences every hit and names the marker in ``fence``."""
        return {"results": results}

    # --------------------- helpers (scoped to closure) --------------------

    async def _require_write(collection: str, operation: str) -> QdrantToken:
        """``rw`` on ``collection``; a refusal leaves an audit row."""
        try:
            return _require_access(collection, "rw")
        except ToolError:
            await _audit(operation, "write", "denied", ref=_collection_ref(collection),
                         error_code="forbidden")  # fmt: skip
            raise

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

    async def _embed_text(query: str, *, model: str) -> list[float]:
        """POST to the OpenAI-compatible embeddings endpoint."""
        headers = {"Content-Type": "application/json"}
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
        get_collection_info,
        search_collection,
        search_collection_by_text,
        scroll_collection,
        list_documents,
        upsert_points,
        delete_points,
        upsert_documents,
        *personal_tools,
        list_acl,
        grant_access,
        revoke_access,
        refresh_acl,
        describe_access,
        check_access,
    ]
    missing = set(OPERATIONS) - {fn.__name__ for fn in tools}
    if missing:  # pragma: no cover - a declared operation without a tool is a bug
        raise RuntimeError(f"declared operations without a tool: {sorted(missing)}")
    for fn in tools:
        mcp.add_tool(declared_tool(fn))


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
