"""Whether a quotation stands in a document word for word.

A model that cites a document can get the wording wrong. This module compares
text only: no model is involved, so the answer is the same every time. It works
on the chunks the caller may read (:func:`mcp_app.retrieval.document_chunks`)
and hands out positions, never the text around a quotation.

What does not count as a difference: case, the kind of white space, quotation
marks, dashes and hyphens, ligatures, soft hyphens, and markdown emphasis.
Everything else does, numbers and negations above all: a number counts as a
whole, so "5" does not stand in "5,000", "1.5", "-5" or "5²". A quotation may
leave words out with ``...`` or ``[...]``; its parts then have to follow each
other closely, and the answer says that something was left out.

A quotation may cross the borders of chunks. Chunks overlap, so the part they
share is recognised and not counted twice, and neither is the heading the
ingest repeats on every piece of a long section.

The text one call compares and the work of looking its quotations up are limited,
counted in characters and steps and not in time, so the answer does not depend on
the machine.
"""
from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass
from functools import cache, cached_property
from itertools import accumulate
from typing import Any

# The words a part of an elided quotation needs; fewer match almost anywhere.
_MIN_PART_WORDS = 2
# Parts of an elided quotation; every part adds to the work of looking it up.
MAX_PARTS = 10
# Characters that may be left out between two parts of a quotation.
MAX_GAP = 600
# Units of work the quotations of one call share: a hit, a position compared.
MAX_WORK = 2_000_000
# Characters of a document one call compares, as they are or as they are normalised,
# whichever are more: one character can stand for up to 18.
MAX_TEXT = 16_000_000
# A chunk of more characters is measured before it is normalised, in pieces.
_LONG_CHUNK = 100_000
_PIECE = 50
# Characters scanned for one unit, and those of a part that make a hit cost one more.
_SCANNED_PER_UNIT = 1_000
_PART_PER_UNIT = 200
# Between chunks searched as one text; normalised text holds no line break.
_SEPARATOR = "\n"
# Words two neighbouring chunks may share.
_MAX_OVERLAP_WORDS = 400
# Words the pieces of a section share at least, to be taken for such pieces.
_MIN_REPEATED_WORDS = 5
# Places an overlap may begin at that are tried one by one.
_FEW_PLACES = 8

# An asterisk between numbers is a power or a product, not emphasis. With spaces
# around it only within a line: at the start of one it is a list bullet.
_POWER = re.compile(r"(?<=\d)\*\*(?=\d)")
_PRODUCT = re.compile(r"(?<=\d)\*(?=\d)|(?<=\d[^\S\n])\*(?=[^\S\n]\d)")
# Behind a digit, a superscript or a fraction: NFKC would make "10²" read "102".
_RAISED = re.compile(
    r"(?<=\d)(?=[\u00b2\u00b3\u00b9\u00bc-\u00be\u2070\u2074-\u207b\u2150-\u215e])"
)
# Characters that hold two digits together as one number.
_JOINTS = ".,:/\u2044\u00d7"

# The white space around it goes when the parts are normalised.
_ELISION = re.compile(r"\[\s*(?:\.{3}|…)\s*\]|\(\s*(?:\.{3}|…)\s*\)|\.{3,}|…")
_QUOTES = "\"'`´“”„‟‘’‚‛«»‹›*"
_DASHES = re.compile("[‐‑‒–—―−]")
_INVISIBLE = "­​‌‍⁠﻿"
_IGNORED = re.compile(f"[{_QUOTES}{_INVISIBLE}]")

# Combining marks in a row that are put in order together, as in the Stream-Safe
# Text Format of Unicode (UAX #15); no writing needs more on one letter.
_MAX_MARKS = 30
# More symbols in a row than that, read from their first one only.
_LONG_SYMBOLS = re.compile(rf"(?<![^\w\s\x00-\x7f])[^\w\s\x00-\x7f]{{{_MAX_MARKS + 1},}}")
# What keeps the marks before it apart from those behind it (combining grapheme joiner).
_JOINER = "\u034f"


@dataclass(frozen=True)
class Match:
    """Chunks (by position in the list) a quotation starts and ends in."""

    first: int
    last: int


