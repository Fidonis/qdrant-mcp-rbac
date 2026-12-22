"""Effects per calling client: a token may use only the effects released for
the client it was issued to (claim ``azp``), whatever the person's rights."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from conftest import ADMIN_ROLE, error_text, make_settings, structured
from fakes.embeddings import Embeddings
from fastmcp.exceptions import ToolError
from papaia_kit.audit import validate_event
from pydantic import ValidationError
from test_personal import OWN, PERSONAL_SETTINGS, PersonalQdrant

import mcp_app.tools
from auth.models import CollectionAccess
from mcp_app.client_effects import (
    CLIENT_EFFECTS,
    ERROR_CODE,
    ClientEffects,
    ClientEffectsError,
    client_effects_from_settings,
    make_gate,
    parse_configured,
    parse_file,
)
from mcp_app.operations import CLIENT_EFFECT_OF, OPERATIONS, load_client_effects
from mcp_app.server import create_app

DECLARATION = Path(__file__).resolve().parent.parent / "src" / "mcp_app" / "operations.json"
AUDIENCE = "mcp-qdrant"
UPSERT = {"collection": "c", "points": [{"id": 1, "vector": [0.1, 0.2]}]}
DELETE = {"collection": "c", "point_ids": [1]}
GRANT = {"role": "analyst", "collection": "c", "access": "r"}
WRITERS = {"writers": [CollectionAccess(collection="c", access="rw")]}


def _write(path: Path, data: Any) -> None:
    """Replace ``path`` by rename, as the platform does."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# The declaration: one client effect per tool
# ---------------------------------------------------------------------------


async def test_every_registered_tool_has_a_client_effect(mcp_client: Any) -> None:
    async with mcp_client([ADMIN_ROLE]) as (mcp, _):
        listed = {tool["name"] for tool in await mcp.list_tools()}
    assert listed == set(CLIENT_EFFECT_OF) == set(OPERATIONS)
    assert set(CLIENT_EFFECT_OF.values()) <= set(CLIENT_EFFECTS)


def test_client_effects_agree_with_the_declared_effects() -> None:
    expected = {"read": "r", "check": "r", "write": "w", "delete": "d"}
    for name, operation in OPERATIONS.items():
        effect = CLIENT_EFFECT_OF[name]
        assert effect in (expected[operation.effect], "manage"), name
    admin = {"list_acl", "grant_access", "revoke_access", "refresh_acl",
             "set_collection_class", "export_personal_data", "erase_personal_data"}
    assert {n for n, e in CLIENT_EFFECT_OF.items() if e == "manage"} == admin
    assert CLIENT_EFFECT_OF["upsert_points"] == "w"
    assert CLIENT_EFFECT_OF["delete_points"] == "d"
    assert CLIENT_EFFECT_OF["describe_access"] == CLIENT_EFFECT_OF["check_access"] == "r"
    for name in ("search_my_collections", "search_collection_by_keyword", "read_document",
                 "list_personal_documents", "search_personal_documents",
                 "export_personal_documents"):
        assert CLIENT_EFFECT_OF[name] == "r", name
    for name in ("upsert_documents", "add_personal_document"):
        assert CLIENT_EFFECT_OF[name] == "w", name
    assert CLIENT_EFFECT_OF["delete_personal_document"] == "d"


@pytest.mark.parametrize(
    "change",
    [
        lambda m: m.pop("upsert_points"),
        lambda m: m.update(unknown_tool="r"),
        lambda m: m.update(upsert_points="rw"),
    ],
)
def test_declaration_without_a_complete_mapping_is_refused(tmp_path: Path, change: Any) -> None:
    data = json.loads(DECLARATION.read_text(encoding="utf-8"))
    change(data["client_effects"])
    path = tmp_path / "operations.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="client_effects"):
        load_client_effects(path)


# ---------------------------------------------------------------------------
# Settings and file format
# ---------------------------------------------------------------------------


def test_configured_clients() -> None:
    assert parse_configured(" librechat=rwd , admin-ui=rwdm,reader=r,checker=x,") == {
        "librechat": {"r", "w", "d"},
        "admin-ui": {"r", "w", "d", "manage"},
        "reader": {"r"},
        "checker": frozenset(),
    }
    assert parse_configured("") == {}
    for broken in ("librechat", "librechat=rq", "=r"):
        with pytest.raises(ClientEffectsError):
            parse_configured(broken)


def test_malformed_settings_fail_the_start() -> None:
    with pytest.raises(ClientEffectsError):
        create_app(make_settings(rbac_client_effects="librechat=everything"))
    with pytest.raises(ValidationError):
        make_settings(rbac_unknown_client_effects="read")


