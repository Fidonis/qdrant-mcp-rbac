"""papaia.audit/1 rows for reads, class refusals and changes of rights."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import ADMIN_ROLE, error_text, make_settings, structured
from papaia_kit.audit import validate_event
from papaia_kit.audit.outbox import OutboxError
from test_data_class import Embeddings

from auth.models import CollectionAccess, OIDCClaims
from mcp_app.audit import AuditLog, build_row
from mcp_app.audit_ref import decode, decode_grant
from mcp_app.server import create_app

QUERY = "zebra-query-4711"
CONTENT = "secret-document-body-0815"
CORRELATION = "0193b4f4-2c6e-7a1b-8c3d-4e5f60718293"


@pytest.fixture(autouse=True)
def _embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", Embeddings)


def _rows(outbox: Path) -> list[dict[str, Any]]:
    with sqlite3.connect(outbox) as conn:
        bodies = conn.execute("SELECT body FROM audit_outbox ORDER BY source_seq").fetchall()
    return [json.loads(body) for (body,) in bodies]


def _dump(outbox: Path) -> str:
    with sqlite3.connect(outbox) as conn:
        return "\n".join(conn.iterdump())


async def test_reads_leave_rows_without_query_or_content(
    mcp_client: Any, tmp_path: Path
) -> None:
    outbox = tmp_path / "audit" / "outbox.sqlite3"
    grants = {"team": [CollectionAccess(collection="c", access="r")]}
    async with mcp_client(["team"], grants, ["c"],
                          settings={"audit_outbox_path": str(outbox)}) as (mcp, qdrant):
        qdrant.payload = {"source": "a.md", "text": CONTENT}
        qdrant.meta["c"] = {"embedding_model": "test-embed", "data_class": "personal"}
        mcp.extra_headers = {"X-Papaia-Route-Class": "personal",
                             "X-Papaia-Correlation-Id": CORRELATION}
        structured(await mcp.call("search_collection_by_text", {
            "collection": "c", "query": QUERY,
            "query_filter": {"must": [{"key": "source", "match": {"value": QUERY}}]}}))
        structured(await mcp.call("search_collection", {"collection": "c", "vector": [0.123456, 2]}))
        structured(await mcp.call("scroll_collection", {"collection": "c"}))
        structured(await mcp.call("list_documents", {"collection": "c"}))
    rows = _rows(outbox)
    assert [(r["operation"], r["result"], r["detail"]) for r in rows] == [
        ("search_collection_by_text", "allowed", {"count": 1}),
        ("search_collection", "allowed", {"count": 1}),
        ("scroll_collection", "allowed", {"count": 1}),
        ("list_documents", "allowed", {"count": 1}),
    ]
    for row in rows:
        validate_event(row)
        assert row["writer"] == "mcp-qdrant"
        assert row["catalog_id"] == "qdrant.collections"
        assert row["role"] == "server"
        assert row["sub"] == "sub-test"
        assert row["identity_kind"] == "person"
        assert row["effect"] == "read"
        assert row["object_ref"] == {"type": "collection", "id": "c"}
        assert row["data_class"] == "personal"
        assert row["correlation_id"] == CORRELATION
    stored = _dump(outbox)
    for secret in (QUERY, CONTENT, "0.123456", "a.md"):
        assert secret not in stored, secret


async def test_class_refusal_leaves_a_denied_row(mcp_client: Any, tmp_path: Path) -> None:
    outbox = tmp_path / "outbox.sqlite3"
    async with mcp_client([ADMIN_ROLE], collections=["c"],
                          settings={"audit_outbox_path": str(outbox)}) as (mcp, qdrant):
        qdrant.meta["c"] = {"embedding_model": "test-embed", "data_class": "confidential"}
        result = await mcp.call("search_collection_by_text", {"collection": "c", "query": QUERY})
    assert error_text(result).startswith("class_exceeded")
    (row,) = _rows(outbox)
    assert (row["operation"], row["result"], row["error_code"], row["data_class"]) == (
        "search_collection_by_text", "denied", "class_exceeded", "confidential")
    assert QUERY not in _dump(outbox)


async def test_search_my_collections_leaves_a_row_per_collection(
    mcp_client: Any, tmp_path: Path
) -> None:
    outbox = tmp_path / "outbox.sqlite3"
    grants = {"team": [CollectionAccess(collection=n, access="r") for n in ("a", "s")]}
    async with mcp_client(["team"], grants, ["a", "s"],
                          settings={"audit_outbox_path": str(outbox)}) as (mcp, qdrant):
        qdrant.payload = {"source": "a.md", "text": CONTENT}
        qdrant.meta["a"] = {"embedding_model": "test-embed", "vector_dimension": 2}
        qdrant.meta["s"] = {"embedding_model": "test-embed", "data_class": "confidential"}
        answer = structured(await mcp.call("search_my_collections", {"query": QUERY}))
    assert answer["collections"] == ["a"]
    assert answer["skipped"] == [{"collection": "s", "reason": "class_exceeded"}]
    rows = _rows(outbox)
    assert [(r["result"], r["object_ref"]["id"], r["data_class"]) for r in rows] == [
        ("denied", "s", "confidential"),
        ("allowed", "a", "internal"),
    ]
    assert rows[0]["error_code"] == "class_exceeded"
    assert rows[1]["detail"] == {"count": answer["count"]}
    for row in rows:
        validate_event(row)
        assert row["operation"] == "search_my_collections"
    stored = _dump(outbox)
    for secret in (QUERY, CONTENT):
        assert secret not in stored, secret


async def test_grant_changes_leave_rows(mcp_client: Any, tmp_path: Path) -> None:
    outbox = tmp_path / "outbox.sqlite3"
    async with mcp_client([ADMIN_ROLE], collections=["c"],
                          settings={"audit_outbox_path": str(outbox)}) as (mcp, qdrant):
        qdrant.meta["c"] = {"embedding_model": "test-embed"}
        structured(await mcp.call("grant_access", {"role": "analyst", "collection": "c",
                                                   "access": "r"}))
        structured(await mcp.call("revoke_access", {"role": "analyst", "collection": "c"}))
        structured(await mcp.call("set_collection_class", {"collection": "c",
                                                           "data_class": "employee"}))
        structured(await mcp.call("grant_access", {"role": "boss", "collection": "*",
                                                   "access": "m"}))
    rows = _rows(outbox)
    assert [(r["operation"], r["effect"], r["result"], r.get("object_ref")) for r in rows] == [
        ("grant_access", "write", "allowed", {"type": "acl_grant", "id": "analyst/c"}),
        ("revoke_access", "delete", "allowed", {"type": "acl_grant", "id": "analyst/c"}),
        ("set_collection_class", "write", "allowed", {"type": "collection", "id": "c"}),
        # The collection of a global grant is kept, encoded (``*`` -> ``0+.+2A``).
        ("grant_access", "write", "allowed", {"type": "acl_grant", "id": "boss/0+.+2A"}),
    ]
    assert rows[2]["data_class"] == "employee"


async def test_rows_keep_group_paths_and_collection_names_outside_the_id_rule(
    mcp_client: Any, tmp_path: Path
) -> None:
    # Fidonis/qdrant-mcp-rbac#121: the object is encoded reversibly instead of
    # being left out when a holder or collection holds a space or an umlaut.
    outbox = tmp_path / "outbox.sqlite3"
    holder, odd = "group:/Vertrieb Süd", "Angebote 2026"
    async with mcp_client([ADMIN_ROLE], collections=["c", odd],
                          settings={"audit_outbox_path": str(outbox)}) as (mcp, qdrant):
        qdrant.meta[odd] = {"embedding_model": "test-embed", "data_class": "confidential"}
        structured(await mcp.call("grant_access", {"role": holder, "collection": "c",
                                                   "access": "r"}))
        structured(await mcp.call("revoke_access", {"role": holder, "collection": "c"}))
        refused = await mcp.call("scroll_collection", {"collection": odd})
        structured(await mcp.call("set_collection_class", {"collection": odd,
                                                           "data_class": "confidential"}))
        mcp.extra_headers = {"X-Papaia-Route-Class": "confidential"}
        structured(await mcp.call("scroll_collection", {"collection": odd}))
    assert error_text(refused).startswith("class_exceeded")
    rows = _rows(outbox)
    assert [(r["operation"], r["result"]) for r in rows] == [
        ("grant_access", "allowed"),
        ("revoke_access", "allowed"),
        ("scroll_collection", "denied"),
        ("set_collection_class", "allowed"),
        ("scroll_collection", "allowed"),
    ]
    for row in rows:
        validate_event(row)
    assert {r["object_ref"]["id"] for r in rows[:2]} == {"group:+2FVertrieb+20S+C3+BCd/c"}
    assert decode_grant(rows[0]["object_ref"]["id"]) == (holder, "c")
    for row in rows[2:]:
        assert row["object_ref"]["type"] == "collection"
        assert decode(row["object_ref"]["id"]) == odd


async def test_refused_admin_call_leaves_a_denied_row(mcp_client: Any, tmp_path: Path) -> None:
    outbox = tmp_path / "outbox.sqlite3"
    async with mcp_client(["team"], {}, ["c"],
                          settings={"audit_outbox_path": str(outbox)}) as (mcp, _):
        await mcp.call("grant_access", {"role": "team", "collection": "c", "access": "rw"})
        await mcp.call("set_collection_class", {"collection": "c", "data_class": "public"})
    rows = _rows(outbox)
    assert [(r["operation"], r["result"], r["error_code"], r["object_ref"]) for r in rows] == [
        ("grant_access", "denied", "forbidden", {"type": "acl_grant", "id": "team/c"}),
        ("set_collection_class", "denied", "forbidden", {"type": "collection", "id": "c"}),
    ]


async def test_every_refused_tool_call_leaves_a_denied_row(
    mcp_client: Any, tmp_path: Path
) -> None:
    outbox = tmp_path / "outbox.sqlite3"
    readers = {"team": [CollectionAccess(collection="c", access="r")]}
    calls: list[tuple[str, dict[str, Any]]] = [
        ("get_collection_info", {"collection": "x"}),
        ("upsert_points", {"collection": "c", "points": [{"id": 1, "vector": [0.1]}]}),
        ("delete_points", {"collection": "c", "point_ids": [1]}),
        ("list_acl", {}),
        ("refresh_acl", {}),
        ("revoke_access", {"role": "team", "collection": "c"}),
    ]
    async with mcp_client(["team"], readers, ["c", "x"],
                          settings={"audit_outbox_path": str(outbox)}) as (mcp, qdrant):
        for name, arguments in calls:
            assert error_text(await mcp.call(name, arguments)).startswith("forbidden"), name
    assert not qdrant.called("upsert") and not qdrant.called("delete")
    rows = _rows(outbox)
    for row in rows:
        validate_event(row)
    assert [(r["operation"], r["effect"], r["result"], r["error_code"], r.get("object_ref"))
            for r in rows] == [
        ("get_collection_info", "read", "denied", "forbidden", {"type": "collection", "id": "x"}),
        ("upsert_points", "write", "denied", "forbidden", {"type": "collection", "id": "c"}),
        ("delete_points", "delete", "denied", "forbidden", {"type": "collection", "id": "c"}),
        ("list_acl", "read", "denied", "forbidden", None),
        ("refresh_acl", "read", "denied", "forbidden", None),
        ("revoke_access", "delete", "denied", "forbidden", {"type": "acl_grant", "id": "team/c"}),
    ]


async def test_read_without_grant_leaves_a_denied_row(mcp_client: Any, tmp_path: Path) -> None:
    outbox = tmp_path / "outbox.sqlite3"
    async with mcp_client(["team"], {}, ["c"],
                          settings={"audit_outbox_path": str(outbox)}) as (mcp, _):
        result = await mcp.call("search_collection_by_text", {"collection": "c", "query": QUERY})
    assert error_text(result).startswith("forbidden")
    (row,) = _rows(outbox)
    assert (row["operation"], row["result"], row["error_code"]) == (
        "search_collection_by_text", "denied", "forbidden")
    assert "data_class" not in row
    assert QUERY not in _dump(outbox)


async def test_without_outbox_no_row_is_written(mcp_client: Any, tmp_path: Path) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, _):
        structured(await mcp.call("scroll_collection", {"collection": "c"}))
    assert list(tmp_path.iterdir()) == []


def test_service_account_and_odd_values() -> None:
    claims = OIDCClaims(sub="5c1d", azp="n8n", preferred_username="service-account-n8n")
    row = build_row(writer="mcp-qdrant", claims=claims, correlation=CORRELATION,
                    operation="scroll_collection", effect="read", result="allowed",
                    ref=None, data_class="internal", count=0)
    validate_event({**row, "source_seq": 1})
    assert (row["identity_kind"], row["service_account"], row["azp"]) == (
        "service", "n8n", "n8n")
    # A token without azp still gives a valid row.
    row = build_row(writer="mcp-qdrant", claims=OIDCClaims(sub="p"), correlation=CORRELATION,
                    operation="grant_access", effect="write", result="allowed")
    validate_event({**row, "source_seq": 1})
    assert row["azp"] == "unknown"


def test_delivery_waits_without_certificate(tmp_path: Path) -> None:
    settings = make_settings(audit_outbox_path=str(tmp_path / "o.sqlite3"),
                             audit_tls_dir=str(tmp_path / "missing"))
    assert AuditLog(settings).start_delivery() is None
    assert AuditLog(make_settings()).start_delivery() is None


def test_unusable_outbox_stops_the_start(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("", encoding="utf-8")
    with pytest.raises(OutboxError):
        create_app(make_settings(audit_outbox_path=str(tmp_path / "file" / "outbox.sqlite3")))
