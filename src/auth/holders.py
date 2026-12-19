"""Grant holders: roles, groups and persons.

A grant in the ACL collection names its holder in the field ``role``:

- a plain name (``finance``) is a realm or client role, as before;
- ``group:<path>`` is a group, matched against the caller's groups claim with
  the same normalisation as the identity filter (:meth:`IdentityFilter.groups_of`:
  duplicates dropped, denied groups removed, the value compared exactly);
- ``user:<sub>`` is one person, matched against the token's ``sub``.

The holder travels in the existing ``role`` argument of ``grant_access``,
``revoke_access`` and ``list_acl``, so the declared input schemas stay as they
are. A grant for a group or a person carries the marker ``holder`` (``group``
or ``user``) in its ``doc_policy``, next to the identity marker. Every earlier
release refuses unknown fields in ``doc_policy`` and skips the grant, so a
rollback never reads ``group:/x`` as a role of that name. A default-allow
``doc_policy`` without conditions admits every document, as no policy does.

A role in the token that itself starts with ``group:`` or ``user:`` never
matches a grant: otherwise a client role named ``user:<sub>`` would pass for
that person.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

HolderType = Literal["role", "group", "user"]

GROUP_PREFIX = "group:"
USER_PREFIX = "user:"
_PREFIXES: dict[str, HolderType] = {GROUP_PREFIX: "group", USER_PREFIX: "user"}


def holder_type(holder: str) -> HolderType:
    """``group``, ``user`` or ``role``, by the prefix of ``holder``."""
    for prefix, kind in _PREFIXES.items():
        if holder.startswith(prefix):
            return kind
    return "role"


def holder_error(holder: str) -> str | None:
    """Why ``holder`` cannot be granted, or ``None`` when it can.

    Refuses a prefix in another case (``Group:x`` would silently be a role)
    and a group or person whose name is empty or has surrounding whitespace,
    which no token claim would ever match.
    """
    for prefix in _PREFIXES:
        head = holder[: len(prefix)]
        if head.lower() == prefix and head != prefix:
            return f"the holder prefix must be written '{prefix}'"
        if head == prefix:
            name = holder[len(prefix):]
            if not name.strip():
                return f"'{prefix}' needs a name after the prefix"
            if name != name.strip():
                return f"the name after '{prefix}' must not start or end with whitespace"
    return None


def caller_holders(roles: Iterable[str], groups: Iterable[str], sub: str) -> list[str]:
    """The holders a caller matches: its roles, ``group:<g>`` and ``user:<sub>``.

    ``groups`` are the caller's groups after the identity filter's
    normalisation. Roles carrying a holder prefix are dropped.
    """
    holders = [role for role in roles if holder_type(role) == "role"]
    holders.extend(f"{GROUP_PREFIX}{group}" for group in groups)
    holders.append(f"{USER_PREFIX}{sub}")
    return list(dict.fromkeys(holders))
