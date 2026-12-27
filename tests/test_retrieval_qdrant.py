"""Hybrid, keyword, paged and multi-collection reads against a real Qdrant.

Runs only when ``QDRANT_URL`` and ``QDRANT_JWT_SECRET`` point at a Qdrant
(1.15.2 or later, for the BM25 inference on the server) whose
``service.api_key`` is that secret and whose ``service.jwt_rbac`` is on, as in
test_identity_qdrant.py. The OIDC validation and the embeddings endpoint are
replaced; grants, filters, the fusion and the full-text match are Qdrant's.
"""
from __future__ import annotations

import os
import types
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import ADMIN_ROLE, McpClient, error_text, make_settings, structured
from fakes.endpoints import Endpoints
from qdrant_client.models import (
    Distance,
    Document,
    Modifier,
    PointStruct,
    SparseVectorParams,
    VectorParams,
)

import mcp_app.tools
from auth.jwt_builder import mint_service_token
from auth.models import OIDCClaims
from auth.oidc import OIDCValidator
from mcp_app.retrieval import SPARSE_MODEL, SPARSE_VECTOR
from mcp_app.server import create_app
from qdrant import meta as qmeta
from qdrant.client import qdrant_client

QDRANT_URL = os.environ.get("QDRANT_URL", "")
SECRET = os.environ.get("QDRANT_JWT_SECRET", "")

pytestmark = pytest.mark.skipif(
    not (QDRANT_URL and SECRET), reason="needs QDRANT_URL and QDRANT_JWT_SECRET"
)

ARTICLE = "AB-4711-X"
# (id, dense vector, text, rights, chunk_index, pages). The query embeds to
# [1, 0]; the chunk with the article number points the other way, so only the
# BM25 ranking brings it up.
CHUNKS: list[tuple[int, list[float], str, dict[str, Any], int, tuple[int, int]]] = [
    (1, [1.0, 0.0], "Allgemeine Lieferbedingungen", {"acl_users": ["alice", "bob"]}, 0, (1, 1)),
    (2, [0.9, 0.1], "Preise und Zahlung", {"acl_users": ["alice", "bob"]}, 1, (1, 2)),
    (3, [0.0, 1.0], f"Schraube {ARTICLE} verzinkt", {"acl_users": ["alice"]}, 2, (2, 3)),
    (4, [0.8, 0.2], "Gewährleistung", {"acl_users": ["alice", "bob"]}, 3, (3, 3)),
]


class _Caller:
    def __init__(self) -> None:
        self.claims = OIDCClaims(sub="admin", realm_roles=[ADMIN_ROLE])

    def be(self, user: str, roles: list[str]) -> None:
        self.claims = OIDCClaims(sub=user, preferred_username=user, realm_roles=roles)

    async def validate(self, _token: str) -> OIDCClaims:
        return self.claims


