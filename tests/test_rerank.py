"""The optional reranking stage of the text searches, and its fallback."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from conftest import ADMIN_ROLE, FakeQdrant, structured
from fakes.endpoints import Endpoints

from auth.models import CollectionAccess

ON = {"rerank_model": "papaia-rerank", "rerank_candidates": 6}


def _candidates(qdrant: FakeQdrant, classes: dict[str, str] | None = None) -> None:
    """Six hits per collection, best vector score first; texts name the hit."""

    async def query_points(**kwargs: Any) -> Any:
        qdrant._record("query_points", **kwargs)
        name = kwargs["collection_name"]
        return SimpleNamespace(points=[
            SimpleNamespace(id=f"{name}{i}", score=1 - i / 10,
                            payload={"source": "a.md", "text": f"{name}{i}"}, version=0)
            for i in range(kwargs["limit"])
        ])

    original = qdrant.retrieve

    async def retrieve(**kwargs: Any) -> Any:
        points = await original(**kwargs)
        from qdrant.meta import meta_point_id
        for name, data_class in (classes or {}).items():
            if kwargs["ids"] == [meta_point_id(name)]:
                points[0].payload["data_class"] = data_class
        return points

    qdrant.query_points = query_points  # type: ignore[method-assign]
    qdrant.retrieve = retrieve  # type: ignore[method-assign]


@pytest.fixture
def endpoints(monkeypatch: pytest.MonkeyPatch) -> Endpoints:
    return Endpoints(monkeypatch)


async def test_order_follows_the_reranker(mcp_client: Any, endpoints: Endpoints) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"], settings=ON) as (mcp, qdrant):
        _candidates(qdrant)
        endpoints.install()
        endpoints.scores = {"c4": 0.9, "c1": 0.8, "c5": 0.1}
        answer = structured(await mcp.call(
            "search_collection_by_text", {"collection": "c", "query": "q", "limit": 2}))
    assert [hit["id"] for hit in answer["results"]] == ["c4", "c1"]
    assert answer["results"][0]["rerank_score"] == 0.9
    assert answer["reranked"] is True
    # N candidates fetched, K returned.
    assert qdrant.called("query_points")[0]["limit"] == 6
    ((headers, body),) = endpoints.called("/rerank")
    assert body["model"] == "papaia-rerank" and body["top_n"] == 2
    assert len(body["documents"]) == 6 and body["query"] == "q"
    assert headers["x-papaia-data-class"] == "internal"


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("down"), httpx.ReadTimeout("slow"), 500],
)
async def test_a_failing_reranker_keeps_the_search_order(
    mcp_client: Any, endpoints: Endpoints, failure: Exception | int
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"], settings=ON) as (mcp, qdrant):
        _candidates(qdrant)
        endpoints.install()
        endpoints.rerank_error = failure
        answer = structured(await mcp.call(
            "search_collection_by_text", {"collection": "c", "query": "q", "limit": 2}))
    assert [hit["id"] for hit in answer["results"]] == ["c0", "c1"]
    assert answer["reranked"] is False


async def test_an_unusable_answer_keeps_the_search_order(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"], settings=ON) as (mcp, qdrant):
        _candidates(qdrant)
        endpoints.install()

        def bad(url: str, headers: dict[str, str], body: dict[str, Any]) -> httpx.Response:
            request = httpx.Request("POST", url)
            if url.endswith("/embeddings"):
                return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]},
                                      request=request)
            return httpx.Response(200, json={"results": [{"index": 99, "relevance_score": 1}]},
                                  request=request)

        endpoints.answer = bad  # type: ignore[method-assign]
        answer = structured(await mcp.call(
            "search_collection_by_text", {"collection": "c", "query": "q", "limit": 2}))
    assert answer["reranked"] is False
    assert [hit["id"] for hit in answer["results"]] == ["c0", "c1"]


async def test_off_by_default(mcp_client: Any, endpoints: Endpoints) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        _candidates(qdrant)
        endpoints.install()
        answer = structured(await mcp.call(
            "search_collection_by_text", {"collection": "c", "query": "q", "limit": 2}))
    assert "reranked" not in answer
    assert qdrant.called("query_points")[0]["limit"] == 2
    assert endpoints.called("/rerank") == []


async def test_rerank_url_and_key_default_to_the_embedding_endpoint(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    settings = {**ON, "embedding_api_url": "http://gateway:4000/v1",
                "embedding_api_key": "k-embed"}
    async with mcp_client([ADMIN_ROLE], collections=["c"], settings=settings) as (mcp, qdrant):
        _candidates(qdrant)
        endpoints.install()
        structured(await mcp.call("search_collection_by_text", {"collection": "c", "query": "q"}))
    url, headers, _ = next(r for r in endpoints.requests if r[0].endswith("/rerank"))
    assert url == "http://gateway:4000/v1/rerank"
    assert headers["Authorization"] == "Bearer k-embed"


async def test_my_collections_rerank_once_per_data_class(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    grants = {"team": [CollectionAccess(collection=n, access="r") for n in ("a", "b", "s")]}
    # The route class admits the confidential collection.
    settings = {**ON, "rbac_default_route_class": "confidential"}
    async with mcp_client(["team"], grants, ["a", "b", "s"], settings=settings) as (mcp, qdrant):
        _candidates(qdrant, classes={"s": "confidential"})
        endpoints.install()
        endpoints.scores = {"s1": 0.95, "b0": 0.9, "a1": 0.5}
        answer = structured(await mcp.call("search_my_collections", {"query": "q", "limit": 3}))
    assert [hit["id"] for hit in answer["results"]] == ["s1", "b0", "a1"]
    assert answer["reranked"] is True
    calls = endpoints.called("/rerank")
    # N candidates of all collections together, not N per collection.
    assert sum(len(b["documents"]) for _, b in calls) == ON["rerank_candidates"]
    by_class = {h["x-papaia-data-class"]: b["documents"] for h, b in calls}
    assert sorted(by_class) == ["confidential", "internal"]
    assert all(doc.startswith("s") for doc in by_class["confidential"])
    assert not any(doc.startswith("s") for doc in by_class["internal"])


async def test_my_collections_fall_back_to_rank_fusion(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    grants = {"team": [CollectionAccess(collection=n, access="r") for n in ("a", "b")]}
    async with mcp_client(["team"], grants, ["a", "b"], settings=ON) as (mcp, qdrant):
        _candidates(qdrant)
        endpoints.install()
        endpoints.rerank_error = 503
        answer = structured(await mcp.call("search_my_collections", {"query": "q", "limit": 2}))
    assert answer["reranked"] is False
    assert sorted(hit["id"] for hit in answer["results"]) == ["a0", "b0"]


def _two_documents(qdrant: FakeQdrant) -> None:
    """A long document fills the first ranks, a short one comes last."""

    async def query_points(**kwargs: Any) -> Any:
        qdrant._record("query_points", **kwargs)
        hits = [("long.md", i) for i in range(20)] + [("short.md", 0), ("short.md", 1)]
        return SimpleNamespace(points=[
            SimpleNamespace(id=f"{source}{i}", score=1 - rank / 100,
                            payload={"source": source, "text": f"{source}{i}"}, version=0)
            for rank, (source, i) in enumerate(hits[: kwargs["limit"]])
        ])

    qdrant.query_points = query_points  # type: ignore[method-assign]


@pytest.mark.parametrize("settings", [{}, ON])
async def test_a_long_document_leaves_room_for_the_others(
    mcp_client: Any, endpoints: Endpoints, settings: dict[str, Any]
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"], settings=settings) as (mcp, qdrant):
        _two_documents(qdrant)
        endpoints.install()
        endpoints.scores = {"long.md2": 0.9, "short.md0": 0.8, "long.md0": 0.7}
        one = structured(await mcp.call("search_collection_by_text", {
            "collection": "c", "query": "q", "limit": 3, "max_per_document": 1}))
        everywhere = structured(await mcp.call(
            "search_my_collections", {"query": "q", "limit": 3, "max_per_document": 1}))
        plain = structured(await mcp.call(
            "search_collection_by_text", {"collection": "c", "query": "q", "limit": 3}))
    assert [h["payload"]["source"] for h in plain["results"]] == ["long.md"] * 3
    for answer in (one, everywhere):
        sources = [h["payload"]["source"].splitlines()[-1] for h in answer["results"]]
        assert sources == ["long.md", "short.md"]
    if settings:
        assert one["results"][0]["id"] == "long.md2"
        # The reranker never gets more than it is set up for.
        assert all(len(body["documents"]) <= 6 for _, body in endpoints.called("/rerank"))


async def test_the_reranker_can_be_left_out_of_a_call(
    mcp_client: Any, endpoints: Endpoints
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"], settings=ON) as (mcp, qdrant):
        _candidates(qdrant)
        endpoints.install()
        answer = structured(await mcp.call("search_collection_by_text", {
            "collection": "c", "query": "q", "limit": 2, "rerank": False}))
    assert [hit["id"] for hit in answer["results"]] == ["c0", "c1"]
    assert endpoints.called("/rerank") == [] and answer["reranked"] is False


def _many_documents(qdrant: FakeQdrant) -> None:
    """Ten documents of three passages, those of one document ranked together."""

    async def query_points(**kwargs: Any) -> Any:
        qdrant._record("query_points", **kwargs)
        hits = [(f"d{d}.md", i) for d in range(10) for i in range(3)]
        return SimpleNamespace(points=[
            SimpleNamespace(id=f"{source}{i}", score=1 - rank / 100,
                            payload={"source": source, "text": f"{source}{i}"}, version=0)
            for rank, (source, i) in enumerate(hits[: kwargs["limit"]])
        ])

    qdrant.query_points = query_points  # type: ignore[method-assign]


@pytest.mark.parametrize("error", [None, 500])
@pytest.mark.parametrize("tool", ["search_collection_by_text", "search_my_collections"])
async def test_no_document_loses_its_place_to_the_candidate_limit(
    mcp_client: Any, endpoints: Endpoints, tool: str, error: int | None
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"], settings=ON) as (mcp, qdrant):
        _many_documents(qdrant)
        endpoints.install()
        endpoints.rerank_error = error
        args: dict[str, Any] = {"query": "q", "limit": 5, "max_per_document": 1}
        if tool == "search_collection_by_text":
            args["collection"] = "c"
        answer = structured(await mcp.call(tool, args))
    sources = {hit["payload"]["source"].splitlines()[-1] for hit in answer["results"]}
    assert answer["count"] == 5 and len(sources) == 5
    assert all(len(body["documents"]) <= 6 for _, body in endpoints.called("/rerank"))
