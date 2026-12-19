"""Data class per collection, refused above the route class of the request."""
from __future__ import annotations

from typing import Any, ClassVar, Self

import httpx
import pytest
from conftest import ADMIN_ROLE, error_text, make_settings, structured
from pydantic import ValidationError

from auth.data_class import collection_class, route_class
from auth.models import CollectionAccess

READS: list[tuple[str, dict[str, Any]]] = [
    ("search_collection", {"collection": "c", "vector": [0.1, 0.2]}),
    ("search_collection_by_text", {"collection": "c", "query": "invoices"}),
    ("scroll_collection", {"collection": "c"}),
    ("list_documents", {"collection": "c"}),
    ("search_collection_by_keyword", {"collection": "c", "query": "invoices"}),
]
# Refused like READS; their answers need a document or an embedding model.
REFUSED_READS = [
    *READS,
    ("read_document", {"collection": "c", "source": "a.md"}),
    # A named collection above the route class is refused, not skipped.
    ("search_my_collections", {"query": "invoices", "collections": ["c"]}),
]


def _grants() -> dict[str, list[CollectionAccess]]:
    return {"team": [CollectionAccess(collection="c", access="r")]}


class Embeddings:
    """Stands in for httpx.AsyncClient towards the embeddings endpoint; keeps the headers."""

    headers: ClassVar[list[dict[str, str]]] = []

    def __init__(self, **_: Any) -> None:
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        Embeddings.headers.append(dict(kwargs.get("headers") or {}))
        request = httpx.Request("POST", url)
        return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]}, request=request)


@pytest.fixture
def embeddings(monkeypatch: pytest.MonkeyPatch) -> type[Embeddings]:
    Embeddings.headers = []
    monkeypatch.setattr(httpx, "AsyncClient", Embeddings)
    return Embeddings


# --------------------------------------------------------------------------
# The classes
# --------------------------------------------------------------------------


def test_collection_without_class_is_internal() -> None:
    assert collection_class(None) == "internal"
    assert collection_class({"embedding_model": "m"}) == "internal"
    assert collection_class({"data_class": None}) == "internal"
    assert collection_class({"data_class": "confidential"}) == "confidential"


def test_unknown_collection_class_counts_as_the_highest() -> None:
    assert collection_class({"data_class": "Confidential"}) == "professional_secret"
    assert collection_class({"data_class": "top-secret"}) == "professional_secret"
    assert collection_class({"data_class": 3}) == "professional_secret"


def test_route_class_from_header_default_and_ceiling() -> None:
    top = "professional_secret"
    assert route_class(None, default="internal", ceiling=top) == "internal"
    assert route_class("  ", default="personal", ceiling=top) == "personal"
    assert route_class("confidential", default="internal", ceiling=top) == "confidential"
    # An unknown value counts as the lowest class.
    assert route_class("secret", default="internal", ceiling=top) == "public"
    assert route_class("CONFIDENTIAL", default="internal", ceiling=top) == "public"
    # Nobody claims more than the operator allows.
    assert route_class("special", default="internal", ceiling="personal") == "personal"
    assert route_class(None, default="confidential", ceiling="personal") == "personal"


def test_settings_refuse_a_class_off_the_scale() -> None:
    with pytest.raises(ValidationError):
        make_settings(rbac_default_route_class="secret")
    with pytest.raises(ValidationError):
        make_settings(rbac_max_route_class="")
    with pytest.raises(ValidationError):
        make_settings(personal_data_class="private")


# --------------------------------------------------------------------------
# Enforcement over MCP
# --------------------------------------------------------------------------


@pytest.mark.parametrize(("tool", "arguments"), REFUSED_READS)
async def test_confidential_collection_is_refused_to_an_internal_route(
    mcp_client: Any, embeddings: type[Embeddings], tool: str, arguments: dict[str, Any]
) -> None:
    async with mcp_client(["team"], _grants(), ["c"]) as (mcp, qdrant):
        qdrant.meta["c"] = {"embedding_model": "test-embed", "data_class": "confidential"}
        result = await mcp.call(tool, arguments)
    assert error_text(result) == (
        "class_exceeded: collection 'c' holds data of class 'confidential', "
        "above the route class 'internal' of this request"
    )
    assert not qdrant.called("query_points")
    assert not qdrant.called("scroll")
    assert not qdrant.called("facet")
    assert embeddings.headers == []


