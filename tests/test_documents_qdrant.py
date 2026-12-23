"""Documents given as text and personal collections, against a real Qdrant.

Runs only when ``QDRANT_URL`` and ``QDRANT_JWT_SECRET`` point at a Qdrant whose
``service.api_key`` is that secret and whose ``service.jwt_rbac`` is on (see
``test_identity_qdrant.py``). The OIDC validation and the embeddings endpoint
are replaced (bag-of-words vectors, ``fakes/embeddings.py``); the ACL, the
metadata and every point live in Qdrant.
"""
from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import ADMIN_ROLE, McpClient, error_text, make_settings, structured
from fakes.embeddings import Embeddings
from qdrant_client.models import (
    Distance,
    Document,
    FieldCondition,
    Filter,
    MatchValue,
    Modifier,
    SparseVectorParams,
    VectorParams,
)

from auth.jwt_builder import mint_service_token
from auth.models import OIDCClaims
from auth.oidc import OIDCValidator
from auth.personal import collection_for
from mcp_app.personal import MAX_METADATA_BYTES
from mcp_app.retrieval import SPARSE_MODEL, SPARSE_VECTOR
from mcp_app.server import create_app
from qdrant import meta as qmeta
from qdrant.client import qdrant_client

QDRANT_URL = os.environ.get("QDRANT_URL", "")
SECRET = os.environ.get("QDRANT_JWT_SECRET", "")
SIZE = 6

pytestmark = pytest.mark.skipif(
    not (QDRANT_URL and SECRET), reason="needs QDRANT_URL and QDRANT_JWT_SECRET"
)


class _Caller:
    def __init__(self) -> None:
        self.claims = OIDCClaims(sub="admin", realm_roles=[ADMIN_ROLE])

    def be(self, sub: str, roles: list[str]) -> None:
        self.claims = OIDCClaims(sub=sub, preferred_username=sub, realm_roles=roles)

    async def validate(self, _token: str) -> OIDCClaims:
        return self.claims


@asynccontextmanager
async def _world(
    monkeypatch: pytest.MonkeyPatch, route_class: str = "personal", **settings: Any
) -> AsyncIterator[dict[str, Any]]:
    # Stored text is compared as written here; the fence has tests of its own
    # (test_fence.py, test_personal_reads_are_fenced_and_need_their_class).
    settings = {"rbac_fence_results": False, **settings}
    run = uuid.uuid4().hex[:8]
    collection = f"it-docs-{run}"
    acl = f"_it_acl_{run}"
    meta = f"_it_meta_{run}"
    caller = _Caller()
    # Further collections a test creates, removed with the world.
    cleanup: set[str] = set()
    monkeypatch.setattr(OIDCValidator, "validate", AsyncMock(side_effect=caller.validate))
    config = make_settings(
        qdrant_url=QDRANT_URL, qdrant_jwt_secret=SECRET,
        rbac_acl_collection=acl, rbac_acl_cache_ttl=1,
        embedding_meta_collection=meta, **settings,
    )
    service = mint_service_token(SECRET, 300)
    async with qdrant_client(QDRANT_URL, service) as client:
        await client.create_collection(
            collection_name=collection,
            vectors_config=VectorParams(size=SIZE, distance=Distance.COSINE),
        )
        await qmeta.ensure_meta_collection(client, meta_collection=meta)
        await client.upsert(collection_name=meta, points=[qmeta.make_meta_point(
            collection, embedding_model="test-embed", vector_dimension=SIZE)])
    app = create_app(config)
    transport = httpx.ASGITransport(app=app)
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as http,
        ):
            mcp = McpClient(http)
            await mcp.initialize()
            mcp.extra_headers = {"X-Papaia-Route-Class": route_class}
            endpoint = Embeddings(size=SIZE).install(monkeypatch, queries=True)
            yield {"mcp": mcp, "caller": caller, "collection": collection, "acl": acl,
                   "meta": meta, "endpoint": endpoint, "cleanup": cleanup}
    finally:
        async with qdrant_client(QDRANT_URL, service) as client:
            for name in (collection, acl, meta, *cleanup):
                if await client.collection_exists(name):
                    await client.delete_collection(collection_name=name)


