"""Identity filter: points visible only to the persons and groups they list."""
from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import ADMIN_ROLE, error_text, structured
from pydantic import BaseModel, ConfigDict, ValidationError
from qdrant_client.models import Filter
from test_operations import _Embeddings

from auth.acl import make_acl_point
from auth.doc_filter import DENY_ALL
from auth.identity import IDENTITY_MARKER, IdentityFilter
from auth.jwt_builder import QdrantJWTBuilder
from auth.models import (
    AclEntry,
    CollectionAccess,
    DocCondition,
    DocPolicy,
    OIDCClaims,
)

FIELDS = {"acl_users", "acl_groups"}
# The fence (test_fence.py) is off here: these tests compare payloads as stored.
SETTINGS = {"rbac_identity_collections": "nc-*,files", "rbac_fence_results": False}


def _claims(user: str | None = "alice", groups: list[str] | None = None) -> OIDCClaims:
    return OIDCClaims(sub="s", preferred_username=user, groups=groups or [])


def _dump(flt: Any) -> dict[str, Any]:
    assert isinstance(flt, Filter)
    data: dict[str, Any] = flt.model_dump(exclude_none=True)
    return data


def _any(key: str, values: list[str]) -> dict[str, Any]:
    return {"key": key, "match": {"any": values}}


# --- the filter itself ----------------------------------------------------------


def test_user_and_groups_are_alternatives() -> None:
    flt = IdentityFilter().build(_claims("alice", ["/team", "/gf"]))
    assert _dump(flt) == {
        "should": [_any("acl_users", ["alice"]), _any("acl_groups", ["/team", "/gf"])]
    }


def test_user_only_and_groups_only() -> None:
    assert _dump(IdentityFilter().build(_claims("alice"))) == {
        "should": [_any("acl_users", ["alice"])]
    }
    assert _dump(IdentityFilter().build(_claims(None, ["/team"]))) == {
        "should": [_any("acl_groups", ["/team"])]
    }


def test_no_identity_sees_nothing() -> None:
    assert IdentityFilter().build(_claims(None, [])) is DENY_ALL
    assert IdentityFilter().build(_claims("", [])) is DENY_ALL


def test_denied_groups_never_count() -> None:
    ident = IdentityFilter(group_denylist=("svc-*", "/admins"))
    assert ident.groups_of(_claims(groups=["svc-backup", "/admins", "/team", "/team"])) == [
        "/team"
    ]
    assert ident.build(_claims(None, ["svc-backup"])) is DENY_ALL


def test_user_claim_and_fields_are_configurable() -> None:
    ident = IdentityFilter(user_field="readers", group_field="teams", user_claim="email")
    claims = OIDCClaims(sub="s", email="a@example.test", email_verified=True,
                        preferred_username="alice")
    assert _dump(ident.build(claims)) == {"should": [_any("readers", ["a@example.test"])]}


def test_an_unverified_email_is_no_identity() -> None:
    ident = IdentityFilter(user_claim="email")
    claims = OIDCClaims(sub="s", email="boss@example.test", preferred_username="mallory")
    assert ident.build(claims) is DENY_ALL
    assert _dump(ident.build(claims.model_copy(update={"groups": ["/team"]}))) == {
        "should": [_any("acl_groups", ["/team"])]
    }


@pytest.mark.parametrize(
    ("user_field", "group_field"),
    [("", "g"), ("u", ""), ("same", "same"), ("acl.users", "g"), ("u", "groups[]"),
     ('"u"', "g"), ("u\n", "g")],
)
def test_invalid_fields_are_refused(user_field: str, group_field: str) -> None:
    with pytest.raises(ValueError):
        IdentityFilter(user_field=user_field, group_field=group_field)


def test_collections_match_names_and_globs() -> None:
    ident = IdentityFilter(collections=("nc-*", "files"))
    assert ident.configured_for("nc-team")
    assert ident.configured_for("files")
    assert not ident.configured_for("files-old")
    assert not ident.configured_for("NC-team")
    assert not IdentityFilter().configured_for("anything")


