"""Identity filter against a real Qdrant: real grants, filters and indexes.

Runs only when ``QDRANT_URL`` and ``QDRANT_JWT_SECRET`` point at a Qdrant whose
``service.api_key`` is that secret and whose ``service.jwt_rbac`` is on, e.g.::

    docker run -p 6333:6333 -e QDRANT__SERVICE__API_KEY=<secret> \\
        -e QDRANT__SERVICE__JWT_RBAC=true qdrant/qdrant:v1.18.1

Only the OIDC validation is replaced; the ACL lives in Qdrant and every tool
call reaches Qdrant as it would in production.
"""
from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import ADMIN_ROLE, McpClient, error_text, make_settings, structured
from qdrant_client.models import Distance, VectorParams

from auth.jwt_builder import mint_service_token
from auth.models import OIDCClaims
from auth.oidc import OIDCValidator
from mcp_app.server import create_app
from qdrant.client import qdrant_client

QDRANT_URL = os.environ.get("QDRANT_URL", "")
SECRET = os.environ.get("QDRANT_JWT_SECRET", "")

pytestmark = pytest.mark.skipif(
    not (QDRANT_URL and SECRET), reason="needs QDRANT_URL and QDRANT_JWT_SECRET"
)

POINTS: list[tuple[str, dict[str, Any]]] = [
    ("a.md", {"acl_users": ["alice"]}),
    ("b.md", {"acl_groups": ["/team"]}),
    ("c.md", {"acl_users": ["bob"], "acl_groups": ["/gf"]}),
    ("d.md", {}),
    ("e.md", {"acl_groups": ["svc-backup"]}),
    ("f.md", {"acl_groups": ["/team"], "acl_tags": ["public"]}),
]
ALL = {source for source, _ in POINTS}


class _Caller:
    """The claims the replaced OIDC validation answers with."""

    def __init__(self) -> None:
        self.claims = OIDCClaims(sub="admin", realm_roles=[ADMIN_ROLE])

    def be(self, user: str | None, roles: list[str], groups: Sequence[str] = ()) -> None:
        self.claims = OIDCClaims(
            sub=user or "anonymous", preferred_username=user,
            realm_roles=roles, groups=list(groups),
        )

    async def validate(self, _token: str) -> OIDCClaims:
        return self.claims


@asynccontextmanager
async def _world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    run = uuid.uuid4().hex[:8]
    collection = f"it-nc-{run}"
    plain = f"it-plain-{run}"
    acl = f"_it_acl_{run}"
    caller = _Caller()
    monkeypatch.setattr(OIDCValidator, "validate", AsyncMock(side_effect=caller.validate))
    settings = make_settings(
        qdrant_url=QDRANT_URL, qdrant_jwt_secret=SECRET,
        rbac_acl_collection=acl, rbac_acl_cache_ttl=1,
        rbac_identity_collections="it-nc-*",
        rbac_identity_group_denylist="svc-*",
    )
    service = mint_service_token(SECRET, 300)
    async with qdrant_client(QDRANT_URL, service) as client:
        for name in (collection, plain):
            await client.create_collection(
                collection_name=name,
                vectors_config=VectorParams(size=2, distance=Distance.COSINE),
            )
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app)
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as http,
        ):
            mcp = McpClient(http)
            await mcp.initialize()
            yield {"mcp": mcp, "caller": caller, "collection": collection,
                   "plain": plain, "acl": acl}
    finally:
        async with qdrant_client(QDRANT_URL, service) as client:
            for name in (collection, plain, acl):
                await client.delete_collection(collection_name=name)


async def _seed(world: dict[str, Any]) -> None:
    mcp, collection = world["mcp"], world["collection"]
    points = [
        {"id": i + 1, "vector": [1.0, 0.1 * i], "payload": {"source": source, **rights}}
        for i, (source, rights) in enumerate(POINTS)
    ]
    for name in (collection, world["plain"]):
        structured(await mcp.call("upsert_points", {"collection": name, "points": points}))
    grants: list[dict[str, Any]] = [
        {"role": "team", "collection": collection, "access": "r"},
        {"role": "writer", "collection": collection, "access": "rw"},
        # Unrestricted second grant: under a most-permissive merge it would
        # lift every restriction of the first.
        {"role": "extra", "collection": collection, "access": "r",
         "doc_policy": {"default": "allow", "conditions": []}},
        {"role": "tagged", "collection": collection, "access": "r",
         "doc_policy": {"default": "deny", "conditions": [
             {"field": "acl_tags", "mode": "allow", "values": ["public"]}]}},
        {"role": "team", "collection": world["plain"], "access": "r"},
    ]
    for grant in grants:
        structured(await mcp.call("grant_access", grant))


