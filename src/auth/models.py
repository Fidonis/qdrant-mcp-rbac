"""Pydantic models used by the auth layer."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from .holders import holder_type

QdrantAccessLevel = Literal["r", "rw", "m"]
DocPolicyDefault = Literal["allow", "deny"]
DocConditionMode = Literal["allow", "deny"]


class OIDCClaims(BaseModel):
    """Subset of OIDC token claims relevant to authorization decisions."""

    sub: str
    email: str | None = None
    email_verified: bool = False
    preferred_username: str | None = None
    realm_roles: list[str] = Field(default_factory=list)
    client_roles: list[str] = Field(default_factory=list)
    groups: list[str] = Field(default_factory=list)

    @property
    def all_roles(self) -> list[str]:
        return [*self.realm_roles, *self.client_roles]


class DocCondition(BaseModel):
    """One clause inside a :class:`DocPolicy`.

    A condition targets a single payload ``field`` and lists the ``values``
    that should be matched. The ``mode`` selects whether matching documents
    are exposed (``allow``) or hidden (``deny``).
    """

    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1)
    mode: DocConditionMode
    values: list[str] = Field(min_length=1)


class DocPolicy(BaseModel):
    """Document-level access policy attached to a role grant.

    The policy is evaluated server-side: a Qdrant payload filter is built
    from it and injected as a ``must`` clause into every read on the
    associated collection.
    """

    model_config = ConfigDict(extra="forbid")

    default: DocPolicyDefault
    conditions: list[DocCondition] = Field(default_factory=list)
    # Set by the server, never by a caller, on every grant for an identity
    # collection (see auth/identity.py). Releases that predate it reject the
    # unknown field and skip the whole grant, which keeps a rollback closed.
    identity_filter: Literal["v1"] | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_marker(self, handler: SerializerFunctionWrapHandler) -> Any:
        # Without the marker the stored shape stays exactly what earlier
        # releases (and other writers of the ACL collection) read and write.
        data = handler(self)
        if isinstance(data, dict) and data.get("identity_filter") is None:
            data.pop("identity_filter", None)
        return data


class CollectionAccess(BaseModel):
    """Effective access on a single Qdrant collection."""

    collection: str
    access: QdrantAccessLevel
    doc_policy: DocPolicy | None = None
    # True when one of the grants behind this rule carries the identity
    # marker: the identity filter then applies whatever the configuration.
    identity_required: bool = False


class AclEntry(BaseModel):
    """A single grant stored as a point in the ACL collection.

    The holder is a role, a group or a person (see :mod:`auth.holders`). A
    grant whose ``holder_type`` does not fit the prefix of ``role`` is
    refused, so a ``group:`` or ``user:`` holder stored without the field (or
    a role carrying it) is skipped like any other malformed grant.

    For ``access == 'm'`` the ``collection`` field is informational only — the
    JWT builder collapses such a grant to a global manage token. Convention:
    use ``collection = '*'`` for global grants.

    ``doc_policy`` is optional. When present, reads on this collection are
    filtered to the documents the policy admits.

    Unknown fields are refused, so a grant written by a later release with a
    field this one does not understand is skipped rather than half-applied.
    """

    model_config = ConfigDict(extra="forbid")

    # The holder: a role name, ``group:<path>`` or ``user:<sub>`` (auth/holders.py).
    role: str = Field(min_length=1)
    collection: str = Field(min_length=1)
    access: QdrantAccessLevel
    doc_policy: DocPolicy | None = None
    # Stored only for a group or a person, and then required: releases that
    # predate it skip the grant instead of reading the holder as a role name.
    holder_type: Literal["group", "user"] | None = None

    @model_validator(mode="after")
    def _holder_type_matches_prefix(self) -> AclEntry:
        expected = holder_type(self.role)
        if (self.holder_type or "role") != expected:
            raise ValueError(
                f"holder_type {self.holder_type!r} does not fit the holder {self.role!r}"
            )
        return self

    @model_serializer(mode="wrap")
    def _omit_role_holder_type(self, handler: SerializerFunctionWrapHandler) -> Any:
        # A role grant keeps exactly the stored shape of earlier releases.
        data = handler(self)
        if isinstance(data, dict) and data.get("holder_type") is None:
            data.pop("holder_type", None)
        return data


class QdrantToken(BaseModel):
    """Signed Qdrant JWT plus the access rules it represents."""

    token: str
    access_rules: list[CollectionAccess]
    has_global_manage: bool = False


_RANK = {"r": 1, "rw": 2, "m": 3}


def access_rank(level: QdrantAccessLevel) -> int:
    """Return a numeric rank so access levels can be compared."""
    return _RANK[level]


def access_satisfies(granted: QdrantAccessLevel, required: QdrantAccessLevel) -> bool:
    """True if `granted` is at least as permissive as `required`."""
    return access_rank(granted) >= access_rank(required)