@pytest.mark.parametrize(
    "user_filter",
    [
        {"must": [{"key": "acl_users", "match": {"value": "bob"}}]},
        {"should": [{"must_not": [{"key": "acl_groups[]", "match": {"any": ["/x"]}}]}]},
        {"must": [{"nested": {"key": "acl_users.inner", "filter": {"must": []}}}]},
        {"must": [{"is_empty": {"key": "acl_groups"}}]},
        {"must": [{"key": '"acl_users"', "match": {"value": "bob"}}]},
        {"must": [{"key": '"acl_groups"[]', "match": {"value": "/x"}}]},
        {"min_should": {"conditions": [{"key": "acl_users", "match": {"value": "x"}}],
                        "min_count": 1}},
    ],
)
def test_filters_on_rights_fields_are_found(user_filter: dict[str, Any]) -> None:
    assert IdentityFilter().referenced_fields(user_filter) & FIELDS


def test_other_filters_pass() -> None:
    flt = {"must": [{"key": "source", "match": {"value": "acl_users"}},
                    {"key": "acl_users_note", "match": {"value": "x"}}]}
    assert IdentityFilter().referenced_fields(flt) == set()
    assert IdentityFilter().referenced_fields(None) == set()


def test_redact_removes_only_the_rights_fields() -> None:
    ident = IdentityFilter()
    payload = {"source": "a.md", "acl_users": ["a"], "acl_groups": ["/t"], "text": "x"}
    assert ident.redact(payload) == {"source": "a.md", "text": "x"}
    assert ident.redact(None) is None


# --- the marker in the stored grant ----------------------------------------------


def test_policy_without_marker_keeps_its_stored_shape() -> None:
    entry = AclEntry(role="r", collection="c", access="r",
                     doc_policy=DocPolicy(default="deny", conditions=[
                         DocCondition(field="source", mode="allow", values=["a.md"])]))
    payload = make_acl_point(entry).payload
    assert payload == {
        "role": "r", "collection": "c", "access": "r",
        "doc_policy": {"default": "deny", "conditions": [
            {"field": "source", "mode": "allow", "values": ["a.md"]}]},
    }
    assert make_acl_point(AclEntry(role="r", collection="c", access="r")).payload == {
        "role": "r", "collection": "c", "access": "r", "doc_policy": None,
    }


class _DocPolicyBefore(BaseModel):
    """DocPolicy as releases 0.2.0 to 0.5.0 declare it."""

    model_config = ConfigDict(extra="forbid")
    default: str
    conditions: list[DocCondition] = []


class _AclEntryBefore(BaseModel):
    """AclEntry as releases 0.2.0 to 0.5.0 declare it."""

    model_config = ConfigDict(extra="ignore")
    role: str
    collection: str
    access: str
    doc_policy: _DocPolicyBefore | None = None


def test_marked_grant_is_unreadable_for_earlier_releases() -> None:
    marked = AclEntry(role="r", collection="c", access="r",
                      doc_policy=DocPolicy(default="allow", identity_filter="v1"))
    payload = make_acl_point(marked).payload
    assert payload is not None
    assert payload["doc_policy"]["identity_filter"] == IDENTITY_MARKER
    with pytest.raises(ValidationError):
        _AclEntryBefore(**payload)
    # An unmarked grant written by this release stays readable for them.
    plain = make_acl_point(AclEntry(role="r", collection="c", access="r")).payload
    assert plain is not None
    _AclEntryBefore(**plain)


def test_grant_from_a_later_release_is_refused() -> None:
    with pytest.raises(ValidationError):
        AclEntry(role="r", collection="c", access="r", scope="later")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        DocPolicy(default="allow", identity_filter="v2")  # type: ignore[arg-type]


