import json
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from jira_issue_rag.api.routes.flows import router
from jira_issue_rag.core.config import Settings, get_settings
from jira_issue_rag.flows.runner import describe_flow, settings_from_flow
from jira_issue_rag.shared.models import FlowNodeState, IssueCanonical, RetrievedEvidence, RuleEvaluation
from jira_issue_rag.validation.distiller import DistillerService
from jira_issue_rag.validation.qdrant_store import QdrantStore


def base_settings(**overrides):
    return Settings(_env_file=None, **{
        "DEFAULT_PROVIDER": "mock",
        "QDRANT_URL": "http://localhost:6333", "ALLOW_EXTERNAL_VECTOR_STORE": True,
        "EMBEDDING_PROVIDER": "ollama", **overrides,
    })


def node(node_id, variant=None, *, active=True):
    return FlowNodeState(id=node_id, selected_variant=variant, active=active)


def test_flow_switches_embedding_provider_and_preserves_local_vector_search():
    base = base_settings()
    assert settings_from_flow([node("embeddings", "OpenAI 3-Small")], base).embedding_provider == "openai"
    assert settings_from_flow([node("embeddings", "Gemini Embedding")], base).embedding_provider == "gemini"
    local = settings_from_flow([node("embeddings", "Ollama (local)")], base)
    assert local.embedding_provider == "ollama"
    assert local.enable_external_retrieval


def test_dense_variant_queries_only_dense_vectors(monkeypatch):
    store = QdrantStore(settings_from_flow([node("retriever", "Qdrant only")], base_settings()))
    monkeypatch.setattr(store.embeddings, "embed_text", lambda _: ([0.1], "ollama:bge-m3"))
    request = Mock(return_value={})
    monkeypatch.setattr(store, "_request", request)
    store.search("example", IssueCanonical(issue_key="TEST-1", summary="Example"))
    request.assert_called_once()
    assert request.call_args.args[2]["using"] == "dense"


def test_preview_and_run_reject_incompatible_dimensions(monkeypatch):
    monkeypatch.setattr(QdrantStore, "inspect_collection", lambda *args: {
        "status": "ready", "dimension": 1536, "points": 409, "compatible_model": None,
    })
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings] = lambda: base_settings()
    client = TestClient(app)
    nodes = [node("flow-mode", "article-analysis"), node("embeddings", "Gemini Embedding")]
    payload = {"nodes": [item.model_dump() for item in nodes], "article_collection": "books"}
    preview = client.post("/run-flow/describe", json=payload)
    assert preview.status_code == 200
    assert preview.json()["embedding_model"] == "gemini:gemini-embedding-001"
    assert preview.json()["blockers"]
    response = client.post("/run-flow", json={
        "nodes": payload["nodes"], "article": {"title": "Example", "content": "Example", "collection": "books"},
    })
    assert response.status_code == 422
    assert "1536" in response.json()["detail"]


def test_model_mismatch_blocks_dense_but_not_lexical(monkeypatch):
    monkeypatch.setattr(QdrantStore, "inspect_collection", lambda self, collection, model, field: {
        "status": "ready", "dimension": 1536, "points": 409, "compatible_model": False if model else None,
    })
    nodes = [node("flow-mode", "article-analysis"), node("embeddings", "OpenAI Ada-002")]
    assert describe_flow(nodes, base_settings(), "books")["blockers"]
    lexical = describe_flow(nodes, base_settings(), "books", "sparse")
    assert lexical["embedding_model"] == "off"
    assert not lexical["blockers"]


def test_neo4j_retriever_survives_inactive_add_on_and_reranker_reaches_articles():
    settings = settings_from_flow([
        node("retriever", "Neo4j GraphRAG"), node("neo4j", active=False),
        node("reranker", "Cross-Encoder multilíngue"),
    ], base_settings())
    assert settings.enable_graphrag
    assert settings.knowledge_reranker == settings.issue_reranker == "multilingual"


def test_text_compression_batches_and_falls_back_when_id_is_lost(monkeypatch):
    service = DistillerService(base_settings(DISTILLER_MODE="refrag"))
    provider = Mock()
    monkeypatch.setattr(service, "_distiller_provider", provider)
    evidence = [RetrievedEvidence(evidence_id="ev", source="ticket", content="TEST-99 failed.")]
    rules = RuleEvaluation()
    provider.run_prompt.return_value = json.dumps({"evidence": ["TEST-99 failed"]})
    service.distill(evidence, rules)
    assert service.used_mode == "llm-compression"
    provider.run_prompt.assert_called_once()
    provider.run_prompt.return_value = json.dumps({"evidence": ["failed"]})
    service.distill(evidence, rules)
    assert service.used_mode == "simple"
    assert service.fallback
