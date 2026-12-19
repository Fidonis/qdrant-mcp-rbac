"""Signing keys fetched over an internal address (OIDC_JWKS_URL, OIDC_DISCOVERY_URL).

The container may have no route to the public issuer URL. These tests serve
the keys from an internal host only: any request to the public host fails, as
it would without a route.
"""
from __future__ import annotations

import httpx
import pytest
from conftest import make_settings
from fakes.oidc import AUDIENCE, ISSUER, FakeIssuer

from auth.oidc import InvalidTokenError, OIDCValidator

INTERNAL = "http://keycloak:8080/realms/papaia"
INTERNAL_JWKS = f"{INTERNAL}/protocol/openid-connect/certs"
INTERNAL_DISCOVERY = f"{INTERNAL}/.well-known/openid-configuration"
PUBLIC_HOST = httpx.URL(ISSUER).host


class _InternalOnly:
    """Serves discovery and keys on the internal host; the public host is unreachable."""

    def __init__(self, issuer: FakeIssuer, *, discovery_issuer: str = INTERNAL) -> None:
        self.issuer = issuer
        self.discovery_issuer = discovery_issuer
        self.requested: list[str] = []

    def transport(self) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            self.requested.append(str(request.url))
            if request.url.host == PUBLIC_HOST:
                raise httpx.ConnectError("no route to the public issuer", request=request)
            if request.url.path.endswith("/.well-known/openid-configuration"):
                # An internal document names internal URLs (or public ones).
                return httpx.Response(200, json={
                    "issuer": self.discovery_issuer, "jwks_uri": INTERNAL_JWKS,
                })
            if request.url.path.endswith("/certs"):
                return httpx.Response(200, json=self.issuer.jwks())
            return httpx.Response(404)

        return httpx.MockTransport(handler)


@pytest.fixture
def issuer() -> FakeIssuer:
    return FakeIssuer()


async def test_jwks_url_validates_without_a_route_to_the_issuer(issuer: FakeIssuer) -> None:
    internal = _InternalOnly(issuer)
    validator = OIDCValidator(
        ISSUER, AUDIENCE, transport=internal.transport(), jwks_url=INTERNAL_JWKS
    )
    claims = await validator.validate(issuer.token(sub="alice"))
    assert claims.sub == "alice"
    # The keys only, no discovery document and nothing on the public host.
    assert internal.requested == [INTERNAL_JWKS]


async def test_jwks_url_keeps_the_public_issuer_check(issuer: FakeIssuer) -> None:
    internal = _InternalOnly(issuer)
    validator = OIDCValidator(
        ISSUER, AUDIENCE, transport=internal.transport(), jwks_url=INTERNAL_JWKS
    )
    # A token naming the internal issuer is not a token of the configured one.
    with pytest.raises(InvalidTokenError):
        await validator.validate(issuer.token(issuer=INTERNAL))


async def test_discovery_url_is_read_but_its_issuer_is_not_trusted(issuer: FakeIssuer) -> None:
    internal = _InternalOnly(issuer)
    validator = OIDCValidator(
        ISSUER, AUDIENCE, transport=internal.transport(), discovery_url=INTERNAL_DISCOVERY
    )
    claims = await validator.validate(issuer.token(sub="bob"))
    assert claims.sub == "bob"
    assert internal.requested == [INTERNAL_DISCOVERY, INTERNAL_JWKS]
    with pytest.raises(InvalidTokenError):
        await validator.validate(issuer.token(issuer=INTERNAL))


async def test_jwks_url_wins_over_discovery_url(issuer: FakeIssuer) -> None:
    internal = _InternalOnly(issuer)
    validator = OIDCValidator(
        ISSUER, AUDIENCE, transport=internal.transport(),
        jwks_url=INTERNAL_JWKS, discovery_url=INTERNAL_DISCOVERY,
    )
    assert (await validator.validate(issuer.token())).sub == "user-1"
    assert internal.requested == [INTERNAL_JWKS]


async def test_unknown_kid_refreshes_from_the_internal_url(issuer: FakeIssuer) -> None:
    internal = _InternalOnly(issuer)
    validator = OIDCValidator(
        ISSUER, AUDIENCE, transport=internal.transport(), jwks_url=INTERNAL_JWKS
    )
    await validator.validate(issuer.token())
    with pytest.raises(InvalidTokenError):
        await validator.validate(issuer.token(kid="rotated-away"))
    assert internal.requested == [INTERNAL_JWKS, INTERNAL_JWKS]


async def test_without_the_settings_the_public_issuer_is_used(issuer: FakeIssuer) -> None:
    internal = _InternalOnly(issuer)
    validator = OIDCValidator(ISSUER, AUDIENCE, transport=internal.transport())
    with pytest.raises(httpx.ConnectError):
        await validator.validate(issuer.token())
    assert internal.requested == [f"{ISSUER}/.well-known/openid-configuration"]


def test_settings_default_to_the_public_issuer() -> None:
    settings = make_settings()
    assert (settings.oidc_jwks_url, settings.oidc_discovery_url) == ("", "")
    configured = make_settings(oidc_jwks_url=INTERNAL_JWKS)
    assert configured.oidc_jwks_url == INTERNAL_JWKS
