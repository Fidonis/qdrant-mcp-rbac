"""search_my_collections: every readable collection in one call, each under its own rights."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from conftest import ADMIN_ROLE, FakeQdrant, error_text, structured
from fakes.endpoints import Endpoints

from auth.models import CollectionAccess, DocCondition, DocPolicy
from mcp_app.retrieval import fuse_ranked
from qdrant.meta import meta_point_id

MODELS = {"a": ("embed-1", 2), "b": ("embed-1", 2), "c": ("embed-2", 2), "d": ("embed-2", 2)}


def _world(qdrant: FakeQdrant, metas: dict[str, dict[str, Any] | None] | None = None) -> None:
    """Collections a-d with their own metadata and two hits each."""
    by_id = {
        meta_point_id(name): (
            metas[name] if metas and name in metas
            else {"embedding_model": model, "vector_dimension": dim}
        )
        for name, (model, dim) in {**MODELS, **{k: ("", 0) for k in metas or {}}}.items()
    }

    async def retrieve(**kwargs: Any) -> Any:
        qdrant._record("retrieve", **kwargs)
        payload = by_id.get(kwargs["ids"][0])
        return [SimpleNamespace(payload=payload)] if payload else []

    async def query_points(**kwargs: Any) -> Any:
        qdrant._record("query_points", **kwargs)
        name = kwargs["collection_name"]
        return SimpleNamespace(points=[
            SimpleNamespace(id=f"{name}{i}", score=0.9 - i / 10,
                            payload={"source": f"{name}.md", "text": f"{name} {i}"}, version=0)
            for i in range(2)
        ])

    qdrant.retrieve = retrieve  # type: ignore[method-assign]
    qdrant.query_points = query_points  # type: ignore[method-assign]


@pytest.fixture
def endpoints(monkeypatch: pytest.MonkeyPatch) -> Endpoints:
    return Endpoints(monkeypatch)


def _grants(*names: str, policy: DocPolicy | None = None) -> dict[str, list[CollectionAccess]]:
    return {"team": [CollectionAccess(collection=n, access="r", doc_policy=policy)
                     for n in names]}


async def test_searches_exactly_the_readable_collections(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client(["team"], _grants("a", "b"), ["a", "b", "c"]) as (mcp, qdrant):
        _world(qdrant)
        endpoints.install()
        answer = structured(await mcp.call("search_my_collections", {"query": "q"}))
    assert answer["collections"] == ["a", "b"]
    assert {hit["collection"] for hit in answer["results"]} == {"a", "b"}
    assert {k["collection_name"] for k in qdrant.called("query_points")} == {"a", "b"}
    # Merged by rank: the best hit of each collection comes first.
    assert [hit["id"] for hit in answer["results"]][:2] in (["a0", "b0"], ["b0", "a0"])
    assert answer["skipped"] == []


async def test_document_policy_of_each_collection_applies(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    grants = {"team": [
        CollectionAccess(collection="a", access="r", doc_policy=DocPolicy(default="deny")),
        CollectionAccess(collection="b", access="r", doc_policy=DocPolicy(
            default="deny", conditions=[
                DocCondition(field="acl_tags", mode="allow", values=["public"])])),
    ]}
    async with mcp_client(["team"], grants, ["a", "b"]) as (mcp, qdrant):
        _world(qdrant)
        endpoints.install()
        answer = structured(await mcp.call("search_my_collections", {"query": "q"}))
    # Nothing of a is readable: it is searched, but never queried.
    assert answer["collections"] == ["a", "b"]
    (call,) = qdrant.called("query_points")
    assert call["collection_name"] == "b"
    assert "acl_tags" in str(call["query_filter"].model_dump())
    assert {hit["collection"] for hit in answer["results"]} == {"b"}


async def test_each_model_is_embedded_once_and_used_for_its_collections(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client(["team"], _grants("a", "b", "c", "d"), list(MODELS)) as (mcp, qdrant):
        _world(qdrant)
        endpoints.install()
        structured(await mcp.call("search_my_collections", {"query": "q"}))
    models = sorted(body["model"] for _, body in endpoints.called("/embeddings"))
    assert models == ["embed-1", "embed-2"]


async def test_a_requested_collection_without_read_is_refused(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client(["team"], _grants("a"), ["a", "c"]) as (mcp, qdrant):
        _world(qdrant)
        endpoints.install()
        result = await mcp.call("search_my_collections", {"query": "q", "collections": ["a", "c"]})
        subset = structured(await mcp.call(
            "search_my_collections", {"query": "q", "collections": ["a"]}))
    assert error_text(result).startswith("forbidden")
    assert subset["collections"] == ["a"]


async def test_system_collections_are_never_searched(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["a", "_rbac_acl", "_collection_meta"]) as (
        mcp, qdrant,
    ):
        _world(qdrant)
        endpoints.install()
        answer = structured(await mcp.call("search_my_collections", {"query": "q"}))
        refused = await mcp.call(
            "search_my_collections", {"query": "q", "collections": ["_rbac_acl"]})
        missing = await mcp.call("search_my_collections", {"query": "q", "collections": ["zz"]})
    assert answer["collections"] == ["a"]
    assert error_text(refused).startswith("forbidden")
    assert error_text(missing).startswith("not_found")


async def test_collections_without_metadata_are_skipped_or_refused(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client(["team"], _grants("a", "x"), ["a", "x"]) as (mcp, qdrant):
        _world(qdrant, metas={"x": None})
        endpoints.install()
        answer = structured(await mcp.call("search_my_collections", {"query": "q"}))
        refused = await mcp.call("search_my_collections", {"query": "q", "collections": ["x"]})
    assert answer["collections"] == ["a"]
    assert answer["skipped"] == [{"collection": "x", "reason": "no_embedding_model"}]
    assert error_text(refused).startswith("no_embedding_model")


async def test_a_wrong_vector_size_is_skipped(mcp_client: Any, endpoints: Endpoints) -> None:
    async with mcp_client(["team"], _grants("a", "x"), ["a", "x"]) as (mcp, qdrant):
        _world(qdrant, metas={"x": {"embedding_model": "embed-1", "vector_dimension": 3}})
        endpoints.install()
        answer = structured(await mcp.call("search_my_collections", {"query": "q"}))
    assert answer["skipped"] == [{"collection": "x", "reason": "vector_size_mismatch"}]


async def test_without_grants_nothing_is_searched(mcp_client: Any, endpoints: Endpoints) -> None:
    async with mcp_client(["nobody"], {}, ["a"]) as (mcp, qdrant):
        _world(qdrant)
        endpoints.install()
        answer = structured(await mcp.call("search_my_collections", {"query": "q"}))
    answer.pop("fence")
    assert answer == {"results": [], "count": 0, "collections": [], "skipped": []}
    assert endpoints.requests == []


async def test_global_manage_searches_every_collection(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["a", "b"]) as (mcp, qdrant):
        _world(qdrant)
        endpoints.install()
        answer = structured(await mcp.call("search_my_collections", {"query": "q", "limit": 3}))
    assert answer["collections"] == ["a", "b"] and answer["count"] == 3


def test_fusion_ranks_across_collections_not_by_raw_score() -> None:
    dense = [{"id": 1, "score": 0.9}, {"id": 2, "score": 0.8}]
    fused = [{"id": 3, "score": 0.03}, {"id": 4, "score": 0.02}]
    assert [h["id"] for h in fuse_ranked([dense, fused], 4)] == [1, 3, 2, 4]