class _Resolver:
    def __init__(self, mapping: dict[str, list[CollectionAccess]]) -> None:
        self._mapping = mapping

    async def get_mapping(self) -> dict[str, list[CollectionAccess]]:
        return self._mapping


async def test_one_marked_grant_makes_the_filter_mandatory() -> None:
    marked = DocPolicy(default="allow", identity_filter="v1")
    builder = QdrantJWTBuilder(
        secret="s" * 32, admin_role="admin", ttl_seconds=60,
        resolver=_Resolver({  # type: ignore[arg-type]
            "team": [CollectionAccess(collection="c", access="r", doc_policy=marked)],
            "other": [CollectionAccess(collection="c", access="rw", doc_policy=None)],
        }),
    )
    token = await builder.build(OIDCClaims(sub="s", realm_roles=["team", "other"]))
    (rule,) = token.access_rules
    assert rule.access == "rw"
    assert rule.doc_policy is None  # the most-permissive policy merge
    assert rule.identity_required is True  # ... cannot drop the identity layer


# --- through the tools ------------------------------------------------------------


def _filter_of(qdrant: Any, call: str, key: str = "query_filter") -> dict[str, Any]:
    (kwargs,) = qdrant.called(call)
    flt = kwargs[key]
    assert isinstance(flt, Filter)
    data: dict[str, Any] = flt.model_dump(exclude_none=True)
    return data


def _grant(collection: str = "nc-team", access: str = "r", policy: Any = None) -> Any:
    return {"team": [CollectionAccess(collection=collection, access=access, doc_policy=policy)]}


async def test_search_is_narrowed_to_the_caller(mcp_client: Any) -> None:
    async with mcp_client(["team"], _grant(), ["nc-team"], user="alice",
                          groups=["/team"], settings=SETTINGS) as (mcp, qdrant):
        qdrant.payload = {"source": "a.md", "acl_users": ["alice", "bob"],
                          "acl_groups": ["/gf"], "text": "x"}
        result = structured(await mcp.call(
            "search_collection", {"collection": "nc-team", "vector": [0.1, 0.2]}))
    assert result["results"][0]["payload"] == {"source": "a.md", "text": "x"}
    assert _filter_of(qdrant, "query_points") == {"must": [{"should": [
        _any("acl_users", ["alice"]), _any("acl_groups", ["/team"])]}]}


async def test_caller_filter_and_doc_policy_still_apply(mcp_client: Any) -> None:
    policy = DocPolicy(default="deny", conditions=[
        DocCondition(field="acl_tags", mode="allow", values=["public"])])
    user_filter = {"must": [{"key": "source", "match": {"value": "a.md"}}]}
    async with mcp_client(["team"], _grant(policy=policy), ["nc-team"], user="alice",
                          settings=SETTINGS) as (mcp, qdrant):
        structured(await mcp.call("scroll_collection", {
            "collection": "nc-team", "query_filter": user_filter}))
    assert _filter_of(qdrant, "scroll", "scroll_filter") == {"must": [
        user_filter,
        {"must": [_any("acl_tags", ["public"])]},
        {"should": [_any("acl_users", ["alice"])]},
    ]}


