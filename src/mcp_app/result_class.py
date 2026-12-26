"""The data class a tool result names.

A result that carries content of a collection names its data class in
``_meta["papaia/data_class"]``, so a client that keeps the result knows how to
treat it. Only a class stored with the collection is named: a collection without
one is checked as ``internal`` by this server (:mod:`auth.data_class`), but its
results name no class.

The results that only describe collections (``list_collections``,
``get_collection_info``) hold names, classes, counts and the collection
configuration, nothing from the stored documents. They name the fixed class
:data:`DESCRIPTION_CLASS`.
"""
from __future__ import annotations

from typing import Any

from fastmcp.tools import ToolResult

META_KEY = "papaia/data_class"
# What the platform declares these operations to carry at most. Their own class,
# not that of the collections they name: never use it for a result that returns
# stored content.
DESCRIPTION_CLASS = "internal"


def named(answer: dict[str, Any], data_class: str | None) -> dict[str, Any] | ToolResult:
    """``answer`` naming ``data_class``; unchanged when there is none to name."""
    if data_class is None:
        return answer
    return ToolResult(structured_content=answer, meta={META_KEY: data_class})
