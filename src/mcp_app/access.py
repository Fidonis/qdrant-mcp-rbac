"""The standard operations ``describe_access`` and ``check_access``.

Both answer with the caller's own rights as this server enforces them: the
roles, the groups and the subject in the token select grants in the ACL
collection (:mod:`auth.holders`), and each grant gives rights on one
collection. Answers carry ids (collection names, grant holders) and rights
only, never a point, a payload or a vector.

Rights on a ``collection`` follow the access level of the caller's grant:

- ``r``: ``read`` (``get_collection_info``, the searches, ``scroll_collection``,
  ``list_documents``);
- ``rw``: ``read``, ``write`` (``upsert_points``) and ``delete``
  (``delete_points``);
- global manage (the admin role, or a grant with access ``m``): all three on
  every collection.

A ``doc_policy`` on a grant narrows which points a read returns, not the
right itself. Neither does the identity filter (:mod:`auth.identity`), but on
an identity collection the write tools are refused without global manage, so
``rw`` gives ``read`` only there. Rights on an ``acl_grant`` (the grants of one holder: a role,
``group:<path>`` or ``user:<sub>``; the resource of ``grant_access`` and
``revoke_access``) are held with global manage only, for every holder.

Only collections that exist count, and the server's own collections (the ACL
and the embedding metadata) are none of the caller's resources. So a
collection the caller holds no grant on, one that does not exist and a system
collection look the same: absent from ``describe_access`` and not allowed in
``check_access``.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from auth.models import QdrantAccessLevel, QdrantToken

Right = Literal["read", "write", "delete"]
RIGHTS: tuple[Right, ...] = ("read", "write", "delete")
CHECK_MAX = 100
# describe_access names the grants of every holder with this pattern.
EVERY_ROLE = "*"

_RIGHTS_OF_ACCESS: dict[QdrantAccessLevel, tuple[Right, ...]] = {
    "r": ("read",),
    "rw": RIGHTS,
    "m": RIGHTS,
}


class AccessResource(BaseModel):
    """One resource asked about in ``check_access``."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["collection", "acl_grant"]
    id: str = Field(min_length=1, max_length=255)


def collection_rights(
    token: QdrantToken, collection: str, read_only: Callable[[str], bool]
) -> tuple[Right, ...]:
    """The rights the token's grants give on ``collection`` (existence aside).

    ``read_only`` names the collections this caller cannot write to whatever the
    grant says: the identity collections.
    """
    if token.has_global_manage:
        return RIGHTS
    for rule in token.access_rules:
        if rule.collection == collection:
            rights = _RIGHTS_OF_ACCESS[rule.access]
            return ("read",) if rights and read_only(collection) else rights
    return ()


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def describe_access(
    token: QdrantToken,
    existing: Callable[[], Awaitable[Collection[str]]],
    read_only: Callable[[str], bool],
) -> dict[str, Any]:
    """``{scopes, as_of}``: per set of rights the collections, and the grants with manage.

    ``existing`` returns the collections Qdrant holds, without the server's
    own; it is called only when the token grants anything. ``read_only``: see
    :func:`collection_rights`.
    """
    scopes: list[dict[str, Any]] = []
    if token.has_global_manage or token.access_rules:
        present = set(await existing())
        groups: dict[tuple[Right, ...], list[str]] = {}
        held = (
            present
            if token.has_global_manage
            else {rule.collection for rule in token.access_rules} & present
        )
        for collection in held:
            rights = collection_rights(token, collection, read_only)
            if rights:
                groups.setdefault(rights, []).append(collection)
        # Most rights first, names in order.
        for rights in sorted(groups, key=len, reverse=True):
            scopes.append(
                {
                    "resource_type": "collection",
                    "ids_or_pattern": sorted(groups[rights]),
                    "rights": list(rights),
                }
            )
    if token.has_global_manage:
        scopes.append(
            {"resource_type": "acl_grant", "ids_or_pattern": EVERY_ROLE, "rights": list(RIGHTS)}
        )
    return {"scopes": scopes, "as_of": _now()}


async def check_access(
    token: QdrantToken,
    resources: Sequence[AccessResource],
    right: Right,
    existing: Callable[[], Awaitable[Collection[str]]],
    read_only: Callable[[str], bool],
) -> dict[str, Any]:
    """``{results}``: for each asked resource, in order, whether the caller holds ``right``.

    ``existing`` is called once, and only when a collection would be allowed
    by the grants alone. ``read_only``: see :func:`collection_rights`.
    """
    granted = {
        r.id
        for r in resources
        if r.type == "collection" and right in collection_rights(token, r.id, read_only)
    }
    present = set(await existing()) if granted else set()

    def allowed(resource: AccessResource) -> bool:
        if resource.type == "acl_grant":
            return token.has_global_manage
        return resource.id in granted and resource.id in present

    return {
        "results": [
            {"type": r.type, "id": r.id, "allowed": allowed(r)} for r in resources
        ]
    }
