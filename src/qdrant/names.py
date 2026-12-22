"""Collection names that reach Qdrant exactly as written.

``qdrant_client`` puts a collection name into the URL path without escaping it.
A name such as ``./x``, ``a/../x``, ``x%41``, ``x?y``, ``x#y`` or one holding a
tab is therefore rewritten on the way, and Qdrant serves another collection
than the one the server has checked. Such a name is refused before any check
that compares names. Everything else stays usable, non-ASCII letters, spaces
and a ``%`` that starts no escape included.
"""
from __future__ import annotations

from urllib.parse import urljoin

import httpx

# The two shapes of the client's paths: the name last, and in the middle.
_SUFFIXES = ("", "/points")


def reaches_qdrant_as_written(name: str) -> bool:
    """True when the URL built for ``name`` addresses that name and nothing else."""
    if "/" in name:
        return False
    for suffix in _SUFFIXES:
        path = f"/collections/{name}{suffix}"
        try:
            url = httpx.URL(urljoin("http://qdrant", path))
        except (httpx.InvalidURL, ValueError):
            return False
        if url.path != path or url.query or url.fragment:
            return False
    return True
