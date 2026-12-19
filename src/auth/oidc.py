"""OIDC bearer-token validator backed by JWKS and OIDC discovery."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Literal, cast

import httpx

# Imported as a module, not by name: PyJWT exports an ``InvalidTokenError`` of
# its own, which would shadow the one this module raises to its callers.
import jwt

from .models import OIDCClaims

logger = logging.getLogger(__name__)

# Asymmetric signing algorithms accepted from OIDC providers. Symmetric (HS*)
# and 'none' are explicitly excluded to prevent algorithm-confusion attacks:
# an attacker controlling only the token cannot mint an HS-signed token using
# the JWKS public key as the HMAC secret.
_ALLOWED_ALGS = frozenset({"RS256", "RS384", "RS512", "ES256", "ES384", "ES512"})


RoleSource = Literal["both", "realm", "client"]


class InvalidTokenError(Exception):
    """Raised when a token cannot be validated."""


@dataclass(frozen=True)
class ClaimMapping:
    """Where roles and groups are read from in a validated token.

    ``role_source`` selects the realm roles (``realm_access``), the client
    roles (``resource_access``) or both. ``role_clients`` limits the client
    roles to the named clients; empty means every client in the token.
    ``groups_claim`` names the claim that lists the caller's groups.
    """

    role_source: RoleSource = "both"
    role_clients: frozenset[str] = field(default_factory=frozenset)
    groups_claim: str = "groups"


class OIDCValidator:
    """Validates OIDC access tokens against a remote JWKS endpoint.

    Discovery and JWKS responses are cached. On unknown `kid` we refresh the
    JWKS once before failing, to handle key rotation gracefully.

    ``jwks_url`` and ``discovery_url`` let the keys be fetched over an internal
    address while tokens still name the public issuer. With ``jwks_url`` the
    keys come from there and no discovery document is read; with only
    ``discovery_url`` the document is read there and its ``jwks_uri`` is used.
    In both cases ``iss`` must equal ``issuer_url`` exactly as configured: an
    internal document may name an internal issuer, which tokens never carry.
    """

    def __init__(
        self,
        issuer_url: str,
        audience: str,
        jwks_cache_ttl: int = 3600,
        http_timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
        claim_mapping: ClaimMapping | None = None,
        jwks_url: str | None = None,
        discovery_url: str | None = None,
    ) -> None:
        self._issuer_url = issuer_url.rstrip("/")
        # The issuer as configured, for the `iss` check when the keys are
        # fetched internally (some providers end their issuer with a slash).
        self._configured_issuer = issuer_url
        self._jwks_url = jwks_url or None
        self._discovery_url = discovery_url or None
        self._audience = audience
        self._claim_mapping = claim_mapping or ClaimMapping()
        self._jwks_cache_ttl = jwks_cache_ttl
        self._http_timeout = http_timeout
        # Seam for tests: lets them serve discovery and JWKS in-process.
        self._transport = transport

        self._discovery: dict[str, Any] | None = None
        self._discovery_fetched_at: float = 0.0
        self._jwks: dict[str, Any] | None = None
        self._jwks_fetched_at: float = 0.0
        # Separate locks: a JWKS refresh must not serialize unrelated
        # discovery fetches, and vice versa.
        self._discovery_lock = asyncio.Lock()
        self._jwks_lock = asyncio.Lock()

    async def validate(self, token: str) -> OIDCClaims:
        """Validate signature, expiry, audience and issuer; return claims."""
        try:
            unverified_header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            logger.info("Rejected token with malformed header")
            raise InvalidTokenError("Malformed token header") from exc

        kid = unverified_header.get("kid")
        key = await self._resolve_key(kid)
        # Derive the algorithm from the JWK itself, not from the token header.
        # Trusting the token's `alg` enables algorithm-confusion attacks.
        alg = _algorithm_for_key(key)
        issuer = await self._issuer_for_validation()

        try:
            # Building the PyJWK inside the try keeps a malformed JWK (a
            # PyJWKError) a plain rejection instead of an unhandled error. The
            # algorithm is passed explicitly so PyJWT infers nothing itself.
            payload = jwt.decode(
                token,
                jwt.PyJWK.from_dict(key, algorithm=alg),
                algorithms=[alg],
                audience=self._audience,
                issuer=issuer,
                options={
                    "verify_signature": True,
                    "verify_aud": True,
                    "verify_iss": True,
                    "verify_exp": True,
                    # verify_exp only checks an expiry that is present; a
                    # token without one would otherwise be a standing key.
                    "require": ["exp"],
                    # `iat` is informational and exp/nbf bound the lifetime.
                    # PyJWT would otherwise refuse a token whose `iat` is
                    # ahead of this host's clock, turning clock skew against
                    # the identity provider into spurious rejections.
                    "verify_iat": False,
                },
            )
        except jwt.ExpiredSignatureError as exc:
            logger.info("Rejected expired token")
            raise InvalidTokenError("Token expired") from exc
        except jwt.PyJWTError as exc:
            # Don't leak token contents into logs.
            logger.info("Token validation failed: %s", exc.__class__.__name__)
            raise InvalidTokenError("Token validation failed") from exc

        return _extract_claims(payload, self._claim_mapping)

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self._http_timeout, transport=self._transport)

    async def _resolve_key(self, kid: str | None) -> dict[str, Any]:
        if kid is None:
            raise InvalidTokenError("Token header missing 'kid'")

        jwks = await self._get_jwks()
        key = _find_key(jwks, kid)
        if key is None:
            # Possible key rotation; force one refresh before giving up.
            logger.info("Unknown kid %s, refreshing JWKS", kid)
            jwks = await self._get_jwks(force_refresh=True)
            key = _find_key(jwks, kid)
        if key is None:
            raise InvalidTokenError("Signing key not found in JWKS")
        return key

    async def _issuer_for_validation(self) -> str:
        if self._jwks_url or self._discovery_url:
            return self._configured_issuer
        discovery = await self._get_discovery()
        return cast(str, discovery.get("issuer", self._issuer_url))

    async def _get_discovery(self) -> dict[str, Any]:
        now = time.monotonic()
        if (
            self._discovery is not None
            and (now - self._discovery_fetched_at) < self._jwks_cache_ttl
        ):
            return self._discovery
        async with self._discovery_lock:
            if (
                self._discovery is not None
                and (time.monotonic() - self._discovery_fetched_at) < self._jwks_cache_ttl
            ):
                return self._discovery
            url = (
                self._discovery_url
                or f"{self._issuer_url}/.well-known/openid-configuration"
            )
            async with self._client() as client:
                response = await client.get(url)
                response.raise_for_status()
                self._discovery = response.json()
                self._discovery_fetched_at = time.monotonic()
        return self._discovery

    async def _get_jwks(self, *, force_refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if (
            not force_refresh
            and self._jwks is not None
            and (now - self._jwks_fetched_at) < self._jwks_cache_ttl
        ):
            return self._jwks
        discovery = {} if self._jwks_url else await self._get_discovery()
        async with self._jwks_lock:
            if (
                not force_refresh
                and self._jwks is not None
                and (time.monotonic() - self._jwks_fetched_at) < self._jwks_cache_ttl
            ):
                return self._jwks
            jwks_uri = self._jwks_url or discovery.get("jwks_uri")
            if not jwks_uri:
                raise InvalidTokenError("OIDC discovery missing 'jwks_uri'")
            async with self._client() as client:
                response = await client.get(jwks_uri)
                response.raise_for_status()
                self._jwks = response.json()
                self._jwks_fetched_at = time.monotonic()
        return self._jwks


def _find_key(jwks: dict[str, Any], kid: str) -> dict[str, Any] | None:
    for key in jwks.get("keys", []):
        if key.get("kid") != kid:
            continue
        # `use` is optional in RFC 7517; if present it must be "sig" for
        # signature verification keys. Skip encryption-only keys.
        if key.get("use") not in (None, "sig"):
            continue
        return cast("dict[str, Any]", key)
    return None


def _algorithm_for_key(key: dict[str, Any]) -> str:
    """Return the signing algorithm to verify with, derived from the JWK.

    Refuses symmetric (HS*) and 'none' algorithms regardless of what the JWK
    or token header claims.
    """
    alg = key.get("alg")
    if alg is None:
        # `alg` is RECOMMENDED but not REQUIRED in RFC 7517. Fall back to a
        # sensible default per key type rather than trusting the token.
        kty = key.get("kty")
        if kty == "RSA":
            return "RS256"
        if kty == "EC":
            return "ES256"
        raise InvalidTokenError(f"Unsupported JWK key type: {kty!r}")
    if alg not in _ALLOWED_ALGS:
        raise InvalidTokenError(f"JWK algorithm not permitted: {alg!r}")
    return cast(str, alg)


def _extract_claims(
    payload: dict[str, Any], mapping: ClaimMapping | None = None
) -> OIDCClaims:
    mapping = mapping or ClaimMapping()
    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub:
        raise InvalidTokenError("Token missing required 'sub' claim")
    try:
        realm_access = payload.get("realm_access") or {}
        resource_access = payload.get("resource_access") or {}
        realm_roles: list[str] = []
        if mapping.role_source in ("both", "realm"):
            realm_roles = list(realm_access.get("roles") or [])
        client_roles: list[str] = []
        if mapping.role_source in ("both", "client"):
            for client, entry in resource_access.items():
                if mapping.role_clients and client not in mapping.role_clients:
                    continue
                client_roles.extend((entry or {}).get("roles") or [])
    except (AttributeError, TypeError) as exc:
        raise InvalidTokenError("Token has malformed role claims") from exc
    return OIDCClaims(
        sub=sub,
        azp=payload.get("azp") if isinstance(payload.get("azp"), str) else None,
        email=payload.get("email"),
        email_verified=payload.get("email_verified") is True,
        preferred_username=payload.get("preferred_username"),
        realm_roles=realm_roles,
        client_roles=client_roles,
        groups=_extract_groups(payload.get(mapping.groups_claim)),
    )


def _extract_groups(value: Any) -> list[str]:
    """The caller's groups as non-empty strings.

    A missing or malformed claim yields no groups rather than a rejected
    token: groups only ever widen what a caller sees through the identity
    filter, so their absence can only narrow it.
    """
    if not isinstance(value, list):
        return []
    return [g for g in value if isinstance(g, str) and g]
