"""Effects released per calling client: what a token's client may do here.

A token carries the rights of a person, and the person's grants decide which
collections a tool may touch. The client the token was issued to (claim
``azp``) may in addition be limited to some effects: a client paired for
reading gets a token that can read within the person's rights and nothing
else, even when the person holds ``rw`` or the admin role.

Every tool has one client effect, declared in ``operations.json`` under
``client_effects``:

- ``r``: reads, including ``describe_access`` and ``check_access``;
- ``w``: writes (``upsert_points``);
- ``d``: deletes (``delete_points``);
- ``manage``: the administration of grants and the other admin tools.

``manage`` does not include ``r``, ``w`` or ``d``; an admin client is released
for all four. The letter ``x`` (check) of a pairing is accepted and releases
no tool.

Where the effects of a client come from, first match wins:

1. ``RBAC_CLIENT_EFFECTS``: clients configured with the server, for example
   the chat and an admin console (``client=letters``, comma-separated).
2. ``RBAC_CLIENT_EFFECTS_FILE``: a JSON file rendered by the platform from the
   confirmed pairings. It is checked on every call and read again when it was
   replaced or changed. A missing or invalid file releases nothing (it is not
   kept from an earlier read): its clients fall back to step 3 until a valid
   file is in place.
3. Every other client, and a token without ``azp``:
   ``RBAC_UNKNOWN_CLIENT_EFFECTS`` (default ``r``), or nothing with
   ``RBAC_CLIENT_EFFECTS_STRICT=true``.

The file holds one of two shapes (at most 1 MiB, UTF-8):

- ``{"<azp>": ["r", "w", "d"], ...}``;
- the platform's allow list ``{"version": 1, "audiences": {"<audience>":
  {"<azp>": ["read", "write", "delete"], ...}}}``, of which only the entry of
  this server's ``OIDC_AUDIENCE`` counts.

Effects are written as letters (``r``, ``w``, ``d``, ``m``, ``x``) or names
(``read``, ``write``, ``delete``, ``manage``, ``check``). An unknown effect,
a client id that is not a non-empty string or any other shape makes the whole
file invalid.

Without ``RBAC_CLIENT_EFFECTS_FILE``, ``RBAC_CLIENT_EFFECTS`` and
``RBAC_CLIENT_EFFECTS_STRICT=true`` nothing is limited, as in earlier releases,
and ``RBAC_UNKNOWN_CLIENT_EFFECTS`` alone changes nothing; the server logs a
warning at start.
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from fastmcp.exceptions import ToolError

from config import Settings

logger = logging.getLogger(__name__)

ClientEffect = Literal["r", "w", "d", "manage"]
CLIENT_EFFECTS: tuple[ClientEffect, ...] = ("r", "w", "d", "manage")

# Letters and names an effect may be written with; None: accepted, releases
# no tool here.
_EFFECT_SPELLINGS: dict[str, ClientEffect | None] = {
    "r": "r",
    "read": "r",
    "w": "w",
    "write": "w",
    "d": "d",
    "delete": "d",
    "m": "manage",
    "manage": "manage",
    "x": None,
    "check": None,
}
MAX_FILE_BYTES = 1 << 20
MAX_CLIENT_ID = 255
UNKNOWN_CLIENT = "unknown"
ERROR_CODE = "client_effect_denied"

Released = frozenset[ClientEffect]


class ClientEffectsError(ValueError):
    """A setting or the file names effects in a form this server refuses."""


def parse_effects(values: Iterable[str]) -> Released:
    """The effects named by ``values`` (letters or names)."""
    released: set[ClientEffect] = set()
    for value in values:
        if not isinstance(value, str) or value not in _EFFECT_SPELLINGS:
            raise ClientEffectsError("unknown effect")
        effect = _EFFECT_SPELLINGS[value]
        if effect is not None:
            released.add(effect)
    return frozenset(released)


def parse_letters(text: str) -> Released:
    """``"rwdm"`` -> the effects; every character is one letter."""
    return parse_effects(text.strip())


def _client_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_CLIENT_ID:
        raise ClientEffectsError("invalid client id")
    return value


def parse_configured(setting: str) -> dict[str, Released]:
    """``RBAC_CLIENT_EFFECTS``: ``client=letters`` items, comma-separated."""
    configured: dict[str, Released] = {}
    for item in setting.split(","):
        if not item.strip():
            continue
        client, sep, letters = item.partition("=")
        client = client.strip()
        if not sep:
            raise ClientEffectsError(f"RBAC_CLIENT_EFFECTS: '{client}' needs '=<letters>'")
        try:
            configured[_client_id(client)] = parse_letters(letters)
        except ClientEffectsError as exc:
            raise ClientEffectsError(f"RBAC_CLIENT_EFFECTS: '{client}': {exc}") from None
    return configured


def _parse_mapping(data: Any) -> dict[str, Released]:
    if not isinstance(data, dict):
        raise ClientEffectsError("a client list must be a JSON object")
    mapping: dict[str, Released] = {}
    for client, effects in data.items():
        if not isinstance(effects, list):
            raise ClientEffectsError("the effects of a client must be a list")
        mapping[_client_id(client)] = parse_effects(effects)
    return mapping


def parse_file(raw: bytes, audience: str) -> dict[str, Released]:
    """The clients and effects of the file's content (see the module docstring)."""
    if len(raw) > MAX_FILE_BYTES:
        raise ClientEffectsError("file larger than 1 MiB")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ClientEffectsError("not a JSON document") from None
    if isinstance(data, dict) and "audiences" in data:
        if set(data) != {"version", "audiences"} or data["version"] != 1:
            raise ClientEffectsError("allow list: expected version 1 and audiences only")
        audiences = data["audiences"]
        if not isinstance(audiences, dict):
            raise ClientEffectsError("allow list: audiences must be a JSON object")
        lists = {name: _parse_mapping(entry) for name, entry in audiences.items()}
        return lists.get(audience, {})
    return _parse_mapping(data)


