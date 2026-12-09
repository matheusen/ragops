"""Base de conhecimento (knowledge/store.py)
Pipeline da base de conhecimento (livros e artigos em PDF/TXT/MD):

  1. Extrai texto (MonkeyOCR -> pypdf se a camada de texto for boa -> Docling -> Tesseract)
  2. Limpa páginas (cabeçalho/rodapé repetidos, hifenização) e divide em chunks
     que atravessam páginas, mantêm o título da seção e têm overlap
  3. Gera embeddings (modelo gravado no payload como `embedding_model`)
  4. Indexa no Qdrant: vetor denso + vetor esparso com IDF; busca híbrida por RRF
  5. (Opcional, ENABLE_GRAPHRAG) grafo no Neo4j, escrito em lote:
       (:Article)-[:HAS_CHUNK]->(:Chunk)-[:HAS_SENTENCE]->(:Sentence)-[:MENTIONS_ENTITY]->(:Entity)
       (:Article)-[:HAS_TOPIC]->(:Topic)
       (:Article)-[:SHARES_TOPIC {weight}]->(:Article)   ← recalculado por coleção

O doc_id é o hash do conteúdo do arquivo: reenviar o mesmo livro substitui os
pontos antigos em vez de duplicar.

O código fica dividido por responsabilidade (mixins):
  - knowledge/ingestion.py — Ingestão: arquivo -> texto -> chunks -> embeddings -> Qdrant (+ Neo4j).
  - knowledge/extraction.py — Extração de texto e imagens de PDFs (MonkeyOCR, pypdf, Docling, Tesseract).
  - knowledge/chunking.py — Divisão do texto em chunks: blocos que atravessam páginas, seções, tabelas, overlap.
  - knowledge/retrieval.py — Busca: híbrida (denso + esparso, RRF), exata por página/frase, grafo, corrective RAG e rerank.
  - knowledge/evaluation.py — Benchmark de modos de busca, avaliação de recuperação e destilação para modelos pequenos.
  - knowledge/qdrant_backend.py — Acesso ao Qdrant via REST: coleções, cache de metadados, scroll, exclusão e vetores esparsos.
  - knowledge/linking.py — Conexões: trechos relacionados no mesmo livro e nos outros, referências internas, pontes do mindmap.
  - knowledge/neo4j_backend.py — GraphRAG no Neo4j (opcional): indexação em lote, arestas entre documentos e relacionados.
"""
from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from jira_issue_rag.core.config import PROJECT_ROOT
from jira_issue_rag.infra.embeddings import EmbeddingService
from jira_issue_rag.infra.minio_store import MinioStore
from jira_issue_rag.knowledge.graph import build_knowledge_graph
from jira_issue_rag.shared.models import (
    KnowledgeGraphResponse,
)

if TYPE_CHECKING:
    from jira_issue_rag.core.config import Settings
from jira_issue_rag.knowledge._common import (
    _CACHE_LOCK,
    _GRAPH_CACHE,
    _GRAPH_VERSION,
    ARTICLE_COLLECTION,
    KnowledgeBackendUnavailable,
)
from jira_issue_rag.knowledge.chunking import ChunkingMixin
from jira_issue_rag.knowledge.evaluation import EvaluationMixin
from jira_issue_rag.knowledge.extraction import ExtractionMixin
from jira_issue_rag.knowledge.ingestion import IngestionMixin
from jira_issue_rag.knowledge.linking import LinkingMixin
from jira_issue_rag.knowledge.neo4j_backend import Neo4jMixin
from jira_issue_rag.knowledge.qdrant_backend import QdrantMixin
from jira_issue_rag.knowledge.retrieval import RetrievalMixin

__all__ = ["ARTICLE_COLLECTION", "ArticleStore", "KnowledgeBackendUnavailable"]


