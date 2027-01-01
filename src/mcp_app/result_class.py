"""The data class a tool result names.

A result that carries content of a collection names its data class in
``_meta["papaia/data_class"]``, so a client that keeps the result knows how to
treat it. Only a class stored with the collection is named: a collection without
one is checked as ``internal`` by this server (:mod:`auth.data_class`), but a
result with its content names no class.

Three kinds of results hold nothing from the stored documents and name the fixed
class :data:`DESCRIPTION_CLASS`, whatever class the collection has or lacks:

* those that only describe collections (``list_collections``,
  ``list_my_collections``, ``get_collection_info``): names, titles, classes,
  counts and the configuration;
* those that answer about the caller's own rights (``describe_access``,
  ``check_access``): names, rights and yes or no;
* those that only confirm a change (``upsert_points``, ``delete_points``,
  ``upsert_documents``, ``grant_access``, ``revoke_access``,
  ``set_collection_class``, ``refresh_acl``): status, ids, counts, classes and
  the grant as the caller sent it.

The answers to a change of personal documents (``add_personal_document``,
``delete_personal_document``, ``erase_personal_data``) say something about one
person. They name the class the personal collection is checked as, so
``PERSONAL_DATA_CLASS`` where none is stored.

A client may count a result without a class as the highest class the server can
hold, and then refuse the next write. A new tool therefore names a class, or
stands with its reason in ``UNNAMED`` of ``tests/test_result_class.py``, like
``list_acl``, which returns the stored grants with their document policies.
"""
from __future__ import annotations

from typing import Any

from fastmcp.tools import ToolResult

META_KEY = "papaia/data_class"
# The class of the answer itself, not that of the collections it names: never use
# it for a result that returns stored content.
DESCRIPTION_CLASS = "internal"


def named(answer: dict[str, Any], data_class: str | None) -> dict[str, Any] | ToolResult:
    """``answer`` naming ``data_class``; unchanged when there is none to name."""
    if data_class is None:
        return answer
    return ToolResult(structured_content=answer, meta={META_KEY: data_class})