def _plain(text: str) -> str:
    """``text`` without what is ignored and with one kind of dash."""
    return _DASHES.sub("-", _IGNORED.sub("", text))


@cache
def _marks() -> frozenset[str]:
    """The combining marks normalising puts in order."""
    return frozenset(
        char
        for char in map(chr, range(0x300, 0x20000))
        # A few marks only show as such once they are taken apart.
        if unicodedata.combining(unicodedata.normalize("NFD", char)[0])
    )


def _join_marks(symbols: re.Match[str]) -> str:
    """The symbols, with a joiner behind every ``_MAX_MARKS`` marks in a row."""
    marks, joined, count = _marks(), [], 0
    for char in symbols[0]:
        count = count + 1 if char in marks else 0
        if count > _MAX_MARKS:
            joined.append(_JOINER)
            count = 1
        joined.append(char)
    return "".join(joined)


def normalise(text: str) -> str:
    """``text`` reduced to what has to agree between a quotation and its source."""
    # The elision character is resolved by NFKC, so it is split off before.
    marked = _PRODUCT.sub("\u00d7", _POWER.sub("^", text))
    marked = _RAISED.sub("^", _plain(marked))
    if not marked.isascii():
        marked = _LONG_SYMBOLS.sub(_join_marks, marked)
    folded = unicodedata.normalize("NFKC", marked).casefold()
    return " ".join(_plain(folded).split())


def _size(text: str, limit: int) -> int:
    """About the characters ``text`` has when normalised, or some number above ``limit``."""
    size = 0
    for start in range(0, len(text), _PIECE):
        piece = text[start : start + _PIECE]
        size += len(unicodedata.normalize("NFKC", piece).casefold())
        if size > limit:
            break
    return size


def parts_of(quote: str) -> list[str]:
    """The normalised parts of a quotation, split where words were left out."""
    parts = [normalise(part) for part in _ELISION.split(quote)]
    return [part for part in parts if part]


def checkable(parts: list[str]) -> bool:
    """Whether a quotation says enough to be looked for."""
    if len(parts) > 1 and any(len(part.split()) < _MIN_PART_WORDS for part in parts):
        return False
    return sum(len(part) for part in parts) >= 8


def _overlap(before: list[str], after: list[str]) -> int:
    """How many words ``after`` repeats from the end of ``before``."""
    tail, head = before[-_MAX_OVERLAP_WORDS:], after[:_MAX_OVERLAP_WORDS]
    if not head:
        return 0
    if tail.count(head[0]) <= _FEW_PLACES:
        for size in range(min(len(tail), len(head)), 0, -1):
            if tail[-size] == head[0] and tail[-size:] == head[:size]:
                return size
        return 0
    # Text that repeats itself: every word is read once (Knuth, Morris and Pratt).
    # shorter[n]: the longest beginning of ``head`` its first n words end with.
    shorter = [0, 0]
    size = 0
    for word in head[1:]:
        while size and head[size] != word:
            size = shorter[size]
        size += head[size] == word
        shorter.append(size)
    size = 0
    for word in tail:
        while size and (size == len(head) or head[size] != word):
            size = shorter[size]
        size += head[size] == word
    return size


def _heading(text: str) -> str | None:
    """The markdown heading a chunk begins with, if any."""
    line = text.lstrip().split("\n", 1)[0].rstrip()
    return line if line.startswith("#") else None


def _inside_number(text: str, at: int) -> bool:
    """Whether a cut at ``at`` would split a number: "1.5" is not "1" and "5"."""
    left, right = text[at - 1], text[at]
    if (right == "^" and left.isdigit()) or left == "^":
        return True
    if right in _JOINTS:
        return left.isdigit() and text[at + 1 : at + 2].isdigit()
    if not right.isdigit():
        return False
    if left in _JOINTS:
        return at >= 2 and text[at - 2].isdigit()
    # A minus sign belongs to its number; "covid-19" and "10-20" may be cut.
    return left == "-" and (at < 2 or not text[at - 2].isalnum())