class ArticleStore(
    LinkingMixin,
    IngestionMixin,
    ExtractionMixin,
    ChunkingMixin,
    RetrievalMixin,
    EvaluationMixin,
    QdrantMixin,
    Neo4jMixin,
):
    """Fachada da base de conhecimento: ingestão, busca, grafo e PDFs."""

    def __init__(self, settings: "Settings") -> None:
        self.settings = settings
        self.embeddings = EmbeddingService(settings)
        self.minio = MinioStore(settings)
        self.reranker_used: str | None = None
        self.reranker_fallback: str | None = None
        self._query_vector_cache: dict[str, tuple[list[float] | None, str | None]] = {}

    def _ensure_article_tenant_scope(
        self,
        *,
        collection: str,
        tenant_id: str | None,
        operation: str,
    ) -> None:
        if not self.settings.article_collection_requires_tenant(collection):
            return
        if tenant_id and tenant_id.strip():
            return
        raise ValueError(
            f"tenant_id is required for article {operation} on multi-tenant collection '{collection}'."
        )

    def knowledge_graph(self, collections: list[str] | None = None) -> KnowledgeGraphResponse:
        """Grafo do mindmap: documentos, tópicos relevantes (TF-IDF), seções e similaridade.

        Lê só metadados do Qdrant (sem o texto dos chunks) e guarda em cache até a
        próxima ingestão ou mudança na contagem de pontos.
        """
        if not self._qdrant_available():
            raise KnowledgeBackendUnavailable(
                "Qdrant indisponível: configure QDRANT_URL e permita o vector store "
                "(ALLOW_EXTERNAL_VECTOR_STORE=true em CONFIDENTIALITY_MODE)."
            )
        names = collections or self.settings.knowledge_collections()
        signature: list[tuple[str, int | None]] = []
        for name in names:
            info = self._collection_info(name, max_age=5.0)
            signature.append((name, None if info is None else info.get("points_count")))
        cache_key = (self.settings.qdrant_url, tuple(signature), _GRAPH_VERSION[0])
        with _CACHE_LOCK:
            cached = _GRAPH_CACHE.get(cache_key)
        if cached is not None:
            return cached

        fields = [
            "doc_id", "title", "canonical_title", "collection", "topics", "section_title",
            "page_number", "chunk_index", "chunk_kind", "source_path", "minio_key",
        ]
        payloads: list[dict[str, Any]] = []
        for name, count in signature:
            if not count:
                continue
            for payload in self._scroll_payloads(name, fields):
                payload.setdefault("collection", name)
                payloads.append(payload)
        graph = build_knowledge_graph(payloads)
        response = KnowledgeGraphResponse(
            **graph,
            generated_at=datetime.now(timezone.utc).isoformat(),
        )
        for node in response.nodes:
            node.has_file = bool(node.minio_key) or self._local_file_exists(node.source_path)
        with _CACHE_LOCK:
            _GRAPH_CACHE.clear()
            _GRAPH_CACHE[cache_key] = response
        return response

    @staticmethod
    def _local_file_exists(source_path: str | None) -> bool:
        if not source_path:
            return False
        candidate = Path(source_path)
        if not candidate.is_absolute():
            candidate = PROJECT_ROOT / candidate
        return candidate.is_file()

    def find_document(self, doc_id: str, collections: list[str] | None = None) -> tuple[str, dict[str, Any]] | None:
        """Localiza em qual coleção um doc_id está. Retorna (coleção, payload do primeiro ponto)."""
        if not self._qdrant_available():
            return None
        for name in collections or self.settings.knowledge_collections():
            if self._collection_info(name) is None:
                continue
            try:
                response = self._qdrant(
                    "POST",
                    f"/collections/{name}/points/scroll",
                    json_body={
                        "filter": {"must": [{"key": "doc_id", "match": {"value": doc_id}}]},
                        "limit": 1,
                        "with_payload": True,
                        "with_vector": False,
                    },
                )
            except httpx.HTTPError:
                continue
            points = (response.get("result") or {}).get("points") or []
            if points:
                return name, points[0].get("payload") or {}
        return None

    def delete_document(self, doc_id: str, collections: list[str] | None = None) -> int:
        """Remove um documento do Qdrant (todas as coleções da base), do Neo4j e as imagens extraídas."""
        names = collections or self.settings.knowledge_collections()
        deleted = 0
        for name in names:
            info = self._collection_info(name, max_age=0)
            if info is None:
                continue
            before = int(info.get("points_count") or 0)
            self._delete_document_points(doc_ids=[doc_id], source_paths=[], collections=[name])
            after_info = self._collection_info(name, max_age=0) or {}
            deleted += max(0, before - int(after_info.get("points_count") or 0))
        if self.settings.enable_graphrag:
            driver = self._neo4j_driver()
            if driver is not None:
                with driver.session(database=self.settings.neo4j_database) as session:
                    session.run(
                        """
                        MATCH (a:Article {id: $id})
                        OPTIONAL MATCH (a)-[:HAS_CHUNK]->(c:Chunk)
                        OPTIONAL MATCH (c)-[:HAS_SENTENCE]->(s:Sentence)
                        DETACH DELETE s, c, a
                        """,
                        id=doc_id,
                    ).consume()
        images_dir = self._images_root() / doc_id
        if images_dir.is_dir() and images_dir.resolve().parent == self._images_root().resolve():
            shutil.rmtree(images_dir, ignore_errors=True)
        _GRAPH_VERSION[0] += 1
        return deleted
