"""Personal collections: one per person, reachable by that person only.

The collection of a person is named after the token subject,
``personal-<SHA-256 of sub in hex>``, and is created on the person's first
document. Every point carries the subject in ``owner_sub``, and every read,
write and delete of the personal tools filters on it as well, so a document
reaches only the person who wrote it even if a name were ever shared.

No grant opens a personal collection: ``grant_access`` refuses one, and every
tool that names a collection refuses one for every caller, global manage and
the admin role included (``_require_access`` in ``mcp_app/tools.py``). The
listings leave them out (:func:`qdrant.collections.list_collection_names`).
The only way in besides the personal tools is the audited export and erase by
subject for the rights of the person (``export_personal_data``,
``erase_personal_data``).
"""
from __future__ import annotations

import hashlib
import re

PREFIX = "personal-"
OWNER_FIELD = "owner_sub"
_NAME = re.compile(r"personal-[0-9a-f]{64}")


def collection_for(sub: str) -> str:
    """The name of the personal collection of the subject ``sub``."""
    return PREFIX + hashlib.sha256(sub.encode("utf-8")).hexdigest()


def is_personal(collection: str) -> bool:
    """True for a name of the shape of a personal collection."""
    return _NAME.fullmatch(collection) is not None