def _is_border(text: str, at: int) -> bool:
    """Whether a quotation may begin or end at ``at``."""
    if at <= 0 or at >= len(text) or _SEPARATOR in (text[at - 1], text[at]):
        return True
    if text[at - 1].isalnum() and text[at].isalnum():
        return False
    return not _inside_number(text, at)


class WorkSpentError(Exception):
    """The work the quotations of one call share is used up."""


class Work:
    """Counts the work of looking quotations up, up to a limit in units."""

    def __init__(self, limit: int) -> None:
        self._limit = limit * _SCANNED_PER_UNIT
        # Kept in characters, so that many short scans add up to a unit too.
        self._spent = 0

    @property
    def units(self) -> int:
        return self._spent // _SCANNED_PER_UNIT

    def spend(self, units: int = 0, scanned: int = 0) -> None:
        self._spent += units * _SCANNED_PER_UNIT + scanned
        if self._spent > self._limit:
            raise WorkSpentError


class _Places:
    """The places of one part in a text as whole words, read forward only."""

    def __init__(self, text: str, part: str, work: Work) -> None:
        self.length = len(part)
        self._text = text
        self._part = part
        self._work = work
        self._at = -1

    def seek(self, start: int) -> int:
        """The first place at or behind ``start``, which never goes back; -1 for none."""
        self._work.spend(units=1)
        while self._at < start:
            at = self._text.find(self._part, start)
            if at < 0:
                self._work.spend(scanned=len(self._text) - start)
                return -1
            self._work.spend(units=1 + self.length // _PART_PER_UNIT, scanned=at - start)
            if _is_border(self._text, at) and _is_border(self._text, at + self.length):
                self._at = at
            else:
                start = at + 1
        return self._at


def _span(text: str, parts: list[str], work: Work) -> tuple[int, int] | None:
    """First and last offset of the parts in order, at most MAX_GAP apart and
    with no separator between them."""
    places = [_Places(text, part, work) for part in parts]
    if any(place.seek(0) < 0 for place in places):
        return None
    stop = -1
    first = places[0].seek(0)
    while first >= 0:
        if first > stop:
            stop = text.find(_SEPARATOR, first)
            stop = len(text) if stop < 0 else stop
            work.spend(scanned=stop - first)
        end = first + places[0].length
        for place in places[1:]:
            at = place.seek(end)
            if at < 0:
                return None
            if at > end + MAX_GAP or at > stop:
                break
            end = at + place.length
        else:
            return first, end - 1
        first = places[0].seek(first + 1)
    return None


def _joined(texts: list[str]) -> tuple[str, list[int]]:
    """The texts as one, and where each of them starts in it."""
    starts = list(accumulate((len(text) + len(_SEPARATOR) for text in texts), initial=0))
    return _SEPARATOR.join(texts), starts[:-1]


class QuoteIndex:
    """The chunks of one document, in order, ready to look quotations up."""

    def __init__(self, chunks: list[tuple[int, str]]) -> None:
        """``chunks``: (chunk index, text) in document order."""
        self._chunks = chunks
        self._texts: list[str] = []
        room = MAX_TEXT
        for _, raw in chunks:
            if len(raw) > _LONG_CHUNK and _size(raw, room) > room:
                break
            text = normalise(raw)
            room -= max(len(raw), len(text))
            if room < 0:
                break
            self._texts.append(text)
        # Whether all of the document was read; behind ``MAX_TEXT`` it is not.
        self.complete = len(self._texts) == len(chunks)
        self._text, self._starts = _joined(self._texts)

    @cached_property
    def _runs(self) -> tuple[str, list[int], list[tuple[int, list[int]]]]:
        """One text per run of chunks without a missing one between them, joined:
        the text, where each run starts in it and, per run, the position of its
        first chunk and where each chunk ends in the run."""
        runs: list[tuple[int, list[str], list[int]]] = []
        previous: list[str] = []
        length = 0
        repeated_heading, heading_words = "", 0
        for position, text in enumerate(self._texts):
            number, raw = self._chunks[position]
            if position == 0 or number != self._chunks[position - 1][0] + 1:
                runs.append((position, [], []))
                previous, length = [], 0
            words = text.split()
            added = words[_overlap(previous, words) :]
            heading = _heading(raw)
            if previous and heading and heading == _heading(self._chunks[position - 1][1]):
                if heading != repeated_heading:
                    repeated_heading, heading_words = heading, len(normalise(heading).split())
                body = words[heading_words:]
                repeated = _overlap(previous, body)
                # Without shared words these are two sections of the same name.
                if repeated >= _MIN_REPEATED_WORDS:
                    added = body[repeated:]
            _, pieces, ends = runs[-1]
            if added:
                piece = " ".join(added)
                length += len(piece) + (1 if pieces else 0)
                pieces.append(piece)
            ends.append(length)
            previous = words
        text, starts = _joined([" ".join(pieces) for _, pieces, _ in runs])
        return text, starts, [(first, ends) for first, _, ends in runs]

    def find(self, parts: list[str], work: Work) -> Match | None:
        # Each chunk on its own first, as a search hit shows it.
        span = _span(self._text, parts, work)
        if span is not None:
            position = bisect_right(self._starts, span[0]) - 1
            return Match(position, position)
        text, starts, runs = self._runs
        span = _span(text, parts, work)
        if span is None:
            return None
        run = bisect_right(starts, span[0]) - 1
        position, ends = runs[run]
        first, last = (position + bisect_right(ends, offset - starts[run]) for offset in span)
        return Match(first, last)


def outline(chunks: list[dict[str, Any]], page_fields: tuple[str, str]) -> list[dict[str, Any]]:
    """One entry per run of chunks under the same heading path, in order."""
    entries: list[dict[str, Any]] = []
    for chunk in chunks:
        payload = chunk.get("payload") or {}
        section = payload.get("section")
        section = section if isinstance(section, str) and section else None
        first, last = (payload.get(field) for field in page_fields)
        if entries and entries[-1]["payload"].get("section") == section:
            entries[-1]["chunks"] += 1
            if isinstance(last, int):
                entries[-1]["page_end"] = last
            continue
        entry: dict[str, Any] = {
            "chunk_index": payload.get("chunk_index"),
            "chunks": 1,
            "payload": {"section": section},
        }
        if isinstance(first, int) and isinstance(last, int):
            entry["page_start"], entry["page_end"] = first, last
        entries.append(entry)
    return entries


def check(
    chunks: list[dict[str, Any]], quotes: list[str], text_field: str, work: Work | None = None
) -> list[dict[str, Any]]:
    """Per quotation whether and where it stands in the chunks, in the asked order.

    The one at which ``work`` (``MAX_WORK`` units unless given) is used up and
    those behind it are ``not_checked``; what is too short is said all the same.
    Behind ``MAX_TEXT`` the document is not read, so a quotation that does not
    stand before it is ``not_checked`` too.
    """
    payloads = [chunk.get("payload") or {} for chunk in chunks]
    # The same document may have been ingested twice; one copy of a chunk is enough.
    ordered: dict[int, dict[str, Any]] = {}
    for payload in payloads:
        number = payload.get("chunk_index")
        if isinstance(number, int) and isinstance(payload.get(text_field), str):
            ordered.setdefault(number, payload)
    numbers = sorted(ordered)
    index = QuoteIndex([(number, ordered[number][text_field]) for number in numbers])
    results: list[dict[str, Any]] = []
    work = work or Work(MAX_WORK)
    spent = False
    for quote in quotes:
        parts = parts_of(quote)
        if not parts or not checkable(parts):
            results.append({"status": "too_short"})
            continue
        match: Match | None = None
        if not spent:
            try:
                match = index.find(parts, work)
            except WorkSpentError:
                spent = True
        if spent:
            results.append({"status": "not_checked"})
            continue
        if match is None:
            results.append({"status": "not_found" if index.complete else "not_checked"})
            continue
        first, last = ordered[numbers[match.first]], ordered[numbers[match.last]]
        result: dict[str, Any] = {"status": "found", "chunk_index": numbers[match.first]}
        if isinstance(first.get("page_start"), int) and isinstance(last.get("page_end"), int):
            result["page_start"], result["page_end"] = first["page_start"], last["page_end"]
        if len(parts) > 1:
            result["elided"] = True
        results.append(result)
    return results
