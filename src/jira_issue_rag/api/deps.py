"""Dependências e helpers compartilhados pelos routers da API."""
from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING, Any

from fastapi import Depends, HTTPException

from jira_issue_rag.core.config import (
    MONGODB_DB_NAME as _MONGO_DB,
)
from jira_issue_rag.core.config import (
    MongoClient as _MongoClient,
)
from jira_issue_rag.core.config import (
    Settings,
    get_settings,
)
from jira_issue_rag.core.config import (
    _resolve_mongodb_uri as _mongo_uri,
)
from jira_issue_rag.knowledge.store import ArticleStore
from jira_issue_rag.shared.models import ArticleSearchResult
from jira_issue_rag.validation.workflow import ValidationWorkflow

if TYPE_CHECKING:
    from jira_issue_rag.roadmap.graph import RoadmapGraphService


# ── Serviços injetados nas rotas ────────────────────────────────────────────

def get_article_store(settings: Settings = Depends(get_settings)) -> ArticleStore:
    return ArticleStore(settings=settings)


def get_workflow(settings: Settings = Depends(get_settings)) -> ValidationWorkflow:
    return ValidationWorkflow(settings=settings)


def _roadmap_graph() -> "RoadmapGraphService | None":
    """Serviço Neo4j do grafo de roadmaps, ou None se não configurado."""
    from jira_issue_rag.roadmap.graph import RoadmapGraphService

    s = get_settings()
    if not s.neo4j_url or not s.neo4j_password:
        return None
    try:
        return RoadmapGraphService(
            url=s.neo4j_url,
            user=s.neo4j_user,
            password=s.neo4j_password,
            database=s.neo4j_database,
        )
    except Exception:
        return None


# ── MongoDB (roadmaps, chats, posts e crons do LinkedIn) ────────────────────

_ROADMAPS_COL = "roadmaps"
_CHATS_COL = "roadmap_chats"
_POSTS_COL = "linkedin_posts"
_CRONS_COL = "linkedin_crons"


@lru_cache(maxsize=4)
def _mongo_client(uri: str) -> Any:
    # Um cliente por URI, reaproveitado: o MongoClient já mantém um pool de conexões.
    return _MongoClient(uri, serverSelectionTimeoutMS=3000)


def mongo_collection(name: str) -> Any:
    uri = _mongo_uri()
    if not uri or _MongoClient is None:
        raise HTTPException(status_code=503, detail="MongoDB não disponível")
    return _mongo_client(uri)[_MONGO_DB][name]


def _roadmap_col() -> Any:
    return mongo_collection(_ROADMAPS_COL)


def _chats_col() -> Any:
    return mongo_collection(_CHATS_COL)


def _posts_col() -> Any:
    return mongo_collection(_POSTS_COL)


def _crons_col() -> Any:
    return mongo_collection(_CRONS_COL)


def _strip_mongo_id(doc: dict) -> dict:
    doc.pop("_id", None)
    return doc


def _strip_json(raw: str) -> str:
    """Remove a cerca ```json … ``` que alguns LLMs colocam em volta do JSON."""
    clean = raw.strip()
    if clean.startswith("```"):
        lines = clean.split("\n")
        clean = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
    return clean


# ── Base de conhecimento ────────────────────────────────────────────────────

_KNOWLEDGE_SUFFIXES = {".pdf", ".txt", ".md"}


def _format_knowledge_context(
    results: list[ArticleSearchResult],
    max_chars_per_chunk: int = 1800,
    continuations: dict[str, str] | None = None,
) -> str:
    """Contexto numerado para o LLM: [n] Título — Seção — p. X, seguido do trecho limpo.

    `continuations` (chunk_id -> início do trecho seguinte) entra logo depois do trecho,
    marcado como continuação, para o LLM não ver a explicação cortada no meio."""
    parts: list[str] = []
    for index, result in enumerate(results, start=1):
        header = [result.title or "Documento"]
        if result.section_title:
            header.append(result.section_title)
        pages = result.page_span or (str(result.page_number) if result.page_number else None)
        if pages:
            header.append(f"p. {pages}")
        body = ArticleStore.clean_chunk_text(result.content)
        if len(body) > max_chars_per_chunk:
            body = body[:max_chars_per_chunk].rsplit(" ", 1)[0] + " […]"
        follow = (continuations or {}).get(result.chunk_id)
        if follow:
            body = f"{body}\n(continuação no livro) {follow}"
        parts.append(f"[{index}] {' — '.join(header)}\n{body}")
    return "\n\n---\n\n".join(parts)
