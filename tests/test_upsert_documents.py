"""upsert_documents: text embedded on the server with the collection's model."""
from __future__ import annotations

import uuid
from typing import Any

import pytest
from conftest import ADMIN_ROLE, error_text, structured
from fakes.embeddings import Embeddings

from auth.models import CollectionAccess

WRITER = {"writer": [CollectionAccess(collection="notes", access="rw")]}
READER = {"reader": [CollectionAccess(collection="notes", access="r")]}
DOC_ID = "6a2f4c1e-0b7d-4e59-9c3a-1f8e2d7b5a40"


def _meta(qdrant: Any, **fields: Any) -> None:
    async def retrieve(**kwargs: Any) -> Any:
        qdrant._record("retrieve", **kwargs)
        payload = {"embedding_model": "test-embed", "vector_dimension": 2, **fields}
        return [type("P", (), {"payload": payload})()]

    qdrant.retrieve = retrieve


async def test_writer_upserts_text_and_the_server_embeds_it(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with mcp_client(["writer"], WRITER, ["notes"]) as (mcp, qdrant):
        endpoint = Embeddings().install(monkeypatch)
        answer = structured(await mcp.call("upsert_documents", {
            "collection": "notes",
            "documents": [
                {"id": 7, "text": "alpha invoice", "payload": {"source": "a.md"}},
                {"id": DOC_ID, "text": "beta holiday"},
            ],
        }))
    assert answer == {"status": "completed", "operation_id": 7, "count": 2,
                      "data_class": "internal"}
    assert endpoint.inputs == ["alpha invoice", "beta holiday"]
    assert endpoint.classes == ["internal"]
    assert endpoint.requests[0][2]["model"] == "test-embed"
    (upsert,) = qdrant.called("upsert")
    points = upsert["points"]
    assert [p.id for p in points] == [7, DOC_ID]
    assert points[0].payload == {"source": "a.md", "text": "alpha invoice"}
    assert points[1].payload == {"text": "beta holiday"}
    # Answers come back in reverse order with their index; each text keeps its vector.
    assert points[0].vector != points[1].vector


async def test_the_class_of_the_collection_goes_to_the_endpoint(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with mcp_client(["writer"], WRITER, ["notes"]) as (mcp, qdrant):
        _meta(qdrant, data_class="confidential")
        endpoint = Embeddings().install(monkeypatch)
        answer = structured(await mcp.call("upsert_documents", {
            "collection": "notes", "documents": [{"id": 1, "text": "alpha"}]}))
    assert answer["data_class"] == "confidential"
    assert endpoint.classes == ["confidential"]


async def test_many_documents_are_embedded_in_batches(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    documents = [{"id": i, "text": f"text {i}"} for i in range(70)]
    async with mcp_client(["writer"], WRITER, ["notes"]) as (mcp, qdrant):
        endpoint = Embeddings().install(monkeypatch)
        structured(await mcp.call("upsert_documents", {"collection": "notes",
                                                       "documents": documents}))
    assert [len(body["input"]) for _, _, body in endpoint.requests] == [32, 32, 6]
    assert endpoint.inputs == [d["text"] for d in documents]
    assert len(qdrant.called("upsert")[0]["points"]) == 70


async def test_a_reader_is_refused_before_anything_is_embedded(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with mcp_client(["reader"], READER, ["notes"]) as (mcp, qdrant):
        endpoint = Embeddings().install(monkeypatch)
        result = await mcp.call("upsert_documents", {
            "collection": "notes", "documents": [{"id": 1, "text": "alpha"}]})
    assert error_text(result).startswith("forbidden: 'rw' access")
    assert endpoint.requests == []
    assert qdrant.calls == []


@pytest.mark.parametrize(
    ("document", "refusal"),
    [
        ({"id": "not-a-uuid", "text": "a"}, "invalid_input: documents.0.id"),
        ({"id": 1, "text": "   "}, "invalid_input: documents.0.text"),
        ({"id": 1, "text": "a", "payload": {"text": "other"}},
         "invalid_input: documents.0.payload: 'text' is set by the server"),
        ({"id": 1, "text": "a", "payload": {"acl_users": ["mallory"]}},
         "invalid_input: documents.0.payload: acl_users holds the rights"),
    ],
)
async def test_documents_are_checked_before_anything_is_embedded(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch, document: dict[str, Any], refusal: str
) -> None:
    async with mcp_client(["writer"], WRITER, ["notes"]) as (mcp, qdrant):
        endpoint = Embeddings().install(monkeypatch)
        result = await mcp.call("upsert_documents", {"collection": "notes",
                                                     "documents": [document]})
    assert error_text(result).startswith(refusal)
    assert endpoint.requests == []
    assert qdrant.called("upsert") == []


async def test_identity_collections_take_documents_with_rights_from_global_manage_only(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = {"rbac_identity_collections": "notes"}
    async with mcp_client(["writer"], WRITER, ["notes"], settings=settings) as (mcp, _):
        Embeddings().install(monkeypatch)
        refused = await mcp.call("upsert_documents", {"collection": "notes", "documents": [
            {"id": 1, "text": "a"}]})
    assert error_text(refused).startswith("forbidden: points of collection 'notes'")
    async with mcp_client([ADMIN_ROLE], {}, ["notes"], settings=settings) as (mcp, qdrant):
        Embeddings().install(monkeypatch)
        without = await mcp.call("upsert_documents", {"collection": "notes", "documents": [
            {"id": 1, "text": "a"}]})
        wrong = await mcp.call("upsert_documents", {"collection": "notes", "documents": [
            {"id": 1, "text": "a", "payload": {"acl_users": "alice"}}]})
        written = structured(await mcp.call("upsert_documents", {
            "collection": "notes",
            "documents": [{"id": 1, "text": "a", "payload": {"acl_users": ["alice"]}}]}))
    assert "needs acl_groups or acl_users" in error_text(without)
    assert "payload.acl_users: a list of non-empty strings" in error_text(wrong)
    assert written["count"] == 1
    assert qdrant.called("upsert")[0]["points"][0].payload["acl_users"] == ["alice"]


async def test_system_collections_and_size_mismatch_are_refused(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with mcp_client([ADMIN_ROLE], {}, ["notes"]) as (mcp, qdrant):
        endpoint = Embeddings(size=3).install(monkeypatch)
        system = await mcp.call("upsert_documents", {"collection": "_rbac_acl", "documents": [
            {"id": 1, "text": "a"}]})
        mismatch = await mcp.call("upsert_documents", {"collection": "notes", "documents": [
            {"id": 1, "text": "a"}]})
    assert "system collection" in error_text(system)
    assert "another size than the 2" in error_text(mismatch)
    assert len(endpoint.requests) == 1
    assert qdrant.called("upsert") == []


async def test_an_endpoint_error_names_the_status_only(
    mcp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = f"secret-{uuid.uuid4().hex}"
    async with mcp_client(["writer"], WRITER, ["notes"]) as (mcp, qdrant):
        endpoint = Embeddings().install(monkeypatch)
        endpoint.status = 502
        result = await mcp.call("upsert_documents", {"collection": "notes", "documents": [
            {"id": 1, "text": secret}]})
    assert error_text(result) == "embedding endpoint returned status 502"
    assert qdrant.called("upsert") == []
