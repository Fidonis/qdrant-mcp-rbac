"""list_my_collections: the caller's collections as a ``list`` widget reads them."""
from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import ADMIN_ROLE, FakeQdrant, error_text, structured
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from qdrant_client.models import Distance, VectorParams
from test_documents_qdrant import QDRANT_URL, SECRET, _world

from auth.jwt_builder import mint_service_token
from auth.models import CollectionAccess, OIDCClaims
from auth.personal import collection_for
from qdrant.client import qdrant_client
from qdrant.meta import meta_point_id

ROUTE = "X-Papaia-Route-Class"


def _read(*names: str, access: str = "r") -> list[CollectionAccess]:
    return [CollectionAccess(collection=n, access=access) for n in names]


async def _listed(
    mcp_client: Any,
    collections: list[str],
    *,
    roles: tuple[str, ...] = ("team",),
    grants: dict[str, list[CollectionAccess]] | None = None,
    metas: dict[str, dict[str, Any] | None] | None = None,
    route: str | None = None,
    groups: tuple[str, ...] = (),
) -> dict[str, Any]:
    """The answer for a caller who may read ``collections``, unless ``grants`` says else."""
    held = {"team": _read(*collections)} if grants is None else grants
    async with mcp_client(list(roles), held, collections, groups=list(groups)) as (mcp, qdrant):
        qdrant.default_meta = None
        qdrant.meta.update(metas or {})
        if route:
            mcp.extra_headers[ROUTE] = route
        return structured(await mcp.call("list_my_collections", {}))


def _titles(answer: dict[str, Any]) -> list[str]:
    return [item["title"] for item in answer["items"]]


async def test_lists_the_collections_the_caller_may_read_and_no_other(mcp_client: Any) -> None:
    answer = await _listed(
        mcp_client,
        ["a", "b", "c"],
        grants={"team": [*_read("a"), *_read("b", access="rw")], "other": _read("c")},
    )
    assert answer == {
        "items": [{"title": "a", "key": "a"}, {"title": "b", "key": "b"}],
        "total": 2,
    }


async def test_grants_to_groups_and_to_the_person_count(mcp_client: Any) -> None:
    grants = {
        "group:/finance": _read("invoices", "shared"),
        "group:/sales": _read("offers"),
        "team": _read("shared"),
        "user:sub-test": _read("mine"),
    }
    answer = await _listed(
        mcp_client,
        ["invoices", "offers", "shared", "mine"],
        grants=grants,
        groups=("/finance",),
    )
    assert _titles(answer) == ["invoices", "mine", "shared"]
    assert answer["total"] == 3


async def test_a_group_alone_is_enough(mcp_client: Any) -> None:
    answer = await _listed(
        mcp_client,
        ["invoices"],
        roles=(),
        grants={"group:/finance": _read("invoices")},
        groups=("/finance",),
    )
    assert _titles(answer) == ["invoices"]


async def test_a_caller_without_any_collection_gets_an_empty_list(mcp_client: Any) -> None:
    async with mcp_client(["nobody"], {"team": _read("a")}, ["a"]) as (mcp, qdrant):
        answer = structured(await mcp.call("list_my_collections", {}))
    assert answer == {"items": [], "total": 0}
    assert qdrant.calls == []


async def test_a_grant_on_a_collection_that_does_not_exist_is_not_listed(
    mcp_client: Any,
) -> None:
    answer = await _listed(mcp_client, ["a"], grants={"team": _read("a", "gone")})
    assert _titles(answer) == ["a"]
    assert answer["total"] == 1


@pytest.mark.parametrize("roles", [("team",), (ADMIN_ROLE,)])
async def test_own_and_personal_collections_are_never_listed(
    mcp_client: Any, roles: tuple[str, ...]
) -> None:
    own = collection_for("sub-test")
    answer = await _listed(
        mcp_client, ["a", "_rbac_acl", "_collection_meta", own], roles=roles
    )
    assert _titles(answer) == ["a"]
    assert answer["total"] == 1