@asynccontextmanager
async def _world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    run = uuid.uuid4().hex[:8]
    hybrid, plain = f"it-hy-{run}", f"it-pl-{run}"
    acl, meta = f"_it_acl_{run}", f"_it_meta_{run}"
    caller = _Caller()
    monkeypatch.setattr(OIDCValidator, "validate", AsyncMock(side_effect=caller.validate))
    # The embeddings endpoint is answered in-process; Qdrant is reached for real,
    # so only the module of the tools sees the replaced client.
    endpoints = Endpoints()
    endpoints.embedding = [1.0, 0.0]
    fake_httpx = types.SimpleNamespace(**vars(httpx))
    fake_httpx.AsyncClient = endpoints.client
    monkeypatch.setattr(mcp_app.tools, "httpx", fake_httpx)
    settings = make_settings(
        qdrant_url=QDRANT_URL, qdrant_jwt_secret=SECRET,
        rbac_acl_collection=acl, embedding_meta_collection=meta, rbac_acl_cache_ttl=1,
        rbac_identity_collections="it-hy-*",
    )
    service = mint_service_token(SECRET, 300)
    async with qdrant_client(QDRANT_URL, service) as client:
        await client.create_collection(
            collection_name=hybrid,
            vectors_config=VectorParams(size=2, distance=Distance.COSINE),
            sparse_vectors_config={SPARSE_VECTOR: SparseVectorParams(modifier=Modifier.IDF)},
        )
        await client.create_collection(
            collection_name=plain, vectors_config=VectorParams(size=2, distance=Distance.COSINE)
        )
        points = []
        for pid, dense, text, rights, index, (first, last) in CHUNKS:
            payload = {"source": "agb.pdf", "text": text, "chunk_index": index,
                       "page_start": first, "page_end": last,
                       "section": "AGB" if index < 2 else "AGB > Ware", **rights}
            points.append(PointStruct(id=pid, payload=payload, vector={
                "": dense, SPARSE_VECTOR: Document(text=text, model=SPARSE_MODEL)}))
        await client.upsert(collection_name=hybrid, points=points, wait=True)
        await client.upsert(collection_name=plain, wait=True, points=[
            PointStruct(id=pid, vector=dense, payload={"source": "p.md", "text": text})
            for pid, dense, text, *_ in CHUNKS
        ])
        await qmeta.ensure_meta_collection(client, meta_collection=meta)
        await client.upsert(collection_name=meta, wait=True, points=[
            qmeta.make_meta_point(name, embedding_model="test-embed", vector_dimension=2)
            for name in (hybrid, plain)
        ])
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app)
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as http,
        ):
            mcp = McpClient(http)
            await mcp.initialize()
            for collection in (hybrid, plain):
                structured(await mcp.call(
                    "grant_access", {"role": "team", "collection": collection, "access": "r"}))
            yield {"mcp": mcp, "caller": caller, "hybrid": hybrid, "plain": plain}
    finally:
        async with qdrant_client(QDRANT_URL, service) as client:
            for name in (hybrid, plain, acl, meta):
                await client.delete_collection(collection_name=name)


async def test_hybrid_finds_the_article_number_only_for_who_may_read_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _world(monkeypatch) as world:
        mcp, hybrid = world["mcp"], world["hybrid"]
        world["caller"].be("alice", ["team"])
        alice = structured(await mcp.call(
            "search_collection_by_text", {"collection": hybrid, "query": ARTICLE, "limit": 1}))
        world["caller"].be("bob", ["team"])
        bob = structured(await mcp.call(
            "search_collection_by_text", {"collection": hybrid, "query": ARTICLE, "limit": 4}))
    assert [hit["id"] for hit in alice["results"]] == [3]
    assert (alice["results"][0]["page_start"], alice["results"][0]["page_end"]) == (2, 3)
    assert "acl_users" not in alice["results"][0]["payload"]
    assert 3 not in {hit["id"] for hit in bob["results"]}
    assert bob["count"] == 3


async def test_keyword_search_under_the_identity_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch) as world:
        mcp, hybrid = world["mcp"], world["hybrid"]
        world["caller"].be("bob", ["team"])
        bob = structured(await mcp.call(
            "search_collection_by_keyword", {"collection": hybrid, "query": ARTICLE}))
        world["caller"].be("alice", ["team"])
        alice = structured(await mcp.call(
            "search_collection_by_keyword", {"collection": hybrid, "query": ARTICLE}))
        world["caller"].be("admin", [ADMIN_ROLE])
        admin = structured(await mcp.call(
            "search_collection_by_keyword", {"collection": hybrid, "query": f"verzinkt {ARTICLE}"}))
        service = mint_service_token(SECRET, 60)
        async with qdrant_client(QDRANT_URL, service) as client:
            schema = (await client.get_collection(hybrid)).payload_schema
    assert bob["count"] == 0
    assert [hit["id"] for hit in alice["results"]] == [3]
    # The admin's search created the full-text index: words in any order.
    assert schema["text"].data_type.value == "text"
    assert [hit["id"] for hit in admin["results"]] == [3]


