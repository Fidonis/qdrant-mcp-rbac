"""Object ids of audit rows: every grant holder and collection encoded reversibly."""
from __future__ import annotations

import random
from typing import Any

import pytest
from conftest import ADMIN_ROLE, error_text, structured

from mcp_app import audit_ref
from mcp_app.audit_ref import (
    OBJECT_ID,
    collection_id,
    collection_ref,
    decode,
    decode_grant,
    encode,
    grant_id,
    grant_ref,
)

PARTS = [
    "finance",
    "group:/Vertrieb Süd",
    "group:/finance/reports",
    "user:4f0c9a52-6d77-4b51-9d6f-0d2c7a1b9e10",
    "*",
    "",
    "_internal",
    "-x",
    "+",
    "0+.x",
    "a+2Fb",
    "Größe & Maß",
    "日本語",
    "emoji 🙂",
    "line\nbreak",
]


@pytest.mark.parametrize("value", PARTS)
def test_each_part_round_trips_and_fits(value: str) -> None:
    encoded = encode(value)
    assert decode(encoded) == value
    assert OBJECT_ID.fullmatch(encoded)
    assert "/" not in encoded


@pytest.mark.parametrize("holder", PARTS)
@pytest.mark.parametrize("collection", ["reports", "Berichte 2026", "*", "a/b"])
def test_grant_ids_round_trip(holder: str, collection: str) -> None:
    ref = grant_id(holder, collection)
    assert ref is not None and OBJECT_ID.fullmatch(ref)
    assert decode_grant(ref) == (holder, collection)


def test_plain_names_keep_their_id() -> None:
    assert grant_id("finance", "reports") == "finance/reports"
    assert collection_id("reports_2026") == "reports_2026"


def test_the_issue_example() -> None:
    ref = grant_id("group:/Vertrieb Süd", "reports")
    assert ref == "group:+2FVertrieb+20S+C3+BCd/reports"
    assert decode_grant(ref) == ("group:/Vertrieb Süd", "reports")


def test_too_long_falls_back_to_the_holder_then_to_nothing() -> None:
    holder = "group:/" + "x" * 100
    assert grant_id(holder, "c" * 200) == encode(holder)
    assert decode_grant(encode(holder)) == (holder, None)
    assert grant_id("ü" * 100, "c") is None
    assert collection_id("ü" * 100) is None


@pytest.mark.parametrize("bad", ["a+", "a+2", "a+zz", "a+2f", "x+.y"])
def test_malformed_ids_are_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        decode(bad)


def test_random_strings_round_trip() -> None:
    rng = random.Random(121)
    alphabet = "aZ09 ._:/@+-*%~äöüß€🙂\t"
    for _ in range(2000):
        value = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12)))
        encoded = encode(value)
        assert OBJECT_ID.fullmatch(encoded), value
        assert decode(encoded) == value


def test_collection_and_grant_refs_keep_their_object() -> None:
    holder, collection = "group:/Vertrieb Süd", "Berichte 2026"
    grant = grant_ref(holder, collection)
    assert grant is not None and grant["type"] == "acl_grant"
    assert OBJECT_ID.fullmatch(grant["id"])
    assert decode_grant(grant["id"]) == (holder, collection)
    ref = collection_ref(collection)
    assert ref is not None and ref["type"] == "collection"
    assert decode(ref["id"]) == collection
    # Plain ids are unchanged.
    assert grant_ref("finance", "reports") == {"type": "acl_grant", "id": "finance/reports"}
    assert collection_ref("reports") == {"type": "collection", "id": "reports"}
    assert collection_ref("x" * 300) is None


@pytest.mark.parametrize("roles", [[ADMIN_ROLE], ["staff"]])
async def test_grant_tools_name_the_grant_encoded(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, roles: list[str]
) -> None:
    # The audit rows of grant_access and revoke_access, allowed or refused,
    # take their object from audit_ref.grant_ref.
    seen: list[dict[str, str] | None] = []

    def spy(holder: str, collection: str) -> dict[str, str] | None:
        ref = grant_ref(holder, collection)
        seen.append(ref)
        return ref

    monkeypatch.setattr(audit_ref, "grant_ref", spy)
    holder = "group:/Vertrieb Süd"
    async with mcp_client(roles) as (mcp, _):
        granted = await mcp.call("grant_access", {
            "role": holder, "collection": "reports", "access": "r"})
        revoked = await mcp.call("revoke_access", {"role": holder, "collection": "reports"})
    if roles == [ADMIN_ROLE]:
        structured(granted)
        assert structured(revoked) == {"removed": True}
    else:
        assert error_text(granted).startswith("forbidden")
        assert error_text(revoked).startswith("forbidden")
    assert len(seen) == 2
    for ref in seen:
        assert ref is not None
        assert decode_grant(ref["id"]) == (holder, "reports")
