"""read_document: one document in order, page by page, under the rights of a search.

Qdrant is the fake of conftest with ``count`` and ``scroll`` answering a
document of five chunks; the filters the tool sends are checked as sent. The
filtering itself is checked against a real Qdrant in test_retrieval_qdrant.py.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from conftest import ADMIN_ROLE, FakeQdrant, error_text, structured

from auth.models import CollectionAccess, DocCondition, DocPolicy
from mcp_app.retrieval import lift_pages


def _document(qdrant: FakeQdrant, chunks: int = 5, *, pages: bool = True) -> None:
    """Serve one document ``a.md``; ``scroll`` answers out of order."""

    def payload(i: int) -> dict[str, Any]:
        p: dict[str, Any] = {"source": "a.md", "chunk_index": i, "text": f"chunk {i}"}
        if pages:
            p.update(page_start=i + 1, page_end=i + 2)
        return p

    async def count(**kwargs: Any) -> Any:
        qdrant._record("count", **kwargs)
        must = kwargs["count_filter"].must
        gte = next(c.range.gte for c in must if getattr(c, "key", None) == "chunk_index")
        return SimpleNamespace(count=max(0, chunks - int(gte)))

    async def scroll(**kwargs: Any) -> Any:
        qdrant._record("scroll", **kwargs)
        rng = next(
            c.range for c in kwargs["scroll_filter"].must
            if getattr(c, "key", None) == "chunk_index"
        )
        found = [i for i in range(chunks) if rng.gte <= i < rng.lt]
        return [SimpleNamespace(id=100 + i, payload=payload(i)) for i in reversed(found)], None

    qdrant.count = count  # type: ignore[method-assign,attr-defined]
    qdrant.scroll = scroll  # type: ignore[method-assign]


async def test_pages_through_a_document_in_order(mcp_client: Any) -> None:
    grants = {"team": [CollectionAccess(collection="c", access="r")]}
    async with mcp_client(["team"], grants, ["c"]) as (mcp, qdrant):
        _document(qdrant)
        first = structured(await mcp.call(
            "read_document", {"collection": "c", "source": "a.md", "limit": 2}))
        last = structured(await mcp.call(
            "read_document", {"collection": "c", "source": "a.md", "offset": 4, "limit": 2}))
    assert [r["payload"]["chunk_index"] for r in first["results"]] == [0, 1]
    assert (first["total_chunks"], first["next_offset"], first["count"]) == (5, 2, 2)
    assert [(r["page_start"], r["page_end"]) for r in first["results"]] == [(1, 2), (2, 3)]
    assert [r["payload"]["chunk_index"] for r in last["results"]] == [4]
    assert last["next_offset"] is None


async def test_without_read_access_it_is_refused(mcp_client: Any) -> None:
    grants = {"team": [CollectionAccess(collection="other", access="r")]}
    async with mcp_client(["team"], grants, ["c"]) as (mcp, qdrant):
        _document(qdrant)
        result = await mcp.call("read_document", {"collection": "c", "source": "a.md"})
    assert error_text(result).startswith("forbidden")
    assert qdrant.called("count") == [] and qdrant.called("scroll") == []


async def test_document_policy_is_part_of_every_filter(mcp_client: Any) -> None:
    policy = DocPolicy(default="deny", conditions=[
        DocCondition(field="acl_tags", mode="allow", values=["public"])])
    grants = {"team": [CollectionAccess(collection="c", access="r", doc_policy=policy)]}
    async with mcp_client(["team"], grants, ["c"]) as (mcp, qdrant):
        _document(qdrant)
        structured(await mcp.call("read_document", {"collection": "c", "source": "a.md"}))
    filters = [k["count_filter"] for k in qdrant.called("count")]
    filters += [k["scroll_filter"] for k in qdrant.called("scroll")]
    assert filters
    for flt in filters:
        dumped = str(flt.model_dump())
        assert "acl_tags" in dumped and "'a.md'" in dumped


async def test_deny_all_policy_reads_nothing(mcp_client: Any) -> None:
    grants = {"team": [CollectionAccess(
        collection="c", access="r", doc_policy=DocPolicy(default="deny"))]}
    async with mcp_client(["team"], grants, ["c"]) as (mcp, qdrant):
        _document(qdrant)
        result = await mcp.call("read_document", {"collection": "c", "source": "a.md"})
    assert error_text(result).startswith("not_found")
    assert "a.md" not in error_text(result)
    assert qdrant.called("scroll") == []


async def test_unknown_document_is_not_found(mcp_client: Any) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        _document(qdrant, chunks=0)
        result = await mcp.call("read_document", {"collection": "c", "source": "x.md"})
    assert error_text(result).startswith("not_found")


async def test_identity_fields_are_removed(mcp_client: Any) -> None:
    grants = {"team": [CollectionAccess(collection="nc", access="r")]}
    settings = {"rbac_identity_collections": "nc"}
    async with mcp_client(["team"], grants, ["nc"], user="alice", settings=settings) as (
        mcp, qdrant,
    ):
        _document(qdrant)
        original = qdrant.scroll

        async def with_rights(**kwargs: Any) -> Any:
            points, nxt = await original(**kwargs)
            for p in points:
                p.payload["acl_users"] = ["alice"]
            return points, nxt

        qdrant.scroll = with_rights  # type: ignore[method-assign]
        answer = structured(await mcp.call("read_document", {"collection": "nc", "source": "a.md"}))
    assert answer["count"] == 5
    assert all("acl_users" not in r["payload"] for r in answer["results"])
    assert "alice" in str(qdrant.called("count")[0]["count_filter"].model_dump())


def test_only_whole_page_numbers_are_lifted() -> None:
    hit = {"id": 1, "payload": {"page_start": 3, "page_end": "4", "text": "x"}}
    assert lift_pages(hit) == {**hit, "page_start": 3}
    assert lift_pages({"id": 2, "payload": {"page_start": True}}) == {
        "id": 2, "payload": {"page_start": True}}
    assert lift_pages({"id": 3, "payload": None}) == {"id": 3, "payload": None}


async def test_search_hits_carry_the_page_range(mcp_client: Any, monkeypatch: Any) -> None:
    import httpx
    from test_operations import _Embeddings

    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        qdrant.payload = {"source": "a.md", "page_start": 7, "page_end": 8}
        monkeypatch.setattr(httpx, "AsyncClient", _Embeddings)
        hits = structured(await mcp.call(
            "search_collection_by_text", {"collection": "c", "query": "q", "with_payload": False}))
    assert hits["results"][0]["page_start"] == 7
    assert hits["results"][0]["page_end"] == 8
    assert hits["results"][0]["payload"] is None
    assert qdrant.called("query_points")[0]["with_payload"] is True
