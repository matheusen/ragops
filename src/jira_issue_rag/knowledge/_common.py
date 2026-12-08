"""Constantes, regex, estruturas e caches compartilhados pelos módulos da base de conhecimento."""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from typing import Any

from jira_issue_rag.knowledge import text_processing as tp

logger = logging.getLogger(__name__)


# ── Qdrant collection name (separada de issue_evidence) ──────────────────────
ARTICLE_COLLECTION = "articles"
_RRF_K = 60
_QDRANT_BATCH = 200
_NEO4J_BATCH = 500
_SUPPORTED_SUFFIXES = {".pdf", ".txt", ".md"}
_LEGACY_PREFIX = re.compile(r"^\[(?:table_title|figure_caption|local_context|global_context)\][^\n]*\n?", re.MULTILINE)

# Caches por processo (o ArticleStore é criado a cada request)
_CACHE_LOCK = threading.Lock()
_COLLECTION_INFO_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] = {}
_ENSURED_COLLECTIONS: set[tuple[str, str]] = set()
_GRAPH_CACHE: dict[tuple, Any] = {}
_GRAPH_VERSION = [0]
_NEO4J_DRIVERS: dict[tuple, Any] = {}
_NEO4J_SCHEMA_READY: set[tuple] = set()


class KnowledgeBackendUnavailable(RuntimeError):
    """Qdrant (ou outro backend obrigatório) indisponível."""


_CROSS_ENCODER_STATE: dict[str, Any] = {}


def _load_cross_encoder() -> Any | None:
    """Cross-encoder opcional (sentence-transformers), carregado só se KNOWLEDGE_RERANKER=cross-encoder."""
    if "model" not in _CROSS_ENCODER_STATE:
        try:
            from jira_issue_rag.infra.rerank import _CROSS_ENCODER

            _CROSS_ENCODER_STATE["model"] = _CROSS_ENCODER
        except Exception:
            _CROSS_ENCODER_STATE["model"] = None
    return _CROSS_ENCODER_STATE["model"]

# ── Regex helpers ─────────────────────────────────────────────────────────────
_SECTION_BREAK = re.compile(r"\n{2,}")          # blank line = paragraph break
_CAMEL_SPLIT   = re.compile(r"(?<=[a-z])(?=[A-Z])")
_ISO_DATE      = re.compile(r"\b(20\d{2})[-_/](\d{1,2})[-_/](\d{1,2})\b")
_DAY_MONTH_YEAR = re.compile(
    r"\b(\d{1,2})\s+de\s+([a-z]+)\s+de\s+(20\d{2})\b"
)
_MONTH_YEAR = re.compile(r"\b([a-z]+)\s+de\s+(20\d{2})\b")
_YEAR_ONLY = re.compile(r"\b(19\d{2}|20\d{2})\b")
_VERSION_PATTERN = re.compile(r"\b(?:v|ver(?:sion)?)[\s._-]*(\d+(?:\.\d+)*)\b")
_MULTISPACE = re.compile(r"\s+")
_ENTITY_PATTERN = re.compile(
    r"\b(?:[A-Z][A-Za-z0-9]+(?:[-/][A-Za-z0-9]+)*|[A-Z]{2,})(?:\s+(?:[A-Z][A-Za-z0-9]+(?:[-/][A-Za-z0-9]+)*|[A-Z]{2,}))*\b"
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_TOKEN_PATTERN = re.compile(r"[a-z0-9]{3,}")
_GRAPH_CONNECTORS = {
    "between", "across", "relationship", "connect", "connected", "chain", "hop",
    "bridge", "dependency", "depends", "influence", "influences", "causes",
    "compare", "versus", "timeline", "version", "conflict", "hidden", "rule",
    "exception", "aggregate", "count", "sum", "network", "path",
}
_NON_ENTITY_TERMS = {
    "GraphRAG", "RAG", "LLM", "PDF", "API", "JSON", "GitHub", "Medium",
    "Why", "The", "This", "That", "And", "Pressione", "Leia", "Conclusion",
    "Introducao", "Artigo", "Documento", "Mas", "Sem", "Ele", "Ela", "Cinco",
    "Existe", "Veja", "Leitura", "Pressione Enter",
}


@dataclass(frozen=True)
class _ChunkRecord:
    # `content` é o texto limpo do trecho (sem prefixos). O contexto (título do
    # documento, seção, página, legenda) entra só no texto indexado — ver _index_text.
    content: str
    chunk_kind: str = "text"
    page_number: int | None = None
    section_title: str | None = None
    page_span: str | None = None
    table_title: str | None = None
    figure_caption: str | None = None
    local_context: str | None = None
    global_context: str | None = None


@dataclass
class _Block:
    kind: str  # text | heading | table | figure
    text: str
    page_start: int | None
    page_end: int | None
    caption: str | None = None
    lines: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _SearchFilters:
    collection: str
    tenant_id: str | None = None
    source_tags: tuple[str, ...] = ()
    source_contains: str | None = None
    doc_ids: tuple[str, ...] = ()  # restringe a busca a estes documentos (ex.: "buscar neste livro")

# ── Stopwords PT/EN (lista completa em text_processing) ──────────────────────
_STOPWORDS = tp.STOPWORDS

_MONTHS = {
    "january": 1,
    "janeiro": 1,
    "february": 2,
    "fevereiro": 2,
    "march": 3,
    "marco": 3,
    "april": 4,
    "abril": 4,
    "may": 5,
    "maio": 5,
    "june": 6,
    "junho": 6,
    "july": 7,
    "julho": 7,
    "august": 8,
    "agosto": 8,
    "september": 9,
    "setembro": 9,
    "october": 10,
    "outubro": 10,
    "november": 11,
    "novembro": 11,
    "december": 12,
    "dezembro": 12,
}
