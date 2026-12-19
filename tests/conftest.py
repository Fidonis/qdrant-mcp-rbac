"""Shared fixtures: the whole ASGI app driven over MCP (JSON-RPC over HTTP).

The OIDC validation and the ACL mapping are replaced by fixed answers, and
Qdrant by :class:`FakeQdrant`, so a test exercises the middleware, the
FastMCP tools and the access checks exactly as a client reaches them.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

import mcp_app.tools
from auth.acl import AclResolver
from auth.models import CollectionAccess, OIDCClaims
from auth.oidc import OIDCValidator
from config import Settings
from mcp_app.server import create_app
from qdrant.meta import meta_point_id

# The test client's own class, kept before a test replaces httpx.AsyncClient
# for the embeddings endpoint.
_HTTP_CLIENT = httpx.AsyncClient

ADMIN_ROLE = "qdrant-admin"
ACL_COLLECTION = "_rbac_acl"
META_COLLECTION = "_collection_meta"


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "oidc_issuer_url": "https://idp.test/realms/papaia",
        "oidc_audience": "mcp-qdrant",
        "qdrant_url": "http://qdrant:6333",
        "qdrant_jwt_secret": "test-secret-for-qdrant-jwt-0123456789",
        "rbac_admin_role": ADMIN_ROLE,
        "rbac_acl_collection": ACL_COLLECTION,
        "embedding_meta_collection": META_COLLECTION,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


class FakeQdrant:
    """The calls the tools make on AsyncQdrantClient, answered from memory."""

    def __init__(self, collections: Iterable[str]) -> None:
        self.collections = list(collections)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # The payload of the one point searches and scrolls return.
        self.payload: dict[str, Any] = {"source": "a.md"}
        # The one document source list_documents returns.
        self.facet_value = "a.md"
        # Entries of the metadata collection per collection name (None: no
        # entry), and the entry of every other collection.
        self.meta: dict[str, dict[str, Any] | None] = {}
        self.default_meta: dict[str, Any] | None = {
            "embedding_model": "test-embed",
            "vector_dimension": 2,
        }

    def _record(self, name: str, **kwargs: Any) -> None:
        self.calls.append((name, kwargs))

    def called(self, name: str) -> list[dict[str, Any]]:
        return [kwargs for call, kwargs in self.calls if call == name]

    async def get_collections(self) -> Any:
        self._record("get_collections")
        return SimpleNamespace(collections=[SimpleNamespace(name=n) for n in self.collections])

    async def get_collection(self, collection_name: str) -> Any:
        self._record("get_collection", collection_name=collection_name)
        return SimpleNamespace(
            status="green",
            points_count=3,
            indexed_vectors_count=0,
            segments_count=1,
            config=None,
        )

    async def query_points(self, **kwargs: Any) -> Any:
        self._record("query_points", **kwargs)
        return SimpleNamespace(
            points=[SimpleNamespace(id=1, score=0.5, payload=dict(self.payload), version=0)]
        )

    async def scroll(self, **kwargs: Any) -> Any:
        self._record("scroll", **kwargs)
        return [SimpleNamespace(id=1, payload=dict(self.payload))], None

    async def facet(self, **kwargs: Any) -> Any:
        self._record("facet", **kwargs)
        return SimpleNamespace(hits=[SimpleNamespace(value=self.facet_value, count=2)])

    async def upsert(self, **kwargs: Any) -> Any:
        self._record("upsert", **kwargs)
        return SimpleNamespace(status="completed", operation_id=7)

    async def delete(self, **kwargs: Any) -> Any:
        self._record("delete", **kwargs)
        return SimpleNamespace(status="completed", operation_id=8)

    async def create_payload_index(self, **kwargs: Any) -> Any:
        self._record("create_payload_index", **kwargs)
        return None

    async def retrieve(self, **kwargs: Any) -> Any:
        # The embedding metadata of a collection (qdrant.meta.read_meta). An
        # entry of ``meta`` replaces the default entry of that collection.
        self._record("retrieve", **kwargs)
        points = []
        for point_id in kwargs["ids"]:
            name = self._meta_names().get(str(point_id))
            payload = self.meta.get(name, self.default_meta) if name else self.default_meta
            if payload is not None:
                points.append(SimpleNamespace(id=point_id, payload=dict(payload)))
        return points

    async def set_payload(self, **kwargs: Any) -> Any:
        self._record("set_payload", **kwargs)
        return SimpleNamespace(status="completed", operation_id=9)

    async def create_collection(self, **kwargs: Any) -> Any:
        self._record("create_collection", **kwargs)
        return True

    def _meta_names(self) -> dict[str, str]:
        return {meta_point_id(name): name for name in [*self.collections, *self.meta]}


class McpClient:
    """A minimal MCP client over the streamable HTTP transport of the app."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http
        self.session: str | None = None
        self._id = 0
        # Sent with every request, e.g. X-Papaia-Route-Class.
        self.extra_headers: dict[str, str] = {}

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            body["params"] = params
        response = await self.http.post("/mcp", json=body, headers=self._headers())
        assert response.status_code == 200, response.text
        session = response.headers.get("mcp-session-id")
        if session:
            self.session = session
        return _message(response, self._id)

    async def notify(self, method: str) -> None:
        body = {"jsonrpc": "2.0", "method": method}
        response = await self.http.post("/mcp", json=body, headers=self._headers())
        assert response.status_code in (200, 202), response.text

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": "Bearer test-token",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        headers.update(self.extra_headers)
        return headers

    async def initialize(self) -> None:
        await self.send(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "tests", "version": "0"},
            },
        )
        await self.notify("notifications/initialized")

    async def list_tools(self) -> list[dict[str, Any]]:
        message = await self.send("tools/list")
        tools: list[dict[str, Any]] = message["result"]["tools"]
        return tools

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        message = await self.send("tools/call", {"name": name, "arguments": arguments})
        result: dict[str, Any] = message["result"]
        return result


