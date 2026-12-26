"""The data class a tool result names.

A result that carries content of a collection names its data class in
``_meta["papaia/data_class"]``, so a client that keeps the result knows how to
treat it. Only a class stored with the collection is named: a collection without
one is checked as ``internal`` by this server (:mod:`auth.data_class`), but its
results name no class.
"""
from __future__ import annotations

from typing import Any

from fastmcp.tools import ToolResult

META_KEY = "papaia/data_class"


def named(answer: dict[str, Any], data_class: str | None) -> dict[str, Any] | ToolResult:
    """``answer`` naming ``data_class``; unchanged when there is none to name."""
    if data_class is None:
        return answer
    return ToolResult(structured_content=answer, meta={META_KEY: data_class})