async def test_text_search_and_documents_are_narrowed(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with mcp_client(["team"], _grant(), ["nc-team"], groups=["/team"],
                          settings=SETTINGS) as (mcp, qdrant):
        monkeypatch.setattr(httpx, "AsyncClient", _Embeddings)
        qdrant.payload = {"source": "a.md", "acl_groups": ["/team"]}
        text = structured(await mcp.call(
            "search_collection_by_text", {"collection": "nc-team", "query": "offer"}))
        structured(await mcp.call("list_documents", {"collection": "nc-team"}))
    assert text["results"][0]["payload"] == {"source": "a.md"}
    expected = {"must": [{"should": [_any("acl_groups", ["/team"])]}]}
    assert _filter_of(qdrant, "query_points") == expected
    assert _filter_of(qdrant, "facet", "facet_filter") == expected


async def test_no_identity_returns_nothing_without_asking_qdrant(mcp_client: Any) -> None:
    async with mcp_client(["team"], _grant(), ["nc-team"], user=None,
                          groups=["svc-backup"],
                          settings={**SETTINGS, "rbac_identity_group_denylist": "svc-*"},
                          ) as (mcp, qdrant):
        search = structured(await mcp.call(
            "search_collection", {"collection": "nc-team", "vector": [0.1]}))
        scroll = structured(await mcp.call("scroll_collection", {"collection": "nc-team"}))
        docs = structured(await mcp.call("list_documents", {"collection": "nc-team"}))
    assert search == {"results": [], "count": 0}
    assert scroll == {"results": [], "next_offset": None}
    assert docs == {"documents": [], "count": 0, "truncated": False}
    assert not qdrant.called("query_points") and not qdrant.called("scroll")
    assert not qdrant.called("facet")


async def test_marked_grant_is_filtered_without_configuration(mcp_client: Any) -> None:
    marked = DocPolicy(default="allow", identity_filter="v1")
    async with mcp_client(["team"], _grant("legacy", policy=marked), ["legacy"],
                          user="alice") as (mcp, qdrant):
        structured(await mcp.call("search_collection", {"collection": "legacy",
                                                        "vector": [0.1]}))
    assert _filter_of(qdrant, "query_points") == {"must": [{"should": [
        _any("acl_users", ["alice"])]}]}


async def test_filtering_on_the_rights_fields_is_refused(mcp_client: Any) -> None:
    flt = {"must": [{"key": "acl_users", "match": {"value": "bob"}}]}
    async with mcp_client(["team"], _grant(), ["nc-team"], user="alice",
                          settings=SETTINGS) as (mcp, qdrant):
        result = await mcp.call("scroll_collection",
                                {"collection": "nc-team", "query_filter": flt})
    assert "invalid_input: query_filter: acl_users" in error_text(result)
    assert not qdrant.called("scroll")


@pytest.mark.parametrize(("tool", "arguments"), [
    ("upsert_points", {"points": [{"id": 1, "vector": [0.1],
                                   "payload": {"acl_users": ["mallory"]}}]}),
    ("delete_points", {"point_ids": [1]}),
])
async def test_writes_need_global_manage(
    mcp_client: Any, tool: str, arguments: dict[str, Any]
) -> None:
    async with mcp_client(["team"], _grant(access="rw"), ["nc-team"], user="alice",
                          settings=SETTINGS) as (mcp, qdrant):
        result = await mcp.call(tool, {"collection": "nc-team", **arguments})
    assert error_text(result).startswith("forbidden")
    assert not qdrant.called("upsert") and not qdrant.called("delete")


@pytest.mark.parametrize(("settings", "policy"), [
    (SETTINGS, None), ({}, DocPolicy(default="allow", identity_filter="v1")),
])
async def test_the_rights_answers_agree_with_the_refused_writes(
    mcp_client: Any, settings: dict[str, Any], policy: Any
) -> None:
    grants = {"team": [
        CollectionAccess(collection="nc-team", access="rw", doc_policy=policy),
        CollectionAccess(collection="plain", access="rw"),
    ]}
    resources = [{"type": "collection", "id": name} for name in ("nc-team", "plain")]
    async with mcp_client(["team"], grants, ["nc-team", "plain"], user="alice",
                          settings=settings) as (mcp, _):
        scopes = structured(await mcp.call("describe_access", {}))["scopes"]
        allowed = {
            right: [row["allowed"] for row in structured(await mcp.call(
                "check_access", {"resources": resources, "right": right}))["results"]]
            for right in ("read", "write", "delete")
        }
    assert [(s["ids_or_pattern"], s["rights"]) for s in scopes] == [
        (["plain"], ["read", "write", "delete"]), (["nc-team"], ["read"])]
    assert allowed == {"read": [True, True], "write": [False, True], "delete": [False, True]}


async def test_global_manage_is_not_filtered(mcp_client: Any) -> None:
    async with mcp_client([ADMIN_ROLE], {}, ["nc-team"], settings=SETTINGS) as (mcp, qdrant):
        qdrant.payload = {"source": "a.md", "acl_users": ["alice"]}
        result = structured(await mcp.call(
            "search_collection", {"collection": "nc-team", "vector": [0.1]}))
        upsert = await mcp.call("upsert_points", {"collection": "nc-team", "points": [
            {"id": 1, "vector": [0.1], "payload": {"acl_users": ["alice"]}}]})
    assert result["results"][0]["payload"] == {"source": "a.md", "acl_users": ["alice"]}
    assert qdrant.called("query_points")[0]["query_filter"] is None
    structured(upsert)


async def test_other_collections_are_unchanged(mcp_client: Any) -> None:
    async with mcp_client(["team"], _grant("plain", access="rw"), ["plain"], user="alice",
                          settings=SETTINGS) as (mcp, qdrant):
        qdrant.payload = {"source": "a.md", "acl_users": ["bob"]}
        result = structured(await mcp.call(
            "search_collection", {"collection": "plain", "vector": [0.1]}))
        structured(await mcp.call("upsert_points", {"collection": "plain", "points": [
            {"id": 1, "vector": [0.1]}]}))
    assert result["results"][0]["payload"] == {"source": "a.md", "acl_users": ["bob"]}
    assert qdrant.called("query_points")[0]["query_filter"] is None
    assert not qdrant.called("create_payload_index")


async def test_rights_fields_are_indexed_once(mcp_client: Any) -> None:
    async with mcp_client(["team"], _grant(), ["nc-team"], user="alice",
                          settings=SETTINGS) as (mcp, qdrant):
        for _ in range(3):
            structured(await mcp.call(
                "search_collection", {"collection": "nc-team", "vector": [0.1]}))
    indexed = [(c["collection_name"], c["field_name"])
               for c in qdrant.called("create_payload_index")]
    assert indexed == [("nc-team", "acl_groups"), ("nc-team", "acl_users")]


async def test_grant_on_identity_collection_carries_the_marker(mcp_client: Any) -> None:
    policy = {"default": "deny",
              "conditions": [{"field": "acl_tags", "mode": "allow", "values": ["x"]}]}
    async with mcp_client([ADMIN_ROLE], collections=["nc-team"],
                          settings=SETTINGS) as (mcp, qdrant):
        plain = structured(await mcp.call(
            "grant_access", {"role": "team", "collection": "nc-team", "access": "r"}))
        with_policy = structured(await mcp.call("grant_access", {
            "role": "gf", "collection": "nc-team", "access": "r", "doc_policy": policy}))
        other = structured(await mcp.call(
            "grant_access", {"role": "team", "collection": "plain", "access": "r"}))
    assert plain["granted"]["doc_policy"] == {
        "default": "allow", "conditions": [], "identity_filter": "v1"}
    assert with_policy["granted"]["doc_policy"] == {**policy, "identity_filter": "v1"}
    assert other["granted"]["doc_policy"] is None
    stored = [call["points"][0].payload for call in qdrant.called("upsert")]
    assert stored[0]["doc_policy"]["identity_filter"] == "v1"
    assert stored[2] == {"role": "team", "collection": "plain", "access": "r",
                         "doc_policy": None}


async def test_identity_marker_cannot_be_sent_by_a_caller(mcp_client: Any) -> None:
    policy = {"default": "allow", "conditions": [], "identity_filter": "v1"}
    async with mcp_client([ADMIN_ROLE], collections=["plain"]) as (mcp, _):
        result = await mcp.call("grant_access", {
            "role": "team", "collection": "plain", "access": "r", "doc_policy": policy})
    assert "invalid_input: doc_policy" in error_text(result)
