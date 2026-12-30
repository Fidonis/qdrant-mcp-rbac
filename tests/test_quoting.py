"""check_quotes and outline_document: comparing words, and the tools over MCP."""
from __future__ import annotations

import random
from itertools import groupby
from types import SimpleNamespace
from typing import Any
from unicodedata import combining, normalize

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


def test_parts_follow_each_other_within_a_chunk_or_a_run() -> None:
    """The parts of a quotation do not reach over a chunk that is missing."""
    chunks = _chunks(["Anfang des Textes", "fehlt", "Ende des Textes", "ganz am Schluss"])
    del chunks[1]
    apart, close = quoting.check(
        chunks, ["Anfang des ... Ende des", "Ende des ... am Schluss"], "text")
    assert apart["status"] == "not_found"
    assert close["status"] == "found" and (close["page_start"], close["page_end"]) == (3, 4)


@pytest.mark.parametrize("text", ["Die Fläche beträgt 10^", "Die Fläche beträgt 10."])
def test_a_chunk_ends_where_its_text_ends(text: str) -> None:
    chunks = _chunks([text, "2 weitere Angaben folgen"])
    assert quoting.check(chunks, [text], "text")[0]["status"] == "found"


def test_white_space_around_an_elision_does_not_count() -> None:
    parts = quoting.parts_of(f"zwei Jahre{' ' * 900}[...]\n\t ab Lieferung … Mängel sind")
    assert parts == ["zwei jahre", "ab lieferung", "mängel sind"]


# A document that repeats itself, and a quotation whose parts never come close.
REPETITIVE = ["der und der und " * 60] * 50 + ["ganz am Ende"]
APART = "der und der ... am Ende"


def test_what_the_work_does_not_reach_is_not_checked() -> None:
    quotes = ["und der und der", "ganz am Anfang", APART, "der ... die", "ganz am Ende"]
    results = quoting.check(_chunks(REPETITIVE), quotes, "text", quoting.Work(1_000))
    assert [r["status"] for r in results] == [
        "found", "not_found", "not_checked", "too_short", "not_checked"
    ]
    assert results[0]["chunk_index"] == 0
    assert results[2] == {"status": "not_checked"}


def test_enough_work_gives_the_answer() -> None:
    work = quoting.Work(quoting.MAX_WORK)
    results = quoting.check(_chunks(REPETITIVE), [APART, "ganz am Ende"], "text", work)
    # The last piece of the repetitive part and the end are neighbours.
    assert [r["status"] for r in results] == ["found", "found"]
    assert 1_000 < work.units < quoting.MAX_WORK


def test_the_answer_depends_on_the_work_and_nothing_else() -> None:
    def asked() -> tuple[list[dict[str, Any]], int]:
        work = quoting.Work(5_000)
        return quoting.check(_chunks(REPETITIVE), [APART] * 5, "text", work), work.units

    assert asked() == asked()


def test_the_work_of_one_call_is_limited() -> None:
    texts = ["a " * 500] * 5_000
    quotes = ["a a a a ... b b b b"] * 20 + ["a a a a ... " * 9 + "b b b b"] * 20
    work = quoting.Work(quoting.MAX_WORK)
    results = quoting.check(_chunks([*texts, "b b b b"]), quotes, "text", work)
    assert {r["status"] for r in results} == {"not_checked"}
    # What is counted last may go over the limit by one scan of the document.
    assert quoting.MAX_WORK <= work.units <= quoting.MAX_WORK + 1_000


def test_an_ordinary_long_document_stays_far_below_the_limit() -> None:
    common = ["der", "die", "und", "in", "den", "von", "zu", "das"]
    body = [common[i % 8] if i % 3 else f"wort{i * 7919 % 20_011}" for i in range(500_000)]
    texts = [" ".join(body[i : i + 110]) for i in range(0, 499_900, 100)]
    quotes = [" ".join(body[i : i + 12]) for i in range(0, 480_000, 16_000)]
    quotes += ["das der und ... kommt nicht vor", "dieser Satz steht nirgends"] * 5
    work = quoting.Work(quoting.MAX_WORK)
    results = quoting.check(_chunks(texts), quotes, "text", work)
    assert [r["status"] for r in results] == ["found"] * 30 + ["not_found"] * 10
    assert work.units < quoting.MAX_WORK // 10


