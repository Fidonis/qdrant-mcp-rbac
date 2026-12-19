"""Grants held by groups and persons next to roles."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from conftest import ADMIN_ROLE, error_text, structured
from pydantic import BaseModel, ConfigDict, ValidationError

from auth.acl import AclResolver, acl_point_id, make_acl_point
from auth.holders import caller_holders, holder_error, holder_type
from auth.identity import IdentityFilter
from auth.jwt_builder import QdrantJWTBuilder
from auth.models import AclEntry, CollectionAccess, DocCondition, DocPolicy, OIDCClaims

READ = [CollectionAccess(collection="docs", access="r")]


# --- the holder in the role argument -------------------------------------------


@pytest.mark.parametrize(("holder", "kind"), [
    ("finance", "role"), ("group:/finance", "group"), ("group:finance", "group"),
    ("user:6f1c-42", "user"), ("Group:/finance", "role"), ("users", "role"),
])
def test_holder_type_follows_the_prefix(holder: str, kind: str) -> None:
    assert holder_type(holder) == kind


@pytest.mark.parametrize("holder", [
    "finance", "group:/finance", "group:/Sales/EU", "user:6f1c-42", "user:a b", "usergroup",
])
def test_valid_holders(holder: str) -> None:
    assert holder_error(holder) is None


@pytest.mark.parametrize(("holder", "reason"), [
    ("group:", "needs a name"), ("user:", "needs a name"), ("group:  ", "needs a name"),
    ("group: /finance", "whitespace"), ("user:abc ", "whitespace"),
    ("Group:/finance", "prefix"), ("USER:abc", "prefix"),
])
def test_invalid_holders(holder: str, reason: str) -> None:
    problem = holder_error(holder)
    assert problem is not None
    assert reason in problem


def test_caller_holders_drop_roles_that_look_like_holders() -> None:
    holders = caller_holders(
        ["finance", "user:victim", "group:/admins", "finance"], ["/sales", "/sales"], "me"
    )
    assert holders == ["finance", "group:/sales", "user:me"]


# --- the stored grant ---------------------------------------------------------------


def _marked(kind: str, **policy: Any) -> DocPolicy:
    return DocPolicy(**{"default": "allow", **policy}, holder=kind)


def test_group_grant_stores_its_marker_in_the_doc_policy() -> None:
    entry = AclEntry(role="group:/finance", collection="docs", access="r",
                     doc_policy=_marked("group"))
    point = make_acl_point(entry)
    assert point.payload == {
        "role": "group:/finance", "collection": "docs", "access": "r",
        "doc_policy": {"default": "allow", "conditions": [], "holder": "group"},
    }
    assert point.id == acl_point_id("group:/finance", "docs")
    assert point.id != acl_point_id("/finance", "docs")


def test_role_grant_keeps_its_stored_shape() -> None:
    payload = make_acl_point(AclEntry(role="finance", collection="docs", access="r")).payload
    assert payload == {"role": "finance", "collection": "docs", "access": "r", "doc_policy": None}
    policy = DocPolicy(default="deny", conditions=[
        DocCondition(field="source", mode="allow", values=["a.md"])])
    payload = make_acl_point(
        AclEntry(role="finance", collection="docs", access="r", doc_policy=policy)).payload
    assert payload is not None
    assert "holder" not in payload["doc_policy"]


@pytest.mark.parametrize(("role", "kind"), [
    ("group:/finance", None), ("user:abc", None), ("user:abc", "group"),
    ("finance", "group"), ("group:/finance", "user"),
])
def test_marker_must_fit_the_prefix(role: str, kind: Any) -> None:
    policy = None if kind is None else _marked(kind)
    with pytest.raises(ValidationError):
        AclEntry(role=role, collection="docs", access="r", doc_policy=policy)


class _DocPolicyBefore(BaseModel):
    """DocPolicy as releases 0.2.0 to 0.6.0 declare it (unknown fields refused)."""

    model_config = ConfigDict(extra="forbid")
    default: str
    conditions: list[DocCondition] = []
    identity_filter: str | None = None


class _AclEntryBefore(BaseModel):
    """AclEntry as releases 0.2.0 to 0.5.x declare it (unknown fields ignored)."""

    model_config = ConfigDict(extra="ignore")
    role: str
    collection: str
    access: str
    doc_policy: _DocPolicyBefore | None = None


def test_group_and_person_grants_are_unreadable_for_earlier_releases() -> None:
    for role, kind in (("group:/finance", "group"), ("user:abc", "user")):
        payload = make_acl_point(
            AclEntry(role=role, collection="docs", access="r", doc_policy=_marked(kind))
        ).payload
        assert payload is not None
        with pytest.raises(ValidationError):
            _AclEntryBefore(**payload)
    plain = make_acl_point(AclEntry(role="finance", collection="docs", access="r")).payload
    assert plain is not None
    _AclEntryBefore(**plain)


async def test_marker_policy_admits_like_no_policy() -> None:
    builder = _builder({
        "finance": [CollectionAccess(collection="docs", access="r", doc_policy=DocPolicy(
            default="deny", conditions=[DocCondition(field="s", mode="allow", values=["a"])]))],
        "group:/finance": [CollectionAccess(collection="docs", access="r",
                                            doc_policy=_marked("group"))],
    })
    token = await builder.build(
        OIDCClaims(sub="a", realm_roles=["finance"], groups=["/finance"]))
    policy = token.access_rules[0].doc_policy
    assert policy is not None
    assert policy.default == "allow"
    assert policy.conditions == []


class _AclClient:
    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self._payloads = payloads

    async def scroll(self, **kwargs: Any) -> Any:
        return [SimpleNamespace(id=i, payload=p) for i, p in enumerate(self._payloads)], None


async def test_resolver_skips_holders_without_a_fitting_marker() -> None:
    resolver = AclResolver("http://qdrant:6333", "_rbac_acl", 60, lambda: "token")
    base = {"collection": "docs", "access": "r"}
    def marked(kind: str) -> dict[str, Any]:
        return {"default": "allow", "conditions": [], "holder": kind}

    entries = await resolver._scroll_all(_AclClient([  # type: ignore[arg-type]
        {**base, "role": "finance"},
        {**base, "role": "group:/finance", "doc_policy": marked("group")},
        {**base, "role": "user:abc", "doc_policy": marked("user")},
        {**base, "role": "group:/unmarked"},
        {**base, "role": "user:abc", "doc_policy": marked("group")},
        {**base, "role": "plain", "doc_policy": marked("user")},
    ]))
    assert [e.role for e in entries] == ["finance", "group:/finance", "user:abc"]


# --- matching in the JWT builder -----------------------------------------------------


class _Resolver:
    def __init__(self, mapping: dict[str, list[CollectionAccess]]) -> None:
        self._mapping = mapping

    async def get_mapping(self) -> dict[str, list[CollectionAccess]]:
        return self._mapping


def _builder(
    mapping: dict[str, list[CollectionAccess]], identity: IdentityFilter | None = None
) -> QdrantJWTBuilder:
    return QdrantJWTBuilder(
        "s" * 32, ADMIN_ROLE, 60, _Resolver(mapping),  # type: ignore[arg-type]
        groups_of=(identity or IdentityFilter()).groups_of,
    )


async def test_group_grant_reaches_its_members() -> None:
    builder = _builder({"group:/finance": READ})
    member = await builder.build(OIDCClaims(sub="a", groups=["/finance"]))
    other = await builder.build(OIDCClaims(sub="b", groups=["/sales", "finance"]))
    assert [r.collection for r in member.access_rules] == ["docs"]
    assert other.access_rules == []


async def test_person_grant_reaches_that_person_only() -> None:
    builder = _builder({"user:6f1c-42": READ})
    person = await builder.build(OIDCClaims(sub="6f1c-42", preferred_username="alice"))
    other = await builder.build(OIDCClaims(sub="7a2d-99", preferred_username="6f1c-42"))
    assert [r.collection for r in person.access_rules] == ["docs"]
    assert other.access_rules == []


async def test_role_named_like_a_holder_matches_nothing() -> None:
    builder = _builder({"user:6f1c-42": READ, "group:/admins": READ})
    token = await builder.build(OIDCClaims(
        sub="attacker", realm_roles=["group:/admins"], client_roles=["user:6f1c-42"]))
    assert token.access_rules == []
    assert token.has_global_manage is False


async def test_denied_group_gives_no_grant() -> None:
    identity = IdentityFilter(group_denylist=("/svc-*",))
    builder = _builder({"group:/svc-ingest": READ}, identity)
    token = await builder.build(OIDCClaims(sub="a", groups=["/svc-ingest"]))
    assert token.access_rules == []


async def test_group_manage_grant_gives_global_manage() -> None:
    builder = _builder({"group:/qdrant-ops": [CollectionAccess(collection="*", access="m")]})
    token = await builder.build(OIDCClaims(sub="a", groups=["/qdrant-ops"]))
    assert token.has_global_manage is True


async def test_role_group_and_person_grants_merge_per_collection() -> None:
    builder = _builder({
        "finance": [CollectionAccess(collection="docs", access="r")],
        "group:/finance": [CollectionAccess(collection="docs", access="rw")],
        "user:a": [CollectionAccess(collection="notes", access="r")],
    })
    token = await builder.build(
        OIDCClaims(sub="a", realm_roles=["finance"], groups=["/finance"]))
    assert {(r.collection, r.access) for r in token.access_rules} == {
        ("docs", "rw"), ("notes", "r")}


# --- over MCP -----------------------------------------------------------------------


async def test_group_member_reads_and_others_do_not(mcp_client: Any) -> None:
    grants = {"group:/finance": READ}
    async with mcp_client(grants=grants, collections=["docs"],
                          groups=["/finance"]) as (mcp, _):
        structured(await mcp.call("search_collection", {"collection": "docs", "vector": [0.1]}))
        rights = structured(await mcp.call("describe_access", {}))
    assert rights["scopes"] == [
        {"resource_type": "collection", "ids_or_pattern": ["docs"], "rights": ["read"]}]
    async with mcp_client(grants=grants, collections=["docs"], groups=["/sales"]) as (mcp, _):
        result = await mcp.call("search_collection", {"collection": "docs", "vector": [0.1]})
    error_text(result)


async def test_person_reads_by_sub(mcp_client: Any) -> None:
    # The test client's token carries sub "sub-test".
    async with mcp_client(grants={"user:sub-test": READ}, collections=["docs"]) as (mcp, _):
        structured(await mcp.call("search_collection", {"collection": "docs", "vector": [0.1]}))
    async with mcp_client(grants={"user:someone-else": READ}, collections=["docs"]) as (mcp, _):
        result = await mcp.call("search_collection", {"collection": "docs", "vector": [0.1]})
    error_text(result)


async def test_denylist_of_the_identity_filter_applies(mcp_client: Any) -> None:
    async with mcp_client(grants={"group:/svc-ingest": READ}, collections=["docs"],
                          groups=["/svc-ingest"],
                          settings={"rbac_identity_group_denylist": "/svc-*"}) as (mcp, _):
        result = await mcp.call("search_collection", {"collection": "docs", "vector": [0.1]})
    error_text(result)


async def test_grant_and_revoke_for_a_group_and_a_person(mcp_client: Any) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["docs"]) as (mcp, qdrant):
        group = structured(await mcp.call(
            "grant_access", {"role": "group:/finance", "collection": "docs", "access": "r"}))
        person = structured(await mcp.call(
            "grant_access", {"role": "user:6f1c-42", "collection": "docs", "access": "rw"}))
        role = structured(await mcp.call(
            "grant_access", {"role": "finance", "collection": "docs", "access": "r"}))
        removed = structured(await mcp.call(
            "revoke_access", {"role": "group:/finance", "collection": "docs"}))
    assert group["granted"]["holder_type"] == "group"
    assert person["granted"]["holder_type"] == "user"
    assert role["granted"]["holder_type"] == "role"
    assert group["granted"]["doc_policy"] == {
        "default": "allow", "conditions": [], "holder": "group"}
    stored = [call["points"][0].payload for call in qdrant.called("upsert")]
    assert stored[0]["doc_policy"]["holder"] == "group"
    assert stored[1]["doc_policy"]["holder"] == "user"
    assert stored[2] == {"role": "finance", "collection": "docs", "access": "r",
                         "doc_policy": None}
    assert removed == {"removed": True}
    assert qdrant.called("delete")[0]["points_selector"] == [
        acl_point_id("group:/finance", "docs")]


@pytest.mark.parametrize("holder", ["group:", "user: abc", "Group:/finance"])
async def test_malformed_holder_is_refused(mcp_client: Any, holder: str) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["docs"]) as (mcp, qdrant):
        result = await mcp.call(
            "grant_access", {"role": holder, "collection": "docs", "access": "r"})
    assert "invalid_input: role" in error_text(result)
    assert qdrant.called("upsert") == []


async def test_list_acl_names_the_holder_type(mcp_client: Any) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["docs"]) as (mcp, qdrant):
        qdrant.payload = {"role": "group:/finance", "collection": "docs", "access": "r",
                          "doc_policy": {"default": "allow", "conditions": [],
                                         "holder": "group"}}
        listed = structured(await mcp.call("list_acl", {"role": "group:/finance"}))
        qdrant.payload = {"role": "finance", "collection": "docs", "access": "r"}
        roles = structured(await mcp.call("list_acl", {}))
    assert listed["entries"][0]["holder_type"] == "group"
    flt = qdrant.called("scroll")[0]["scroll_filter"]
    assert flt.must[0].key == "role"
    assert flt.must[0].match.value == "group:/finance"
    assert roles["entries"][0]["holder_type"] == "role"


async def test_policy_and_identity_marker_are_kept_next_to_the_holder(mcp_client: Any) -> None:
    policy = {"default": "allow",
              "conditions": [{"field": "acl_tags", "mode": "deny", "values": ["x"]}]}
    async with mcp_client([ADMIN_ROLE], collections=["nc-team"],
                          settings={"rbac_identity_collections": "nc-*"}) as (mcp, _):
        result = structured(await mcp.call("grant_access", {
            "role": "user:abc", "collection": "nc-team", "access": "r", "doc_policy": policy}))
    assert result["granted"]["doc_policy"] == {
        **policy, "holder": "user", "identity_filter": "v1"}


async def test_holder_marker_cannot_be_sent_by_a_caller(mcp_client: Any) -> None:
    policy = {"default": "allow", "conditions": [], "holder": "group"}
    async with mcp_client([ADMIN_ROLE], collections=["docs"]) as (mcp, qdrant):
        result = await mcp.call("grant_access", {
            "role": "finance", "collection": "docs", "access": "r", "doc_policy": policy})
    assert "invalid_input: doc_policy" in error_text(result)
    assert qdrant.called("upsert") == []