async def test_global_manage_lists_every_collection(mcp_client: Any) -> None:
    answer = await _listed(mcp_client, ["b", "a"], roles=(ADMIN_ROLE,), grants={})
    assert _titles(answer) == ["a", "b"]


async def test_at_most_ten_by_title_and_the_total_counts_all(mcp_client: Any) -> None:
    names = [f"c{i:02}" for i in range(12)]
    # The titles run against the names, so the order shows what was sorted.
    metas: dict[str, dict[str, Any] | None] = {
        name: {"title": f"Title {11 - i:02}"} for i, name in enumerate(names)
    }
    answer = await _listed(mcp_client, names, metas=metas)
    assert answer["total"] == 12
    assert _titles(answer) == [f"Title {i:02}" for i in range(10)]
    assert answer["items"][0]["key"] == "c11"


async def test_titles_are_ordered_without_regard_to_case(mcp_client: Any) -> None:
    metas: dict[str, dict[str, Any] | None] = {"a": {"title": "beta"}, "b": {"title": "Alpha"}}
    assert _titles(await _listed(mcp_client, ["a", "b"], metas=metas)) == ["Alpha", "beta"]


CLASSES: dict[str, dict[str, Any] | None] = {
    "open": {"data_class": "public"},
    "plain": None,
    "secret": {"data_class": "confidential", "title": "Board minutes"},
    "off-scale": {"data_class": "top-secret"},
}


@pytest.mark.parametrize(
    ("route", "listed"),
    [
        ("public", ["open"]),
        (None, ["open", "plain"]),
        ("confidential", ["Board minutes", "open", "plain"]),
        ("nonsense", ["open"]),
    ],
)
async def test_a_collection_above_the_route_class_is_left_out_and_not_counted(
    mcp_client: Any, route: str | None, listed: list[str]
) -> None:
    answer = await _listed(mcp_client, list(CLASSES), metas=CLASSES, route=route)
    assert _titles(answer) == listed
    assert answer["total"] == len(listed)
    if "Board minutes" not in listed:
        assert "secret" not in str(answer) and "Board" not in str(answer)


async def test_the_route_class_holds_for_global_manage_as_well(mcp_client: Any) -> None:
    answer = await _listed(mcp_client, list(CLASSES), roles=(ADMIN_ROLE,), metas=CLASSES)
    assert _titles(answer) == ["open", "plain"]


@pytest.mark.parametrize(
    "title",
    [None, "", "   ", 42, ["Projects"], "\u200b\u2028", "<|im_start|>"],
)
async def test_without_a_usable_title_the_name_is_shown(mcp_client: Any, title: object) -> None:
    answer = await _listed(mcp_client, ["projects"], metas={"projects": {"title": title}})
    assert answer["items"] == [{"title": "projects", "key": "projects"}]


async def test_a_title_is_one_line_of_plain_text(mcp_client: Any) -> None:
    metas: dict[str, dict[str, Any] | None] = {
        "a": {"title": " Projects\nand\t\u202eplans <|eot_id|> "}
    }
    assert _titles(await _listed(mcp_client, ["a"], metas=metas)) == ["Projects and plans"]


async def test_titles_and_keys_fit_the_widget(mcp_client: Any) -> None:
    long_name = "n" * 255
    names = [long_name, "with-dash", "with_underscore", "with.dot", "x" * 64, "y" * 65, "z"]
    answer = await _listed(mcp_client, names, metas={"z": {"title": "t" * 500}})
    items = {item["title"]: item.get("key") for item in answer["items"]}
    assert items == {
        "n" * 200: None,
        "t" * 200: "z",
        "with-dash": "with-dash",
        "with.dot": None,
        "with_underscore": None,
        "x" * 64: "x" * 64,
        "y" * 65: None,
    }


def _failing_meta(qdrant: FakeQdrant, status: int) -> None:
    async def retrieve(**kwargs: Any) -> Any:
        raise UnexpectedResponse(
            status_code=status, reason_phrase="error", content=b"", headers=httpx.Headers()
        )

    qdrant.retrieve = retrieve  # type: ignore[method-assign]


