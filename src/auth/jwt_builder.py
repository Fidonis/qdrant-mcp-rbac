"""Build short-lived Qdrant JWTs from validated OIDC claims."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import jwt

from .acl import AclResolver
from .doc_filter import merge_doc_policies
from .holders import caller_holders
from .models import (
    CollectionAccess,
    DocPolicy,
    OIDCClaims,
    QdrantToken,
    access_rank,
)

logger = logging.getLogger(__name__)

# Qdrant validates JWTs against the static api_key as a shared secret, which
# only works with HS256. There is no plausible reason to parameterize this.
_QDRANT_JWT_ALG = "HS256"


def mint_service_token(secret: str, ttl_seconds: int) -> str:
    """Mint a short-lived global-manage Qdrant JWT for server-internal calls.

    Free function (rather than a builder method) so the ACL resolver can be
    wired with a ``functools.partial`` and doesn't need a back-reference to
    the :class:`QdrantJWTBuilder` instance.
    """
    payload = {
        "exp": int(time.time()) + ttl_seconds,
        "access": "m",
    }
    return jwt.encode(payload, secret, algorithm=_QDRANT_JWT_ALG)


def _distinct_groups(claims: OIDCClaims) -> list[str]:
    return list(dict.fromkeys(claims.groups))


class QdrantJWTBuilder:
    """Maps OIDC roles, groups and the subject onto Qdrant access rules and
    signs the resulting JWT.

    Two routes to global-manage:
      1. The OIDC claims contain the configured ``admin_role`` (env-defined
         break-glass admin; a role only, never a group or a person), or
      2. an ACL grant held by the caller has ``access == 'm'``.

    ``groups_of`` gives the caller's groups as grants for ``group:<path>``
    see them; the server passes :meth:`IdentityFilter.groups_of`, so the
    denylist of the identity filter applies to group grants as well.
    """

    def __init__(
        self,
        secret: str,
        admin_role: str,
        ttl_seconds: int,
        resolver: AclResolver,
        groups_of: Callable[[OIDCClaims], list[str]] | None = None,
    ) -> None:
        self._secret = secret
        self._admin_role = admin_role
        self._ttl = ttl_seconds
        self._resolver = resolver
        self._groups_of = groups_of or _distinct_groups

    async def build(self, claims: OIDCClaims) -> QdrantToken:
        if self._admin_role and self._admin_role in claims.all_roles:
            logger.debug("Issuing global-manage token to admin sub=%s", claims.sub)
            return self._build_global_manage_token()

        mapping = await self._resolver.get_mapping()
        access_rules, has_global_manage = self._derive_access(claims, mapping)

        if has_global_manage:
            return self._build_global_manage_token()

        payload: dict[str, Any] = {
            "exp": int(time.time()) + self._ttl,
            "access": [
                {"collection": rule.collection, "access": rule.access}
                for rule in access_rules
            ],
        }
        token = jwt.encode(payload, self._secret, algorithm=_QDRANT_JWT_ALG)

        logger.debug(
            "Issued Qdrant JWT for sub=%s with %d access rules",
            claims.sub,
            len(access_rules),
        )

        return QdrantToken(
            token=token,
            access_rules=access_rules,
            has_global_manage=False,
        )

    def _build_global_manage_token(self) -> QdrantToken:
        payload = {
            "exp": int(time.time()) + self._ttl,
            "access": "m",
        }
        token = jwt.encode(payload, self._secret, algorithm=_QDRANT_JWT_ALG)
        return QdrantToken(token=token, access_rules=[], has_global_manage=True)

    def _derive_access(
        self,
        claims: OIDCClaims,
        mapping: dict[str, list[CollectionAccess]],
    ) -> tuple[list[CollectionAccess], bool]:
        """Reduce the caller's grants to one effective access entry per collection.

        The caller holds the grants of its roles, of ``group:<g>`` for each of
        its groups and of ``user:<sub>`` (:func:`auth.holders.caller_holders`).

        If any matching grant has ``access == 'm'`` we short-circuit to a global
        manage token.

        When the user holds multiple grants on the same collection, the
        effective ``access`` is the most permissive level and the effective
        ``doc_policy`` is the most-permissive merge of the individual policies
        (see :func:`auth.doc_filter.merge_doc_policies`).
        """
        per_collection: dict[str, list[CollectionAccess]] = {}
        holders = caller_holders(claims.all_roles, self._groups_of(claims), claims.sub)
        for holder in holders:
            for grant in mapping.get(holder, []):
                if grant.access == "m":
                    return [], True
                per_collection.setdefault(grant.collection, []).append(grant)

        rules: list[CollectionAccess] = []
        for collection, grants in per_collection.items():
            best = grants[0]
            for grant in grants[1:]:
                if access_rank(grant.access) > access_rank(best.access):
                    best = grant
            merged_policy = self._merge_policies(grants)
            rules.append(
                CollectionAccess(
                    collection=collection,
                    access=best.access,
                    doc_policy=merged_policy,
                    # Mandatory layer: one marked grant is enough, and the
                    # most-permissive policy merge cannot drop it.
                    identity_required=any(
                        g.identity_required
                        or (g.doc_policy is not None and g.doc_policy.identity_filter is not None)
                        for g in grants
                    ),
                )
            )
        return rules, False

    @staticmethod
    def _merge_policies(grants: list[CollectionAccess]) -> DocPolicy | None:
        return merge_doc_policies([g.doc_policy for g in grants])