def _message(response: httpx.Response, request_id: int) -> dict[str, Any]:
    if response.headers.get("content-type", "").startswith("application/json"):
        message: dict[str, Any] = response.json()
        return message
    for line in response.text.splitlines():
        if line.startswith("data:"):
            data = json.loads(line[5:].strip())
            if isinstance(data, dict) and data.get("id") == request_id:
                return data
    raise AssertionError(f"no JSON-RPC response with id {request_id}")


def error_text(result: dict[str, Any]) -> str:
    assert result.get("isError") is True, result
    text: str = result["content"][0]["text"]
    return text


def structured(result: dict[str, Any]) -> dict[str, Any]:
    assert result.get("isError") is not True, result
    content: dict[str, Any] = result["structuredContent"]
    return content


Grants = dict[str, list[CollectionAccess]]


@pytest.fixture
def mcp_client(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    """``async with mcp_client(roles, grants, collections) as (client, qdrant)``.

    ``roles`` are the caller's realm roles, ``grants`` the ACL mapping
    (role -> grants) and ``collections`` the collections Qdrant holds.
    ``user`` and ``groups`` set the caller's ``preferred_username`` and
    groups, ``azp`` the calling client; ``settings`` overrides fields of
    :func:`make_settings`.
    """

    @asynccontextmanager
    async def connect(
        roles: Iterable[str] = (),
        grants: Grants | None = None,
        collections: Iterable[str] = (),
        *,
        user: str | None = None,
        groups: Iterable[str] = (),
        settings: dict[str, Any] | None = None,
        azp: str | None = None,
    ) -> AsyncIterator[tuple[McpClient, FakeQdrant]]:
        claims = OIDCClaims(
            sub="sub-test",
            azp=azp,
            preferred_username=user,
            realm_roles=list(roles),
            groups=list(groups),
        )
        monkeypatch.setattr(OIDCValidator, "validate", AsyncMock(return_value=claims))
        monkeypatch.setattr(AclResolver, "get_mapping", AsyncMock(return_value=grants or {}))
        monkeypatch.setattr(AclResolver, "ensure_collection", AsyncMock(return_value=None))
        qdrant = FakeQdrant(collections)

        @asynccontextmanager
        async def fake_client(url: str, jwt_token: str) -> AsyncIterator[FakeQdrant]:
            yield qdrant

        monkeypatch.setattr(mcp_app.tools, "qdrant_client", fake_client)
        app = create_app(make_settings(**(settings or {})))
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            _HTTP_CLIENT(transport=transport, base_url="http://testserver") as http,
        ):
            client = McpClient(http)
            await client.initialize()
            yield client, qdrant

    return connect
