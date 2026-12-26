"""Data class of a collection and route class of a request.

Both are values of the one data class scale of the platform
(``papaia_kit.data_classes``), from ``public`` up to ``professional_secret``.

* The **collection class** is the field ``data_class`` of the collection's
  entry in the metadata collection (``_collection_meta``). A collection without
  the field, or without an entry, is ``internal``: collections written before
  the field existed keep working as before. A value that is not on the scale
  counts as the highest class, so a misspelt class never opens a collection.
* The **route class** is the class of the model route the caller answers
  through, sent by the platform in the header ``X-Papaia-Route-Class``. Without
  the header the configured default applies (``RBAC_DEFAULT_ROUTE_CLASS``); a
  value that is not on the scale counts as the lowest class. The configured
  ceiling (``RBAC_MAX_ROUTE_CLASS``) caps whatever a caller claims.

Content of a collection reaches a caller only while the collection class is at
most the route class. A result that carries such content names the class stored
with the collection, the highest one for content of several collections
(:mod:`mcp_app.result_class`).
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from papaia_kit import data_classes
from papaia_kit.data_classes import UnknownDataClassError

ROUTE_CLASS_HEADER = "X-Papaia-Route-Class"
# Sent with every embedding request, so the model gateway can judge the call.
EMBEDDING_CLASS_HEADER = "x-papaia-data-class"
META_FIELD = "data_class"
DEFAULT_COLLECTION_CLASS = "internal"
# The error code of the kit for a class above the allowed one.
CLASS_EXCEEDED = "class_exceeded"


def is_class(value: object) -> bool:
    """True when ``value`` is exactly the id of a class of the scale."""
    try:
        data_classes.parse(value)
    except UnknownDataClassError:
        return False
    return True


def class_ids() -> tuple[str, ...]:
    """The ids of the scale, from the lowest to the highest class."""
    return data_classes.ids()


def stored_class(meta: Mapping[str, Any] | None) -> str | None:
    """The class a metadata entry names, ``None`` when it names none."""
    if meta is None or meta.get(META_FIELD) is None:
        return None
    try:
        return data_classes.parse(meta[META_FIELD]).id
    except UnknownDataClassError:
        return data_classes.highest().id


def collection_class(
    meta: Mapping[str, Any] | None, *, default: str = DEFAULT_COLLECTION_CLASS
) -> str:
    """The class of a collection from its metadata entry (``None``: no entry).

    ``default`` is the class of a collection whose entry names none.
    """
    return stored_class(meta) or default


def highest_stored(classes: Iterable[str | None]) -> str | None:
    """The highest of the stored classes of several collections.

    ``None`` when one of them names no class, and when there is no collection:
    then nothing can be said about the content as a whole.
    """
    highest: str | None = None
    for value in classes:
        if value is None:
            return None
        if highest is None or data_classes.exceeds(value, highest):
            highest = value
    return highest


def route_class(header: str | None, *, default: str, ceiling: str) -> str:
    """The route class of a request: the header, else ``default``, at most ``ceiling``."""
    if header is None or not header.strip():
        claimed = default
    else:
        try:
            claimed = data_classes.parse(header.strip()).id
        except UnknownDataClassError:
            claimed = data_classes.lowest().id
    return ceiling if data_classes.exceeds(claimed, ceiling) else claimed


def exceeds(value: str, limit: str) -> bool:
    """True when class ``value`` is above class ``limit``."""
    return data_classes.exceeds(value, limit)
