"""Hybrid search (dense and BM25 fused) and the keyword search, over MCP.

The fake Qdrant of conftest answers; what is checked is what the tools send:
the fused query with the rights filter on every prefetch, the plain dense
query elsewhere, the keyword match under the rights filter, and that only a
caller with global manage creates the full-text index. The ranking itself is
checked against a real Qdrant in test_retrieval_qdrant.py.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from conftest import ADMIN_ROLE, FakeQdrant, error_text, structured
from fakes.endpoints import Endpoints
from qdrant_client.models import (
    Distance,
    Document,
    FusionQuery,
    PayloadSchemaType,
    SparseVectorParams,
    TextIndexParams,
    VectorParams,
)

from auth.models import CollectionAccess, DocCondition, DocPolicy
from mcp_app.retrieval import SPARSE_MODEL, SPARSE_VECTOR

POLICY = DocPolicy(default="deny", conditions=[
    DocCondition(field="acl_tags", mode="allow", values=["public"])])


def _hybrid(
    qdrant: FakeQdrant, *, text_index: bool = False, phrases: bool | None = None
) -> None:
    async def get_collection(collection_name: str) -> Any:
        qdrant._record("get_collection", collection_name=collection_name)
        params = SimpleNamespace(
            vectors=VectorParams(size=2, distance=Distance.COSINE),
            sparse_vectors={SPARSE_VECTOR: SparseVectorParams()},
        )
        index = SimpleNamespace(
            data_type=PayloadSchemaType.TEXT, params=SimpleNamespace(phrase_matching=phrases)
        )
        schema = {"text": index} if text_index else {}
        return SimpleNamespace(config=SimpleNamespace(params=params), payload_schema=schema)

    qdrant.get_collection = get_collection  # type: ignore[method-assign]


@pytest.fixture
def endpoints(monkeypatch: pytest.MonkeyPatch) -> Endpoints:
    """Install with ``endpoints.install()`` once the test client is connected."""
    return Endpoints(monkeypatch)


async def test_hybrid_collection_fuses_both_rankings_under_the_rights(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    grants = {"team": [CollectionAccess(collection="c", access="r", doc_policy=POLICY)]}
    async with mcp_client(["team"], grants, ["c"]) as (mcp, qdrant):
        endpoints.install()
        _hybrid(qdrant)
        answer = structured(await mcp.call(
            "search_collection_by_text", {"collection": "c", "query": "AB-1234", "limit": 5}))
    assert answer["count"] == 1
    (call,) = qdrant.called("query_points")
    assert isinstance(call["query"], FusionQuery)
    assert call["limit"] == 5
    dense, sparse = call["prefetch"]
    assert dense.query == [0.1, 0.2] and dense.using is None
    assert sparse.using == SPARSE_VECTOR
    assert sparse.query == Document(text="AB-1234", model=SPARSE_MODEL)
    for flt in (call["query_filter"], dense.filter, sparse.filter):
        assert flt is not None and "acl_tags" in str(flt.model_dump())


async def test_dense_collection_is_searched_as_before(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        endpoints.install()
        structured(await mcp.call("search_collection_by_text", {"collection": "c", "query": "q"}))
    (call,) = qdrant.called("query_points")
    assert call["query"] == [0.1, 0.2] and "prefetch" not in call


async def test_hybrid_can_be_turned_off(mcp_client: Any, endpoints: Endpoints) -> None:
    settings = {"search_hybrid": False}
    async with mcp_client([ADMIN_ROLE], collections=["c"], settings=settings) as (mcp, qdrant):
        endpoints.install()
        _hybrid(qdrant)
        structured(await mcp.call("search_collection_by_text", {"collection": "c", "query": "q"}))
    (call,) = qdrant.called("query_points")
    assert "prefetch" not in call
    assert qdrant.called("get_collection") == []


async def test_the_embedding_request_names_the_data_class(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    # The route class admits the confidential collection of the second call.
    route = {"rbac_default_route_class": "confidential"}
    async with mcp_client([ADMIN_ROLE], collections=["c"], settings=route) as (mcp, qdrant):
        endpoints.install()
        structured(await mcp.call("search_collection_by_text", {"collection": "c", "query": "q"}))
        original = qdrant.retrieve

        async def classified(**kwargs: Any) -> Any:
            points = await original(**kwargs)
            points[0].payload["data_class"] = "confidential"
            return points

        qdrant.retrieve = classified  # type: ignore[method-assign]
        structured(await mcp.call("search_collection_by_text", {"collection": "c", "query": "q"}))
    classes = [h["x-papaia-data-class"] for h, _ in endpoints.called("/embeddings")]
    assert classes == ["internal", "confidential"]


async def test_keyword_search_matches_the_text_under_the_rights(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    grants = {"team": [CollectionAccess(collection="c", access="r", doc_policy=POLICY)]}
    async with mcp_client(["team"], grants, ["c"]) as (mcp, qdrant):
        endpoints.install()
        qdrant.payload = {"source": "a.md", "text": "Artikel AB-1234", "page_start": 2}
        answer = structured(await mcp.call(
            "search_collection_by_keyword",
            {"collection": "c", "query": "AB-1234", "limit": 3, "with_payload": False}))
    assert answer["count"] == 1 and answer["next_offset"] is None
    assert answer["results"][0]["page_start"] == 2
    assert answer["results"][0]["payload"] is None
    (call,) = qdrant.called("scroll")
    dumped = str(call["scroll_filter"].model_dump())
    assert "'text': 'AB-1234'" in dumped and "acl_tags" in dumped
    assert call["limit"] == 3
    # A reader never changes the indexes of a collection.
    assert qdrant.called("create_payload_index") == []
    assert endpoints.requests == []


async def test_keyword_search_needs_read_access(mcp_client: Any, endpoints: Endpoints) -> None:
    grants = {"team": [CollectionAccess(collection="other", access="r")]}
    async with mcp_client(["team"], grants, ["c"]) as (mcp, qdrant):
        endpoints.install()
        result = await mcp.call("search_collection_by_keyword", {"collection": "c", "query": "x"})
    assert error_text(result).startswith("forbidden")
    assert qdrant.calls == []


async def test_keyword_search_on_an_identity_collection_filters_and_redacts(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    grants = {"team": [CollectionAccess(collection="nc", access="r")]}
    async with mcp_client(["team"], grants, ["nc"], user="alice",
                          settings={"rbac_identity_collections": "nc"}) as (mcp, qdrant):
        endpoints.install()
        qdrant.payload = {"source": "a.md", "text": "x", "acl_users": ["alice"]}
        answer = structured(await mcp.call(
            "search_collection_by_keyword", {"collection": "nc", "query": "x"}))
    assert "acl_users" not in answer["results"][0]["payload"]
    assert "alice" in str(qdrant.called("scroll")[0]["scroll_filter"].model_dump())


async def test_global_manage_creates_the_full_text_index_once(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        endpoints.install()
        for _ in range(2):
            structured(await mcp.call(
                "search_collection_by_keyword", {"collection": "c", "query": "x"}))
    (index,) = qdrant.called("create_payload_index")
    assert index["field_name"] == "text"
    assert isinstance(index["field_schema"], TextIndexParams)


async def test_an_existing_full_text_index_is_left_alone(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        endpoints.install()
        _hybrid(qdrant, text_index=True)
        structured(await mcp.call(
            "search_collection_by_keyword", {"collection": "c", "query": "x"}))
    assert qdrant.called("create_payload_index") == []


async def test_the_way_to_search_can_be_chosen_per_call(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        endpoints.install()
        _hybrid(qdrant)
        args = {"collection": "c", "query": "q"}
        dense = structured(await mcp.call("search_collection_by_text", {**args, "mode": "dense"}))
        both = structured(await mcp.call(
            "search_collection_by_text", {**args, "mode": "hybrid", "rerank": True}))
        default = structured(await mcp.call("search_collection_by_text", args))
    first, second, third = qdrant.called("query_points")
    assert "prefetch" not in first and "prefetch" in second and "prefetch" in third
    assert dense["mode"] == "dense" and both["mode"] == "hybrid"
    # Asked for, but this server has no reranker: said, not passed over.
    assert both["reranked"] is False
    assert "mode" not in default and "reranked" not in default


async def test_hybrid_on_a_dense_collection_says_what_was_used(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, _):
        endpoints.install()
        answer = structured(await mcp.call(
            "search_collection_by_text", {"collection": "c", "query": "q", "mode": "hybrid"}))
    assert answer["mode"] == "dense"


async def test_a_phrase_is_matched_as_a_phrase(mcp_client: Any, endpoints: Endpoints) -> None:
    grants = {"team": [CollectionAccess(collection="c", access="r", doc_policy=POLICY)]}
    async with mcp_client(["team"], grants, ["c"]) as (mcp, qdrant):
        endpoints.install()
        _hybrid(qdrant, text_index=True, phrases=True)
        structured(await mcp.call(
            "search_collection_by_keyword", {"collection": "c", "query": "a b", "phrase": True}))
    dumped = str(qdrant.called("scroll")[0]["scroll_filter"].model_dump(exclude_none=True))
    assert "'phrase': 'a b'" in dumped and "acl_tags" in dumped


@pytest.mark.parametrize("state", [{"text_index": False}, {"text_index": True}])
async def test_a_phrase_without_a_fitting_index_is_refused(
    mcp_client: Any, endpoints: Endpoints, state: dict[str, bool]
) -> None:
    grants = {"team": [CollectionAccess(collection="c", access="r")]}
    async with mcp_client(["team"], grants, ["c"]) as (mcp, qdrant):
        endpoints.install()
        _hybrid(qdrant, **state)
        result = await mcp.call(
            "search_collection_by_keyword", {"collection": "c", "query": "a b", "phrase": True})
    assert error_text(result).startswith("phrase_not_supported")
    assert qdrant.called("scroll") == []


async def test_a_dropped_full_text_index_is_made_again_for_a_phrase(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    def text_index(phrases: bool | None) -> Any:
        return SimpleNamespace(
            data_type=PayloadSchemaType.TEXT, params=SimpleNamespace(phrase_matching=phrases)
        )

    schema = {"text": text_index(None)}  # made before phrases were supported
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        endpoints.install()

        async def get_collection(collection_name: str) -> Any:
            return SimpleNamespace(payload_schema=dict(schema))

        async def create_payload_index(**kwargs: Any) -> Any:
            qdrant._record("create_payload_index", **kwargs)
            schema["text"] = text_index(True)

        qdrant.get_collection = get_collection  # type: ignore[method-assign]
        qdrant.create_payload_index = create_payload_index  # type: ignore[method-assign]
        args = {"collection": "c", "query": "a b"}
        structured(await mcp.call("search_collection_by_keyword", args))
        schema.clear()  # dropped by the operator
        structured(await mcp.call("search_collection_by_keyword", {**args, "phrase": True}))
    assert len(qdrant.called("create_payload_index")) == 1