def test_flat_file_with_letters_and_names() -> None:
    raw = json.dumps({
        "flow-engine": ["r"],
        "papaia-me": ["read", "write", "delete"],
        "console": ["r", "w", "d", "m"],
        "auditor": ["x"],
    }).encode()
    assert parse_file(raw, AUDIENCE) == {
        "flow-engine": {"r"},
        "papaia-me": {"r", "w", "d"},
        "console": {"r", "w", "d", "manage"},
        "auditor": frozenset(),
    }


def test_platform_allow_list_counts_the_own_audience_only() -> None:
    raw = json.dumps({
        "version": 1,
        "audiences": {
            AUDIENCE: {"flow-engine": ["read"], "papaia-me": ["read", "write", "delete"]},
            "mcp-paperless": {"flow-engine": ["read", "write", "delete"]},
        },
    }).encode()
    assert parse_file(raw, AUDIENCE) == {"flow-engine": {"r"}, "papaia-me": {"r", "w", "d"}}
    assert parse_file(raw, "mcp-other") == {}


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        b"[]",
        json.dumps({"flow-engine": "r"}).encode(),
        json.dumps({"flow-engine": ["send"]}).encode(),
        json.dumps({"flow-engine": [1]}).encode(),
        json.dumps({"": ["r"]}).encode(),
        json.dumps({"version": 2, "audiences": {}}).encode(),
        json.dumps({"version": 1, "audiences": {}, "extra": 1}).encode(),
        json.dumps({"version": 1, "audiences": []}).encode(),
        json.dumps({"version": 1, "audiences": {AUDIENCE: {"a": "r"}}}).encode(),
        b" " * (1 << 20) + b"{}",
    ],
)
def test_invalid_file_content_is_refused(content: bytes) -> None:
    with pytest.raises(ClientEffectsError):
        parse_file(content, AUDIENCE)


# ---------------------------------------------------------------------------
# Which client gets which effects
# ---------------------------------------------------------------------------


def test_nothing_configured_releases_everything(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="mcp_app.client_effects"):
        effects = client_effects_from_settings(make_settings())
    assert not effects.enabled
    assert effects.released("any-client") == set(CLIENT_EFFECTS)
    assert effects.released(None) == set(CLIENT_EFFECTS)
    assert sum("No client effects configured" in r.message for r in caplog.records) == 1


def test_unknown_client_effects_alone_is_reported_as_without_effect(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="mcp_app.client_effects"):
        effects = client_effects_from_settings(make_settings(rbac_unknown_client_effects=""))
    assert not effects.enabled
    assert sum("has no effect on its own" in r.message for r in caplog.records) == 1


def test_configured_entry_wins_over_the_file(tmp_path: Path) -> None:
    path = tmp_path / "client-effects.json"
    _write(path, {"librechat": ["r"], "flow-engine": ["r", "w"]})
    effects = ClientEffects(
        audience=AUDIENCE, path=path, configured={"librechat": frozenset({"r", "w", "d"})}
    )
    assert effects.released("librechat") == {"r", "w", "d"}
    assert effects.released("flow-engine") == {"r", "w"}
    assert effects.released("someone-else") == {"r"}
    assert effects.released(None) == {"r"}


def test_unknown_clients_and_strict_mode() -> None:
    configured = {"librechat": frozenset({"r", "w", "d"})}
    lenient = ClientEffects(audience=AUDIENCE, configured=configured, unknown=frozenset())
    assert lenient.released("other") == frozenset()
    strict = ClientEffects(audience=AUDIENCE, strict=True, unknown=frozenset({"r"}))
    assert strict.enabled
    assert strict.released("other") == frozenset()
    assert strict.released(None) == frozenset()


