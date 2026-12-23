"""Object ids of audit rows for grants and collections, encoded reversibly.

An object id of a ``papaia.audit/1`` row must match ``OBJECT_ID``: a letter or
digit, then letters, digits and ``. _ : / @ + -``, at most 256 characters. Group
paths (``group:/Vertrieb Süd``) and collection names may hold other characters,
and a group path holds ``/``, which also joins holder and collection in a grant
id. Each part is therefore encoded on its own:

* letters, digits and ``. _ : @ -`` stay as they are, so a plain role and
  collection keep the id ``<role>/<collection>`` of earlier rows;
* every other byte of the UTF-8 form, ``/`` and ``+`` included, becomes ``+HH``
  (two upper-case hex digits);
* a part whose encoding would not start with a letter or digit gets the prefix
  ``0+.``, which no encoding contains otherwise (``+`` is always followed by two
  hex digits);
* where the result would look like a token value to the row schema (``sk-...``,
  ``AKIA...``), the first character of that place is written as ``+HH`` too.

``/`` then only ever separates holder and collection, so :func:`decode_grant`
gives back both exactly. A grant whose id would be longer than the schema allows
is named by its holder alone; a holder too long for that has no object.
"""
from __future__ import annotations

import re

# The id rule of papaia.audit/1 (object_ref.id).
OBJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}")

_KEPT = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._:@-")
_LEAD = "0+."
# The first character of a part the row schema would take for a token value
# (audit.v1.schema.json, ``token_free``) and reject with the whole row. Names
# such as ``sk-finance-documents-2025`` are ordinary collection names.
_TOKEN_START = re.compile(
    r"(?<![A-Za-z0-9])(?:s(?=k-[A-Za-z0-9_-]{20})"
    r"|g(?=h[opusr]_[A-Za-z0-9]{20}|ithub_pat_[A-Za-z0-9_]{20}|lpat-[A-Za-z0-9_-]{20})"
    r"|x(?=ox[abeprs]-[A-Za-z0-9-]{10})"
    r"|A(?=KIA[0-9A-Z]{16}))"
    r"|e(?=yJ[A-Za-z0-9_-]{0,256}\.)"
    r"|(?<=-----)B(?=EGIN)"
)
_ESCAPE = re.compile(r"\+([0-9A-F]{2})")


def encode(value: str) -> str:
    """One part (holder or collection) in the characters an object id admits."""
    out = "".join(chr(b) if b in _KEPT else f"+{b:02X}" for b in value.encode("utf-8"))
    out = _TOKEN_START.sub(lambda match: f"+{ord(match.group()):02X}", out)
    if not out[:1].isascii() or not out[:1].isalnum():
        out = _LEAD + out
    return out


def decode(text: str) -> str:
    """The inverse of :func:`encode`."""
    if text.startswith(_LEAD):
        text = text[len(_LEAD):]
    if "+" in _ESCAPE.sub("", text):
        raise ValueError("not an encoded object id part")
    raw = bytearray()
    pos = 0
    for match in _ESCAPE.finditer(text):
        raw += text[pos:match.start()].encode("ascii")
        raw.append(int(match.group(1), 16))
        pos = match.end()
    raw += text[pos:].encode("ascii")
    return raw.decode("utf-8")


def _fits(value: str) -> str | None:
    return value if OBJECT_ID.fullmatch(value) else None


def collection_id(collection: str) -> str | None:
    """The object id of a collection, or ``None`` when it would be too long."""
    return _fits(encode(collection))


def grant_id(holder: str, collection: str) -> str | None:
    """``<holder>/<collection>``, else ``<holder>``, else ``None`` (too long)."""
    holder_part = encode(holder)
    return _fits(f"{holder_part}/{encode(collection)}") or _fits(holder_part)


def decode_grant(object_id: str) -> tuple[str, str | None]:
    """``(holder, collection)`` of a grant id; ``collection`` is ``None`` when left out."""
    holder, sep, collection = object_id.partition("/")
    return decode(holder), (decode(collection) if sep else None)


def collection_ref(collection: str) -> dict[str, str] | None:
    """The audit object ``{type: collection, id}`` of a collection; ``None`` when too long."""
    object_id = collection_id(collection)
    return {"type": "collection", "id": object_id} if object_id else None


def grant_ref(holder: str, collection: str) -> dict[str, str] | None:
    """The audit object ``{type: acl_grant, id}`` of a grant; ``None`` when too long."""
    object_id = grant_id(holder, collection)
    return {"type": "acl_grant", "id": object_id} if object_id else None
