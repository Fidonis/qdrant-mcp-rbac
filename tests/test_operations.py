"""The tools as the catalog declares them: names, input schemas, effects, the
twelve tools of 0.4 with unchanged parameters, and the input check before
anything reaches Qdrant."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Self

import httpx
import pytest
from conftest import ADMIN_ROLE, error_text, structured

from auth.models import CollectionAccess, DocPolicy
from mcp_app.operations import OPERATIONS

DECLARATION = Path(__file__).resolve().parent.parent / "src" / "mcp_app" / "operations.json"

# The tools of 0.4.x and their parameters (required ones marked), which 0.5.0 keeps.
TOOLS_04: dict[str, dict[str, bool]] = {
    "list_collections": {},
    "get_collection_info": {"collection": True},
    "search_collection": {
        "collection": True, "vector": True, "limit": False, "query_filter": False,
        "with_payload": False,
    },
    "search_collection_by_text": {
        "collection": True, "query": True, "limit": False, "query_filter": False,
        "with_payload": False,
    },
    "scroll_collection": {
        "collection": True, "limit": False, "offset": False, "query_filter": False,
        "with_payload": False,
    },
    "list_documents": {"collection": True, "limit": False, "query_filter": False},
    "upsert_points": {"collection": True, "points": True},
    "delete_points": {"collection": True, "point_ids": True},
    "list_acl": {"role": False},
    "grant_access": {"role": True, "collection": True, "access": True, "doc_policy": False},
    "revoke_access": {"role": True, "collection": True},
    "refresh_acl": {},
}
STANDARD = {"describe_access", "check_access"}
# Tools added in 0.7.0 that take text and embed it on the server, and the
# personal collections.
TOOLS_TEXT: dict[str, dict[str, bool]] = {
    "upsert_documents": {"collection": True, "documents": True},
    "add_personal_document": {
        "text": False, "file": False, "document_id": False, "title": False, "metadata": False,
    },
    "list_personal_documents": {"limit": False, "offset": False},
    "search_personal_documents": {"query": True, "limit": False},
    "export_personal_documents": {"limit": False, "offset": False},
    "delete_personal_document": {"document_id": True},
    "export_personal_data": {"subject": True, "limit": False, "offset": False},
    "erase_personal_data": {"subject": True},
}
# Read tools added in 0.7.0.
TOOLS_07: dict[str, dict[str, bool]] = {
    "read_document": {"collection": True, "source": True, "offset": False, "limit": False},
    "search_my_collections": {"query": True, "limit": False, "collections": False},
    "search_collection_by_keyword": {
        "collection": True, "query": True, "limit": False, "offset": False,
        "query_filter": False, "with_payload": False,
    },
}
# Read tools added in 0.8.0.
TOOLS_08: dict[str, dict[str, bool]] = {
    "outline_document": {"collection": True, "source": True},
    "check_quotes": {"collection": True, "source": True, "quotes": True},
}
# Optional parameters added in 0.8.0; the operation then has version 2.
ADDED_PARAMETERS: dict[str, set[str]] = {
    "search_collection_by_text": {"mode", "rerank", "max_per_document"},
    "search_my_collections": {"max_per_document"},
    "search_collection_by_keyword": {"phrase"},
}
# Added in 0.7.0 (with the data class).
ADDED_06 = {"set_collection_class"}
# Read tools added in 0.9.0.
TOOLS_09: dict[str, dict[str, bool]] = {"list_my_collections": {}}


@pytest.fixture
async def tools(mcp_client: Any) -> dict[str, dict[str, Any]]:
    async with mcp_client([ADMIN_ROLE]) as (mcp, _):
        listed = await mcp.list_tools()
    return {tool["name"]: tool for tool in listed}


def test_declaration_names_every_tool_once() -> None:
    data = json.loads(DECLARATION.read_text(encoding="utf-8"))
    assert data["entry"] == "qdrant.collections"
    assert data["audience"] == "mcp-qdrant"
    names = [op["name"] for op in data["operations"]]
    added = [TOOLS_07, TOOLS_TEXT, TOOLS_08, TOOLS_09]
    assert len(names) == len(set(names)) == 15 + sum(map(len, added))
    assert set(names) == set(TOOLS_04) | STANDARD | ADDED_06 | set().union(*added)


async def test_tools_list_reports_exactly_the_declared_operations(
    tools: dict[str, Any],
) -> None:
    assert sorted(tools) == sorted(OPERATIONS)


async def test_input_schemas_are_the_declared_ones(tools: dict[str, Any]) -> None:
    for name, operation in OPERATIONS.items():
        assert tools[name]["inputSchema"] == operation.input_schema, name
        assert tools[name]["outputSchema"] == operation.output_schema == {"type": "object"}, name


async def test_annotations_follow_effect_and_retry(tools: dict[str, Any]) -> None:
    for name, operation in OPERATIONS.items():
        hints = tools[name]["annotations"]
        assert hints["readOnlyHint"] is (operation.effect in ("read", "check")), name
        assert hints["destructiveHint"] is (operation.effect == "delete"), name
        assert hints["idempotentHint"] is (operation.retry in ("safe", "idempotent")), name
    assert OPERATIONS["delete_points"].effect == "delete"
    assert OPERATIONS["revoke_access"].effect == "delete"
    assert OPERATIONS["check_access"].effect == "check"
    assert OPERATIONS["describe_access"].effect == "read"


async def test_tools_of_04_keep_their_parameters(tools: dict[str, Any]) -> None:
    for name, parameters in {
        **TOOLS_04, **TOOLS_07, **TOOLS_TEXT, **TOOLS_08, **TOOLS_09
    }.items():
        schema = tools[name]["inputSchema"]
        added = ADDED_PARAMETERS.get(name, set())
        assert set(schema.get("properties", {})) == set(parameters) | added, name
        assert OPERATIONS[name].version == (2 if added else 1), name
        required = {p for p, needed in parameters.items() if needed}
        assert set(schema.get("required", [])) == required, name
        assert schema["additionalProperties"] is False, name


async def test_standard_operations_schemas(tools: dict[str, Any]) -> None:
    schema = tools["check_access"]["inputSchema"]
    assert schema["required"] == ["resources", "right"]
    resources = schema["properties"]["resources"]
    assert (resources["minItems"], resources["maxItems"]) == (1, 100)
    assert resources["items"]["properties"]["type"] == {"enum": ["collection", "acl_grant"]}
    assert schema["properties"]["right"] == {"enum": ["read", "write", "delete"]}
    assert tools["describe_access"]["inputSchema"] == {
        "type": "object", "additionalProperties": False, "properties": {}
    }


# ---------------------------------------------------------------------------
# Input checks before anything reaches Qdrant
# ---------------------------------------------------------------------------

SECRET = "confidential-value"


@pytest.mark.parametrize(
    ("name", "arguments", "refusal"),
    [
        ("list_collections", {"unknown": SECRET}, "arguments: additionalProperties"),
        ("get_collection_info", {}, "arguments: required"),
        ("get_collection_info", {"collection": ""}, "collection: minLength"),
        ("get_collection_info", {"collection": SECRET * 20}, "collection: maxLength"),
        ("search_collection", {"collection": "c", "vector": []}, "vector: minItems"),
        ("search_collection", {"collection": "c", "vector": [SECRET]}, "vector.0: type"),
        ("search_collection", {"collection": "c", "vector": [0.1], "limit": 1001},
         "limit: maximum"),
        ("search_collection_by_text", {"collection": "c", "query": SECRET, "limit": 0},
         "limit: minimum"),
        ("search_collection_by_text", {"collection": "c", "query": ""}, "query: minLength"),
        ("scroll_collection", {"collection": "c", "limit": "10"}, "limit: type"),
        ("scroll_collection", {"collection": "c", "with_payload": "yes"}, "with_payload: type"),
        ("scroll_collection", {"collection": "c", "query_filter": [SECRET]},
         "query_filter: type"),
        ("list_documents", {"collection": "c", "limit": 10001}, "limit: maximum"),
        ("upsert_points", {"collection": "c", "points": []}, "points: minItems"),
        ("upsert_points", {"collection": "c", "points": [{"id": -1, "vector": [0.1]}]},
         "points.0.id: minimum"),
        ("upsert_points", {"collection": "c", "points": [{"id": 1, "vector": [0.1], "x": 1}]},
         "points.0: additionalProperties"),
        ("delete_points", {"collection": "c", "point_ids": []}, "point_ids: minItems"),
        ("list_acl", {"role": ""}, "role: minLength"),
        ("grant_access", {"role": "r", "collection": "c", "access": SECRET}, "access: enum"),
        ("revoke_access", {"role": "r"}, "arguments: required"),
        ("refresh_acl", {"now": True}, "arguments: additionalProperties"),
        ("describe_access", {"collection": "c"}, "arguments: additionalProperties"),
        ("read_document", {"collection": "c"}, "arguments: required"),
        ("search_my_collections", {"query": SECRET, "collections": []},
         "collections: minItems"),
        ("search_my_collections", {"query": SECRET, "collections": [""]},
         "collections.0: minLength"),
        ("search_collection_by_keyword", {"collection": "c", "query": ""}, "query: minLength"),
        ("search_collection_by_keyword", {"collection": "c", "query": SECRET, "limit": 0},
         "limit: minimum"),
        ("read_document", {"collection": "c", "source": "a", "offset": -1}, "offset: minimum"),
        ("read_document", {"collection": "c", "source": "a", "limit": 201}, "limit: maximum"),
        ("check_access", {"resources": [], "right": "read"}, "resources: minItems"),
        ("check_access", {"resources": [{"type": "collection", "id": "c"}] * 101,
                          "right": "read"}, "resources: maxItems"),
        ("check_access", {"resources": [{"type": "document", "id": "c"}], "right": "read"},
         "resources.0.type: enum"),
        ("check_access", {"resources": [{"type": "collection", "id": ""}], "right": "read"},
         "resources.0.id: minLength"),
        ("check_access", {"resources": [{"type": "collection", "id": "c"}], "right": SECRET},
         "right: enum"),
    ],
)
async def test_invalid_input_is_refused_without_the_value(
    mcp_client: Any, name: str, arguments: dict[str, Any], refusal: str
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        text = error_text(await mcp.call(name, arguments))
    assert text == f"invalid_input: {refusal}"
    assert SECRET not in text
    assert qdrant.calls == []


async def test_invalid_doc_policy_is_refused(mcp_client: Any) -> None:
    policy = {"default": "deny", "conditions": [{"field": "f", "mode": "allow", "values": []}]}
    async with mcp_client([ADMIN_ROLE]) as (mcp, qdrant):
        result = await mcp.call(
            "grant_access", {"role": "r", "collection": "c", "access": "r", "doc_policy": policy}
        )
    assert error_text(result) == "invalid_input: doc_policy.conditions.0.values: minItems"
    assert qdrant.calls == []


async def test_null_for_an_optional_field_is_left_out(mcp_client: Any) -> None:
    arguments = {
        "collection": "c", "limit": None, "offset": None, "query_filter": None,
        "with_payload": None,
    }
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        result = await mcp.call("scroll_collection", arguments)
        assert structured(result)["next_offset"] is None
        acl = await mcp.call("list_acl", {"role": None})
        assert structured(acl)["count"] == 1
    first, second = qdrant.called("scroll")
    assert (first["limit"], first["offset"], first["scroll_filter"]) == (50, None, None)
    assert first["with_payload"] is True
    assert second["scroll_filter"] is None


async def test_null_for_a_required_field_is_refused(mcp_client: Any) -> None:
    async with mcp_client([ADMIN_ROLE]) as (mcp, qdrant):
        text = error_text(await mcp.call("get_collection_info", {"collection": None}))
    assert text == "invalid_input: collection: type"
    assert qdrant.calls == []


async def test_whitespace_query_is_still_refused(mcp_client: Any) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        result = await mcp.call("search_collection_by_text", {"collection": "c", "query": "  "})
    assert error_text(result) == "query must be a non-empty string"
    assert qdrant.calls == []


# ---------------------------------------------------------------------------
# The twelve tools of 0.4 still answer
# ---------------------------------------------------------------------------


class _Embeddings:
    """Stands in for httpx.AsyncClient towards the embeddings endpoint."""

    def __init__(self, **_: Any) -> None:
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def post(self, url: str, **_: Any) -> httpx.Response:
        request = httpx.Request("POST", url)
        return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]}, request=request)


async def test_the_tools_of_04_answer(mcp_client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    point = "4f0c9a52-6d77-4b51-9d6f-0d2c7a1b9e10"
    calls: list[tuple[str, dict[str, Any]]] = [
        ("list_collections", {}),
        ("get_collection_info", {"collection": "c"}),
        ("search_collection", {"collection": "c", "vector": [0.1, 2], "limit": 5}),
        ("search_collection_by_text", {"collection": "c", "query": "invoices"}),
        ("scroll_collection", {"collection": "c", "offset": 3}),
        ("list_documents", {"collection": "c", "limit": 10}),
        ("upsert_points", {"collection": "c", "points": [
            {"id": 1, "vector": [0.1, 0.2], "payload": {"source": "a.md"}},
            {"id": point, "vector": [0.3, 0.4], "payload": None},
        ]}),
        ("delete_points", {"collection": "c", "point_ids": [1, point]}),
        ("list_acl", {"role": "analyst"}),
        ("grant_access", {"role": "analyst", "collection": "c", "access": "r", "doc_policy": {
            "default": "deny",
            "conditions": [{"field": "source", "mode": "allow", "values": ["a.md"]}],
        }}),
        ("revoke_access", {"role": "analyst", "collection": "c"}),
        ("refresh_acl", {}),
    ]
    assert {name for name, _ in calls} == set(TOOLS_04)
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        monkeypatch.setattr(httpx, "AsyncClient", _Embeddings)
        answers = {name: structured(await mcp.call(name, arguments)) for name, arguments in calls}
    assert answers["list_collections"] == {
        "collections": ["c"],
        "data_classes": {"c": "internal"},
        "route_class": "internal",
    }
    assert answers["search_collection"]["count"] == 1
    assert answers["search_collection_by_text"]["count"] == 1
    assert answers["list_documents"] == {
        "documents": [{"source": "a.md", "chunks": 2}], "count": 1, "truncated": False
    }
    assert answers["upsert_points"] == {"status": "completed", "operation_id": 7}
    assert answers["grant_access"]["granted"]["doc_policy"]["default"] == "deny"
    assert answers["revoke_access"] == {"removed": True}
    assert answers["refresh_acl"] == {"status": "invalidated"}
    vector_query, text_query = qdrant.called("query_points")
    assert (vector_query["query"], vector_query["limit"]) == ([0.1, 2.0], 5)
    assert text_query["query"] == [0.1, 0.2]
    assert qdrant.called("scroll")[0]["offset"] == 3


async def test_a_list_of_nothing_says_that_it_is_complete(mcp_client: Any) -> None:
    grants = {"team": [CollectionAccess(
        collection="c", access="r", doc_policy=DocPolicy(default="deny"))]}
    async with mcp_client(["team"], grants, ["c"]) as (mcp, _):
        answer = structured(await mcp.call("list_documents", {"collection": "c"}))
    assert answer == {"documents": [], "count": 0, "truncated": False}