async def _sources(world: dict[str, Any], collection: str | None = None) -> dict[str, set[str]]:
    """What the current caller sees through each read tool."""
    mcp, name = world["mcp"], collection or world["collection"]
    search = structured(await mcp.call(
        "search_collection", {"collection": name, "vector": [1.0, 0.0], "limit": 100}))
    scroll = structured(await mcp.call(
        "scroll_collection", {"collection": name, "limit": 100}))
    docs = structured(await mcp.call("list_documents", {"collection": name}))
    seen = {
        "search": {p["payload"]["source"] for p in search["results"]},
        "scroll": {p["payload"]["source"] for p in scroll["results"]},
        "documents": {d["source"] for d in docs["documents"]},
    }
    payload_keys = {k for p in search["results"] + scroll["results"] for k in p["payload"]}
    seen["payload_keys"] = payload_keys
    return seen


def _assert_sees(seen: dict[str, set[str]], expected: set[str]) -> None:
    assert seen["search"] == expected
    assert seen["scroll"] == expected
    assert seen["documents"] == expected


CASES: list[tuple[str, str | None, list[str], list[str], set[str]]] = [
    ("listed by name", "alice", ["team"], [], {"a.md"}),
    ("listed by name and by group", "bob", ["team"], ["/team"], {"b.md", "c.md", "f.md"}),
    ("second unrestricted grant", "carol", ["team", "extra"], [], set()),
    ("denied group never counts", "dave", ["team", "extra"], ["/gf", "svc-backup"], {"c.md"}),
    ("doc_policy and identity both apply", "erin", ["tagged"], ["/team"], {"f.md"}),
    ("no identity at all", None, ["team"], [], set()),
]


@pytest.mark.parametrize(("case", "user", "roles", "groups", "expected"), CASES)
async def test_each_caller_sees_exactly_their_points(
    monkeypatch: pytest.MonkeyPatch, case: str, user: str | None, roles: list[str],
    groups: list[str], expected: set[str],
) -> None:
    async with _world(monkeypatch) as world:
        await _seed(world)
        world["caller"].be(user, roles, groups)
        seen = await _sources(world)
    _assert_sees(seen, expected)
    assert not seen["payload_keys"] & {"acl_users", "acl_groups"}, case


async def test_global_manage_and_plain_collections_are_unfiltered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _world(monkeypatch) as world:
        await _seed(world)
        admin = await _sources(world)
        world["caller"].be("alice", ["team"])
        plain = await _sources(world, world["plain"])
    _assert_sees(admin, ALL)
    assert {"acl_users", "acl_groups"} <= admin["payload_keys"]
    _assert_sees(plain, ALL)


async def test_rights_fields_are_indexed_and_guarded(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch) as world:
        await _guarded(world)


async def _guarded(world: dict[str, Any]) -> None:
    await _seed(world)
    mcp, collection = world["mcp"], world["collection"]
    world["caller"].be("alice", ["writer"])
    await _sources(world)
    info = structured(await mcp.call("get_collection_info", {"collection": collection}))
    flt = {"must": [{"key": "acl_users", "match": {"value": "bob"}}]}
    refused = await mcp.call("scroll_collection", {"collection": collection,
                                                   "query_filter": flt})
    write = await mcp.call("upsert_points", {"collection": collection, "points": [
        {"id": 99, "vector": [1.0, 0.0], "payload": {"acl_users": ["alice"]}}]})
    assert "invalid_input: query_filter" in error_text(refused)
    assert error_text(write).startswith("forbidden")
    service = mint_service_token(SECRET, 60)
    async with qdrant_client(QDRANT_URL, service) as client:
        described = await client.get_collection(collection)
        stored, _ = await client.scroll(collection_name=world["acl"], limit=100,
                                        with_payload=True)
    schema = described.payload_schema
    assert schema["acl_users"].data_type.value == "keyword"
    assert schema["acl_groups"].data_type.value == "keyword"
    assert info  # the caller may still read the collection's metadata
    for point in stored:
        payload: Any = point.payload
        if payload["collection"] == collection:
            assert payload["doc_policy"]["identity_filter"] == "v1"
        else:
            assert payload["doc_policy"] is None