async def test_a_writer_writes_text_a_reader_finds_it(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch) as world:
        mcp, collection = world["mcp"], world["collection"]
        for role, access in (("writer", "rw"), ("reader", "r")):
            structured(await mcp.call("grant_access", {
                "role": role, "collection": collection, "access": access}))
        world["caller"].be("wanda", ["writer"])
        written = structured(await mcp.call("upsert_documents", {
            "collection": collection,
            "documents": [
                {"id": 1, "text": "alpha invoice invoice", "payload": {"source": "a.md"}},
                {"id": str(uuid.uuid4()), "text": "beta holiday", "payload": {"source": "b.md"}},
            ],
        }))
        world["caller"].be("rita", ["reader"])
        found = structured(await mcp.call("search_collection_by_text", {
            "collection": collection, "query": "invoice", "limit": 1}))
        refused = await mcp.call("upsert_documents", {
            "collection": collection, "documents": [{"id": 2, "text": "gamma"}]})
    assert written["count"] == 2
    assert written["data_class"] == "internal"
    (hit,) = found["results"]
    assert hit["payload"] == {"source": "a.md", "text": "alpha invoice invoice"}
    assert error_text(refused).startswith("forbidden: 'rw' access")


# ---------------------------------------------------------------------------
# Personal collections
# ---------------------------------------------------------------------------

PERSONAL = {"personal_embedding_model": "test-embed", "personal_chunk_size": 200,
            "personal_chunk_overlap": 40}
LONG = "\n\n".join(
    f"Paragraph {i}: alpha beta gamma, the invoice of month {i} is due." for i in range(30)
)


async def _count(world: dict[str, Any], collection: str, **match: Any) -> int:
    flt = Filter(must=[FieldCondition(key=k, match=MatchValue(value=v))
                       for k, v in match.items()])
    async with qdrant_client(QDRANT_URL, mint_service_token(SECRET, 60)) as client:
        if not await client.collection_exists(collection):
            return -1
        return (await client.count(collection, count_filter=flt, exact=True)).count


async def test_only_the_owner_finds_their_documents(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch, **PERSONAL) as world:
        mcp, caller, run = world["mcp"], world["caller"], world["collection"][-8:]
        alice, bob = f"alice-{run}", f"bob-{run}"
        mine = collection_for(alice)
        world["cleanup"].update({mine, collection_for(bob)})
        structured(await mcp.call("grant_access", {
            "role": "staff", "collection": world["collection"], "access": "rw"}))

        caller.be(alice, ["staff"])
        added = structured(await mcp.call("add_personal_document", {
            "text": LONG, "document_id": "long", "title": "Invoices"}))
        structured(await mcp.call("add_personal_document", {
            "text": "delta delta, a private note", "document_id": "note"}))
        caller.be(bob, ["staff"])
        structured(await mcp.call("add_personal_document", {"text": "invoice invoice of bob"}))

        caller.be(alice, ["staff"])
        own = structured(await mcp.call("search_personal_documents", {"query": "delta"}))
        listed = structured(await mcp.call("list_personal_documents", {}))
        exported = structured(await mcp.call("export_personal_documents", {}))
        mine_all = structured(await mcp.call("search_personal_documents", {
            "query": "invoice", "limit": 100}))
        caller.be(bob, ["staff"])
        bobs = structured(await mcp.call("search_personal_documents", {
            "query": "invoice delta", "limit": 100}))

        # The admin role and global manage: every generic way is closed.
        caller.be("root", [ADMIN_ROLE])
        collections = structured(await mcp.call("list_collections", {}))["collections"]
        refusals = [
            await mcp.call("search_collection", {"collection": mine, "vector": [1.0] * SIZE}),
            await mcp.call("scroll_collection", {"collection": mine}),
            await mcp.call("list_documents", {"collection": mine}),
            await mcp.call("grant_access", {"role": "x", "collection": mine, "access": "r"}),
        ]
        admin_own = structured(await mcp.call("list_personal_documents", {}))
    assert added["chunks"] > 3 and added["data_class"] == "personal"
    assert world["endpoint"].classes.count("personal") >= 4
    assert own["results"][0]["payload"]["document_id"] == "note"
    assert {d["document_id"] for d in listed["documents"]} == {"long", "note"}
    assert listed["data_class"] == "personal"
    texts = {d["document_id"]: d["text"] for d in exported["documents"]}
    assert texts == {"long": LONG, "note": "delta delta, a private note"}
    assert {hit["payload"]["document_id"] for hit in mine_all["results"]} == {"long", "note"}
    assert all("owner_sub" not in hit["payload"] for hit in mine_all["results"])
    assert {hit["payload"]["text"] for hit in bobs["results"]} == {"invoice invoice of bob"}
    assert not [name for name in collections if name.startswith("personal-")]
    for refusal in refusals:
        assert "is a personal collection" in error_text(refusal)
    assert admin_own["documents"] == []


