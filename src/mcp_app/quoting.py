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
"""
from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass
from functools import cached_property
from typing import Any

# The words a part of an elided quotation needs; fewer match almost anywhere.
_MIN_PART_WORDS = 2
# Parts of an elided quotation; every part adds to the work of looking it up.
MAX_PARTS = 10
# Characters that may be left out between two parts of a quotation.
MAX_GAP = 600
# Words two neighbouring chunks may share.
_MAX_OVERLAP_WORDS = 400
# Words the pieces of a section share at least, to be taken for such pieces.
_MIN_REPEATED_WORDS = 5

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

_ELISION = re.compile(r"\s*(?:\[\s*(?:\.{3}|…)\s*\]|\(\s*(?:\.{3}|…)\s*\)|\.{3,}|…)\s*")
_QUOTES = dict.fromkeys(map(ord, "\"'`´“”„‟‘’‚‛«»‹›*"), None)
_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−"), "-")
_INVISIBLE = dict.fromkeys(map(ord, "­​‌‍⁠﻿"), None)
_TABLE: dict[int, str | None] = {**_QUOTES, **_DASHES, **_INVISIBLE}


@dataclass(frozen=True)
class Match:
    """Chunks (by position in the list) a quotation starts and ends in."""

    first: int
    last: int


def normalise(text: str) -> str:
    """``text`` reduced to what has to agree between a quotation and its source."""
    # The elision character is resolved by NFKC, so it is split off before.
    marked = _PRODUCT.sub("\u00d7", _POWER.sub("^", text))
    marked = _RAISED.sub("^", marked.translate(_TABLE))
    folded = unicodedata.normalize("NFKC", marked).casefold()
    return " ".join(folded.translate(_TABLE).split())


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
    for size in range(min(len(before), len(after), _MAX_OVERLAP_WORDS), 0, -1):
        # The first word decides almost always; the slices are only cut when it fits.
        if before[-size] == after[0] and before[-size:] == after[:size]:
            return size
    return 0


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
    if at <= 0 or at >= len(text):
        return True
    if text[at - 1].isalnum() and text[at].isalnum():
        return False
    return not _inside_number(text, at)


def _find_words(text: str, part: str, start: int, end: int | None = None) -> int:
    """Where ``part`` stands in ``text`` as whole words; -1 when it does not."""
    stop = len(text) if end is None else min(end, len(text))
    at = text.find(part, start, stop)
    while at >= 0:
        if _is_border(text, at) and _is_border(text, at + len(part)):
            return at
        at = text.find(part, at + 1, stop)
    return -1


def _span(text: str, parts: list[str]) -> tuple[int, int] | None:
    """First and last offset of the parts in order, at most MAX_GAP apart."""
    # Where each part stands last: nothing that begins behind it can find it.
    latest = [text.rfind(part) for part in parts]
    if min(latest) < 0:
        return None
    first = _find_words(text, parts[0], 0)
    while first >= 0:
        end = first + len(parts[0])
        for part, last in zip(parts[1:], latest[1:], strict=True):
            if end > last:
                return None
            at = _find_words(text, part, end, end + MAX_GAP + len(part))
            if at < 0:
                break
            end = at + len(part)
        else:
            return first, end - 1
        first = _find_words(text, parts[0], first + 1)
    return None


class QuoteIndex:
    """The chunks of one document, in order, ready to look quotations up."""

    def __init__(self, chunks: list[tuple[int, str]]) -> None:
        """``chunks``: (chunk index, text) in document order."""
        self._chunks = chunks
        self._texts = [normalise(text) for _, text in chunks]

    @cached_property
    def _runs(self) -> list[tuple[int, str, list[int]]]:
        """One text per run of chunks without a missing one between them: the
        position of its first chunk, the text, and where each chunk ends in it."""
        runs: list[tuple[int, list[str], list[int]]] = []
        previous: list[str] = []
        length = 0
        for position, (number, raw) in enumerate(self._chunks):
            if position == 0 or number != self._chunks[position - 1][0] + 1:
                runs.append((position, [], []))
                previous, length = [], 0
            words = self._texts[position].split()
            added = words[_overlap(previous, words) :]
            heading = _heading(raw)
            if previous and heading and heading == _heading(self._chunks[position - 1][1]):
                body = normalise(raw.lstrip().removeprefix(heading)).split()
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
        return [(first, " ".join(pieces), ends) for first, pieces, ends in runs]

    def find(self, parts: list[str]) -> Match | None:
        # Each chunk on its own first, as a search hit shows it.
        for i, text in enumerate(self._texts):
            if _span(text, parts) is not None:
                return Match(i, i)
        for position, text, ends in self._runs:
            span = _span(text, parts)
            if span is not None:
                first, last = (position + bisect_right(ends, offset) for offset in span)
                return Match(first, last)
        return None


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
    chunks: list[dict[str, Any]], quotes: list[str], text_field: str
) -> list[dict[str, Any]]:
    """Per quotation whether and where it stands in the chunks, in the asked order."""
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
    for quote in quotes:
        parts = parts_of(quote)
        if not parts or not checkable(parts):
            results.append({"status": "too_short"})
            continue
        match = index.find(parts)
        if match is None:
            results.append({"status": "not_found"})
            continue
        first, last = ordered[numbers[match.first]], ordered[numbers[match.last]]
        result: dict[str, Any] = {"status": "found", "chunk_index": numbers[match.first]}
        if isinstance(first.get("page_start"), int) and isinstance(last.get("page_end"), int):
            result["page_start"], result["page_end"] = first["page_start"], last["page_end"]
        if len(parts) > 1:
            result["elided"] = True
        results.append(result)
    return results
