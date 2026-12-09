"""flow_runner.py
Translates a canvas pipeline configuration (list of node states saved from the
dashboard Pipeline Canvas) into a live ``Settings`` instance, then runs the
full validation workflow with those settings.

Node-to-Settings mapping
------------------------
The canvas persists each node as::

    { id: str, data: { active: bool, selectedVariant: str | None } }

This module maps those values to the boolean flags and model-name fields that
``ValidationWorkflow`` already understands — zero changes needed in any other
service file.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from collections import Counter
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from jira_issue_rag.core.config import Settings
from jira_issue_rag.providers.mock_provider import MockProvider
from jira_issue_rag.infra.audit import AuditStore
from jira_issue_rag.infra.embeddings import EmbeddingError, EmbeddingService
from jira_issue_rag.infra.rerank import reranker_status
from jira_issue_rag.knowledge.store import ArticleStore
from jira_issue_rag.validation.decision import ProviderRouter
from jira_issue_rag.validation.neo4j_store import Neo4jGraphStore
from jira_issue_rag.infra.prompt_catalog import PromptCatalog
from jira_issue_rag.validation.qdrant_store import QdrantStore
from jira_issue_rag.validation.workflow import ValidationWorkflow
from jira_issue_rag.shared.models import (
    FlowDSPyOptimizationResult,
    FlowNodeState,
    FlowRunRequest,
    FlowRunResponse,
    PromptExecutionRequest,
)

_ARTICLE_PROMPT_MULTI_DOC_BUDGET = 50000
_ARTICLE_PROMPT_SINGLE_DOC_LIMIT = 16000
_ARTICLE_PROMPT_MAX_DOCS = 24
_ARTICLE_PROMPT_MAX_RETRIEVED = 8


# ---------------------------------------------------------------------------
# Variant label → model / flag overrides
# ---------------------------------------------------------------------------

_PROVIDER_VARIANTS: dict[str, dict[str, Any]] = {
    "codex_cli": {"default_provider": "codex_cli", "allow_third_party_llm": True},
    "codex cli": {"default_provider": "codex_cli", "allow_third_party_llm": True},
    "claude_code": {"default_provider": "claude_code", "allow_third_party_llm": True},
    "claude code cli": {"default_provider": "claude_code", "allow_third_party_llm": True},
    "gpt4o": {
        "default_provider": "openai",
        "openai_model": "gpt-4o",
        "allow_third_party_llm": True,
    },
    "gpt-4o": {
        "default_provider": "openai",
        "openai_model": "gpt-4o",
        "allow_third_party_llm": True,
    },
    "gpt4o-mini": {
        "default_provider": "openai",
        "openai_model": "gpt-4o-mini",
        "allow_third_party_llm": True,
    },
    "gpt-4o mini": {
        "default_provider": "openai",
        "openai_model": "gpt-4o-mini",
        "allow_third_party_llm": True,
    },
    "gpt41": {
        "default_provider": "openai",
        "openai_model": "gpt-4.1",
        "allow_third_party_llm": True,
    },
    "gpt-4.1": {
        "default_provider": "openai",
        "openai_model": "gpt-4.1",
        "allow_third_party_llm": True,
    },
    "gemini-flash": {
        "default_provider": "gemini",
        "gemini_model": "gemini-2.5-flash",
        "allow_third_party_llm": True,
    },
    "gemini 2.5 flash": {
        "default_provider": "gemini",
        "gemini_model": "gemini-2.5-flash",
        "allow_third_party_llm": True,
    },
    "gemini-pro": {
        "default_provider": "gemini",
        "gemini_model": "gemini-2.5-pro",
        "allow_third_party_llm": True,
    },
    "gemini 2.5 pro": {
        "default_provider": "gemini",
        "gemini_model": "gemini-2.5-pro",
        "allow_third_party_llm": True,
    },
    "ollama": {
        "default_provider": "ollama",
        "allow_third_party_llm": False,
    },
    "ollama local": {
        "default_provider": "ollama",
        "allow_third_party_llm": False,
    },
    "ollm": {
        "default_provider": "ollm",
        "allow_third_party_llm": False,
    },
    "ollm in-process": {
        "default_provider": "ollm",
        "allow_third_party_llm": False,
    },
    "ollm local offload": {
        "default_provider": "ollm",
        "allow_third_party_llm": False,
    },
    "mock": {
        "default_provider": "mock",
        "allow_third_party_llm": False,
    },
    "mock provider": {
        "default_provider": "mock",
        "allow_third_party_llm": False,
    },
}

_EMBEDDING_VARIANTS: dict[str, dict[str, Any]] = {
    "openai-ada": {
        "embedding_provider": "openai",
        "openai_embedding_model": "text-embedding-ada-002",
        "embedding_dimension": 1536,
        "allow_third_party_embeddings": True,
    },
    "openai ada-002": {
        "embedding_provider": "openai",
        "openai_embedding_model": "text-embedding-ada-002",
        "embedding_dimension": 1536,
        "allow_third_party_embeddings": True,
    },
    "openai-3s": {
        "embedding_provider": "openai",
        "openai_embedding_model": "text-embedding-3-small",
        "embedding_dimension": 1536,
        "allow_third_party_embeddings": True,
    },
    "openai 3-small": {
        "embedding_provider": "openai",
        "openai_embedding_model": "text-embedding-3-small",
        "embedding_dimension": 1536,
        "allow_third_party_embeddings": True,
    },
    "gemini embedding": {
        "embedding_provider": "gemini",
        "gemini_embedding_model": "gemini-embedding-001",
        "embedding_dimension": 3072,
        "allow_third_party_embeddings": True,
    },
    "ollama": {
        "embedding_provider": "ollama",
        "allow_third_party_embeddings": False,
    },
    "ollama local": {
        "embedding_provider": "ollama",
        "allow_third_party_embeddings": False,
    },
}

_RETRIEVER_VARIANTS: dict[str, dict[str, Any]] = {
    "hybrid": {
        "enable_external_retrieval": True,
        "enable_cascade_retrieval": False,
        "enable_graphrag": False,
    },
    "hybrid bm25+dense": {
        "enable_external_retrieval": True,
        "enable_cascade_retrieval": False,
        "enable_graphrag": False,
    },
    "hybrid bm25 + dense": {
        "enable_external_retrieval": True,
        "enable_cascade_retrieval": False,
        "enable_graphrag": False,
    },
    "qdrant": {
        "issue_dense_only": True,
        "enable_external_retrieval": True,
        "enable_cascade_retrieval": False,
        "enable_graphrag": False,
    },
    "qdrant only": {
        "issue_dense_only": True,
        "enable_external_retrieval": True,
        "enable_cascade_retrieval": False,
        "enable_graphrag": False,
    },
    "qdrant denso": {
        "issue_dense_only": True,
        "enable_external_retrieval": True,
        "enable_cascade_retrieval": False,
        "enable_graphrag": False,
    },
    "neo4j": {
        "enable_external_retrieval": True,
        "enable_graphrag": True,
        "enable_cascade_retrieval": False,
    },
    "neo4j graphrag": {
        "enable_external_retrieval": True,
        "enable_graphrag": True,
        "enable_cascade_retrieval": False,
    },
    "memory": {
        "enable_external_retrieval": False,
        "enable_cascade_retrieval": False,
        "enable_graphrag": False,
    },
    "in-memory": {
        "enable_external_retrieval": False,
        "enable_cascade_retrieval": False,
        "enable_graphrag": False,
    },
}

_DISTILLER_VARIANTS: dict[str, dict[str, Any]] = {
    "simple": {
        "distiller_mode": "simple",
    },
    "refrag": {
        "distiller_mode": "refrag",
    },
    "compressão com llm": {"distiller_mode": "refrag"},
}

_PLANNER_VARIANTS: dict[str, dict[str, Any]] = {
    "step-plan": {
        "planner_mode": "step-plan",
    },
    "step plan": {
        "planner_mode": "step-plan",
    },
    "tool-aware": {
        "planner_mode": "tool-aware",
    },
}

_QUERY_REWRITER_VARIANTS: dict[str, dict[str, Any]] = {
    "metadata-aware": {
        "query_rewriter_mode": "metadata-aware",
    },
    "hyde": {
        "query_rewriter_mode": "hyde",
    },
    "hipótese por template": {"query_rewriter_mode": "hyde"},
}

_REFLECTION_VARIANTS: dict[str, dict[str, Any]] = {
    "summary-log": {
        "reflection_mode": "summary-log",
    },
    "summary log": {
        "reflection_mode": "summary-log",
    },
    "evidence-ledger": {
        "reflection_mode": "evidence-ledger",
    },
    "evidence ledger": {
        "reflection_mode": "evidence-ledger",
    },
}

_POLICY_VARIANTS: dict[str, dict[str, Any]] = {
    "rule-gated": {
        "policy_mode": "rule-gated",
    },
    "policy-agent": {
        "policy_mode": "policy-agent",
    },
    "policy agent": {
        "policy_mode": "policy-agent",
    },
    "regra com reflexão": {"policy_mode": "policy-agent"},
}

_TEMPORAL_GRAPH_VARIANTS: dict[str, dict[str, Any]] = {
    "fact-graph": {
        "temporal_graphrag_mode": "fact-graph",
    },
    "fact graph": {
        "temporal_graphrag_mode": "fact-graph",
    },
    "versioned-graph": {
        "temporal_graphrag_mode": "versioned-graph",
    },
    "versioned graph": {
        "temporal_graphrag_mode": "versioned-graph",
    },
}

_FLOW_MODE_VARIANTS: dict[str, str] = {
    "issue validation": "issue-validation",
    "issue-validation": "issue-validation",
    "jira issue triage": "issue-validation",
    "article analysis": "article-analysis",
    "article-analysis": "article-analysis",
}

_EXPLORATORY_ONLY_NODES = {"ragas"}

_SCENARIO_IGNORED_NODES: dict[str, set[str]] = {
    "issue-validation": set(_EXPLORATORY_ONLY_NODES),
    "article-analysis": {
        "dspy",
        *tuple(_EXPLORATORY_ONLY_NODES),
        "monkeyocr",
        "normalizer",
        "artifacts",
        "rules",
        "planner",
        "query-rewriter",
        "temporal-graphrag",
        "distiller",
        "reflection-memory",
        "policy-loop",
        "result-norm",
        "audit",
    },
}


class FlowConfigurationError(ValueError):
    pass


def _normalise(label: str | None) -> str:
    """Lowercase + strip for loose matching."""
    normalized = (label or "").strip().lower()
    normalized = normalized.replace("(", " ").replace(")", " ")
    return " ".join(normalized.split())


def _clean_article_label(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "Documento"
    candidate = Path(raw).stem if any(sep in raw for sep in ("\\", "/", ".")) else raw
    candidate = candidate.replace("_", " ").replace("-", " ")
    candidate = re.sub(r"\s+", " ", candidate).strip(" ,;")
    return candidate or raw


def _compact_article_text(text: str, max_chars: int) -> str:
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"[ \t]+", " ", normalized)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized).strip()
    if len(normalized) <= max_chars:
        return normalized
    head_chars = max(int(max_chars * 0.78), 1)
    tail_chars = max(max_chars - head_chars - 5, 0)
    head = normalized[:head_chars].rstrip()
    if tail_chars <= 0:
        return head
    tail = normalized[-tail_chars:].lstrip()
    return f"{head}\n...\n{tail}"


def build_article_collection_title(
    source_names: list[str],
    explicit_title: str | None = None,
) -> str:
    if explicit_title and explicit_title.strip():
        return explicit_title.strip()
    cleaned: list[str] = []
    seen: set[str] = set()
    for name in source_names:
        label = _clean_article_label(name)
        key = label.lower()
        if not label or key in seen:
            continue
        seen.add(key)
        cleaned.append(label)
    if not cleaned:
        return "Colecao de artigos"
    if len(cleaned) == 1:
        return cleaned[0]
    if len(cleaned) == 2:
        return f"{cleaned[0]} | {cleaned[1]}"
    return f"Colecao de {len(cleaned)} artigos: {cleaned[0]} | {cleaned[1]} | +{len(cleaned) - 2}"


def build_article_search_query(
    explicit_query: str | None,
    source_names: list[str],
    fallback_title: str | None = None,
) -> str:
    if explicit_query and explicit_query.strip():
        return explicit_query.strip()
    cleaned: list[str] = []
    seen: set[str] = set()
    for name in source_names:
        label = _clean_article_label(name)
        key = label.lower()
        if not label or key in seen:
            continue
        seen.add(key)
        cleaned.append(label)
        if len(cleaned) >= 5:
            break
    if cleaned:
        return "; ".join(cleaned) + "; temas centrais, tecnicas, riscos e recomendacoes praticas"
    return str(fallback_title or "").strip()


def build_article_prompt_packet(
    *,
    title: str,
    raw_content: str,
    source_documents: list[dict[str, Any]] | None = None,
    article_search: list[Any] | None = None,
    article_distillation: Any | None = None,
) -> str:
    docs = [doc for doc in (source_documents or []) if str(doc.get("text") or "").strip()]
    article_search = list(article_search or [])
    lines: list[str] = [
        "Dossie estruturado para analise de artigo/corpus.",
        f"Tema de referencia: {title.strip() or 'artigo enviado'}",
    ]

    if docs:
        total_docs = len(docs)
        lines.append(f"Escopo: colecao com {total_docs} documento(s).")
        shown_docs = docs[: min(total_docs, _ARTICLE_PROMPT_MAX_DOCS)]
        budget = _ARTICLE_PROMPT_SINGLE_DOC_LIMIT if total_docs == 1 else _ARTICLE_PROMPT_MULTI_DOC_BUDGET
        excerpt_chars = min(2200, max(700, budget // max(len(shown_docs), 1)))
        lines.extend(["", "## Documentos analisados"])
        for index, doc in enumerate(shown_docs, start=1):
            file_name = str(doc.get("file_name") or "").strip()
            doc_title = str(doc.get("title") or _clean_article_label(file_name) or f"Documento {index}").strip()
            excerpt_limit = _ARTICLE_PROMPT_SINGLE_DOC_LIMIT if total_docs == 1 else excerpt_chars
            excerpt = _compact_article_text(str(doc.get("text") or ""), excerpt_limit)
            lines.append(f"### Documento {index}: {doc_title}")
            if file_name:
                lines.append(f"Arquivo: {file_name}")
            if doc.get("char_count"):
                lines.append(f"Caracteres extraidos: {doc['char_count']}")
            lines.append("Trecho-base:")
            lines.append(excerpt)
            lines.append("")
        remaining = docs[len(shown_docs):]
        if remaining:
            remaining_titles = ", ".join(
                _clean_article_label(str(item.get("title") or item.get("file_name") or "Documento"))
                for item in remaining[:16]
            )
            suffix = f" (+{len(remaining) - 16} adicionais)" if len(remaining) > 16 else ""
            lines.append(f"Documentos adicionais no corpus: {remaining_titles}{suffix}")
            lines.append("")
    else:
        lines.extend(["", "## Conteudo principal", _compact_article_text(raw_content, _ARTICLE_PROMPT_SINGLE_DOC_LIMIT), ""])

    if article_search:
        lines.append("## Evidencias recuperadas do corpus")
        for index, item in enumerate(article_search[:_ARTICLE_PROMPT_MAX_RETRIEVED], start=1):
            meta_parts = [f"modo={getattr(item, 'retrieval_mode', '') or 'vector-global'}"]
            score = getattr(item, "score", None)
            if isinstance(score, (int, float)):
                meta_parts.append(f"score={score:.2f}")
            page_number = getattr(item, "page_number", None)
            if page_number is not None:
                meta_parts.append(f"page={page_number}")
            section_title = getattr(item, "section_title", None)
            if section_title:
                meta_parts.append(f"secao={section_title}")
            chunk_kind = getattr(item, "chunk_kind", None)
            if chunk_kind:
                meta_parts.append(f"tipo={chunk_kind}")
            lines.append(f"- Evidencia {index}: {getattr(item, 'title', 'Sem titulo')} ({' | '.join(meta_parts)})")
            lines.append(_compact_article_text(str(getattr(item, "content", "") or ""), 900))
            lines.append("")

    if article_distillation is not None:
        lines.append("## Distilacao estrutural")
        context_text = _compact_article_text(str(getattr(article_distillation, "context_text", "") or ""), 2400)
        if context_text:
            lines.append(context_text)
        key_topics = list(getattr(article_distillation, "key_topics", []) or [])
        if key_topics:
            lines.append(f"Topicos-chave: {', '.join(key_topics[:12])}")
        key_entities = list(getattr(article_distillation, "key_entities", []) or [])
        if key_entities:
            lines.append(f"Entidades-chave: {', '.join(key_entities[:12])}")
        lines.append("")

    return "\n".join(lines).strip()


def resolve_flow_mode(nodes: list[FlowNodeState]) -> str:
    for node in nodes:
        if node.id != "flow-mode":
            continue
        return _FLOW_MODE_VARIANTS.get(_normalise(node.selected_variant), "issue-validation")
    return "issue-validation"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def settings_from_flow(nodes: list[FlowNodeState], base: Settings | None = None) -> Settings:
    """Return a new ``Settings`` instance derived from *base* (or defaults) with
    every field overridden according to the canvas node list.

    Only nodes that are *active* (or have no active concept, like required nodes)
    contribute their overrides.  Inactive optional nodes explicitly disable the
    corresponding flag.
    """
    # Start from a dict of the base settings so we can patch individual fields.
    if base is None:
        base = Settings()

    overrides: dict[str, Any] = base.model_dump(by_alias=False)

    # Index nodes by id for fast lookup
    by_id: dict[str, FlowNodeState] = {n.id: n for n in nodes}

    # ── provider ──────────────────────────────────────────────────────────
    if provider_node := by_id.get("provider"):
        variant_key = _normalise(provider_node.selected_variant)
        if patches := _PROVIDER_VARIANTS.get(variant_key):
            overrides.update(patches)

    # ── embeddings ────────────────────────────────────────────────────────
    if emb_node := by_id.get("embeddings"):
        variant_key = _normalise(emb_node.selected_variant)
        if patches := _EMBEDDING_VARIANTS.get(variant_key):
            overrides.update(patches)

    # ── retriever ─────────────────────────────────────────────────────────
    if ret_node := by_id.get("retriever"):
        overrides["issue_dense_only"] = False
        retriever_variant = _normalise(ret_node.selected_variant)
        if patches := _RETRIEVER_VARIANTS.get(retriever_variant):
            overrides.update(patches)
    else:
        retriever_variant = ""

    # ── agentic planner / rewriter / reflection / policy ────────────────
    if planner_node := by_id.get("planner"):
        overrides["enable_planner"] = planner_node.active
        if patches := _PLANNER_VARIANTS.get(_normalise(planner_node.selected_variant)):
            overrides.update(patches)

    if rewriter_node := by_id.get("query-rewriter"):
        overrides["enable_query_rewriter"] = rewriter_node.active
        if patches := _QUERY_REWRITER_VARIANTS.get(_normalise(rewriter_node.selected_variant)):
            overrides.update(patches)

    if reflection_node := by_id.get("reflection-memory"):
        overrides["enable_reflection_memory"] = reflection_node.active
        if patches := _REFLECTION_VARIANTS.get(_normalise(reflection_node.selected_variant)):
            overrides.update(patches)

    if policy_node := by_id.get("policy-loop"):
        overrides["enable_policy_loop"] = policy_node.active
        if patches := _POLICY_VARIANTS.get(_normalise(policy_node.selected_variant)):
            overrides.update(patches)

    if temporal_node := by_id.get("temporal-graphrag"):
        overrides["enable_temporal_graphrag"] = temporal_node.active
        if patches := _TEMPORAL_GRAPH_VARIANTS.get(_normalise(temporal_node.selected_variant)):
            overrides.update(patches)

    # ── optional modules — active flag drives the boolean toggle ──────────
    _toggle(overrides, by_id, node_id="monkeyocr", flag="enable_monkeyocr_pdf_parser")
    _toggle(overrides, by_id, node_id="reranker", flag="enable_reranker")
    if reranker := by_id.get("reranker"):
        variant = _normalise(reranker.selected_variant)
        if not reranker.active:
            mode = "off"
        elif variant in {"multilingual", "cross-encoder multilíngue"}:
            mode = "multilingual"
        elif variant in {"heuristic", "heurístico", "cohere", "cohere rerank"}:
            mode = "heuristic"
        else:
            mode = "cross-encoder"
        overrides.update(issue_reranker=mode, knowledge_reranker=mode)
    if neo4j := by_id.get("neo4j"):
        if neo4j.active and retriever_variant not in {"memory", "in-memory"}:
            overrides["enable_graphrag"] = True
        elif not retriever_variant:
            overrides["enable_graphrag"] = False

    # ── distiller variant ─────────────────────────────────────────────────
    if dist_node := by_id.get("distiller"):
        variant_key = _normalise(dist_node.selected_variant)
        if patches := _DISTILLER_VARIANTS.get(variant_key):
            overrides.update(patches)
        # If node is inactive, fall back to simple (zero cost)
        if not dist_node.active:
            overrides["distiller_mode"] = "simple"

    # ── confidentiality ───────────────────────────────────────────────────
    if conf_node := by_id.get("confidentiality"):
        overrides["confidentiality_mode"] = conf_node.active

    # Reconstruct a validated Settings from the patched dict.
    # ``model_validate`` respects field aliases — use field names directly.
    return Settings.model_validate(overrides)


def _runtime_settings_from_flow(
    nodes: list[FlowNodeState],
    base: Settings | None = None,
) -> Settings:
    settings = settings_from_flow(nodes, base=copy.deepcopy(base) if base is not None else None)
    settings.enforce_runtime_policy()
    return settings


def run_flow(
    nodes: list[FlowNodeState],
    request: FlowRunRequest,
    base_settings: Settings | None = None,
) -> FlowRunResponse:
    """Build a runtime from the canvas *nodes* config and dispatch the selected flow mode."""
    settings = _runtime_settings_from_flow(nodes, base=base_settings)
    flow_mode = resolve_flow_mode(nodes)
    runtime_summary = describe_flow(
        nodes, base_settings=base_settings,
        article_collection=request.article.collection if request.article else None,
        article_retrieval_policy=request.article.retrieval_policy if request.article else None,
    )
    if runtime_summary["blockers"]:
        raise FlowConfigurationError(" ".join(runtime_summary["blockers"]))
    if runtime_summary["retrieval_index_status"] in {"missing", "empty", "unavailable"}:
        settings.enable_external_retrieval = False
    dspy_result = _run_dspy_optimization(
        nodes=nodes,
        settings=settings,
        flow_mode=flow_mode,
        effective_provider=runtime_summary["provider"],
    )
    warnings = list(runtime_summary["warnings"])
    if dspy_result and dspy_result.skipped_reason:
        warnings.append(dspy_result.skipped_reason)

    workflow = ValidationWorkflow(settings=settings)
    if flow_mode == "article-analysis":
        if request.article is None:
            raise ValueError("Flow mode 'article-analysis' requires the 'article' payload.")
        article_store = ArticleStore(settings=settings)
        article_request = request.article
        article_policy = runtime_summary["retrieval_strategy"]
        if article_request.exact_match_required and article_policy != "in-memory":
            article_policy = "exact-page"
        article_request = article_request.model_copy(update={"retrieval_policy": article_policy})
        flow_started = time.perf_counter()
        source_documents = article_request.metadata.get("source_documents") if isinstance(article_request.metadata, dict) else None
        source_names = [
            str(item.get("file_name") or item.get("title") or "")
            for item in (source_documents if isinstance(source_documents, list) else [])
            if isinstance(item, dict)
        ]
        query_text = (
            build_article_search_query(article_request.search_query, source_names, article_request.title)
            or article_request.content[:280]
        ).strip()
        graph_assessment = article_store.assess_graph_usefulness(query_text) if query_text else None
        timings_ms: dict[str, float] = {}
        search_started = time.perf_counter()
        article_search = article_store.search(
            query=query_text,
            top_k=article_request.top_k,
            collection=article_request.collection,
            retrieval_policy=article_request.retrieval_policy,
            tenant_id=article_request.tenant_id,
            source_tags=article_request.source_tags,
            source_contains=article_request.source_contains,
            exact_match_required=article_request.exact_match_required,
            enable_corrective_rag=article_request.enable_corrective_rag,
        ) if query_text and article_request.retrieval_policy != "in-memory" else []
        reranker_used = article_store.reranker_used
        if article_store.reranker_fallback:
            warnings.append(article_store.reranker_fallback)
        timings_ms["search"] = round((time.perf_counter() - search_started) * 1000, 2)
        if any(item.retrieval_mode == "corrective" for item in article_search):
            warnings.append("Corrective retrieval was triggered for this article query.")
        if query_text and article_store.retrieval_requires_human_review(
            query_text,
            article_search,
            exact_match_required=article_request.exact_match_required,
        ):
            warnings.append("Retrieval quality remained weak after routing; human review is recommended.")
        related_articles = article_store.related_articles(
            doc_id=article_request.related_doc_id,
            limit=article_request.related_limit,
            tenant_id=article_request.tenant_id,
            collection=article_request.collection,
        ) if article_request.related_doc_id else []
        benchmark_started = time.perf_counter()
        article_benchmark = article_store.benchmark_query_modes(
            query=query_text,
            top_k=min(article_request.top_k, 4),
            collection=article_request.collection,
            tenant_id=article_request.tenant_id,
            source_tags=article_request.source_tags,
            source_contains=article_request.source_contains,
            exact_match_required=article_request.exact_match_required,
            enable_corrective_rag=article_request.enable_corrective_rag,
        ) if query_text and settings.external_vector_store_enabled() else None
        timings_ms["benchmark"] = round((time.perf_counter() - benchmark_started) * 1000, 2)
        distill_started = time.perf_counter()
        article_distillation = (
            article_store.distill_for_small_model(
                query=query_text,
                results=article_search,
                assessment=graph_assessment,
            )
            if query_text and article_search and article_request.use_small_model_distillation
            else None
        )
        timings_ms["distill"] = round((time.perf_counter() - distill_started) * 1000, 2)

        prompt_content = build_article_prompt_packet(
            title=article_request.title,
            raw_content=article_request.content.strip(),
            source_documents=source_documents if isinstance(source_documents, list) else None,
            article_search=article_search[:article_request.top_k],
            article_distillation=article_distillation,
        )

        prompt_started = time.perf_counter()
        prompt_result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name=article_request.prompt_name,
                content=prompt_content,
                provider=article_request.provider,
                title=article_request.title,
                metadata=article_request.metadata,
            )
        )
        timings_ms["prompt"] = round((time.perf_counter() - prompt_started) * 1000, 2)
        timings_ms["total"] = round((time.perf_counter() - flow_started) * 1000, 2)
        article_runtime = _build_article_runtime_payload(
            article_store=article_store,
            query_text=query_text,
            article_search=article_search,
            article_request=article_request,
            graph_assessment=graph_assessment,
            article_distillation=article_distillation,
            article_benchmark=article_benchmark,
            prompt_result=prompt_result,
            timings_ms=timings_ms,
            warnings=warnings,
            execution_path="run-flow",
        )
        write_article_analysis_audit(
            settings=settings,
            article_request=article_request,
            prompt_result=prompt_result,
            article_search=article_search,
            related_articles=related_articles,
            query_text=query_text,
            warnings=_dedupe_warnings(warnings),
            runtime_summary={**runtime_summary, **article_runtime},
            graph_assessment=graph_assessment,
            article_distillation=article_distillation,
            article_benchmark=article_benchmark,
        )
        return FlowRunResponse(
            flow_mode=flow_mode,
            prompt_execution=prompt_result,
            article_search=article_search,
            related_articles=related_articles,
            article_graph_assessment=graph_assessment,
            article_distillation=article_distillation,
            article_benchmark=article_benchmark,
            runtime={**runtime_summary, **article_runtime, "reranker_used": reranker_used},
            dspy_optimization=dspy_result,
            warnings=_dedupe_warnings(warnings),
        )

    if request.validation is None:
        raise ValueError("Flow mode 'issue-validation' requires the 'validation' payload.")
    decision = workflow.validate_issue(request.validation)
    reranker = workflow.retriever.reranker
    if reranker and reranker.fallback:
        warnings.append(reranker.fallback)
    if workflow.distiller.fallback:
        warnings.append(workflow.distiller.fallback)
    return FlowRunResponse(
        flow_mode=flow_mode,
        decision=decision,
        runtime={
            **runtime_summary,
            "reranker_used": reranker.used_model if reranker else None,
            "distiller_used": workflow.distiller.used_mode,
        },
        dspy_optimization=dspy_result,
        warnings=_dedupe_warnings(warnings),
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _toggle(
    overrides: dict[str, Any],
    by_id: dict[str, "FlowNodeState"],
    *,
    node_id: str,
    flag: str,
) -> None:
    """Set *flag* in *overrides* to the ``active`` state of *node_id*, if present."""
    if node := by_id.get(node_id):
        overrides[flag] = node.active


def _run_dspy_optimization(
    *,
    nodes: list[FlowNodeState],
    settings: Settings,
    flow_mode: str,
    effective_provider: str,
) -> FlowDSPyOptimizationResult | None:
    by_id = {node.id: node for node in nodes}
    if not by_id.get("dspy", FlowNodeState(id="dspy", active=False)).active:
        return None

    result = FlowDSPyOptimizationResult(
        active=True,
        optimizer="gepa",
        provider=effective_provider,
    )

    if flow_mode != "issue-validation":
        result.skipped_reason = (
            "DSPy + GEPA currently targets the issue-validation golden dataset and is skipped for article-analysis."
        )
        result.history_file = _write_dspy_history(
            settings=settings,
            result=result,
            flow_mode=flow_mode,
        )
        return result

    if not settings.golden_dataset_path.exists():
        result.skipped_reason = (
            f"DSPy + GEPA skipped because the golden dataset was not found at '{settings.golden_dataset_path}'."
        )
        result.history_file = _write_dspy_history(
            settings=settings,
            result=result,
            flow_mode=flow_mode,
        )
        return result

    if effective_provider not in {"openai", "gemini", "ollama"}:
        result.skipped_reason = (
            f"DSPy + GEPA requires openai, gemini or ollama, but the current runtime provider is '{effective_provider}'."
        )
        result.history_file = _write_dspy_history(
            settings=settings,
            result=result,
            flow_mode=flow_mode,
        )
        return result

    try:
        from jira_issue_rag.evaluation.dspy_optimizer import DSPyOptimizationLab
    except Exception as exc:
        result.skipped_reason = f"DSPy + GEPA is not available in this environment: {exc}"
        result.history_file = _write_dspy_history(
            settings=settings,
            result=result,
            flow_mode=flow_mode,
        )
        return result

    try:
        lab = DSPyOptimizationLab(settings)
        lab.configure_lm(provider=effective_provider)
        opt_result = lab.optimize(
            golden_path=settings.golden_dataset_path,
            optimizer="gepa",
        )
        exported = lab.export_to_prompts(opt_result["program"], output_dir=settings.prompts_dir)
    except Exception as exc:
        result.skipped_reason = f"DSPy + GEPA failed at runtime: {exc}"
        result.history_file = _write_dspy_history(
            settings=settings,
            result=result,
            flow_mode=flow_mode,
        )
        return result

    result.triggered = True
    result.dev_score = opt_result.get("dev_score")
    result.exported_files = exported
    result.history_file = _write_dspy_history(
        settings=settings,
        result=result,
        flow_mode=flow_mode,
    )
    return result


def _dedupe_warnings(warnings: list[str]) -> list[str]:
    unique: list[str] = []
    seen: set[str] = set()
    for warning in warnings:
        if not warning or warning in seen:
            continue
        seen.add(warning)
        unique.append(warning)
    return unique


def _fallback_article_quality_state(warnings: list[str]) -> dict[str, Any]:
    normalized_warnings = _dedupe_warnings(warnings)
    joined = " ".join(normalized_warnings).lower()
    requires_human_review = "human review is recommended." in joined
    confidence = 0.42 if requires_human_review else 0.68
    return {
        "confidence": round(confidence, 4),
        "requires_human_review": requires_human_review,
        "failure_type": "human_review_required" if requires_human_review else None,
        "result_state": "review_required" if requires_human_review else "grounded",
        "next_action": (
            "Human review is recommended before treating this article analysis as a strong conclusion."
            if requires_human_review
            else "Article analysis can be used as grounded guidance with normal caution."
        ),
    }


def _derive_article_quality_state(
    *,
    article_store: ArticleStore,
    query_text: str,
    article_search: list[Any],
    article_request: Any,
    warnings: list[str],
) -> dict[str, Any]:
    normalized_warnings = _dedupe_warnings(warnings)
    joined = " ".join(normalized_warnings).lower()
    requires_human_review = "human review is recommended." in joined
    exact_match_required = bool(getattr(article_request, "exact_match_required", False))
    quality = article_store._quality_proxies(query_text, article_search) if query_text else {
        "avg_score": 0.0,
        "precision_proxy": 0.0,
        "recall_proxy": 0.0,
        "faithfulness_proxy": 0.0,
    }
    coverage = article_store._query_coverage(query_text, article_search) if query_text else 0.0
    exact_hits = sum(1 for item in article_search if getattr(item, "retrieval_mode", "") == "exact-page")
    corrective_used = any(getattr(item, "retrieval_mode", "") == "corrective" for item in article_search)

    failure_type: str | None = None
    if query_text and not article_search:
        failure_type = "retrieval_miss"
    elif exact_match_required and exact_hits == 0:
        failure_type = "citation_failure"
    elif requires_human_review or coverage < 0.35:
        failure_type = "low_coverage"
    elif article_search and quality.get("faithfulness_proxy", 0.0) < 0.2 and coverage >= 0.35:
        failure_type = "grounding_failure"

    base_confidence = (
        0.18
        + (0.42 * float(quality.get("precision_proxy", 0.0)))
        + (0.25 * float(quality.get("recall_proxy", 0.0)))
        + (0.15 * float(quality.get("faithfulness_proxy", 0.0)))
    )
    if article_search:
        base_confidence += 0.06
    if corrective_used:
        base_confidence -= 0.05
    if failure_type == "citation_failure":
        base_confidence -= 0.08
    if failure_type == "retrieval_miss":
        base_confidence = min(base_confidence, 0.22)
    if requires_human_review:
        base_confidence = min(base_confidence, 0.45)
    confidence = round(max(0.12, min(base_confidence, 0.94)), 4)

    if requires_human_review:
        result_state = "review_required"
        next_action = "Human review is recommended because retrieval coverage remained weak after routing."
    elif confidence < 0.7:
        result_state = "partial_grounding"
        next_action = "Treat this article analysis as partial guidance and verify the key claims against the cited evidence."
    else:
        result_state = "grounded"
        next_action = "Article analysis is grounded enough for normal use, with standard verification of key claims."

    return {
        "confidence": confidence,
        "requires_human_review": requires_human_review,
        "failure_type": failure_type,
        "result_state": result_state,
        "next_action": next_action,
    }


def _build_article_runtime_payload(
    *,
    article_store: ArticleStore,
    query_text: str,
    article_search: list[Any],
    article_request: Any,
    graph_assessment: Any | None,
    article_distillation: Any | None,
    article_benchmark: Any | None,
    prompt_result: Any,
    timings_ms: dict[str, float],
    warnings: list[str],
    execution_path: str,
) -> dict[str, Any]:
    quality = article_store._quality_proxies(query_text, article_search) if query_text else {
        "avg_score": 0.0,
        "precision_proxy": 0.0,
        "recall_proxy": 0.0,
        "faithfulness_proxy": 0.0,
    }
    coverage = article_store._query_coverage(query_text, article_search) if query_text else 0.0
    chunk_kind_distribution = dict(Counter(item.chunk_kind for item in article_search))
    pages = sorted({item.page_number for item in article_search if item.page_number is not None})
    retrieval_modes = sorted({item.retrieval_mode for item in article_search if item.retrieval_mode})
    exact_hits = sum(1 for item in article_search if item.retrieval_mode == "exact-page")
    corrective_hits = sum(1 for item in article_search if item.retrieval_mode == "corrective")
    graph_paths = sum(len(getattr(item, "evidence_paths", [])) for item in article_search)
    multimodal_hits = sum(1 for item in article_search if item.chunk_kind in {"table", "figure"})
    top_item = article_search[0] if article_search else None
    quality_state = _derive_article_quality_state(
        article_store=article_store,
        query_text=query_text,
        article_search=article_search,
        article_request=article_request,
        warnings=warnings,
    )
    benchmark_summary = None
    if article_benchmark is not None and getattr(article_benchmark, "scenarios", None):
        ranked_scenarios = sorted(
            article_benchmark.scenarios,
            key=lambda item: (item.recall_proxy, item.precision_proxy, item.avg_score),
            reverse=True,
        )
        best = ranked_scenarios[0]
        benchmark_summary = {
            "recommended_mode": getattr(article_benchmark, "recommended_mode", ""),
            "best_mode_by_proxy": best.mode,
            "best_recall_proxy": best.recall_proxy,
            "best_precision_proxy": best.precision_proxy,
        }

    return {
        "execution_path": execution_path,
        "timings_ms": timings_ms,
        "warnings": _dedupe_warnings(warnings),
        "quality_state": quality_state,
        "retrieval_diagnostics": {
            "query_text": query_text,
            "requested_policy": article_request.retrieval_policy,
            "resolved_modes": retrieval_modes,
            "search_hits": len(article_search),
            "top_score": getattr(top_item, "score", 0.0) if top_item is not None else 0.0,
            "query_coverage": coverage,
            "quality_proxies": quality,
            "chunk_kind_distribution": chunk_kind_distribution,
            "page_coverage": pages,
            "exact_page_hits": exact_hits,
            "corrective_hits": corrective_hits,
            "graph_path_count": graph_paths,
            "multimodal_hits": multimodal_hits,
            "human_review_recommended": bool(
                "human review is recommended." in " ".join(warnings).lower()
            ),
            "graph_assessment": graph_assessment.model_dump(mode="json") if hasattr(graph_assessment, "model_dump") else graph_assessment,
        },
        "prompt_diagnostics": {
            "provider": prompt_result.provider,
            "model": prompt_result.model,
            "prompt_name": prompt_result.prompt_name,
            "input_chars": len(article_request.content or ""),
            "output_chars": len(prompt_result.output_text or ""),
            "context_augmented": bool(article_search),
        },
        "distillation_diagnostics": {
            "used": article_distillation is not None,
            "mode": getattr(article_distillation, "mode", ""),
            "key_entities": getattr(article_distillation, "key_entities", []) if article_distillation is not None else [],
            "key_topics": getattr(article_distillation, "key_topics", []) if article_distillation is not None else [],
            "evidence_path_count": len(getattr(article_distillation, "evidence_paths", [])) if article_distillation is not None else 0,
        },
        "benchmark_summary": benchmark_summary,
    }


def _write_dspy_history(
    *,
    settings: Settings,
    result: FlowDSPyOptimizationResult,
    flow_mode: str,
) -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    optimizer = (result.optimizer or "gepa").lower().replace(" ", "-")
    provider = (result.provider or "unknown").lower().replace(" ", "-")
    target_dir = settings.dspy_lab_dir / "runs"
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / f"{timestamp}__{optimizer}__{provider}.json"
    payload = {
        "timestamp": timestamp,
        "flow_mode": flow_mode,
        "optimizer": result.optimizer,
        "provider": result.provider,
        "triggered": result.triggered,
        "skipped_reason": result.skipped_reason,
        "dev_score": result.dev_score,
        "exported_files": result.exported_files,
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return str(path)


def write_article_analysis_audit(
    *,
    settings: Settings,
    article_request: Any,
    prompt_result: Any,
    article_search: list[Any],
    related_articles: list[dict[str, Any]],
    query_text: str,
    warnings: list[str],
    runtime_summary: dict[str, Any] | None = None,
    graph_assessment: Any | None = None,
    article_distillation: Any | None = None,
    article_benchmark: Any | None = None,
) -> str:
    source = str(
        article_request.metadata.get("source")
        or article_request.metadata.get("source_path")
        or article_request.metadata.get("file_name")
        or ""
    )
    source_seed = source or article_request.title or article_request.content[:120]
    digest = hashlib.sha1(source_seed.encode("utf-8")).hexdigest()[:6].upper()
    issue_key = f"ARTICLE-{digest}"
    artifact_id = f"article:{hashlib.sha1((article_request.title + source + article_request.content[:500]).encode('utf-8')).hexdigest()}"
    artifact_kind = "pdf" if source.lower().endswith(".pdf") else "text"
    extraction_reports = article_request.metadata.get("extraction_reports", []) if isinstance(article_request.metadata, dict) else []
    source_documents = article_request.metadata.get("source_documents", []) if isinstance(article_request.metadata, dict) else []
    runtime_payload = dict(runtime_summary or {})
    quality_state = (
        runtime_payload.get("quality_state")
        if isinstance(runtime_payload.get("quality_state"), dict)
        else _fallback_article_quality_state(warnings)
    )
    runtime_payload.update(
        {
            "flow_mode": str(runtime_payload.get("flow_mode") or "article-analysis"),
            "provider": prompt_result.provider,
            "llm_model": prompt_result.model,
            "model": prompt_result.model,
            "prompt_name": prompt_result.prompt_name,
            "query_text": query_text,
            "collection": article_request.collection,
            "retrieval_policy": article_request.retrieval_policy,
            "tenant_id": article_request.tenant_id,
            "source_tags": article_request.source_tags,
            "source_contains": article_request.source_contains,
            "exact_match_required": article_request.exact_match_required,
            "graph_assessment": graph_assessment.model_dump(mode="json") if hasattr(graph_assessment, "model_dump") else graph_assessment,
            "search_hits": len(article_search),
            "quality_state": quality_state,
            "warnings": _dedupe_warnings([*warnings, *runtime_payload.get("warnings", [])] if isinstance(runtime_payload.get("warnings"), list) else warnings),
        }
    )

    artifacts_payload: list[dict[str, Any]] = []
    if isinstance(source_documents, list) and source_documents:
        report_by_name: dict[str, dict[str, Any]] = {}
        for report in extraction_reports if isinstance(extraction_reports, list) else []:
            if not isinstance(report, dict):
                continue
            file_name = str(report.get("file_name") or "").strip().lower()
            source_path_key = Path(str(report.get("source_path") or "")).name.lower()
            if file_name:
                report_by_name[file_name] = report
            if source_path_key:
                report_by_name[source_path_key] = report

        for index, item in enumerate(source_documents, start=1):
            if not isinstance(item, dict):
                continue
            file_name = str(item.get("file_name") or f"documento_{index}").strip()
            title = str(item.get("title") or _clean_article_label(file_name) or f"Documento {index}").strip()
            excerpt = str(item.get("excerpt") or item.get("text") or "").strip()
            char_count = int(item.get("char_count") or len(excerpt or ""))
            matched_report = report_by_name.get(file_name.lower()) or report_by_name.get(Path(file_name).name.lower()) or {}
            source_path_value = str(matched_report.get("source_path") or file_name)
            artifacts_payload.append(
                {
                    "artifact_id": f"{artifact_id}:{index}",
                    "artifact_type": "pdf" if file_name.lower().endswith(".pdf") else artifact_kind,
                    "source_path": source_path_value,
                    "extracted_text": excerpt,
                    "facts": {
                        "article_title": title,
                        "primary_theme": "",
                        "secondary_themes": [],
                        "char_count": char_count,
                        "extraction_reports": [matched_report] if matched_report else [],
                        "pdf_extraction": matched_report if matched_report else {},
                    },
                    "confidence": 1.0,
                }
            )

    if not artifacts_payload:
        artifacts_payload = [
            {
                "artifact_id": artifact_id,
                "artifact_type": artifact_kind,
                "source_path": source or article_request.title,
                "extracted_text": article_request.content,
                "facts": {
                    "article_title": article_request.title,
                    "primary_theme": str(article_request.metadata.get("theme") or ""),
                    "secondary_themes": article_request.metadata.get("tags", []),
                    "extraction_reports": extraction_reports,
                    "pdf_extraction": extraction_reports[0] if len(extraction_reports) == 1 else {},
                },
                "confidence": 1.0,
            }
        ]

    audit_path = AuditStore(settings.audit_dir).write(
        issue_key=issue_key,
        payload={
            "run_kind": "article-analysis",
            "issue": {
                "issue_key": issue_key,
                "summary": article_request.title,
                "description": article_request.content[:4000],
                "comments": [],
                "acceptance_criteria": [],
                "reproduction_steps": [],
                "expected_behavior": "",
                "actual_behavior": "",
                "priority": None,
                "issue_type": "Article",
                "status": None,
                "project": None,
                "component": None,
                "service": None,
                "environment": None,
                "affected_version": None,
                "labels": ["article-analysis"],
                "issue_links": [],
                "attachments": [],
                "changelog": [],
                "collected_at": datetime.now(timezone.utc).isoformat(),
            },
            "attachment_facts": {
                "issue_key": issue_key,
                "artifacts": artifacts_payload,
                "contradictions": [],
                "missing_information": [],
            },
            "rule_evaluation": {
                "missing_items": [],
                "contradictions": [],
                "financial_impact_detected": False,
                "requires_human_review": bool(quality_state.get("requires_human_review")),
                "results": [
                    {
                        "rule_name": "article_quality_gate",
                        "severity": "warning" if quality_state.get("requires_human_review") else "info",
                        "message": quality_state.get("next_action", ""),
                        "metadata": {
                            "failure_type": quality_state.get("failure_type"),
                            "result_state": quality_state.get("result_state"),
                        },
                    }
                ],
            },
            "retrieved": [item.model_dump(mode="json") for item in article_search],
            "distilled": {
                "key_facts": [],
                "preserved_quotes": [],
                "evidence": [],
            },
            "decision": {
                "issue_key": issue_key,
                "classification": "article_analysis",
                "is_bug": False,
                "is_complete": True,
                "ready_for_dev": True,
                "confidence": float(quality_state.get("confidence", 0.68)),
                "missing_items": [],
                "evidence_used": [item.chunk_id for item in article_search],
                "contradictions": [],
                "financial_impact_detected": False,
                "requires_human_review": bool(quality_state.get("requires_human_review")),
                "next_action": str(quality_state.get("next_action", "")),
                "rationale": prompt_result.output_text,
                "provider": prompt_result.provider,
                "model": prompt_result.model,
                "failure_type": quality_state.get("failure_type"),
                "result_state": quality_state.get("result_state"),
            },
            "prompt_execution": prompt_result.model_dump(mode="json"),
            "article_run": {
                "title": article_request.title,
                "source": source,
                "prompt_name": article_request.prompt_name,
                "search_query": query_text,
                "collection": article_request.collection,
                "retrieval_policy": article_request.retrieval_policy,
                "tenant_id": article_request.tenant_id,
                "source_tags": article_request.source_tags,
                "source_contains": article_request.source_contains,
                "exact_match_required": article_request.exact_match_required,
                "enable_corrective_rag": article_request.enable_corrective_rag,
                "prompt_chunk_ids": [item.chunk_id for item in article_search],
                "top_k": article_request.top_k,
                "related_doc_id": article_request.related_doc_id,
                "related_limit": article_request.related_limit,
                "use_small_model_distillation": article_request.use_small_model_distillation,
                "metadata": article_request.metadata,
                "extraction_reports": extraction_reports,
                "content_excerpt": article_request.content[:4000],
                "output_text": prompt_result.output_text,
                "warnings": warnings,
                "quality_state": quality_state,
                "related_articles": related_articles,
                "graph_assessment": graph_assessment.model_dump(mode="json") if hasattr(graph_assessment, "model_dump") else graph_assessment,
                "distillation": article_distillation.model_dump(mode="json") if hasattr(article_distillation, "model_dump") else article_distillation,
                "benchmark": article_benchmark.model_dump(mode="json") if hasattr(article_benchmark, "model_dump") else article_benchmark,
            },
            "runtime": {
                **runtime_payload,
            },
        },
    )
    return audit_path


def describe_flow(
    nodes: list[FlowNodeState],
    base_settings: Settings | None = None,
    article_collection: str | None = None,
    article_retrieval_policy: str | None = None,
) -> dict[str, Any]:
    """Return a human-readable summary of what the canvas config will do.
    Useful for the dashboard "explain this flow" feature.
    """
    configured_settings = settings_from_flow(
        nodes,
        base=copy.deepcopy(base_settings) if base_settings is not None else None,
    )
    settings = _runtime_settings_from_flow(nodes, base=base_settings)
    flow_mode = resolve_flow_mode(nodes)
    by_id = {n.id: n for n in nodes}
    provider_info = _resolve_effective_provider(settings=settings)
    qdrant = QdrantStore(settings)
    qdrant_available = qdrant.is_available()
    neo4j_available = Neo4jGraphStore(settings).is_available() and find_spec("neo4j") is not None
    is_article = flow_mode == "article-analysis"
    collection = (article_collection or "articles") if is_article else settings.qdrant_collection
    strategy = "auto" if is_article and "retriever" not in by_id else "vector-global" if is_article else "hybrid"
    if not settings.enable_external_retrieval:
        strategy = "in-memory"
    if settings.enable_graphrag:
        strategy = "graph-local" if is_article else "hybrid+graph"
    elif settings.issue_dense_only:
        strategy = "dense"
    elif settings.enable_cascade_retrieval and settings.qdrant_quantization_type != "none" and not is_article:
        strategy = "cascade"
    if is_article and strategy != "in-memory" and article_retrieval_policy not in {None, "", "auto"}:
        strategy = article_retrieval_policy

    blockers: list[str] = []
    embedding_model = "off"
    index: dict[str, Any] = {"status": "disabled"}
    if qdrant_available:
        if strategy != "sparse":
            try:
                embedding_model = EmbeddingService(settings).model_id()
            except EmbeddingError as exc:
                embedding_model = "unavailable"
                blockers.append(str(exc))
        index = qdrant.inspect_collection(
            collection, embedding_model if embedding_model not in {"off", "unavailable"} else None,
            "embedding_model" if is_article else "embedding_backend",
        )
        size = index.get("dimension")
        if strategy != "sparse" and size is not None and size != settings.embedding_dimension:
            blockers.append(
                f"A coleção '{collection}' usa {size} dimensões e o flow solicita "
                f"{settings.embedding_dimension}. Selecione um modelo compatível ou use outra coleção indexada."
            )
        elif index.get("compatible_model") is False:
            blockers.append(
                f"A coleção '{collection}' não contém vetores de '{embedding_model}'. "
                "Selecione o modelo do índice ou indexe em uma coleção separada."
            )
    mode = settings.knowledge_reranker if is_article else settings.issue_reranker if settings.enable_reranker else "off"
    reranker_model, reranker_warning = reranker_status(mode, settings.multilingual_reranker_model)
    ignored_nodes = [
        node.id
        for node in nodes
        if node.active and node.id in _SCENARIO_IGNORED_NODES.get(flow_mode, set())
    ]
    supported_runtime_nodes = [
        node.id
        for node in nodes
        if node.active and node.id not in _SCENARIO_IGNORED_NODES.get(flow_mode, set())
    ]
    warnings = _build_describe_warnings(
        nodes=nodes,
        flow_mode=flow_mode,
        settings=settings,
        configured_settings=configured_settings,
        ignored_nodes=ignored_nodes,
        provider_warning=provider_info["warning"],
        effective_provider=provider_info["provider"],
        qdrant_available=qdrant_available,
        neo4j_available=neo4j_available,
    )
    if index["status"] in {"missing", "empty", "unavailable"}:
        warnings.append(f"Coleção Qdrant '{collection}': {index['status']}. Sem recuperação de documentos nesse índice.")
    if reranker_warning:
        warnings.append(reranker_warning)
    reranker_node = by_id.get("reranker")
    if reranker_node and reranker_node.active and _normalise(reranker_node.selected_variant) in {"cohere", "cohere rerank"}:
        warnings.append("A configuração salva Cohere Rerank foi substituída pelo reranker heurístico.")
    return {
        "flow_mode": flow_mode,
        "provider": provider_info["provider"],
        "llm_model": provider_info["model"],
        "configured_provider": configured_settings.default_provider,
        "configured_llm_model": _llm_model_for_provider(
            configured_settings,
            configured_settings.default_provider,
        ),
        "embedding_model": embedding_model,
        "embedding_dimension": settings.embedding_dimension,
        "retrieval_strategy": strategy,
        "retrieval_collection": collection,
        "retrieval_index_status": index["status"],
        "retrieval_index_dimension": index.get("dimension"),
        "retrieval_index_points": index.get("points"),
        "reranker_model": reranker_model,
        "blockers": blockers,
        "retrieval": {
            "external": index["status"] == "ready" and not blockers,
            "graphrag": neo4j_available,
            "cascade": index["status"] == "ready" and not blockers and strategy == "cascade",
        },
        "agentic": {
            "planner": not is_article and settings.enable_langgraph and settings.enable_planner,
            "query_rewriter": not is_article and settings.enable_langgraph and settings.enable_query_rewriter,
            "reflection_memory": not is_article and settings.enable_langgraph and settings.enable_reflection_memory,
            "policy_loop": not is_article and settings.enable_langgraph and settings.enable_policy_loop,
            "temporal_graphrag": not is_article and settings.enable_temporal_graphrag,
        },
        "reranker": reranker_model != "off",
        "distiller": "off" if is_article else settings.distiller_mode,
        "planner_mode": settings.planner_mode,
        "query_rewriter_mode": settings.query_rewriter_mode,
        "reflection_mode": "query-notes",
        "policy_mode": settings.policy_mode,
        "temporal_graphrag_mode": "changelog",
        "confidentiality": settings.confidentiality_mode,
        "langgraph": settings.enable_langgraph,
        "monkeyocr": settings.enable_monkeyocr_pdf_parser,
        "dspy_active": (
            not is_article and "dspy" in by_id and by_id["dspy"].active
            and find_spec("dspy") is not None
            and provider_info["provider"] in {"openai", "gemini", "ollama"}
            and settings.golden_dataset_path.exists()
        ),
        "ragas_active": False,
        "supported_runtime_nodes": supported_runtime_nodes,
        "ignored_nodes": ignored_nodes,
        "warnings": warnings,
    }


def _llm_model_for_provider(settings: Settings, provider_name: str) -> str:
    lowered = (provider_name or "mock").lower()
    if lowered == "codex_cli":
        return settings.codex_cli_model or "CLI default"
    if lowered == "claude_code":
        return settings.claude_code_model or "CLI default"
    if lowered == "openai":
        return settings.openai_model
    if lowered == "gemini":
        return settings.gemini_model
    if lowered == "ollama":
        return settings.ollama_model
    if lowered == "ollm":
        return settings.ollm_model
    return settings.primary_model


def _resolve_effective_provider(settings: Settings) -> dict[str, str]:
    router = ProviderRouter(settings)
    configured_provider = settings.default_provider
    provider = router._get_provider(configured_provider)
    warning = ""
    if not provider.is_available():
        warning = (
            f"Provider '{configured_provider}' is not available in the current runtime; "
            "the flow will fall back to mock."
        )
        provider = MockProvider(settings.primary_model)
    return {
        "provider": provider.provider_name,
        "model": provider.model_name,
        "warning": warning,
    }


def _build_describe_warnings(
    *,
    nodes: list[FlowNodeState],
    flow_mode: str,
    settings: Settings,
    configured_settings: Settings,
    ignored_nodes: list[str],
    provider_warning: str,
    effective_provider: str,
    qdrant_available: bool,
    neo4j_available: bool,
) -> list[str]:
    warnings: list[str] = []
    by_id = {node.id: node for node in nodes}

    if provider_warning:
        warnings.append(provider_warning)

    if configured_settings.enable_external_retrieval and not qdrant_available:
        warnings.append(
            "External retrieval is configured in the canvas, but Qdrant is not available. "
            "The flow will use only in-memory evidence plus local policies."
        )

    if configured_settings.enable_graphrag and not neo4j_available:
        warnings.append(
            "GraphRAG is configured in the canvas, but Neo4j is not available. "
            "Related-issue graph traversal will be skipped."
        )

    if configured_settings.enable_monkeyocr_pdf_parser and flow_mode == "issue-validation":
        warnings.append(
            "MonkeyOCR is enabled in the flow. PDF parsing will try the local sidecar first and silently fall back if it is unavailable."
        )
    elif configured_settings.enable_monkeyocr_pdf_parser and flow_mode == "article-analysis":
        warnings.append(
            "MonkeyOCR does not affect text-only article-analysis in /run-flow. It is used for PDF attachments in issue-validation and for article PDF upload/ingest endpoints."
        )

    if ignored_nodes:
        warnings.append(
            "Some active nodes do not affect the selected /run-flow runtime: "
            + ", ".join(sorted(ignored_nodes))
            + "."
        )

    if not settings.enable_langgraph and any(
        settings_flag
        for settings_flag in (
            settings.enable_planner,
            settings.enable_query_rewriter,
            settings.enable_reflection_memory,
            settings.enable_policy_loop,
        )
    ):
        warnings.append(
            "Agentic nodes depend on LangGraph. Enable LangGraph in runtime settings for planner, rewriter, reflection and policy loop to execute."
        )

    if flow_mode == "article-analysis":
        warnings.append(
            "Article-analysis mode currently runs through PromptCatalog plus optional ArticleStore search. "
            "Issue-specific nodes such as normalizer, rules and audit are ignored."
        )

    dspy_active = by_id.get("dspy", FlowNodeState(id="dspy", active=False)).active
    if dspy_active:
        if flow_mode != "issue-validation":
            warnings.append(
                "DSPy + GEPA is wired only for issue-validation. In article-analysis mode, the DSPy node is skipped."
            )
        elif not settings.golden_dataset_path.exists():
            warnings.append(
                f"DSPy + GEPA needs a golden dataset, but '{settings.golden_dataset_path}' does not exist."
            )
        elif _normalise(effective_provider) not in {"openai", "gemini", "ollama"}:
            warnings.append(
                "DSPy + GEPA requires an OpenAI, Gemini or Ollama runtime provider. "
                f"Current effective provider: {effective_provider}."
            )
        elif find_spec("dspy") is None:
            warnings.append("DSPy não instalado. Instale o extra [optimization] para usar GEPA.")

    try:
        prompt_catalog = PromptCatalog(settings.prompts_dir)
        if not prompt_catalog.list_prompts():
            warnings.append(
                f"No prompts were found in '{settings.prompts_dir}'. Prompt-driven runs such as article_analysis will fail."
            )
    except Exception as exc:
        warnings.append(f"Prompt catalog could not be read from '{settings.prompts_dir}': {exc}")

    unique_warnings: list[str] = []
    seen: set[str] = set()
    for warning in warnings:
        if warning in seen:
            continue
        seen.add(warning)
        unique_warnings.append(warning)
    return unique_warnings
