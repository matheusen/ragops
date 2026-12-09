"""knowledge_jobs.py
Fila de ingestão em segundo plano para a base de conhecimento.

Ingerir um livro (OCR, embeddings, Qdrant, Neo4j) leva minutos. Fazer isso dentro
da requisição HTTP travava a API e estourava o timeout do proxy do dashboard (que
então reenviava o upload para outro backend). Aqui o upload só salva o arquivo e
devolve um job; um worker processa os arquivos em série e o dashboard consulta o status.

Os jobs ficam em memória: um restart da API perde o histórico (os arquivos salvos
continuam em KNOWLEDGE_DIR e podem ser reindexados).
"""
from __future__ import annotations

import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from ragops.shared.models import ArticleIngestResponse, KnowledgeUploadJob

if TYPE_CHECKING:
    from ragops.core.config import Settings

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class KnowledgeJobManager:
    def __init__(self, *, max_jobs: int = 200) -> None:
        # Um worker: livros são processados em série para não disputar CPU/GPU/Ollama.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="knowledge-ingest")
        self._jobs: dict[str, KnowledgeUploadJob] = {}
        self._lock = threading.Lock()
        self._max_jobs = max_jobs

    def submit(
        self,
        settings: "Settings",
        files: list[tuple[Path, str]],
        collection: str,
        replaces: dict[str, str] | None = None,
    ) -> KnowledgeUploadJob:
        """Enfileira a ingestão. `replaces` (nome do arquivo -> doc_id antigo) remove a versão
        anterior quando a reindexação gera outro doc_id (documentos antigos tinham o hash do caminho)."""
        job = KnowledgeUploadJob(
            job_id=uuid.uuid4().hex[:12],
            status="queued",
            collection=collection,
            files=[path.name for path, _ in files],
            total=len(files),
            created_at=_now(),
            updated_at=_now(),
        )
        with self._lock:
            self._jobs[job.job_id] = job
            self._trim()
        self._executor.submit(self._run, job.job_id, settings, files, collection, replaces or {})
        return job.model_copy(deep=True)

    def get(self, job_id: str) -> KnowledgeUploadJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.model_copy(deep=True) if job else None

    def list(self, limit: int = 50) -> list[KnowledgeUploadJob]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda job: job.created_at, reverse=True)[:limit]
            return [job.model_copy(deep=True) for job in jobs]

    def _update(self, job_id: str, **changes: object) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            for key, value in changes.items():
                setattr(job, key, value)
            job.updated_at = _now()

    def _append_result(self, job_id: str, result: ArticleIngestResponse) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.results.append(result)
            job.completed += 1
            job.updated_at = _now()

    def _run(
        self,
        job_id: str,
        settings: "Settings",
        files: list[tuple[Path, str]],
        collection: str,
        replaces: dict[str, str],
    ) -> None:
        from ragops.knowledge.store import ArticleStore

        self._update(job_id, status="running")
        try:
            store = ArticleStore(settings=settings)
            for path, title in files:
                self._update(job_id, current_file=path.name)
                try:
                    result = store.ingest(paths=[str(path)], titles=[title], collection=collection)[0]
                    old_doc_id = replaces.get(path.name)
                    if result.ok and old_doc_id and result.doc_id != old_doc_id:
                        store.delete_document(old_doc_id, collections=[collection])
                except Exception as exc:  # um arquivo ruim não derruba os outros
                    logger.exception("Falha ao ingerir %s", path)
                    result = ArticleIngestResponse(
                        doc_id="",
                        title=title,
                        path=str(path),
                        collection=collection,
                        chunks_indexed=0,
                        ok=False,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                self._append_result(job_id, result)
            with self._lock:
                job = self._jobs.get(job_id)
                failed = [item for item in job.results if not item.ok] if job else []
            self._update(
                job_id,
                status="error" if failed and len(failed) == len(files) else "done",
                current_file=None,
                error=failed[0].error if failed and len(failed) == len(files) else None,
            )
        except Exception as exc:
            logger.exception("Job de ingestão %s falhou", job_id)
            self._update(job_id, status="error", error=f"{type(exc).__name__}: {exc}", current_file=None)

    def _trim(self) -> None:
        if len(self._jobs) <= self._max_jobs:
            return
        finished = sorted(
            (job for job in self._jobs.values() if job.status in {"done", "error"}),
            key=lambda job: job.updated_at,
        )
        for job in finished[: len(self._jobs) - self._max_jobs]:
            self._jobs.pop(job.job_id, None)


_MANAGER: KnowledgeJobManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_job_manager() -> KnowledgeJobManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = KnowledgeJobManager()
        return _MANAGER
