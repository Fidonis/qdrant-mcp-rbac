"""Stand-ins for httpx.AsyncClient towards the embeddings and rerank endpoints.

Patch ``httpx.AsyncClient`` with :meth:`Endpoints.client` after the app has
started (the fake Qdrant of conftest does not use httpx). Every request is
recorded with its headers and body.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, Self

import httpx
import pytest

Handler = Callable[[dict[str, Any]], httpx.Response]


class Endpoints:
    def __init__(self, monkeypatch: pytest.MonkeyPatch | None = None) -> None:
        self._monkeypatch = monkeypatch
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.embedding: list[float] = [0.1, 0.2]
        # Rerank: the score of a document is looked up by its text; unknown
        # texts score 0. ``rerank_error`` makes the endpoint fail.
        self.scores: dict[str, float] = {}
        self.rerank_error: Exception | int | None = None

    def install(self) -> None:
        """Answer httpx.AsyncClient from here; call it once the test client is up."""
        assert self._monkeypatch is not None
        self._monkeypatch.setattr(httpx, "AsyncClient", self.client)

    def called(self, path: str) -> list[tuple[dict[str, str], dict[str, Any]]]:
        return [(h, b) for url, h, b in self.requests if url.endswith(path)]

    def client(self, **_: Any) -> _Client:
        return _Client(self)

    def answer(self, url: str, headers: dict[str, str], body: dict[str, Any]) -> httpx.Response:
        self.requests.append((url, headers, body))
        request = httpx.Request("POST", url)
        if url.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": self.embedding}]},
                                  request=request)
        if url.endswith("/rerank"):
            if isinstance(self.rerank_error, Exception):
                raise self.rerank_error
            if isinstance(self.rerank_error, int):
                return httpx.Response(self.rerank_error, json={}, request=request)
            ranked = sorted(
                ({"index": i, "relevance_score": self.scores.get(doc, 0.0)}
                 for i, doc in enumerate(body["documents"])),
                key=lambda r: -float(r["relevance_score"]),
            )
            return httpx.Response(200, json={"results": ranked[: body.get("top_n")]},
                                  request=request)
        return httpx.Response(404, request=request)


class _Client:
    def __init__(self, endpoints: Endpoints) -> None:
        self.endpoints = endpoints

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def post(
        self, url: str, *, json: dict[str, Any], headers: dict[str, str] | None = None
    ) -> httpx.Response:
        return self.endpoints.answer(url, dict(headers or {}), json)