def test_what_is_behind_the_text_of_one_call_is_not_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    texts = ["das erste Stück", "das zweite Stück", "das dritte Stück", "das vierte Stück"]
    quotes = ["das erste Stück", "erste ... zweite Stück", "das dritte Stück", "kein Stück", "das"]
    assert [r["status"] for r in quoting.check(_chunks(texts), quotes, "text")] == [
        "found", "too_short", "found", "not_found", "too_short"
    ]
    monkeypatch.setattr(quoting, "MAX_TEXT", len(texts[0]) + len(texts[1]))
    assert [r["status"] for r in quoting.check(_chunks(texts), quotes, "text")] == [
        "found", "too_short", "not_checked", "not_checked", "too_short"
    ]


def test_text_counts_as_long_as_it_is_normalised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(quoting, "MAX_TEXT", 1_000)
    # One character that stands for a phrase of 18.
    chunks = _chunks(["ein kurzes Stück", "\ufdfa" * 100, "noch ein kurzes Stück"])
    results = quoting.check(chunks, ["ein kurzes", "noch ein kurzes"], "text")
    assert [r["status"] for r in results] == ["found", "not_checked"]


@pytest.mark.parametrize(("word", "times"), [("\ufdfa", 150_000), ("wort ", 600_000)])
def test_a_chunk_that_is_too_long_is_not_normalised(
    monkeypatch: pytest.MonkeyPatch, word: str, times: int
) -> None:
    monkeypatch.setattr(quoting, "MAX_TEXT", 2_000_000)
    lengths: list[int] = []
    normalise = quoting.normalise

    def seen(text: str) -> str:
        lengths.append(len(text))
        return normalise(text)

    monkeypatch.setattr(quoting, "normalise", seen)
    results = quoting.check(_chunks([word * times]), ["steht nicht darin"], "text")
    assert results == [{"status": "not_checked"}]
    assert max(lengths) < 100


def test_combining_marks_are_put_in_order_a_few_at_a_time() -> None:
    marks = "\u0301\u0316" * 500
    longest = max(len(list(run)) for is_mark, run in groupby(
        quoting.normalise(f"a{marks} b"), lambda char: bool(combining(char))) if is_mark)
    assert longest <= 31
    assert _one(f"das Wort a{marks} b", f"wort a{marks} b") == "found"


@pytest.mark.parametrize("marks", ["\u0301", "\u0323\u0307", "\u0301\u0316" * 15, "\u0f73" * 15])
def test_marks_as_writing_has_them_are_only_normalised(marks: str) -> None:
    assert quoting.normalise(f"a{marks}") == normalize("NFKC", f"a{marks}")


def test_a_row_of_other_symbols_stays_as_it_is() -> None:
    assert quoting.normalise("→" * 100) == "→" * 100


class _Word(str):
    """A word that counts how often it is compared."""

    compared = 0
    __hash__ = str.__hash__

    def __eq__(self, other: object) -> bool:
        _Word.compared += 1
        return str.__eq__(self, other)


def test_shared_words_are_found_with_few_comparisons() -> None:
    before = [_Word("ab") for _ in range(400)]
    after = [_Word("ab") for _ in range(200)] + [_Word("b")] + [_Word("ab") for _ in range(400)]
    _Word.compared = 0
    assert quoting._overlap(before, after) == 200
    assert _Word.compared < 5 * 400


def test_shared_words_are_the_most_there_are() -> None:
    rnd = random.Random(7)
    for _ in range(3_000):
        before = rnd.choices("ab", weights=[9, 1], k=rnd.randrange(60))
        after = rnd.choices("ab", weights=[9, 1], k=rnd.randrange(1, 60))
        sizes = [n for n in range(1, 60) if n <= len(before) and before[-n:] == after[:n]]
        assert quoting._overlap(before, after) == max(sizes, default=0)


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


async def test_an_answer_with_unchecked_quotations_is_not_complete(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(quoting, "MAX_WORK", 1_000)
    async with mcp_client([ADMIN_ROLE], collections=["c"]) as (mcp, qdrant):
        _serve(qdrant, _chunks(REPETITIVE))
        answer = structured(await mcp.call("check_quotes", {
            **ARGS, "quotes": ["ganz am Ende", APART, "ganz am Ende"]}))
    assert answer == {
        "results": [
            {"status": "found", "chunk_index": 50, "page_start": 51, "page_end": 51},
            {"status": "not_checked"},
            {"status": "not_checked"},
        ],
        "found": 1,
        "complete": False,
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
