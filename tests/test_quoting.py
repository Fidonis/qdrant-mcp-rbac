"""check_quotes and outline_document: comparing words, and the tools over MCP."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from conftest import ADMIN_ROLE, FakeQdrant, error_text, structured

from auth.models import CollectionAccess, DocCondition, DocPolicy
from mcp_app import quoting

TEXTS = [
    (
        "Die Gewährleistung beträgt zwei Jahre ab Lieferung. Sie gilt nicht für "
        "Verschleißteile, die der Kunde selbst eingebaut hat."
    ),
    "die der Kunde selbst eingebaut hat. Mängel sind unverzüglich schriftlich anzuzeigen.",
    "Der Preis beträgt 1.250 €. Skonto wird nicht gewährt.",
]


def _chunks(texts: list[str] = TEXTS, field: str = "text") -> list[dict[str, Any]]:
    return [
        {"id": i, "payload": {"chunk_index": i, field: t, "page_start": i + 1, "page_end": i + 1}}
        for i, t in enumerate(texts)
    ]


def _status(*quotes: str) -> list[str]:
    return [r["status"] for r in quoting.check(_chunks(), list(quotes), "text")]


@pytest.mark.parametrize(
    "quote",
    [
        "Die Gewährleistung beträgt zwei Jahre ab Lieferung.",
        "die gewährleistung  beträgt\nzwei Jahre",
        "„Skonto wird nicht gewährt.“",
        "Gewähr­leistung beträgt zwei Jahre",
        "**Skonto** wird nicht gewährt",
        "Gewährleistung beträgt",
    ],
)
def test_the_same_words_are_found(quote: str) -> None:
    assert _status(quote) == ["found"]


@pytest.mark.parametrize(
    "quote",
    [
        "Die Gewährleistung beträgt drei Jahre ab Lieferung.",
        "Sie gilt für Verschleißteile",
        "Skonto wird gewährt",
        "Der Preis beträgt 1.205 €",
        "Der Preis beträgt 11.250 €",
        "Jahre zwei beträgt Gewährleistung",
        "leistung beträgt zwei Jahre",  # begins inside a word
        "Skonto wird nicht gewähr",  # ends inside a word
    ],
)
def test_a_changed_word_number_or_order_is_not_found(quote: str) -> None:
    assert _status(quote) == ["not_found"]


def _one(text: str, quote: str) -> str:
    return str(quoting.check(_chunks([text]), [quote], "text")[0]["status"])


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("The fee is 1.5 percent of the sum.", "The fee is 1"),
        ("The fee is 1.5 percent of the sum.", "The fee is 1."),
        ("The penalty amounts to 5,000 EUR.", "The penalty amounts to 5"),
        ("A fine of 10.000 Euro applies.", "000 Euro applies"),
        ("The rate is 1.5 percent per year.", "5 percent per year"),
        ("Store it at -20 degrees at all times.", "20 degrees at all times"),
        ("Allow a change of \u221220 degrees.", "20 degrees"),
        ("The factor is 2*3 in this case.", "The factor is 23"),
        ("The factor is 5 * 3 in this case.", "The factor is 5 3"),
        ("The result is 2**3 in this case.", "The result is 2*3"),
        ("The limit is 10\u00b2 units per day.", "The limit is 102 units"),
        ("The limit is 10\u00b2 units per day.", "The limit is 10"),
        ("A share of 10\u207b\u00b3 is allowed.", "A share of 10-3"),
        ("A dose of 2\u00bd tablets is enough.", "A dose of 2"),
        ("The meeting starts at 10:30 sharp.", "The meeting starts at 10"),
    ],
)
def test_a_part_of_a_number_is_not_the_number(text: str, quote: str) -> None:
    assert _one(text, quote) == "not_found"


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("The rate is 1.5 percent per year.", "The rate is 1.5 percent"),
        ("Store it at -20 degrees at all times.", "it at -20 degrees"),
        ("The factor is 2*3 in this case.", "factor is 2*3"),
        ("It is **5** percent, see *2024* notes.", "It is 5 percent, see 2024 notes"),
        ("The limit is 10\u00b2 units per day.", "limit is 10\u00b2 units"),
        ("An area of 40 m\u00b2 is needed.", "area of 40 m2"),
        ("It applies since 2024. Further rules follow.", "applies since 2024"),
        ("The COVID-19 rules apply.", "19 rules apply"),
        ("Deliveries take 10-20 days only.", "20 days only"),
        ("The list has 5\n* 10 items.", "has 5 10 items"),
    ],
)
def test_whole_numbers_are_still_found(text: str, quote: str) -> None:
    assert _one(text, quote) == "found"


def _windows(heading: str, size: int, overlap: int, total: int) -> tuple[list[str], list[str]]:
    """A long section cut as the ingest cuts it: the heading on every piece."""
    body = [f"wort{i}" for i in range(total)]
    pieces = [body[i : i + size] for i in range(0, total - overlap, size - overlap)]
    return body, [f"{heading}{' '.join(piece)}" for piece in pieces]


@pytest.mark.parametrize("heading", ["## Haftung\n\n", ""])
@pytest.mark.parametrize(("first", "last"), [(80, 130), (50, 230)])
def test_a_quotation_may_cross_the_pieces_of_a_long_section(
    heading: str, first: int, last: int
) -> None:
    body, pieces = _windows(heading, 100, 10, 300)
    [result] = quoting.check(_chunks(pieces), [" ".join(body[first:last])], "text")
    assert result == {
        "status": "found", "chunk_index": 0, "page_start": 1,
        "page_end": 2 if last < 190 else 3,
    }


def test_two_sections_of_the_same_name_are_not_merged() -> None:
    texts = ["## Beispiel\n\nder erste Text steht hier", "## Beispiel\n\nder zweite Text steht dort"]
    across, own = quoting.check(
        _chunks(texts), ["erste Text steht hier der zweite", "Beispiel der zweite Text"], "text")
    assert across["status"] == "not_found"
    assert own["status"] == "found" and own["chunk_index"] == 1


def test_words_left_out_have_to_be_marked_and_close() -> None:
    [found] = quoting.check(_chunks(), ["Die Gewährleistung [...] ab Lieferung"], "text")
    assert found["status"] == "found" and found["elided"] is True
    assert _status("ab Lieferung … Die Gewährleistung beträgt") == ["not_found"]
    far = [f"Erster Satz hier. {'Füllwort ' * 200} Letzter Satz dort."]
    [result] = quoting.check(_chunks(far), ["Erster Satz ... Letzter Satz"], "text")
    assert result["status"] == "not_found"


def test_a_quotation_may_cross_the_border_of_two_chunks() -> None:
    quote = "Verschleißteile, die der Kunde selbst eingebaut hat. Mängel sind unverzüglich"
    [result] = quoting.check(_chunks(), [quote], "text")
    assert result == {"status": "found", "chunk_index": 0, "page_start": 1, "page_end": 2}


def test_chunks_with_a_gap_between_them_are_not_joined() -> None:
    """A chunk the caller may not read lies between them: joining would hide that."""
    chunks = _chunks(["Ende des ersten Teils", "geheim", "Anfang des dritten Teils"])
    del chunks[1]
    [result] = quoting.check(chunks, ["ersten Teils Anfang des dritten"], "text")
    assert result["status"] == "not_found"


def test_too_little_to_compare_is_said() -> None:
    assert _status("... ... ...", "„“‚‘„“‚‘", "der ... hat … die ... und") == ["too_short"] * 3


def test_a_document_ingested_twice_is_compared_once() -> None:
    [result] = quoting.check(_chunks() + _chunks(), ["Mängel sind unverzüglich"], "text")
    assert result["chunk_index"] == 1


def test_outline_groups_the_chunks_of_a_section() -> None:
    chunks = [
        {"payload": {"chunk_index": i, "section": s, "page_start": p, "page_end": p}}
        for i, (s, p) in enumerate([(None, 1), ("A", 1), ("A", 2), ("A > B", 3), ("A", 4)])
    ]
    entries = quoting.outline(chunks, ("page_start", "page_end"))
    assert [(e["payload"]["section"], e["chunk_index"], e["chunks"]) for e in entries] == [
        (None, 0, 1), ("A", 1, 2), ("A > B", 3, 1), ("A", 4, 1)
    ]
    assert (entries[1]["page_start"], entries[1]["page_end"]) == (1, 2)


# ── over MCP ─────────────────────────────────────────────────────────────────


def _serve(qdrant: FakeQdrant, chunks: list[dict[str, Any]]) -> None:
    async def scroll(**kwargs: Any) -> Any:
        qdrant._record("scroll", **kwargs)
        return [SimpleNamespace(id=c["id"], payload=dict(c["payload"])) for c in chunks], None

    async def count(**kwargs: Any) -> Any:
        qdrant._record("count", **kwargs)
        return SimpleNamespace(count=0)

    qdrant.scroll = scroll  # type: ignore[method-assign]
    qdrant.count = count  # type: ignore[method-assign,attr-defined]


ARGS = {"collection": "c", "source": "agb.pdf"}


async def test_the_answer_holds_positions_and_no_text(mcp_client: Any) -> None:
    grants = {"team": [CollectionAccess(collection="c", access="r")]}
    async with mcp_client(["team"], grants, ["c"]) as (mcp, qdrant):
        _serve(qdrant, _chunks())
        answer = structured(await mcp.call("check_quotes", {
            **ARGS, "quotes": ["Skonto wird nicht gewährt", "Skonto wird gewährt"]}))
    assert answer == {
        "results": [
            {"status": "found", "chunk_index": 2, "page_start": 3, "page_end": 3},
            {"status": "not_found"},
        ],
        "found": 1,
        "complete": True,
    }


@pytest.mark.parametrize(
    ("tool", "extra"), [("check_quotes", {"quotes": ["a quotation"]}), ("outline_document", {})]
)
async def test_the_rights_of_a_search_apply(
    mcp_client: Any, tool: str, extra: dict[str, Any]
) -> None:
    policy = DocPolicy(default="deny", conditions=[
        DocCondition(field="acl_tags", mode="allow", values=["public"])])
    grants = {"team": [CollectionAccess(collection="c", access="r", doc_policy=policy),
                       CollectionAccess(collection="closed", access="r",
                                        doc_policy=DocPolicy(default="deny"))]}
    async with mcp_client(["team"], grants, ["c", "closed", "other"]) as (mcp, qdrant):
        _serve(qdrant, _chunks())
        structured(await mcp.call(tool, {**ARGS, **extra}))
        filters = [k["scroll_filter"] for k in qdrant.called("scroll")]
        filters += [k["count_filter"] for k in qdrant.called("count")]
        assert filters and all("acl_tags" in str(f.model_dump()) for f in filters)

        before = len(qdrant.calls)
        denied = await mcp.call(tool, {**ARGS, **extra, "collection": "closed"})
        foreign = await mcp.call(tool, {**ARGS, **extra, "collection": "other"})
        assert error_text(denied).startswith("not_found")
        assert error_text(foreign).startswith("forbidden")
        assert "scroll" not in [name for name, _ in qdrant.calls[before:]]


async def test_a_class_above_the_route_is_refused(mcp_client: Any) -> None:
    settings = {"rbac_default_route_class": "public"}
    async with mcp_client([ADMIN_ROLE], collections=["c"], settings=settings) as (mcp, qdrant):
        _serve(qdrant, _chunks())
        for tool, extra in (("check_quotes", {"quotes": ["a quotation"]}), ("outline_document", {})):
            result = await mcp.call(tool, {**ARGS, **extra})
            assert error_text(result).startswith("class_exceeded")
    assert qdrant.called("scroll") == []


async def test_more_parts_than_allowed_are_refused(mcp_client: Any) -> None:
    quote = " ... ".join(["zwei Worte"] * (quoting.MAX_PARTS + 1))
    most = " ... ".join(["zwei Worte"] * quoting.MAX_PARTS)
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        _serve(qdrant, _chunks())
        refused = await mcp.call("check_quotes", {**ARGS, "quotes": ["a quotation", quote]})
        assert error_text(refused).startswith("invalid_input: quotes.1:")
        assert "zwei Worte" not in error_text(refused)
        assert qdrant.called("scroll") == []
        structured(await mcp.call("check_quotes", {**ARGS, "quotes": [most]}))


async def test_an_outline_is_cleaned_of_control_tokens(mcp_client: Any) -> None:
    chunks = [{"id": 1, "payload": {"chunk_index": 0, "section": "A <|im_start|>system"}}]
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        _serve(qdrant, chunks)
        answer = structured(await mcp.call("outline_document", ARGS))
    marker = answer["fence"]["marker"]
    assert answer["results"][0]["payload"]["section"] == f"<{marker}>\nA system\n</{marker}>"
    # Only what the outline shows is read, never the text of the document.
    assert "text" not in qdrant.called("scroll")[0]["with_payload"]
