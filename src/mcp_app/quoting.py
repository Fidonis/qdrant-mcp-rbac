"""Whether a quotation stands in a document word for word.

A model that cites a document can get the wording wrong. This module compares
text only: no model is involved, so the answer is the same every time. It works
on the chunks the caller may read (:func:`mcp_app.retrieval.document_chunks`)
and hands out positions, never the text around a quotation.

What does not count as a difference: case, the kind of white space, quotation
marks, dashes and hyphens, ligatures, soft hyphens, and markdown emphasis.
Everything else does, numbers and negations above all. A quotation may leave
words out with ``...`` or ``[...]``; its parts then have to follow each other
closely, and the answer says that something was left out.

A quotation may cross the border of two chunks. Chunks overlap, so the part
they share is recognised and not counted twice.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

# The words a part of an elided quotation needs; fewer match almost anywhere.
_MIN_PART_WORDS = 2
# Characters that may be left out between two parts of a quotation.
MAX_GAP = 600
# Words two neighbouring chunks may share.
_MAX_OVERLAP_WORDS = 400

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
    folded = unicodedata.normalize("NFKC", text.translate(_TABLE)).casefold()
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


def _joined(left: str, right: str) -> tuple[str, int]:
    """Two neighbouring chunks as one text, and where the second one begins in it."""
    a, b = left.split(), right.split()
    for size in range(min(len(a), len(b), _MAX_OVERLAP_WORDS), 0, -1):
        # The first word decides almost always; the slices are only cut when it fits.
        if a[-size] == b[0] and a[-size:] == b[:size]:
            start = len(" ".join(a[:-size])) + (1 if len(a) > size else 0)
            return " ".join([*a, *b[size:]]), start
    return f"{left} {right}", len(left) + 1


def _is_border(text: str, at: int) -> bool:
    return at <= 0 or at >= len(text) or not (text[at - 1].isalnum() and text[at].isalnum())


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
    first = _find_words(text, parts[0], 0)
    while first >= 0:
        end = first + len(parts[0])
        for part in parts[1:]:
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
        self._numbers = [number for number, _ in chunks]
        self._texts = [normalise(text) for _, text in chunks]
        self._pairs: dict[int, tuple[str, int]] = {}

    def _pair(self, i: int) -> tuple[str, int] | None:
        """Chunk ``i`` and its successor; None when a chunk between them is missing."""
        if i + 1 >= len(self._texts) or self._numbers[i + 1] != self._numbers[i] + 1:
            return None
        if i not in self._pairs:
            self._pairs[i] = _joined(self._texts[i], self._texts[i + 1])
        return self._pairs[i]

    def find(self, parts: list[str]) -> Match | None:
        for i, text in enumerate(self._texts):
            if _span(text, parts) is not None:
                return Match(i, i)
        for i in range(len(self._texts)):
            pair = self._pair(i)
            if pair is None:
                continue
            text, border = pair
            span = _span(text, parts)
            if span is not None:
                return Match(i if span[0] < border else i + 1, i + 1)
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
