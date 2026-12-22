"""Collection names that Qdrant would read differently, and the server's own collections."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from conftest import ACL_COLLECTION, ADMIN_ROLE, META_COLLECTION, error_text, structured
from papaia_kit.audit import validate_event
from test_documents_qdrant import _world
from test_documents_qdrant import pytestmark as needs_qdrant

from auth.models import CollectionAccess
from auth.personal import collection_for
from qdrant.names import reaches_qdrant_as_written

HEX = collection_for("alice").removeprefix("personal-")
ALIASES = [
    f"./personal-{HEX}",
    f"x/../personal-{HEX}",
    f"personal%2D{HEX}",
    f"personal-{HEX}?a=",
    f"personal-{HEX}#",
    f"personal-{HEX}/",
    f"pers\tonal-{HEX}",
    f"./{ACL_COLLECTION}",
]
READS: list[tuple[str, dict[str, Any]]] = [
    ("get_collection_info", {}),
    ("search_collection", {"vector": [0.1, 0.2]}),
    ("search_collection_by_text", {"query": "q"}),
    ("search_collection_by_keyword", {"query": "q"}),
    ("scroll_collection", {}),
    ("list_documents", {}),
    ("read_document", {"source": "a.md"}),
]
WRITES: list[tuple[str, dict[str, Any]]] = [
    ("upsert_points", {"points": [{"id": 1, "vector": [0.1, 0.2]}]}),
    ("delete_points", {"point_ids": [1]}),
    ("upsert_documents", {"documents": [{"id": 1, "text": "t"}]}),
]


def _rows(outbox: Path) -> list[dict[str, Any]]:
    with sqlite3.connect(outbox) as conn:
        bodies = conn.execute("SELECT body FROM audit_outbox ORDER BY source_seq").fetchall()
    return [json.loads(body) for (body,) in bodies]


@pytest.mark.parametrize(
    "name",
    ["docs", "Vertrieb Süd", " a ", "100%", "a%zz", "a+b&c=d;e", "...", ".hidden", "a..b", "{x}"],
)
def test_ordinary_names_stay_usable(name: str) -> None:
    assert reaches_qdrant_as_written(name)


@pytest.mark.parametrize(
    "name", [*ALIASES, ".", "..", "a/b", "a%41", "a?b", "a#b", "a\nb", "a\rb", "a\x01b", "a\x7fb"]
)
def test_rewritten_names_are_recognised(name: str) -> None:
    assert not reaches_qdrant_as_written(name)


async def test_every_tool_refuses_a_rewritten_name(mcp_client: Any) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        for alias in ALIASES:
            for tool, arguments in [*READS, *WRITES]:
                result = await mcp.call(tool, {"collection": alias, **arguments})
                assert error_text(result).startswith("invalid_input"), (tool, alias)
            for tool, arguments in (
                ("search_my_collections", {"query": "q", "collections": [alias]}),
                ("grant_access", {"role": "r", "collection": alias, "access": "r"}),
            ):
                result = await mcp.call(tool, arguments)
                assert error_text(result).startswith("invalid_input"), (tool, alias)
            result = await mcp.call(
                "set_collection_class", {"collection": alias, "data_class": "public"}
            )
            assert error_text(result).startswith("invalid_input"), alias
    assert not [name for name, _ in qdrant.calls if name != "get_collections"]


@pytest.mark.parametrize("collection", [ACL_COLLECTION, META_COLLECTION])
async def test_system_collections_are_refused_to_everyone(
    mcp_client: Any, collection: str
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        for tool, arguments in [*READS, *WRITES]:
            result = await mcp.call(tool, {"collection": collection, **arguments})
            assert "system collection" in error_text(result), tool
    assert not qdrant.calls


async def test_refused_names_and_writes_leave_rows(mcp_client: Any, tmp_path: Path) -> None:
    outbox = tmp_path / "outbox.sqlite3"
    grants = {"team": [CollectionAccess(collection="ids", access="rw")]}
    async with mcp_client(["team"], grants, ["ids"], settings={
        "audit_outbox_path": str(outbox), "rbac_identity_collections": "ids",
    }) as (mcp, qdrant):  # fmt: skip
        for tool, arguments in WRITES:
            assert error_text(await mcp.call(tool, {"collection": "ids", **arguments}))
        await mcp.call("scroll_collection", {"collection": "./ids"})
        await mcp.call("upsert_points", {"collection": META_COLLECTION, **WRITES[0][1]})
    assert not qdrant.called("upsert") and not qdrant.called("delete")
    rows = _rows(outbox)
    for row in rows:
        validate_event(row)
    assert [(r["operation"], r["effect"], r["result"], r["error_code"]) for r in rows] == [
        ("upsert_points", "write", "denied", "forbidden"),
        ("delete_points", "delete", "denied", "forbidden"),
        ("upsert_documents", "write", "denied", "forbidden"),
        ("scroll_collection", "read", "denied", "invalid_input"),
        ("upsert_points", "write", "denied", "forbidden"),
    ]


async def test_refused_class_change_and_search_leave_rows(
    mcp_client: Any, tmp_path: Path
) -> None:
    outbox = tmp_path / "outbox.sqlite3"
    async with mcp_client([ADMIN_ROLE], collections=["c"], settings={
        "audit_outbox_path": str(outbox),
    }) as (mcp, qdrant):  # fmt: skip
        for collection in ("./c", ACL_COLLECTION):
            await mcp.call(
                "set_collection_class", {"collection": collection, "data_class": "public"}
            )
        await mcp.call("search_my_collections", {"query": "q", "collections": [ACL_COLLECTION]})
    assert not qdrant.called("set_payload") and not qdrant.called("query_points")
    rows = _rows(outbox)
    for row in rows:
        validate_event(row)
    assert [(r["operation"], r["result"], r["error_code"]) for r in rows] == [
        ("set_collection_class", "denied", "invalid_input"),
        ("set_collection_class", "denied", "forbidden"),
        ("search_my_collections", "denied", "forbidden"),
    ]


async def test_personal_collection_without_entry_keeps_its_class(mcp_client: Any) -> None:
    name = collection_for("sub-test")
    async with mcp_client([], collections=[name]) as (mcp, qdrant):
        qdrant.default_meta = None
        qdrant.collection_exists = _exists  # type: ignore[attr-defined]
        for tool in ("list_personal_documents", "export_personal_documents"):
            result = await mcp.call(tool, {})
            assert error_text(result).startswith("class_exceeded"), tool
        mcp.extra_headers = {"X-Papaia-Route-Class": "personal"}
        answer = structured(await mcp.call("list_personal_documents", {}))
        assert answer["data_class"] == "personal"


async def _exists(_name: str) -> bool:
    return True


@needs_qdrant
async def test_qdrant_serves_no_other_collection_under_a_rewritten_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _world(monkeypatch, personal_embedding_model="test-embed") as world:
        mcp, caller = world["mcp"], world["caller"]
        caller.be("alice", [])
        structured(await mcp.call("add_personal_document", {"text": "alpha private"}))
        name = collection_for("alice")
        world["cleanup"].add(name)
        caller.be("root", [ADMIN_ROLE])
        hexpart = name.removeprefix("personal-")
        for alias in (f"./{name}", f"x/../{name}", f"personal%2D{hexpart}", f"{name}?a="):
            for tool, arguments in (("scroll_collection", {}), ("get_collection_info", {}),
                                    ("delete_points", {"point_ids": [1]})):  # fmt: skip
                result = await mcp.call(tool, {"collection": alias, **arguments})
                assert error_text(result).startswith("invalid_input"), (tool, alias)