async def test_read_document_pages_through_the_readable_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _world(monkeypatch) as world:
        mcp, hybrid = world["mcp"], world["hybrid"]
        world["caller"].be("bob", ["team"])
        first = structured(await mcp.call(
            "read_document", {"collection": hybrid, "source": "agb.pdf", "limit": 2}))
        second = structured(await mcp.call(
            "read_document",
            {"collection": hybrid, "source": "agb.pdf", "offset": 2, "limit": 2}))
        world["caller"].be("eve", ["nobody"])
        refused = await mcp.call("read_document", {"collection": hybrid, "source": "agb.pdf"})
    assert [r["payload"]["chunk_index"] for r in first["results"]] == [0, 1]
    assert (first["total_chunks"], first["next_offset"]) == (3, 2)
    # Chunk 2 is alice's only.
    assert [r["payload"]["chunk_index"] for r in second["results"]] == [3]
    assert second["next_offset"] is None
    assert error_text(refused).startswith("forbidden")


async def test_my_collections_search_both_with_their_own_rights(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _world(monkeypatch) as world:
        mcp = world["mcp"]
        world["caller"].be("bob", ["team"])
        bob = structured(await mcp.call(
            "search_my_collections", {"query": ARTICLE, "limit": 20}))
    assert sorted(bob["collections"]) == sorted([world["hybrid"], world["plain"]])
    seen = {(hit["collection"], hit["id"]) for hit in bob["results"]}
    assert (world["hybrid"], 3) not in seen
    assert (world["plain"], 3) in seen
    assert bob["count"] == 7


async def test_quotes_and_outline_stop_at_what_the_person_may_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quotes = [f"Schraube {ARTICLE} verzinkt", "Preise und Zahlung", "Preise ohne Zahlung"]
    async with _world(monkeypatch) as world:
        mcp = world["mcp"]
        where = {"collection": world["hybrid"], "source": "agb.pdf"}
        world["caller"].be("alice", ["team"])
        alice = structured(await mcp.call("check_quotes", {**where, "quotes": quotes}))
        alice_outline = structured(await mcp.call("outline_document", where))
        world["caller"].be("bob", ["team"])
        bob = structured(await mcp.call("check_quotes", {**where, "quotes": quotes}))
        bob_outline = structured(await mcp.call("outline_document", where))
    assert [r["status"] for r in alice["results"]] == ["found", "found", "not_found"]
    assert alice["results"][0] == {
        "status": "found", "chunk_index": 2, "page_start": 2, "page_end": 3}
    # Chunk 2 is alice's only: bob learns nothing about it, not even that it exists.
    assert [r["status"] for r in bob["results"]] == ["not_found", "found", "not_found"]
    def headings(outline: dict[str, Any]) -> list[tuple[str, int]]:
        # Line 1 of a fenced heading is the heading itself.
        return [(e["payload"]["section"].splitlines()[1], e["chunks"]) for e in outline["results"]]

    assert headings(alice_outline) == [("AGB", 2), ("AGB > Ware", 2)]
    assert headings(bob_outline) == [("AGB", 2), ("AGB > Ware", 1)]


async def test_a_phrase_needs_the_words_side_by_side(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch) as world:
        mcp, hybrid = world["mcp"], world["hybrid"]

        async def search(query: str, phrase: bool) -> dict[str, Any]:
            return await mcp.call("search_collection_by_keyword", {  # type: ignore[no-any-return]
                "collection": hybrid, "query": query, "phrase": phrase})

        world["caller"].be("bob", ["team"])
        early = await search("Preise und", True)
        world["caller"].be("admin", [ADMIN_ROLE])
        structured(await search("anything", False))  # creates the index
        world["caller"].be("bob", ["team"])
        together = structured(await search("preise und", True))
        apart = structured(await search("Preise Zahlung", True))
        words = structured(await search("Zahlung Preise", False))
        hidden = structured(await search(ARTICLE, True))
    assert error_text(early).startswith("phrase_not_supported")
    assert [hit["id"] for hit in together["results"]] == [2]
    assert apart["count"] == 0
    assert [hit["id"] for hit in words["results"]] == [2]
    assert hidden["count"] == 0
