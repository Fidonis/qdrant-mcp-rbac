"""Identity filter: documents visible only to the persons and groups they list.

On an identity collection every point names the persons and the groups that
may read it, in two payload fields (``acl_users`` and ``acl_groups`` by
default). A read by a caller without global manage is narrowed to the points
that list the caller's user claim or one of the caller's groups. The filter is
applied in addition to a grant's ``doc_policy`` and to the caller's own
``query_filter``; no grant can lift it.

A collection is an identity collection when its name matches one of the
configured patterns, or when one of the caller's grants on it carries the
marker ``identity_filter`` in its ``doc_policy``. ``grant_access`` sets the
marker for every grant on a configured collection. Releases that do not know
the marker reject such a ``doc_policy`` as malformed and skip the grant, so a
rollback serves nothing instead of everything.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, Literal

from qdrant_client.models import Condition, FieldCondition, Filter, MatchAny

from config import IDENTITY_FIELD_PATTERN, Settings, split_list

from .doc_filter import DENY_ALL, DocFilter
from .models import OIDCClaims

UserClaim = Literal["preferred_username", "sub", "email"]

IDENTITY_MARKER = "v1"

# Splits a Qdrant payload key into its top-level field: `acl_users[]`,
# `acl_users.x` and `acl_users` all address `acl_users`. Qdrant also accepts a
# quoted segment (`"acl_users"[]`), so quotes are dropped before the split.
_KEY_HEAD = re.compile(r"[.\[]")
# A field outside this shape would be a path, which neither the guard on
# caller filters nor the redaction of results covers.
_PLAIN_FIELD = re.compile(IDENTITY_FIELD_PATTERN)


@dataclass(frozen=True)
class IdentityFilter:
    """Settings of the identity filter and the filters derived from them."""

    collections: tuple[str, ...] = ()
    user_field: str = "acl_users"
    user_claim: UserClaim = "preferred_username"
    group_field: str = "acl_groups"
    group_denylist: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not all(_PLAIN_FIELD.fullmatch(field) for field in (self.user_field, self.group_field)):
            raise ValueError("the identity fields must be plain top-level payload fields")
        if self.user_field == self.group_field:
            raise ValueError("the user field and the group field must differ")

    @property
    def fields(self) -> frozenset[str]:
        """The payload fields that hold the rights of a point."""
        return frozenset({self.user_field, self.group_field})

    def configured_for(self, collection: str) -> bool:
        """True when ``collection`` matches one of the configured patterns."""
        return any(fnmatchcase(collection, pattern) for pattern in self.collections)

    def groups_of(self, claims: OIDCClaims) -> list[str]:
        """The caller's groups without the denied ones, in token order."""
        return [
            group
            for group in dict.fromkeys(claims.groups)
            if not any(fnmatchcase(group, pattern) for pattern in self.group_denylist)
        ]

    def user_of(self, claims: OIDCClaims) -> str | None:
        # Many identity providers let a person change the own e-mail address, so
        # an unverified one proves nothing about who is calling.
        if self.user_claim == "email" and not claims.email_verified:
            return None
        value = getattr(claims, self.user_claim)
        return value if isinstance(value, str) and value else None

    def build(self, claims: OIDCClaims) -> DocFilter:
        """The filter admitting the points that list the caller.

        Returns :data:`DENY_ALL` when the caller has neither a user value nor
        a group: a point is never visible through an empty identity.
        """
        conditions: list[Condition] = []
        user = self.user_of(claims)
        if user is not None:
            conditions.append(
                FieldCondition(key=self.user_field, match=MatchAny(any=[user]))
            )
        groups = self.groups_of(claims)
        if groups:
            conditions.append(
                FieldCondition(key=self.group_field, match=MatchAny(any=groups))
            )
        if not conditions:
            return DENY_ALL
        return Filter(should=conditions)

    def referenced_fields(self, user_filter: Any) -> set[str]:
        """The rights fields a caller-supplied filter addresses.

        Walks the whole filter, so a condition nested in ``must``, ``should``,
        ``must_not``, ``nested`` or ``min_should`` is found as well.
        """
        found: set[str] = set()
        for key in _filter_keys(user_filter):
            head = _KEY_HEAD.split(key.replace('"', ""), maxsplit=1)[0].strip()
            if head in self.fields:
                found.add(head)
        return found

    def redact(self, payload: Any) -> Any:
        """``payload`` without the rights fields; anything else unchanged."""
        if not isinstance(payload, dict):
            return payload
        return {k: v for k, v in payload.items() if k not in self.fields}


def identity_filter_from_settings(settings: Settings) -> IdentityFilter:
    return IdentityFilter(
        collections=tuple(split_list(settings.rbac_identity_collections)),
        user_field=settings.rbac_identity_user_field,
        user_claim=settings.rbac_identity_user_claim,
        group_field=settings.rbac_identity_group_field,
        group_denylist=tuple(split_list(settings.rbac_identity_group_denylist)),
    )


def _filter_keys(node: Any) -> Iterable[str]:
    if isinstance(node, dict):
        for name, value in node.items():
            if name == "key" and isinstance(value, str):
                yield value
            else:
                yield from _filter_keys(value)
    elif isinstance(node, list):
        for item in node:
            yield from _filter_keys(item)
