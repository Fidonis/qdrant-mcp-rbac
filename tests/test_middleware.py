"""The auth middleware in front of the tools: who is admitted, and what a
person without any grant gets from the tools."""
from __future__ import annotations

from typing import Any

import httpx
from conftest import error_text, make_settings, structured

from auth.models import CollectionAccess
from mcp_app.server import create_app


async def test_request_without_bearer_is_refused() -> None:
    app = create_app(make_settings())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        response = await http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert response.status_code == 401
    assert response.json() == {"error": "missing_bearer_token"}


async def test_health_needs_no_token() -> None:
    app = create_app(make_settings())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        response = await http.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_person_without_grants_is_admitted_and_refused_per_tool(mcp_client: Any) -> None:
    grants = {"finance-team": [CollectionAccess(collection="finance", access="r")]}
    async with mcp_client(roles=["staff"], grants=grants, collections=["finance"]) as (mcp, qdrant):
        assert structured(await mcp.call("list_collections", {})) == {"collections": []}
        text = error_text(await mcp.call("get_collection_info", {"collection": "finance"}))
        assert text.startswith("forbidden:")
        text = error_text(await mcp.call("list_acl", {}))
        assert text.startswith("forbidden:")
    assert qdrant.calls == []


async def test_person_with_a_grant_reads_the_granted_collection(mcp_client: Any) -> None:
    grants = {"finance-team": [CollectionAccess(collection="finance", access="r")]}
    async with mcp_client(
        roles=["finance-team"], grants=grants, collections=["finance", "hr"]
    ) as (mcp, qdrant):
        assert structured(await mcp.call("list_collections", {})) == {"collections": ["finance"]}
        info = structured(await mcp.call("get_collection_info", {"collection": "finance"}))
        assert info["points_count"] == 3
        text = error_text(await mcp.call("get_collection_info", {"collection": "hr"}))
        assert text.startswith("forbidden:")
    assert [c["collection_name"] for c in qdrant.called("get_collection")] == ["finance"]
