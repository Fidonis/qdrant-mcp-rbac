"""Where roles and groups come from in the token, and global manage grants."""
from __future__ import annotations

from typing import Any

import pytest
from conftest import ADMIN_ROLE as APP_ADMIN_ROLE
from conftest import error_text, structured
from fakes.oidc import AUDIENCE, ISSUER, FakeIssuer

from auth.oidc import ClaimMapping, OIDCValidator
from config import split_list


@pytest.fixture
def issuer() -> FakeIssuer:
    return FakeIssuer()


def _validator(issuer: FakeIssuer, mapping: ClaimMapping | None = None) -> OIDCValidator:
    return OIDCValidator(ISSUER, AUDIENCE, transport=issuer.transport(), claim_mapping=mapping)


def _mixed_token(issuer: FakeIssuer, **extra: Any) -> str:
    return issuer.token(
        roles=["realm-role"],
        client_roles={"librechat": ["client-role"], "other-app": ["admin"]},
        extra=extra or None,
    )


@pytest.mark.parametrize(("extra", "verified"), [
    ({"email_verified": True}, True), ({"email_verified": False}, False),
    ({"email_verified": "false"}, False), ({}, False),
])
async def test_email_counts_as_verified_only_when_the_token_says_so(
    issuer: FakeIssuer, extra: dict[str, Any], verified: bool
) -> None:
    claims = await _validator(issuer).validate(
        _mixed_token(issuer, email="a@example.test", **extra)
    )
    assert claims.email == "a@example.test"
    assert claims.email_verified is verified


# --- role source --------------------------------------------------------------


async def test_default_reads_realm_and_every_client(issuer: FakeIssuer) -> None:
    claims = await _validator(issuer).validate(_mixed_token(issuer))
    assert claims.all_roles == ["realm-role", "client-role", "admin"]


async def test_realm_source_ignores_client_roles(issuer: FakeIssuer) -> None:
    claims = await _validator(issuer, ClaimMapping(role_source="realm")).validate(
        _mixed_token(issuer)
    )
    assert claims.all_roles == ["realm-role"]
    assert claims.client_roles == []


async def test_client_source_ignores_realm_roles(issuer: FakeIssuer) -> None:
    claims = await _validator(issuer, ClaimMapping(role_source="client")).validate(
        _mixed_token(issuer)
    )
    assert claims.realm_roles == []
    assert claims.client_roles == ["client-role", "admin"]


@pytest.mark.parametrize("source", ["both", "client"])
async def test_role_clients_limit_the_client_roles(issuer: FakeIssuer, source: Any) -> None:
    mapping = ClaimMapping(role_source=source, role_clients=frozenset({"librechat"}))
    claims = await _validator(issuer, mapping).validate(_mixed_token(issuer))
    assert "admin" not in claims.all_roles
    assert "client-role" in claims.all_roles


def test_split_list_drops_blanks() -> None:
    assert split_list(" a, ,b ,") == ["a", "b"]
    assert split_list("") == []


# --- groups -------------------------------------------------------------------


async def test_groups_are_read_from_the_groups_claim(issuer: FakeIssuer) -> None:
    token = _mixed_token(issuer, groups=["/team", "/gf"])
    claims = await _validator(issuer).validate(token)
    assert claims.groups == ["/team", "/gf"]


async def test_groups_claim_name_is_configurable(issuer: FakeIssuer) -> None:
    token = _mixed_token(issuer, groups=["/ignored"], memberOf=["/team"])
    claims = await _validator(issuer, ClaimMapping(groups_claim="memberOf")).validate(token)
    assert claims.groups == ["/team"]


@pytest.mark.parametrize(
    "value", [None, "/team", {"0": "/team"}, 7, [None, 3, "", {"x": 1}]]
)
async def test_malformed_groups_yield_no_groups(issuer: FakeIssuer, value: Any) -> None:
    token = issuer.token(extra={"groups": value})
    claims = await _validator(issuer).validate(token)
    assert claims.groups == []


async def test_only_string_groups_are_kept(issuer: FakeIssuer) -> None:
    token = issuer.token(extra={"groups": ["/team", 3, None, "", "/gf"]})
    claims = await _validator(issuer).validate(token)
    assert claims.groups == ["/team", "/gf"]


# --- manage grants are global -------------------------------------------------


async def test_manage_grant_on_a_named_collection_is_refused(mcp_client: Any) -> None:
    async with mcp_client([APP_ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        result = await mcp.call(
            "grant_access", {"role": "ops", "collection": "c", "access": "m"}
        )
    assert "invalid_input: collection" in error_text(result)
    assert qdrant.called("upsert") == []


async def test_manage_grant_on_star_is_stored(mcp_client: Any) -> None:
    async with mcp_client([APP_ADMIN_ROLE], collections=["c"]) as (mcp, _):
        result = await mcp.call(
            "grant_access", {"role": "ops", "collection": "*", "access": "m"}
        )
    assert structured(result)["granted"]["access"] == "m"
