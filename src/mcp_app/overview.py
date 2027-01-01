"""The answer of ``list_my_collections``: the caller's collections for an overview.

The shape is the one a ``list`` widget of the platform's start page reads:
``items`` of ``{title, key?}``, at most ten, and ``total``. A renderer takes a
title as plain text of at most 200 characters and refuses the whole answer for
one item without it, so every item gets a title that fits: the ``title`` of
the collection's metadata entry where one is set, else the collection name.

A collection above the route class of the request is left out, and ``total``
counts without it, so the answer neither names it nor says that it exists.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from auth.data_class import collection_class, exceeds

from .fence import clean

MAX_ITEMS = 10
MAX_TITLE = 200
TITLE_FIELD = "title"
_KEY = re.compile(r"[A-Za-z0-9-]{1,64}")
# Control characters, line separators, lone surrogates, the marks that reorder
# text and the invisible ones; the joiners U+200C and U+200D stay.
_HIDDEN = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069\ufeff"
    r"\ud800-\udfff]"
)


def display_title(value: object) -> str:
    """``value`` as one line of plain text, empty when it is no usable title."""
    if not isinstance(value, str):
        return ""
    line = " ".join(_HIDDEN.sub(" ", value).split())
    return " ".join(clean(line).split())[:MAX_TITLE].rstrip()


def _item(name: str, meta: Mapping[str, Any] | None) -> dict[str, str]:
    title = display_title((meta or {}).get(TITLE_FIELD)) or display_title(name)
    item = {"title": title or name[:MAX_TITLE]}
    if _KEY.fullmatch(name):
        item["key"] = name
    return item


def overview(
    metas: Mapping[str, Mapping[str, Any] | None], route_class: str
) -> dict[str, Any]:
    """``{items, total}`` of the collections in ``metas`` (name to metadata
    entry, ``None`` without one) that ``route_class`` reaches, ordered by title."""
    reached = [
        (name, _item(name, meta))
        for name, meta in metas.items()
        if not exceeds(collection_class(meta), route_class)
    ]
    reached.sort(key=lambda entry: (entry[1]["title"].casefold(), entry[0]))
    return {"items": [item for _, item in reached[:MAX_ITEMS]], "total": len(reached)}