def test_file_is_read_again_when_replaced(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "client-effects.json"
    effects = ClientEffects(audience=AUDIENCE, path=path)
    with caplog.at_level(logging.ERROR, logger="mcp_app.client_effects"):
        # Missing: the client is unknown, logged once.
        assert effects.released("flow-engine") == {"r"}
        assert effects.released("flow-engine") == {"r"}
        _write(path, {"flow-engine": ["r", "w", "d"]})
        assert effects.released("flow-engine") == {"r", "w", "d"}
        _write(path, {"flow-engine": ["r"]})
        assert effects.released("flow-engine") == {"r"}
        # Invalid: nothing from the file, not the last valid list.
        _write(path, {"papaia-me": ["r", "w", "d"], "flow-engine": ["everything"]})
        assert effects.released("papaia-me") == {"r"}
        assert effects.released("papaia-me") == {"r"}
        _write(path, {"papaia-me": ["r", "w", "d"]})
        assert effects.released("papaia-me") == {"r", "w", "d"}
        path.unlink()
        assert effects.released("papaia-me") == {"r"}
    problems = [r.message for r in caplog.records]
    assert sum("is missing" in m for m in problems) == 2
    assert sum("is invalid" in m for m in problems) == 1


async def test_refusal_is_audited_and_raised() -> None:
    rows: list[tuple[Any, ...]] = []

    async def audit(*args: Any, **kwargs: Any) -> None:
        rows.append((*args, kwargs))

    effects = ClientEffects(audience=AUDIENCE, configured={"flow-engine": frozenset({"r"})})
    gate = make_gate(
        effects,
        CLIENT_EFFECT_OF,
        lambda: ("sub-1", "flow-engine"),
        {name: op.effect for name, op in OPERATIONS.items()},
        audit,
    )
    await gate("search_collection")
    assert rows == []
    with pytest.raises(ToolError, match="'flow-engine' is not released for effect 'd'"):
        await gate("delete_points")
    with pytest.raises(ToolError, match="effect 'manage'"):
        await gate("refresh_acl")
    assert rows == [
        ("delete_points", "delete", "denied", {"error_code": ERROR_CODE}),
        ("refresh_acl", "read", "denied", {"error_code": ERROR_CODE}),
    ]


# ---------------------------------------------------------------------------
# Through the server
# ---------------------------------------------------------------------------


async def test_reading_client_cannot_write_with_an_admin_person(
    mcp_client: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "client-effects.json"
    _write(path, {"flow-engine": ["r"]})
    settings = {"rbac_client_effects_file": str(path)}
    with caplog.at_level(logging.WARNING, logger="mcp_app.client_effects"):
        async with mcp_client(
            [ADMIN_ROLE], collections=["c"], azp="flow-engine", settings=settings
        ) as (mcp, qdrant):
            assert structured(await mcp.call("list_collections", {}))["collections"] == ["c"]
            assert structured(await mcp.call("scroll_collection", {"collection": "c"}))
            assert structured(await mcp.call("describe_access", {}))
            for name, arguments, effect in [
                ("upsert_points", UPSERT, "w"),
                ("delete_points", DELETE, "d"),
                ("grant_access", GRANT, "manage"),
                ("revoke_access", {"role": "analyst", "collection": "c"}, "manage"),
                ("refresh_acl", {}, "manage"),
                ("list_acl", {}, "manage"),
            ]:
                text = error_text(await mcp.call(name, arguments))
                assert text == (
                    "forbidden: the calling client 'flow-engine' is not released for "
                    f"effect '{effect}', which '{name}' requires"
                ), name
    assert not qdrant.called("upsert") and not qdrant.called("delete")
    denied = [r.message for r in caplog.records if r.message.startswith("CLIENT.deny")]
    assert len(denied) == 6
    assert "azp=flow-engine operation=upsert_points effect=w released=r" in denied[0]


async def test_reading_client_cannot_write_with_a_person_holding_rw(
    mcp_client: Any, tmp_path: Path
) -> None:
    path = tmp_path / "client-effects.json"
    _write(path, {"version": 1, "audiences": {AUDIENCE: {"flow-engine": ["read"]}}})
    settings = {"rbac_client_effects_file": str(path)}
    async with mcp_client(
        ["writers"], WRITERS, ["c"], azp="flow-engine", settings=settings
    ) as (mcp, qdrant):
        assert structured(await mcp.call("get_collection_info", {"collection": "c"}))
        assert error_text(await mcp.call("upsert_points", UPSERT)).startswith("forbidden:")
        assert error_text(await mcp.call("delete_points", DELETE)).startswith("forbidden:")
    assert not qdrant.called("upsert") and not qdrant.called("delete")


async def test_client_released_for_rwd_writes_and_deletes(
    mcp_client: Any, tmp_path: Path
) -> None:
    path = tmp_path / "client-effects.json"
    _write(path, {"papaia-me": ["r", "w", "d"]})
    settings = {"rbac_client_effects_file": str(path)}
    async with mcp_client(
        ["writers"], WRITERS, ["c"], azp="papaia-me", settings=settings
    ) as (mcp, qdrant):
        assert structured(await mcp.call("upsert_points", UPSERT))["status"] == "completed"
        assert structured(await mcp.call("delete_points", DELETE))
    assert len(qdrant.called("upsert")) == len(qdrant.called("delete")) == 1


async def test_admin_client_configured_explicitly(mcp_client: Any, tmp_path: Path) -> None:
    path = tmp_path / "client-effects.json"
    _write(path, {"console": ["r"]})
    settings = {"rbac_client_effects_file": str(path), "rbac_client_effects": "console=rwdm"}
    async with mcp_client([ADMIN_ROLE], collections=["c"], azp="console", settings=settings) as (
        mcp,
        _,
    ):
        assert structured(await mcp.call("grant_access", GRANT))["granted"]["role"] == "analyst"
        assert structured(await mcp.call("upsert_points", UPSERT))


async def test_unknown_client_reads_only_and_strict_mode_refuses(mcp_client: Any) -> None:
    configured = {"rbac_client_effects": "librechat=rwd"}
    async with mcp_client([ADMIN_ROLE], collections=["c"], azp="other", settings=configured) as (
        mcp,
        _,
    ):
        assert structured(await mcp.call("list_collections", {}))
        assert error_text(await mcp.call("upsert_points", UPSERT)).startswith("forbidden:")
    strict = {**configured, "rbac_client_effects_strict": True}
    for azp in ("other", None):
        async with mcp_client([ADMIN_ROLE], collections=["c"], azp=azp, settings=strict) as (
            mcp,
            qdrant,
        ):
            text = error_text(await mcp.call("list_collections", {}))
            assert text.startswith("forbidden: the calling client")
            assert ("'unknown'" in text) is (azp is None)
        assert qdrant.calls == []


async def test_refusal_comes_before_the_input_check(mcp_client: Any) -> None:
    settings = {"rbac_client_effects": "librechat=rwd"}
    async with mcp_client([ADMIN_ROLE], azp="flow-engine", settings=settings) as (mcp, _):
        text = error_text(await mcp.call("upsert_points", {"collection": "c", "points": []}))
    assert text.startswith("forbidden: the calling client 'flow-engine'")


async def test_without_configuration_nothing_changes(mcp_client: Any) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"], azp="flow-engine") as (mcp, qdrant):
        assert structured(await mcp.call("upsert_points", UPSERT))["status"] == "completed"
        assert structured(await mcp.call("delete_points", DELETE))
        assert structured(await mcp.call("refresh_acl", {})) == {"status": "invalidated"}
    assert len(qdrant.called("upsert")) == 1


async def test_personal_documents_follow_the_client_effects(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Acceptance of #126: a client paired rwd adds and deletes personal
    # documents; a client paired r reads them only, and each refusal is a row.
    path = tmp_path / "client-effects.json"
    _write(path, {"papaia-me": ["r", "w", "d"], "flow-engine": ["r"]})
    outbox = tmp_path / "outbox.sqlite3"
    settings = {**PERSONAL_SETTINGS, "rbac_client_effects_file": str(path),
                "audit_outbox_path": str(outbox)}
    qdrant = PersonalQdrant([OWN])

    @asynccontextmanager
    async def fake_client(url: str, jwt_token: str) -> AsyncIterator[PersonalQdrant]:
        yield qdrant

    answers: dict[str, Any] = {}
    for azp in ("papaia-me", "flow-engine"):
        async with mcp_client(["nobody"], {}, azp=azp, settings=settings) as (mcp, _):
            monkeypatch.setattr(mcp_app.tools, "qdrant_client", fake_client)
            Embeddings().install(monkeypatch)
            mcp.extra_headers = {"X-Papaia-Route-Class": "personal"}
            answers[azp] = {
                "add": await mcp.call("add_personal_document", {
                    "text": "alpha beta", "document_id": "d1"}),
                "search": await mcp.call("search_personal_documents", {"query": "alpha"}),
                "delete": await mcp.call("delete_personal_document", {"document_id": "d1"}),
                "upsert": await mcp.call("upsert_documents", {
                    "collection": "c", "documents": [{"id": 1, "text": "x"}]}),
            }
    writer, reader = answers["papaia-me"], answers["flow-engine"]
    assert structured(writer["add"])["document_id"] == "d1"
    assert structured(writer["delete"])["deleted"] is True
    assert structured(reader["search"])["count"] >= 0
    for name, effect in (("add", "w"), ("delete", "d"), ("upsert", "w")):
        assert error_text(reader[name]) == (
            "forbidden: the calling client 'flow-engine' is not released for effect "
            f"'{effect}', which '{_TOOL[name]}' requires"
        ), name
    assert len(qdrant.called("upsert")) == 1
    with sqlite3.connect(outbox) as conn:
        rows = [json.loads(b) for (b,) in conn.execute(
            "SELECT body FROM audit_outbox ORDER BY source_seq")]
    denied = [r for r in rows if r.get("error_code") == ERROR_CODE]
    for row in denied:
        validate_event(row)
        assert row["azp"] == "flow-engine" and row["result"] == "denied"
    assert [(r["operation"], r["effect"]) for r in denied] == [
        ("add_personal_document", "write"),
        ("delete_personal_document", "delete"),
        ("upsert_documents", "write"),
    ]


_TOOL = {"add": "add_personal_document", "delete": "delete_personal_document",
         "upsert": "upsert_documents"}
