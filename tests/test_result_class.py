"""The data class a tool result names in ``_meta["papaia/data_class"]``."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import ADMIN_ROLE, FakeQdrant, structured
from fakes.embeddings import Embeddings
from jsonschema import Draft202012Validator
from qdrant_client.http.exceptions import UnexpectedResponse
from test_my_collections import OWN, _grants, _world
from test_personal import PERSONAL_SETTINGS, PersonalQdrant

import mcp_app.tools
from auth.data_class import highest_stored, stored_class
from auth.models import CollectionAccess
from mcp_app.operations import OPERATIONS

KEY = "papaia/data_class"
ROUTE = "X-Papaia-Route-Class"
TOP = "professional_secret"
META = {"embedding_model": "test-embed", "vector_dimension": 2}

READS: list[tuple[str, dict[str, Any]]] = [
    ("search_collection", {"collection": "c", "vector": [0.1, 0.2]}),
    ("search_collection_by_text", {"collection": "c", "query": "invoice"}),
    ("search_collection_by_keyword", {"collection": "c", "query": "invoice"}),
    ("scroll_collection", {"collection": "c"}),
    ("list_documents", {"collection": "c"}),
    ("read_document", {"collection": "c", "source": "a.md"}),
    ("outline_document", {"collection": "c", "source": "a.md"}),
    ("check_quotes", {"collection": "c", "source": "a.md", "quotes": ["the invoice is due"]}),
    ("search_my_collections", {"query": "invoice", "collections": ["c"]}),
]


def named_class(result: dict[str, Any]) -> str | None:
    """The class of a successful result, ``None`` when it names none."""
    structured(result)
    value: str | None = (result.get("_meta") or {}).get(KEY)
    return value


def _countable(qdrant: FakeQdrant) -> None:
    """``read_document`` counts the chunks before it reads them."""

    async def count(**kwargs: Any) -> Any:
        qdrant._record("count", **kwargs)
        return SimpleNamespace(count=1)

    qdrant.count = count  # type: ignore[attr-defined]


async def _read(
    mcp_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    meta: dict[str, Any] | None,
    route: str = TOP,
) -> dict[str, Any]:
    async with mcp_client(["team"], _grants("c"), ["c"]) as (mcp, qdrant):
        _countable(qdrant)
        qdrant.meta["c"] = meta
        Embeddings().install(monkeypatch, queries=True)
        mcp.extra_headers = {ROUTE: route}
        result: dict[str, Any] = await mcp.call(tool, arguments)
    return result


# --------------------------------------------------------------------------
# The stored classes
# --------------------------------------------------------------------------


def test_a_class_is_stored_only_where_the_entry_names_one() -> None:
    assert stored_class(None) is None
    assert stored_class({"embedding_model": "m"}) is None
    assert stored_class({"data_class": None}) is None
    assert stored_class({"data_class": "public"}) == "public"
    assert stored_class({"data_class": "Public"}) == TOP
    assert stored_class({"data_class": ""}) == TOP


def test_several_collections_have_the_highest_class_or_none() -> None:
    assert highest_stored(["public", "confidential", "internal"]) == "confidential"
    assert highest_stored(["employee", "personal"]) == "employee"
    assert highest_stored(["public", None]) is None
    assert highest_stored([None, "confidential"]) is None
    assert highest_stored([]) is None


# --------------------------------------------------------------------------
# Reads of one collection
# --------------------------------------------------------------------------


@pytest.mark.parametrize(("tool", "arguments"), READS)
@pytest.mark.parametrize("data_class", ["public", "confidential"])
async def test_a_read_names_the_stored_class(
    mcp_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    data_class: str,
) -> None:
    meta = {**META, "data_class": data_class}
    result = await _read(mcp_client, monkeypatch, tool, arguments, meta)
    assert named_class(result) == data_class
    # The declared output schema holds beside it, and the text is the same answer.
    Draft202012Validator(OPERATIONS[tool].output_schema).validate(structured(result))
    assert result["content"][0]["type"] == "text"


@pytest.mark.parametrize(("tool", "arguments"), READS)
@pytest.mark.parametrize("meta", [META, {**META, "data_class": None}], ids=["no-field", "null"])
async def test_a_read_without_a_stored_class_names_none(
    mcp_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    meta: dict[str, Any],
) -> None:
    result = await _read(mcp_client, monkeypatch, tool, arguments, meta, route="internal")
    assert named_class(result) is None


# The text searches need the entry for the embedding model.
WITHOUT_ENTRY = [r for r in READS if r[0] not in (
    "search_collection_by_text", "search_my_collections")]  # fmt: skip


@pytest.mark.parametrize(("tool", "arguments"), WITHOUT_ENTRY)
async def test_a_read_of_a_collection_without_entry_names_none(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    result = await _read(mcp_client, monkeypatch, tool, arguments, None, route="internal")
    assert named_class(result) is None


@pytest.mark.parametrize(("tool", "arguments"), READS)
async def test_a_class_off_the_scale_is_named_as_the_highest(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    meta = {**META, "data_class": "top-secret"}
    result = await _read(mcp_client, monkeypatch, tool, arguments, meta)
    assert named_class(result) == TOP


async def test_the_answer_is_the_same_with_and_without_the_class(
    mcp_client: Any,
) -> None:
    results = []
    for meta in (META, {**META, "data_class": "public"}):
        async with mcp_client(
            ["team"], _grants("c"), ["c"], settings={"rbac_fence_results": False}
        ) as (mcp, qdrant):
            qdrant.meta["c"] = meta
            results.append(await mcp.call("scroll_collection", {"collection": "c"}))
    without, with_class = results
    assert with_class["content"] == without["content"]
    assert with_class["structuredContent"] == without["structuredContent"]


# --------------------------------------------------------------------------
# Several collections
# --------------------------------------------------------------------------


async def _search_mine(
    mcp_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    classes: dict[str, str | None],
    route: str = TOP,
) -> dict[str, Any]:
    async with mcp_client(["team"], _grants(*classes), list(classes)) as (mcp, qdrant):
        _world(qdrant, metas={
            name: {**META, **({"data_class": value} if value else {})}
            for name, value in classes.items()
        })  # fmt: skip
        Embeddings().install(monkeypatch, queries=True)
        mcp.extra_headers = {ROUTE: route}
        result: dict[str, Any] = await mcp.call("search_my_collections", {"query": "invoice"})
    return result


async def test_several_collections_name_their_highest_class(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = await _search_mine(
        mcp_client, monkeypatch, {"a": "public", "b": "confidential", "c": "internal"}
    )
    assert structured(result)["collections"] == ["a", "b", "c"]
    assert named_class(result) == "confidential"


async def test_one_collection_without_a_class_leaves_the_result_unnamed(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = await _search_mine(mcp_client, monkeypatch, {"a": "confidential", "b": None})
    assert structured(result)["collections"] == ["a", "b"]
    assert named_class(result) is None


async def test_a_collection_without_hits_counts_too(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with mcp_client(["team"], _grants("a", "b"), ["a", "b"]) as (mcp, qdrant):
        _world(qdrant, metas={"a": {**META, "data_class": "public"}, "b": {**META}})
        Embeddings().install(monkeypatch, queries=True)
        result = await mcp.call("search_my_collections", {"query": "invoice", "limit": 1})
    assert [hit["collection"] for hit in structured(result)["results"]] == ["a"]
    assert named_class(result) is None


async def test_a_skipped_collection_does_not_count(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = await _search_mine(
        mcp_client, monkeypatch, {"a": "public", "b": "confidential"}, route="internal"
    )
    assert structured(result)["skipped"] == [{"collection": "b", "reason": "class_exceeded"}]
    assert named_class(result) == "public"


async def test_a_search_of_nothing_names_no_class(mcp_client: Any) -> None:
    async with mcp_client(["team"], {}, []) as (mcp, _):
        result = await mcp.call("search_my_collections", {"query": "invoice"})
    assert structured(result)["collections"] == []
    assert named_class(result) is None


@pytest.mark.parametrize(
    ("own_class", "expected"), [("personal", "personal"), (None, None)], ids=["stored", "none"]
)
async def test_the_own_personal_collection_counts(
    mcp_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    own_class: str | None,
    expected: str | None,
) -> None:
    async def collection_exists(collection_name: str) -> bool:
        return collection_name == OWN

    async with mcp_client(
        ["team"], _grants("a"), ["a", OWN], settings={"personal_embedding_model": "test-embed"}
    ) as (mcp, qdrant):
        own = {**META, **({"data_class": own_class} if own_class else {})}
        _world(qdrant, metas={"a": {**META, "data_class": "public"}, OWN: own})
        qdrant.collection_exists = collection_exists  # type: ignore[attr-defined]
        Embeddings().install(monkeypatch, queries=True)
        mcp.extra_headers = {ROUTE: "personal"}
        result = await mcp.call("search_my_collections", {"query": "invoice"})
    assert structured(result)["collections"] == [OWN, "a"]
    assert named_class(result) == expected


# --------------------------------------------------------------------------
# Descriptions of collections
# --------------------------------------------------------------------------

# Collection "a" holds a high class, "b" none, "c" one off the scale.
MIXED: dict[str, dict[str, Any] | None] = {
    "a": {"data_class": "special"},
    "b": None,
    "c": {"data_class": "top-secret"},
}


@pytest.mark.parametrize("roles", [["team"], [ADMIN_ROLE]])
async def test_the_listing_names_internal_whatever_the_collections_hold(
    mcp_client: Any, roles: list[str]
) -> None:
    async with mcp_client(roles, _grants(*MIXED), list(MIXED)) as (mcp, qdrant):
        qdrant.meta.update(MIXED)
        result = await mcp.call("list_collections", {})
    assert named_class(result) == "internal"
    # The answer still says which class each collection has.
    assert structured(result)["data_classes"] == {"a": "special", "b": "internal", "c": TOP}
    Draft202012Validator(OPERATIONS["list_collections"].output_schema).validate(
        structured(result)
    )


async def test_an_empty_listing_names_internal(mcp_client: Any) -> None:
    async with mcp_client(["nobody"], {}, []) as (mcp, _):
        result = await mcp.call("list_collections", {})
    assert structured(result)["collections"] == []
    assert named_class(result) == "internal"


@pytest.mark.parametrize("data_class", ["public", "special", None])
async def test_the_info_of_a_collection_names_internal(
    mcp_client: Any, data_class: str | None
) -> None:
    async with mcp_client(["team"], _grants("c"), ["c"]) as (mcp, qdrant):
        qdrant.meta["c"] = {"data_class": data_class} if data_class else None
        result = await mcp.call("get_collection_info", {"collection": "c"})
    assert named_class(result) == "internal"
    assert structured(result)["data_class"] == (data_class or "internal")


RIGHTS: list[tuple[str, dict[str, Any]]] = [
    ("describe_access", {}),
    ("check_access", {"resources": [{"type": "collection", "id": "a"}], "right": "read"}),
]


@pytest.mark.parametrize(("tool", "arguments"), RIGHTS)
@pytest.mark.parametrize("roles", [["team"], ["nobody"], [ADMIN_ROLE]])
async def test_the_own_rights_name_internal_whatever_the_collections_hold(
    mcp_client: Any, roles: list[str], tool: str, arguments: dict[str, Any]
) -> None:
    async with mcp_client(roles, _grants(*MIXED), list(MIXED)) as (mcp, qdrant):
        qdrant.meta.update(MIXED)
        result = await mcp.call(tool, arguments)
    assert named_class(result) == "internal"
    Draft202012Validator(OPERATIONS[tool].output_schema).validate(structured(result))


async def test_a_refused_description_names_no_class(mcp_client: Any) -> None:
    async with mcp_client(["team"], _grants("a"), ["a", "c"]) as (mcp, _):
        result = await mcp.call("get_collection_info", {"collection": "c"})
    assert result["isError"] is True
    assert KEY not in (result.get("_meta") or {})


# --------------------------------------------------------------------------
# Answers to a change
# --------------------------------------------------------------------------

DESCRIPTIONS: list[tuple[str, dict[str, Any]]] = [
    ("list_collections", {}),
    ("list_my_collections", {}),
    ("get_collection_info", {"collection": "c"}),
]
CONTENT_WRITES: list[tuple[str, dict[str, Any]]] = [
    ("upsert_points", {"collection": "c", "points": [
        {"id": 1, "vector": [0.1, 0.2], "payload": {"text": "alpha"}}]}),
    ("delete_points", {"collection": "c", "point_ids": [1]}),
    ("upsert_documents", {"collection": "c", "documents": [{"id": 1, "text": "alpha"}]}),
]  # fmt: skip
ADMIN_CHANGES: list[tuple[str, dict[str, Any]]] = [
    ("grant_access", {"role": "team", "collection": "c", "access": "r"}),
    ("revoke_access", {"role": "team", "collection": "c"}),
    ("set_collection_class", {"collection": "c", "data_class": "special"}),
    ("refresh_acl", {}),
]
ENTRIES: dict[str, dict[str, Any] | None] = {
    "public": {**META, "data_class": "public"},
    "special": {**META, "data_class": "special"},
    "off-scale": {**META, "data_class": "top-secret"},
    "no-class": META,
    "no-entry": None,
}
# upsert_documents needs the entry for the embedding model.
CHANGES = [
    pytest.param(role, tool, arguments, meta, id=f"{tool}-{entry}")
    for role, calls in (("writer", CONTENT_WRITES), (ADMIN_ROLE, ADMIN_CHANGES))
    for tool, arguments in calls
    for entry, meta in ENTRIES.items()
    if not (tool == "upsert_documents" and meta is None)
]


@pytest.mark.parametrize(("role", "tool", "arguments", "meta"), CHANGES)
async def test_a_change_names_internal_whatever_the_collection_holds(
    mcp_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    tool: str,
    arguments: dict[str, Any],
    meta: dict[str, Any] | None,
) -> None:
    grants = {"writer": [CollectionAccess(collection="c", access="rw")]}
    async with mcp_client([role], grants, ["c"]) as (mcp, qdrant):
        qdrant.meta["c"] = meta
        Embeddings().install(monkeypatch)
        result = await mcp.call(tool, arguments)
    assert named_class(result) == "internal"
    # Nothing of the stored or written text is in the answer.
    assert "alpha" not in str(result)
    Draft202012Validator(OPERATIONS[tool].output_schema).validate(structured(result))


async def test_a_revoke_without_an_acl_collection_names_internal(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def missing(**kwargs: Any) -> Any:
        raise UnexpectedResponse(404, "Not Found", b"", None)  # type: ignore[arg-type]

    async with mcp_client([ADMIN_ROLE], {}, ["c"]) as (mcp, qdrant):
        qdrant.delete = missing
        result = await mcp.call("revoke_access", {"role": "team", "collection": "c"})
    assert structured(result) == {"removed": False}
    assert named_class(result) == "internal"


async def test_a_refused_change_names_no_class(mcp_client: Any) -> None:
    async with mcp_client(["team"], _grants("c"), ["c"]) as (mcp, _):
        result = await mcp.call("delete_points", {"collection": "c", "point_ids": [1]})
    assert result["isError"] is True
    assert KEY not in (result.get("_meta") or {})


# --------------------------------------------------------------------------
# Personal documents
# --------------------------------------------------------------------------

PERSONAL_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("add_personal_document", {"text": "alpha beta", "document_id": "d1"}),
    ("list_personal_documents", {}),
    ("search_personal_documents", {"query": "alpha"}),
    ("export_personal_documents", {}),
    ("delete_personal_document", {"document_id": "d1"}),
    ("export_personal_data", {"subject": "sub-test"}),
]
# Their answers name the class the collection is checked as when it stores none.
PERSONAL_CHANGES = {"add_personal_document", "delete_personal_document"}


class _Stored(PersonalQdrant):
    """A personal collection whose metadata entry is ``entry`` (``None``: none)."""

    def __init__(self, entry: dict[str, Any] | None, collections: list[str]) -> None:
        super().__init__(collections)
        self.entry = entry

    async def retrieve(self, **kwargs: Any) -> Any:
        self._record("retrieve", **kwargs)
        return [] if self.entry is None else [
            SimpleNamespace(id=i, payload=dict(self.entry)) for i in kwargs["ids"]]


async def _personal_calls(
    mcp_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    qdrant: PersonalQdrant,
    calls: list[tuple[str, dict[str, Any]]],
) -> dict[str, str | None]:
    @asynccontextmanager
    async def fake_client(url: str, jwt_token: str) -> AsyncIterator[PersonalQdrant]:
        yield qdrant

    async with mcp_client([ADMIN_ROLE], {}, settings=PERSONAL_SETTINGS) as (mcp, _):
        monkeypatch.setattr(mcp_app.tools, "qdrant_client", fake_client)
        Embeddings().install(monkeypatch, queries=True)
        mcp.extra_headers = {ROUTE: "personal"}
        return {tool: named_class(await mcp.call(tool, args)) for tool, args in calls}


async def test_personal_documents_name_the_stored_class(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = {**META, "data_class": "internal"}
    qdrant = _Stored(entry, [OWN])
    classes = await _personal_calls(mcp_client, monkeypatch, qdrant, PERSONAL_CALLS)
    assert classes == {tool: "internal" for tool, _ in PERSONAL_CALLS}


async def test_without_a_stored_class_only_the_personal_changes_name_one(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    qdrant = _Stored(dict(META), [OWN])
    classes = await _personal_calls(mcp_client, monkeypatch, qdrant, PERSONAL_CALLS)
    assert classes == {
        tool: "personal" if tool in PERSONAL_CHANGES else None for tool, _ in PERSONAL_CALLS}


async def test_the_first_document_names_the_class_it_is_stored_with(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    qdrant = _Stored(None, [])
    classes = await _personal_calls(mcp_client, monkeypatch, qdrant, PERSONAL_CALLS[:1])
    assert classes == {"add_personal_document": "personal"}


async def test_without_a_personal_collection_only_the_changes_name_a_class(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    qdrant = _Stored(None, [])
    classes = await _personal_calls(mcp_client, monkeypatch, qdrant, PERSONAL_CALLS[1:])
    assert classes == {
        tool: "personal" if tool in PERSONAL_CHANGES else None for tool, _ in PERSONAL_CALLS[1:]}


async def test_an_erasure_names_the_class_of_personal_collections(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = [("erase_personal_data", {"subject": "sub-test"})]
    for qdrant in (_Stored({**META, "data_class": "public"}, [OWN]), _Stored(None, [])):
        assert await _personal_calls(mcp_client, monkeypatch, qdrant, call) == {
            "erase_personal_data": "personal"}


# --------------------------------------------------------------------------
# Every tool
# --------------------------------------------------------------------------

# The tools whose results name no class, and why. Every other tool names one.
UNNAMED: dict[str, str] = {
    "list_acl": "a read that returns the stored grants, document policies of others included",
}
UNNAMED_CALLS: list[tuple[str, dict[str, Any]]] = [("list_acl", {})]
# What each tool names while the collections hold the class "partner_contact".
EXPECTED: dict[str, tuple[dict[str, Any], str | None]] = {
    **{tool: (args, "partner_contact") for tool, args in [*READS, *PERSONAL_CALLS]},
    **{tool: (args, "internal") for tool, args in [
        *DESCRIPTIONS, *RIGHTS, *CONTENT_WRITES, *ADMIN_CHANGES]},
    "erase_personal_data": ({"subject": "sub-test"}, "personal"),
    **{tool: (args, None) for tool, args in UNNAMED_CALLS},
}  # fmt: skip


@pytest.mark.parametrize("tool", sorted(OPERATIONS))
async def test_every_tool_names_a_class_or_is_listed_with_a_reason(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    assert tool in EXPECTED, f"{tool}: name a class (mcp_app/result_class.py) and add its call"
    arguments, expected = EXPECTED[tool]
    qdrant = _Stored({**META, "data_class": "partner_contact"}, ["c", OWN])
    classes = await _personal_calls(mcp_client, monkeypatch, qdrant, [(tool, arguments)])
    assert classes[tool] == expected
    assert (classes[tool] is None) == (tool in UNNAMED), f"{tool}: no class and no reason"
