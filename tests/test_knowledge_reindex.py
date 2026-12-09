from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ragops.api.deps import get_article_store
from ragops.api.routes import knowledge as knowledge_routes
from ragops.core.config import Settings, get_settings
from ragops.knowledge.jobs import KnowledgeJobManager
from ragops.shared.models import ArticleIngestResponse, KnowledgeUploadJob


class _FakeStore:
    def __init__(self, found, available: bool = True) -> None:
        self._found = found
        self._available = available

    def _qdrant_available(self) -> bool:
        return self._available

    def find_document(self, doc_id: str):
        return self._found


class _FakeManager:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def submit(self, settings, files, collection, replaces=None):
        self.calls.append({"files": files, "collection": collection, "replaces": replaces})
        return KnowledgeUploadJob(job_id="job123", collection=collection, files=[p.name for p, _ in files], total=len(files))


def _client(store: _FakeStore, manager: _FakeManager, monkeypatch) -> TestClient:
    app = FastAPI()
    app.include_router(knowledge_routes.router)
    app.dependency_overrides[get_article_store] = lambda: store
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None)
    monkeypatch.setattr(knowledge_routes, "get_job_manager", lambda: manager)
    return TestClient(app)


def test_reindex_queues_a_job_for_the_original_file(tmp_path, monkeypatch):
    pdf = tmp_path / "livro.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    manager = _FakeManager()
    store = _FakeStore(("books", {"source_path": str(pdf), "title": "Meu Livro"}))

    response = _client(store, manager, monkeypatch).post("/knowledge/documents/abc12345/reindex")

    assert response.status_code == 200
    assert response.json()["job_id"] == "job123"
    call = manager.calls[0]
    assert call["files"] == [(pdf, "Meu Livro")]
    assert call["collection"] == "books"
    assert call["replaces"] == {"livro.pdf": "abc12345"}


@pytest.mark.parametrize(
    ("store", "doc_id", "status"),
    [
        (_FakeStore(None), "abc12345", 404),
        (_FakeStore(("books", {"source_path": "nao-existe.pdf"})), "abc12345", 409),
        (_FakeStore(("books", {})), "abc12345", 409),
        (_FakeStore(None, available=False), "abc12345", 503),
        (_FakeStore(None), "../etc", 404),  # rota não casa com barras
        (_FakeStore(None), "a!", 400),
    ],
)
def test_reindex_errors(store, doc_id, status, monkeypatch):
    response = _client(store, _FakeManager(), monkeypatch).post(f"/knowledge/documents/{doc_id}/reindex")
    assert response.status_code == status


def test_job_removes_the_old_version_when_the_doc_id_changes(tmp_path, monkeypatch):
    pdf = tmp_path / "livro.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    deleted: list[tuple[str, list[str]]] = []

    class _Store:
        def __init__(self, settings) -> None:
            pass

        def ingest(self, paths, titles, collection):
            return [ArticleIngestResponse(doc_id="novo", title=titles[0], path=paths[0], collection=collection, chunks_indexed=3, ok=True)]

        def delete_document(self, doc_id, collections=None):
            deleted.append((doc_id, collections))
            return 1

    monkeypatch.setattr("ragops.knowledge.store.ArticleStore", _Store)
    manager = KnowledgeJobManager()
    manager._run("j1", Settings(_env_file=None), [(pdf, "Livro")], "books", {"livro.pdf": "antigo"})

    assert deleted == [("antigo", ["books"])]


def test_job_keeps_the_document_when_the_doc_id_is_the_same(tmp_path, monkeypatch):
    pdf = tmp_path / "livro.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    deleted: list = []

    class _Store:
        def __init__(self, settings) -> None:
            pass

        def ingest(self, paths, titles, collection):
            return [ArticleIngestResponse(doc_id="igual", title=titles[0], path=paths[0], collection=collection, chunks_indexed=3, ok=True)]

        def delete_document(self, doc_id, collections=None):
            deleted.append(doc_id)
            return 1

    monkeypatch.setattr("ragops.knowledge.store.ArticleStore", _Store)
    KnowledgeJobManager()._run("j1", Settings(_env_file=None), [(pdf, "Livro")], "books", {"livro.pdf": "igual"})

    assert deleted == []