async def test_replace_delete_export_and_erase(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch, **PERSONAL) as world:
        mcp, caller, run = world["mcp"], world["caller"], world["collection"][-8:]
        carol = f"carol-{run}"
        mine = collection_for(carol)
        world["cleanup"].add(mine)

        caller.be(carol, [])
        first = structured(await mcp.call("add_personal_document", {
            "text": LONG, "document_id": "doc"}))
        second = structured(await mcp.call("add_personal_document", {
            "text": "alpha, now short", "document_id": "doc"}))
        after_replace = await _count(world, mine, document_id="doc")
        structured(await mcp.call("add_personal_document", {"text": LONG, "document_id": "keep"}))
        deleted = structured(await mcp.call("delete_personal_document", {"document_id": "doc"}))
        after_delete = await _count(world, mine, document_id="doc")
        refused = await mcp.call("erase_personal_data", {"subject": carol})

        caller.be("root", [ADMIN_ROLE])
        exported = structured(await mcp.call("export_personal_data", {"subject": carol}))
        erased = structured(await mcp.call("erase_personal_data", {"subject": carol}))
        again = structured(await mcp.call("erase_personal_data", {"subject": carol}))
        async with qdrant_client(QDRANT_URL, mint_service_token(SECRET, 60)) as client:
            meta_left = await client.retrieve(world["meta"], ids=[qmeta.meta_point_id(mine)])
        caller.be(carol, [])
        empty = structured(await mcp.call("list_personal_documents", {}))
    assert first["chunks"] > 3 and second["chunks"] == 1
    assert after_replace == 1
    assert deleted == {"deleted": True, "points": 1}
    assert after_delete == 0
    assert error_text(refused).startswith("forbidden")
    assert [(d["document_id"], d["text"]) for d in exported["documents"]] == [("keep", LONG)]
    assert erased == {"erased": True, "points": first["chunks"]}
    assert again == {"erased": False, "points": 0}
    assert await _count(world, mine) == -1
    assert meta_left == []
    assert empty["documents"] == []


async def test_search_my_collections_finds_only_ones_own_personal_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _world(monkeypatch, **PERSONAL) as world:
        mcp, caller, run = world["mcp"], world["caller"], world["collection"][-8:]
        alice, bob = f"alice-{run}", f"bob-{run}"
        alices = collection_for(alice)
        world["cleanup"].update({alices, collection_for(bob)})
        for role, access in (("writer", "rw"), ("staff", "r")):
            structured(await mcp.call("grant_access", {
                "role": role, "collection": world["collection"], "access": access}))
        caller.be("wanda", ["writer"])
        structured(await mcp.call("upsert_documents", {
            "collection": world["collection"],
            "documents": [{"id": 1, "text": "zeta shared handbook"}],
        }))
        caller.be(alice, ["staff"])
        structured(await mcp.call("add_personal_document", {
            "text": "zeta zeta, the private note of alice", "document_id": "a1"}))
        caller.be(bob, ["staff"])
        structured(await mcp.call("add_personal_document", {
            "text": "zeta of bob", "document_id": "b1"}))

        query = {"query": "zeta note", "limit": 50}
        caller.be(alice, ["staff"])
        as_alice = structured(await mcp.call("search_my_collections", query))
        caller.be(bob, ["staff"])
        as_bob = structured(await mcp.call("search_my_collections", query))
        caller.be("root", [ADMIN_ROLE])
        as_admin = structured(await mcp.call("search_my_collections", query))
        named = await mcp.call("search_my_collections", {**query, "collections": [alices]})

    def texts(answer: dict[str, Any], personal: bool) -> set[str]:
        return {hit["payload"]["text"] for hit in answer["results"]
                if bool(hit.get("personal")) is personal}

    assert texts(as_alice, True) == {"zeta zeta, the private note of alice"}
    assert texts(as_alice, False) == {"zeta shared handbook"}
    assert as_alice["collections"] == [alices, world["collection"]]
    assert texts(as_bob, True) == {"zeta of bob"}
    assert texts(as_admin, True) == set()
    assert texts(as_admin, False) == {"zeta shared handbook"}
    assert alices not in as_bob["collections"] + as_admin["collections"]
    for answer in (as_alice, as_bob, as_admin):
        assert all("owner_sub" not in hit["payload"] for hit in answer["results"])
        assert answer["skipped"] == []
    assert "is a personal collection" in error_text(named)