_FileKey = tuple[int, int, int, int, int]


@dataclass
class _FileState:
    key: _FileKey | None = None
    mapping: dict[str, Released] = field(default_factory=dict)
    problem: str | None = None


class ClientEffects:
    """The effects released for each calling client."""

    def __init__(
        self,
        *,
        audience: str,
        path: Path | None = None,
        configured: Mapping[str, Released] | None = None,
        unknown: Released = frozenset({"r"}),
        strict: bool = False,
    ) -> None:
        self._audience = audience
        self._path = path
        self._configured = dict(configured or {})
        self._unknown: Released = frozenset() if strict else unknown
        self.enabled = path is not None or bool(self._configured) or strict
        self._file = _FileState()

    def released(self, azp: str | None) -> Released:
        """The effects the client ``azp`` may use (all of them while disabled)."""
        if not self.enabled:
            return frozenset(CLIENT_EFFECTS)
        if azp:
            if azp in self._configured:
                return self._configured[azp]
            from_file = self._from_file()
            if azp in from_file:
                return from_file[azp]
        return self._unknown

    def _from_file(self) -> dict[str, Released]:
        if self._path is None:
            return {}
        try:
            st = os.stat(self._path)
        except FileNotFoundError:
            self._set_problem(None, "is missing")
            return {}
        except OSError as exc:
            self._set_problem(None, f"is unreadable ({exc.__class__.__name__})")
            return {}
        key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        if key == self._file.key and self._file.problem is None:
            return self._file.mapping
        if key == self._file.key:
            return {}
        try:
            mapping = parse_file(self._path.read_bytes(), self._audience)
        except OSError as exc:
            self._set_problem(key, f"is unreadable ({exc.__class__.__name__})")
            return {}
        except ClientEffectsError as exc:
            self._set_problem(key, f"is invalid: {exc}")
            return {}
        self._file = _FileState(key=key, mapping=mapping)
        logger.info(
            "Client effects file %s read: %d client(s)", self._path, len(mapping)
        )
        return mapping

    def _set_problem(self, key: _FileKey | None, problem: str) -> None:
        # Logged once per state of the file, not on every call.
        if self._file.key != key or self._file.problem != problem:
            logger.error(
                "Client effects file %s %s: its clients get the effects of an "
                "unknown client until it is valid",
                self._path,
                problem,
            )
        self._file = _FileState(key=key, problem=problem)


def client_effects_from_settings(settings: Settings) -> ClientEffects:
    """Build the client effects of ``settings``; a malformed setting fails the start."""
    path = Path(settings.rbac_client_effects_file) if settings.rbac_client_effects_file else None
    effects = ClientEffects(
        audience=settings.oidc_audience,
        path=path,
        configured=parse_configured(settings.rbac_client_effects),
        unknown=parse_letters(settings.rbac_unknown_client_effects),
        strict=settings.rbac_client_effects_strict,
    )
    if not effects.enabled and "rbac_unknown_client_effects" in settings.model_fields_set:
        logger.warning(
            "RBAC_UNKNOWN_CLIENT_EFFECTS has no effect on its own: set "
            "RBAC_CLIENT_EFFECTS_FILE, RBAC_CLIENT_EFFECTS or "
            "RBAC_CLIENT_EFFECTS_STRICT=true to limit clients"
        )
    if not effects.enabled:
        logger.warning(
            "No client effects configured (RBAC_CLIENT_EFFECTS_FILE, "
            "RBAC_CLIENT_EFFECTS): every calling client may use every tool "
            "within the person's rights"
        )
    return effects


# The refusal's audit row: (operation, effect of the declaration, result, error_code=...).
RefusalAudit = Callable[..., Awaitable[None]]


def make_gate(
    effects: ClientEffects,
    client_effect_of: Mapping[str, ClientEffect],
    caller: Callable[[], tuple[str, str | None]],
    catalog_effect_of: Mapping[str, str],
    audit: RefusalAudit,
) -> Callable[[str], Awaitable[None]]:
    """The check run before every tool: refuse an effect not released for the client.

    ``caller`` returns ``(sub, azp)`` of the request. A refusal is logged, handed
    to ``audit`` as a ``denied`` row and raised as a ``ToolError``.
    """

    async def gate(operation: str) -> None:
        if not effects.enabled:
            return
        needed = client_effect_of[operation]
        sub, azp = caller()
        released = effects.released(azp)
        if needed in released:
            return
        client = azp or UNKNOWN_CLIENT
        logger.warning(
            "CLIENT.deny sub=%s azp=%s operation=%s effect=%s released=%s",
            sub,
            client,
            operation,
            needed,
            "".join(sorted(e[0] for e in released)) or "-",
        )
        await audit(operation, catalog_effect_of[operation], "denied", error_code=ERROR_CODE)
        raise ToolError(
            f"forbidden: the calling client '{client}' is not released for effect "
            f"'{needed}', which '{operation}' requires"
        )

    return gate