@pytest.mark.parametrize(("tool", "arguments"), REFUSED_READS)
async def test_global_manage_is_refused_as_well(
    mcp_client: Any, embeddings: type[Embeddings], tool: str, arguments: dict[str, Any]
) -> None:
    # The route class guards the model the answer goes to, not the person.
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        qdrant.meta["c"] = {"data_class": "special"}
        result = await mcp.call(tool, arguments)
    assert error_text(result).startswith("class_exceeded: collection 'c'")


@pytest.mark.parametrize(("tool", "arguments"), READS)
async def test_route_of_the_class_reads_the_collection(
    mcp_client: Any, embeddings: type[Embeddings], tool: str, arguments: dict[str, Any]
) -> None:
    async with mcp_client(["team"], _grants(), ["c"]) as (mcp, qdrant):
        qdrant.meta["c"] = {
            "embedding_model": "test-embed",
            "vector_dimension": 2,
            "data_class": "confidential",
        }
        mcp.extra_headers = {"X-Papaia-Route-Class": "confidential"}
        structured(await mcp.call(tool, arguments))


async def test_embedding_request_carries_the_collection_class(
    mcp_client: Any, embeddings: type[Embeddings]
) -> None:
    async with mcp_client(["team"], _grants(), ["c"]) as (mcp, qdrant):
        qdrant.meta["c"] = {"embedding_model": "test-embed", "data_class": "personal"}
        mcp.extra_headers = {"X-Papaia-Route-Class": "special"}
        structured(await mcp.call("search_collection_by_text", READS[1][1]))
        qdrant.meta["c"] = {"embedding_model": "test-embed"}
        structured(await mcp.call("search_collection_by_text", READS[1][1]))
    assert [h["x-papaia-data-class"] for h in embeddings.headers] == ["personal", "internal"]


@pytest.mark.parametrize("meta", [None, {"embedding_model": "test-embed", "vector_dimension": 2}])
@pytest.mark.parametrize(("tool", "arguments"), READS)
async def test_collection_from_before_the_class_is_internal(
    mcp_client: Any,
    embeddings: type[Embeddings],
    tool: str,
    arguments: dict[str, Any],
    meta: dict[str, Any] | None,
) -> None:
    if meta is None and tool == "search_collection_by_text":
        pytest.skip("the text search needs the embedding model of the entry")
    async with mcp_client(["team"], _grants(), ["c"]) as (mcp, qdrant):
        qdrant.meta["c"] = meta
        structured(await mcp.call(tool, arguments))
        mcp.extra_headers = {"X-Papaia-Route-Class": "public"}
        refused = await mcp.call(tool, arguments)
    assert "class 'internal', above the route class 'public'" in error_text(refused)


async def test_unknown_route_class_counts_as_public(mcp_client: Any) -> None:
    async with mcp_client(["team"], _grants(), ["c"]) as (mcp, _):
        mcp.extra_headers = {"X-Papaia-Route-Class": "everything"}
        result = await mcp.call("scroll_collection", {"collection": "c"})
    assert "above the route class 'public'" in error_text(result)


async def test_ceiling_caps_the_claimed_route_class(mcp_client: Any) -> None:
    async with mcp_client(["team"], _grants(), ["c"],
                          settings={"rbac_max_route_class": "internal"}) as (mcp, qdrant):
        qdrant.meta["c"] = {"data_class": "confidential"}
        mcp.extra_headers = {"X-Papaia-Route-Class": "professional_secret"}
        result = await mcp.call("scroll_collection", {"collection": "c"})
    assert "above the route class 'internal'" in error_text(result)


async def test_default_route_class_applies_without_header(mcp_client: Any) -> None:
    async with mcp_client(["team"], _grants(), ["c"],
                          settings={"rbac_default_route_class": "public"}) as (mcp, _):
        result = await mcp.call("scroll_collection", {"collection": "c"})
    assert "above the route class 'public'" in error_text(result)