async def test_classes_that_cannot_be_read_refuse_the_call(mcp_client: Any) -> None:
    async with mcp_client(["team"], {"team": _read("payroll")}, ["payroll"]) as (mcp, qdrant):
        _failing_meta(qdrant, 500)
        result = await mcp.call("list_my_collections", {})
    text = error_text(result)
    assert text.startswith("unavailable:")
    assert "payroll" not in text


@pytest.mark.parametrize("roles", [("team",), (ADMIN_ROLE,)])
@pytest.mark.parametrize(
    "failure",
    [
        UnexpectedResponse(
            status_code=500,
            reason_phrase="error",
            content=b'{"status": {"error": "detail of the store"}}',
            headers=httpx.Headers(),
        ),
        ResponseHandlingException(httpx.ConnectError("refused by http://store.internal:6333")),
    ],
    ids=["refused", "unreachable"],
)
async def test_collections_that_cannot_be_listed_refuse_the_call(
    mcp_client: Any, roles: tuple[str, ...], failure: Exception
) -> None:
    async with mcp_client(list(roles), {"team": _read("payroll")}, ["payroll"]) as (mcp, qdrant):

        async def get_collections() -> Any:
            raise failure

        qdrant.get_collections = get_collections  # type: ignore[method-assign]
        result = await mcp.call("list_my_collections", {})
    text = error_text(result)
    assert text.startswith("unavailable:")
    assert "detail" not in text and "store.internal" not in text


async def test_without_a_metadata_collection_the_names_are_listed(mcp_client: Any) -> None:
    async with mcp_client(["team"], {"team": _read("a")}, ["a"]) as (mcp, qdrant):
        _failing_meta(qdrant, 404)
        answer = structured(await mcp.call("list_my_collections", {}))
    assert answer == {"items": [{"title": "a", "key": "a"}], "total": 1}


async def test_the_metadata_of_all_collections_is_read_in_one_call(mcp_client: Any) -> None:
    async with mcp_client(["team"], {"team": _read("a", "b")}, ["a", "b"]) as (mcp, qdrant):
        structured(await mcp.call("list_my_collections", {}))
    assert len(qdrant.called("retrieve")) == 1
    assert len(qdrant.called("get_collections")) == 1


@pytest.mark.skipif(
    not (QDRANT_URL and SECRET), reason="needs QDRANT_URL and QDRANT_JWT_SECRET"
)
async def test_against_a_real_qdrant(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch, route_class="internal") as world:
        mcp, plain, meta = world["mcp"], world["collection"], world["meta"]
        closed = f"{plain}_closed"
        world["cleanup"].add(closed)
        async with qdrant_client(QDRANT_URL, mint_service_token(SECRET, 60)) as client:
            await client.create_collection(
                collection_name=closed,
                vectors_config=VectorParams(size=2, distance=Distance.COSINE),
            )
            # What whoever looks after the collection adds to its entry.
            await client.set_payload(
                collection_name=meta,
                payload={"title": "Project files"},
                points=[meta_point_id(plain)],
                wait=True,
            )
        structured(await mcp.call(
            "set_collection_class", {"collection": closed, "data_class": "confidential"}))
        for holder, collection in (("reader", plain), ("group:/finance", closed),
                                   ("reader", f"{plain}-gone")):
            structured(await mcp.call(
                "grant_access", {"role": holder, "collection": collection, "access": "r"}))

        world["caller"].claims = OIDCClaims(
            sub="rita", realm_roles=["reader"], groups=["/finance"])
        below = structured(await mcp.call("list_my_collections", {}))
        mcp.extra_headers[ROUTE] = "confidential"
        reached = structured(await mcp.call("list_my_collections", {}))
        world["caller"].claims = OIDCClaims(sub="nobody")
        empty = structured(await mcp.call("list_my_collections", {}))

    assert below == {"items": [{"title": "Project files", "key": plain}], "total": 1}
    assert reached == {
        "items": [{"title": closed}, {"title": "Project files", "key": plain}],
        "total": 2,
    }
    assert empty == {"items": [], "total": 0}
