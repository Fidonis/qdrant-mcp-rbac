"""A stand-in for the embeddings endpoint, installed as ``mcp_app.documents.httpx``.

Only the modules that embed see it (the documents module, and with
``queries`` the text search in ``mcp_app.tools``); the Qdrant client keeps the
real httpx, so it works against a fake and against a real Qdrant alike.

Vectors are bags of words over a fixed vocabulary: texts that share words
point the same way, so a search finds what was written. The answer lists the
vectors in reverse order with their ``index``, as an endpoint may.
"""
from __future__ import annotations

import math
import re
from types import SimpleNamespace
from typing import Any, Self

import httpx
import pytest

import mcp_app.documents
import mcp_app.tools

VOCABULARY = ("alpha", "beta", "gamma", "delta", "invoice", "holiday", "recipe", "salary")


def bag_of_words(text: str, size: int) -> list[float]:
    words = re.findall(r"[a-z]+", text.lower())
    vector = [float(words.count(word)) for word in VOCABULARY[: size - 1]]
    vector.append(0.01)  # never the zero vector
    norm = math.sqrt(sum(v * v for v in vector))
    return [v / norm for v in vector]


class Embeddings:
    def __init__(self, size: int = 2) -> None:
        self.size = size
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.status = 200

    def install(self, monkeypatch: pytest.MonkeyPatch, *, queries: bool = False) -> Self:
        """Answer the documents module; with ``queries`` the text search as well."""
        fake = SimpleNamespace(
            AsyncClient=self.client, HTTPError=httpx.HTTPError, Timeout=httpx.Timeout
        )
        monkeypatch.setattr(mcp_app.documents, "httpx", fake)
        if queries:
            monkeypatch.setattr(mcp_app.tools, "httpx", fake)
        return self

    @property
    def inputs(self) -> list[str]:
        return [
            text
            for _, _, body in self.requests
            for text in ([body["input"]] if isinstance(body["input"], str) else body["input"])
        ]

    @property
    def classes(self) -> list[str]:
        return [headers.get("x-papaia-data-class", "") for _, headers, _ in self.requests]

    def client(self, **_: Any) -> _Client:
        return _Client(self)

    def answer(self, url: str, headers: dict[str, str], body: dict[str, Any]) -> httpx.Response:
        self.requests.append((url, headers, body))
        request = httpx.Request("POST", url)
        if self.status != 200:
            return httpx.Response(self.status, json={}, request=request)
        texts = [body["input"]] if isinstance(body["input"], str) else body["input"]
        data = [
            {"index": i, "embedding": bag_of_words(text, self.size)}
            for i, text in enumerate(texts)
        ]
        return httpx.Response(200, json={"data": data[::-1]}, request=request)


class _Client:
    def __init__(self, endpoint: Embeddings) -> None:
        self.endpoint = endpoint

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def post(
        self, url: str, *, json: dict[str, Any], headers: dict[str, str] | None = None
    ) -> httpx.Response:
        return self.endpoint.answer(url, dict(headers or {}), json)
