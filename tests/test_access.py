"""describe_access and check_access: the caller's own rights, ids and rights only."""
from __future__ import annotations

import re
from typing import Any

from conftest import ACL_COLLECTION, ADMIN_ROLE, META_COLLECTION, error_text, structured

from auth.models import CollectionAccess

ALL = ["read", "write", "delete"]
# In Qdrant: two collections the analyst holds grants on, one without a grant,
# and the server's own two.
COLLECTIONS = ["finance", "hr", "sales", ACL_COLLECTION, META_COLLECTION]
GRANTS = {
    "analyst": [
        CollectionAccess(collection="finance", access="rw"),
        CollectionAccess(collection="hr", access="r"),
        # A grant on a collection Qdrant does not hold, and one on a system collection.
        CollectionAccess(collection="ghost", access="rw"),
        CollectionAccess(collection=ACL_COLLECTION, access="r"),
    ],
    "reader": [CollectionAccess(collection="hr", access="r")],
    "ops": [CollectionAccess(collection="*", access="m")],
}
ASKED = ["finance", "hr", "sales", "ghost", ACL_COLLECTION, "finance"]


def _resources(*ids: str, kind: str = "collection") -> list[dict[str, str]]:
    return [{"type": kind, "id": i} for i in ids]


def _allowed(result: dict[str, Any]) -> list[bool]:
    return [row["allowed"] for row in structured(result)["results"]]


# ---------------------------------------------------------------------------
# describe_access
# ---------------------------------------------------------------------------


async def test_describe_access_groups_the_collections_by_rights(mcp_client: Any) -> None:
    async with mcp_client(["analyst"], GRANTS, COLLECTIONS) as (mcp, qdrant):
        answer = structured(await mcp.call("describe_access", {}))
    assert set(answer) == {"scopes", "as_of"}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", answer["as_of"])
    assert answer["scopes"] == [
        {"resource_type": "collection", "ids_or_pattern": ["finance"], "rights": ALL},
        {"resource_type": "collection", "ids_or_pattern": ["hr"], "rights": ["read"]},
    ]
    assert len(qdrant.called("get_collections")) == 1


async def test_describe_access_for_read_only(mcp_client: Any) -> None:
    async with mcp_client(["reader"], GRANTS, COLLECTIONS) as (mcp, _):
        answer = structured(await mcp.call("describe_access", {}))
    assert answer["scopes"] == [
        {"resource_type": "collection", "ids_or_pattern": ["hr"], "rights": ["read"]},
    ]


async def test_describe_access_merges_the_grants_of_several_roles(mcp_client: Any) -> None:
    async with mcp_client(["reader", "analyst"], GRANTS, COLLECTIONS) as (mcp, _):
        answer = structured(await mcp.call("describe_access", {}))
    assert answer["scopes"] == [
        {"resource_type": "collection", "ids_or_pattern": ["finance"], "rights": ALL},
        {"resource_type": "collection", "ids_or_pattern": ["hr"], "rights": ["read"]},
    ]


async def test_describe_access_with_global_manage(mcp_client: Any) -> None:
    for roles in ([ADMIN_ROLE], ["ops"]):
        async with mcp_client(roles, GRANTS, COLLECTIONS) as (mcp, _):
            answer = structured(await mcp.call("describe_access", {}))
        assert answer["scopes"] == [
            {
                "resource_type": "collection",
                "ids_or_pattern": ["finance", "hr", "sales"],
                "rights": ALL,
            },
            {"resource_type": "acl_grant", "ids_or_pattern": "*", "rights": ALL},
        ], roles


async def test_describe_access_without_grants(mcp_client: Any) -> None:
    async with mcp_client(["staff"], GRANTS, COLLECTIONS) as (mcp, qdrant):
        answer = structured(await mcp.call("describe_access", {}))
    assert answer["scopes"] == []
    assert qdrant.calls == []


async def test_describe_access_carries_ids_and_rights_only(mcp_client: Any) -> None:
    async with mcp_client(["analyst"], GRANTS, COLLECTIONS) as (mcp, _):
        result = await mcp.call("describe_access", {})
    for scope in structured(result)["scopes"]:
        assert set(scope) == {"resource_type", "ids_or_pattern", "rights"}


# ---------------------------------------------------------------------------
# check_access
# ---------------------------------------------------------------------------


async def test_check_access_answers_in_the_asked_order(mcp_client: Any) -> None:
    async with mcp_client(["analyst"], GRANTS, COLLECTIONS) as (mcp, qdrant):
        result = await mcp.call("check_access", {"resources": _resources(*ASKED), "right": "read"})
        rows = structured(result)["results"]
        assert [(r["type"], r["id"]) for r in rows] == [("collection", i) for i in ASKED]
        assert [set(r) for r in rows] == [{"type", "id", "allowed"}] * len(ASKED)
        assert _allowed(result) == [True, True, False, False, False, True]
        for right, want in (
            ("write", [True, False, False, False, False, True]),
            ("delete", [True, False, False, False, False, True]),
        ):
            result = await mcp.call(
                "check_access", {"resources": _resources(*ASKED), "right": right}
            )
            assert _allowed(result) == want, right
    # One look at the existing collections per call.
    assert len(qdrant.called("get_collections")) == 3


async def test_check_access_read_only(mcp_client: Any) -> None:
    async with mcp_client(["reader"], GRANTS, COLLECTIONS) as (mcp, _):
        for right, want in (("read", [False, True, False]), ("write", [False, False, False])):
            result = await mcp.call(
                "check_access", {"resources": _resources("finance", "hr", "sales"), "right": right}
            )
            assert _allowed(result) == want, right


async def test_check_access_with_global_manage(mcp_client: Any) -> None:
    asked = [
        *_resources("finance", "ghost", ACL_COLLECTION),
        *_resources("analyst", kind="acl_grant"),
    ]
    async with mcp_client([ADMIN_ROLE], GRANTS, COLLECTIONS) as (mcp, _):
        for right in ALL:
            result = await mcp.call("check_access", {"resources": asked, "right": right})
            assert _allowed(result) == [True, False, False, True], right


async def test_check_access_acl_grant_needs_global_manage(mcp_client: Any) -> None:
    async with mcp_client(["analyst"], GRANTS, COLLECTIONS) as (mcp, qdrant):
        result = await mcp.call(
            "check_access", {"resources": _resources("analyst", kind="acl_grant"), "right": "read"}
        )
    rows = structured(result)["results"]
    assert rows == [{"type": "acl_grant", "id": "analyst", "allowed": False}]
    assert qdrant.calls == []


async def test_check_access_without_grants(mcp_client: Any) -> None:
    async with mcp_client(["staff"], GRANTS, COLLECTIONS) as (mcp, qdrant):
        result = await mcp.call(
            "check_access", {"resources": _resources("finance", "hr"), "right": "read"}
        )
    assert _allowed(result) == [False, False]
    assert qdrant.calls == []


async def test_check_access_takes_at_most_100_resources(mcp_client: Any) -> None:
    async with mcp_client(["analyst"], GRANTS, COLLECTIONS) as (mcp, qdrant):
        result = await mcp.call(
            "check_access", {"resources": _resources(*["finance"] * 101), "right": "read"}
        )
        assert error_text(result)
        result = await mcp.call(
            "check_access", {"resources": _resources(*["finance"] * 100), "right": "read"}
        )
        assert _allowed(result) == [True] * 100
    assert len(qdrant.called("get_collections")) == 1