async def test_a_collection_without_grant_reveals_no_class(mcp_client: Any) -> None:
    async with mcp_client(["team"], _grants(), ["c", "other"]) as (mcp, qdrant):
        qdrant.meta["other"] = {"data_class": "special"}
        result = await mcp.call("scroll_collection", {"collection": "other"})
    assert error_text(result).startswith("forbidden:")


async def test_listing_and_info_show_the_class(mcp_client: Any) -> None:
    grants = {"team": [CollectionAccess(collection="c", access="r"),
                       CollectionAccess(collection="d", access="r"),
                       CollectionAccess(collection="e", access="r")]}
    async with mcp_client(["team"], grants, ["c", "d", "e"]) as (mcp, qdrant):
        qdrant.meta["c"] = {"data_class": "confidential"}
        qdrant.meta["d"] = None
        qdrant.meta["e"] = {"data_class": "unheard-of"}
        mcp.extra_headers = {"X-Papaia-Route-Class": "personal"}
        listing = structured(await mcp.call("list_collections", {}))
        info = structured(await mcp.call("get_collection_info", {"collection": "c"}))
    assert listing == {
        "collections": ["c", "d", "e"],
        "data_classes": {"c": "confidential", "d": "internal", "e": "professional_secret"},
        "route_class": "personal",
    }
    assert info["data_class"] == "confidential"


async def test_describe_access_keeps_its_standard_shape(mcp_client: Any) -> None:
    async with mcp_client(["team"], _grants(), ["c"]) as (mcp, qdrant):
        qdrant.meta["c"] = {"data_class": "confidential"}
        described = structured(await mcp.call("describe_access", {}))
    assert set(described) == {"scopes", "as_of"}
    assert described["scopes"] == [
        {"resource_type": "collection", "ids_or_pattern": ["c"], "rights": ["read"]}
    ]


# --------------------------------------------------------------------------
# set_collection_class
# --------------------------------------------------------------------------


async def test_admin_sets_the_class_keeping_the_entry(mcp_client: Any) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        qdrant.meta["c"] = {"embedding_model": "test-embed", "vector_dimension": 2}
        answer = structured(await mcp.call(
            "set_collection_class", {"collection": "c", "data_class": "confidential"}))
    assert answer == {"collection": "c", "data_class": "confidential", "previous": "internal"}
    (merge,) = qdrant.called("set_payload")
    assert merge["payload"] == {"data_class": "confidential"}
    assert merge["collection_name"] == "_collection_meta"
    assert not qdrant.called("upsert")


async def test_admin_sets_the_class_of_a_collection_without_entry(mcp_client: Any) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        qdrant.meta["c"] = None
        structured(await mcp.call(
            "set_collection_class", {"collection": "c", "data_class": "personal"}))
    (upsert,) = qdrant.called("upsert")
    (point,) = upsert["points"]
    assert point.payload == {"collection": "c", "data_class": "personal"}


async def test_set_collection_class_is_refused_without_global_manage(mcp_client: Any) -> None:
    grants = {"team": [CollectionAccess(collection="c", access="rw")]}
    async with mcp_client(["team"], grants, ["c"]) as (mcp, qdrant):
        result = await mcp.call(
            "set_collection_class", {"collection": "c", "data_class": "public"})
    assert error_text(result) == "forbidden: admin (global manage) access is required"
    assert not qdrant.called("set_payload") and not qdrant.called("upsert")


@pytest.mark.parametrize(
    ("collection", "data_class", "message"),
    [
        ("missing", "public", "collection 'missing' does not exist"),
        ("_collection_meta", "public", "the system collection '_collection_meta' has no"),
        ("c", "secret", "invalid_input: data_class: enum"),
    ],
)
async def test_set_collection_class_refuses(
    mcp_client: Any, collection: str, data_class: str, message: str
) -> None:
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        result = await mcp.call(
            "set_collection_class", {"collection": collection, "data_class": data_class})
    assert error_text(result).startswith(message)
    assert not qdrant.called("set_payload") and not qdrant.called("upsert")