async def test_personal_reads_are_fenced_and_need_their_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _world(monkeypatch, route_class="internal", rbac_fence_results=True,
                      **PERSONAL) as world:
        mcp, caller, run = world["mcp"], world["caller"], world["collection"][-8:]
        carol = f"carol-{run}"
        world["cleanup"].add(collection_for(carol))
        caller.be(carol, ["staff"])
        # Writing needs no route class: nothing stored goes back to the model.
        structured(await mcp.call("add_personal_document", {"text": "epsilon note"}))
        refused = await mcp.call("search_personal_documents", {"query": "epsilon"})
        mcp.extra_headers = {"X-Papaia-Route-Class": "personal"}
        found = structured(await mcp.call("search_personal_documents", {"query": "epsilon"}))
        caller.be("admin", [ADMIN_ROLE])
        reclassed = await mcp.call("set_collection_class", {
            "collection": collection_for(carol), "data_class": "public"})
    assert error_text(refused).startswith(
        f"class_exceeded: collection '{collection_for(carol)}' holds data of class 'personal'"
    )
    marker = found["fence"]["marker"]
    assert found["results"][0]["payload"]["text"] == f"<{marker}>\nepsilon note\n</{marker}>"
    assert error_text(reclassed).startswith("forbidden: '" + collection_for(carol))


async def test_documents_of_a_hybrid_collection_get_the_keyword_vector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _world(monkeypatch) as world:
        mcp = world["mcp"]
        hybrid = f"{world['collection']}-hybrid"
        world["cleanup"].add(hybrid)
        async with qdrant_client(QDRANT_URL, mint_service_token(SECRET, 60)) as client:
            await client.create_collection(
                collection_name=hybrid,
                vectors_config=VectorParams(size=SIZE, distance=Distance.COSINE),
                sparse_vectors_config={SPARSE_VECTOR: SparseVectorParams(modifier=Modifier.IDF)},
            )
            await client.upsert(collection_name=world["meta"], wait=True, points=[
                qmeta.make_meta_point(hybrid, embedding_model="test-embed",
                                      vector_dimension=SIZE)])
        # Written and written again: neither loses the keyword vector.
        for text in ("alpha first version", "beta AB4711X replaced"):
            structured(await mcp.call("upsert_documents", {
                "collection": hybrid, "documents": [{"id": 1, "text": text}]}))
        async with qdrant_client(QDRANT_URL, mint_service_token(SECRET, 60)) as client:
            found = await client.query_points(
                collection_name=hybrid, using=SPARSE_VECTOR, limit=5,
                query=Document(text="AB4711X", model=SPARSE_MODEL))
    assert [point.id for point in found.points] == [1]


async def test_a_long_personal_document_is_written_in_batches_and_metadata_is_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _world(monkeypatch, **PERSONAL) as world:
        mcp, caller = world["mcp"], world["caller"]
        carol = f"carol-{world['collection'][-8:]}"
        world["cleanup"].add(collection_for(carol))
        caller.be(carol, [])
        refused = await mcp.call("add_personal_document", {
            "text": "alpha", "metadata": {"k": "x" * MAX_METADATA_BYTES}})
        long = "alpha beta gamma " * 1500
        for text in (long, "delta " * 40):
            added = structured(await mcp.call("add_personal_document", {
                "text": text, "document_id": "long", "metadata": {"k": "v" * 1000}}))
            kept = await _count(world, collection_for(carol), document_id="long")
            assert kept == added["chunks"]
    assert error_text(refused).startswith("invalid_input: metadata")
