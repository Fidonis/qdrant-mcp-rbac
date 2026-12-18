"""Documents given as text, against a real Qdrant.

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
from qdrant_client.models import Distance, VectorParams

from auth.jwt_builder import mint_service_token
from auth.models import OIDCClaims
from auth.oidc import OIDCValidator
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
    monkeypatch: pytest.MonkeyPatch, **settings: Any
) -> AsyncIterator[dict[str, Any]]:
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
