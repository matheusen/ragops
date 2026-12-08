"""Artigos: análise de upload, ingestão, busca, benchmark e relacionados (API legada por coleção)."""
from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from jira_issue_rag.api.deps import (
    _KNOWLEDGE_SUFFIXES,
    get_article_store,
    get_workflow,
)
from jira_issue_rag.core.config import Settings, get_settings
from jira_issue_rag.flows.runner import (
    _build_article_runtime_payload,
    build_article_collection_title,
    build_article_prompt_packet,
    build_article_search_query,
    write_article_analysis_audit,
)
from jira_issue_rag.knowledge.store import ArticleStore
from jira_issue_rag.shared.models import (
    ArticleBenchmarkRequest,
    ArticleBenchmarkResponse,
    ArticleIngestRequest,
    ArticleIngestResponse,
    ArticlePromptUploadResponse,
    ArticleRelatedRequest,
    ArticleRetrievalEvaluationRequest,
    ArticleRetrievalEvaluationResponse,
    ArticleSearchRequest,
    ArticleSearchResult,
    PromptExecutionRequest,
)
from jira_issue_rag.validation.workflow import ValidationWorkflow

router = APIRouter()


@router.post(
    "/articles/analyze-upload",
    response_model=ArticlePromptUploadResponse,
    tags=["articles"],
    summary="Analisar artigo(s) enviados",
    description=(
        "Recebe um ou mais arquivos via multipart/form-data, extrai o texto e executa um prompt textual "
        "de análise de artigo. Ideal para PDFs, TXTs ou notas técnicas que não devem passar pelo pipeline de issue."
    ),
)
def analyze_article_upload(
    title: str | None = Form(None),
    provider: str | None = Form(None),
    prompt_name: str = Form("article_analysis"),
    search_query: str | None = Form(None),
    files: list[UploadFile] = File(...),
    workflow: ValidationWorkflow = Depends(get_workflow),
    store: ArticleStore = Depends(get_article_store),
    settings: Settings = Depends(get_settings),
) -> ArticlePromptUploadResponse:
    from types import SimpleNamespace

    tmpdir = tempfile.mkdtemp(prefix="ragflow_article_")
    try:
        saved_paths: list[Path] = []
        saved_names: list[str] = []
        source_documents: list[dict[str, object]] = []
        extraction_reports: list[dict[str, object]] = []
        for upload in files:
            fname = upload.filename or "file"
            dest = Path(tmpdir) / fname
            with dest.open("wb") as fh:
                shutil.copyfileobj(upload.file, fh)
            saved_paths.append(dest)
            saved_names.append(fname)
            extracted, extraction_report = store._extract_text_with_report(dest)
            extraction_reports.append(extraction_report)
            extracted = extracted.strip()
            if extracted:
                source_documents.append(
                    {
                        "file_name": fname,
                        "title": Path(fname).stem.replace("_", " ").replace("-", " ").strip(),
                        "text": extracted,
                        "char_count": len(extracted),
                    }
                )

        combined_text = "\n\n".join(str(doc["text"]) for doc in source_documents).strip()
        effective_title = build_article_collection_title(saved_names, title)
        ingest_titles = [effective_title] if len(saved_paths) == 1 else [path.stem.replace("_", " ").replace("-", " ").title() for path in saved_paths]
        ingest_results = store.ingest(
            paths=[str(path) for path in saved_paths],
            titles=ingest_titles,
            collection="articles",
        )
        upload_started = time.perf_counter()
        query_text = build_article_search_query(search_query, saved_names, effective_title)
        graph_assessment = store.assess_graph_usefulness(query_text) if query_text else None
        timings_ms: dict[str, float] = {}
        warnings: list[str] = []
        for result in ingest_results:
            warnings.extend(getattr(result, "warnings", []) or [])
            if getattr(result, "error", None):
                warnings.append(f"Ingest warning for {result.path}: {result.error}")
        missing_extractions = len(saved_names) - len(source_documents)
        if missing_extractions > 0:
            warnings.append(
                f"{missing_extractions} file(s) were uploaded but did not produce extracted text for the article corpus."
            )
        search_started = time.perf_counter()
        retrieval_top_k = min(max(6, len(saved_names) // 6), 10)
        article_search = store.search(query=query_text, top_k=retrieval_top_k) if query_text else []
        timings_ms["search"] = round((time.perf_counter() - search_started) * 1000, 2)
        if any(item.retrieval_mode == "corrective" for item in article_search):
            warnings.append("Corrective retrieval was triggered for this article query.")
        if query_text and store.retrieval_requires_human_review(query_text, article_search):
            warnings.append("Retrieval quality remained weak after routing; human review is recommended.")

        prompt_content = build_article_prompt_packet(
            title=effective_title,
            raw_content=combined_text,
            source_documents=source_documents,
            article_search=article_search,
            article_distillation=None,
        )

        prompt_started = time.perf_counter()
        try:
            prompt_execution = workflow.execute_prompt(
                PromptExecutionRequest(
                    prompt_name=prompt_name,
                    content=prompt_content,
                    provider=provider,
                    title=effective_title,
                    metadata={
                        "source_files": saved_names,
                        "source_path": str(saved_paths[0]) if len(saved_paths) == 1 else "",
                        "source_document_count": len(source_documents),
                        "source_documents": [
                            {
                                "file_name": str(doc["file_name"]),
                                "title": str(doc["title"]),
                                "char_count": int(doc["char_count"]),
                            }
                            for doc in source_documents
                        ],
                        "extraction_reports": extraction_reports,
                    },
                )
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        timings_ms["prompt"] = round((time.perf_counter() - prompt_started) * 1000, 2)
        timings_ms["total"] = round((time.perf_counter() - upload_started) * 1000, 2)
        runtime_payload = _build_article_runtime_payload(
            article_store=store,
            query_text=query_text,
            article_search=article_search,
            article_request=SimpleNamespace(
                title=effective_title,
                content=combined_text,
                metadata={
                    "source": str(saved_paths[0]) if len(saved_paths) == 1 else ", ".join(saved_names),
                    "source_files": saved_names,
                    "source_document_count": len(source_documents),
                    "source_documents": [
                        {
                            "file_name": str(doc["file_name"]),
                            "title": str(doc["title"]),
                            "char_count": int(doc["char_count"]),
                        }
                        for doc in source_documents
                    ],
                    "extraction_reports": extraction_reports,
                },
                prompt_name=prompt_name,
                collection="articles",
                retrieval_policy="auto",
                tenant_id=None,
                source_tags=[],
                source_contains=None,
                exact_match_required=False,
                enable_corrective_rag=True,
                top_k=retrieval_top_k,
                related_doc_id=None,
                related_limit=5,
                use_small_model_distillation=False,
            ),
            graph_assessment=graph_assessment,
            article_distillation=None,
            article_benchmark=None,
            prompt_result=prompt_execution,
            timings_ms=timings_ms,
            warnings=warnings,
            execution_path="run-upload",
        )

        audit_path = write_article_analysis_audit(
            settings=settings,
            article_request=SimpleNamespace(
                title=effective_title,
                content=combined_text,
                metadata={
                    "source": str(saved_paths[0]) if len(saved_paths) == 1 else ", ".join(saved_names),
                    "source_files": saved_names,
                    "source_document_count": len(source_documents),
                    "source_documents": [
                        {
                            "file_name": str(doc["file_name"]),
                            "title": str(doc["title"]),
                            "char_count": int(doc["char_count"]),
                            "excerpt": str(doc["text"])[:1600],
                        }
                        for doc in source_documents
                    ],
                    "extraction_reports": extraction_reports,
                },
                prompt_name=prompt_name,
                top_k=retrieval_top_k,
                related_doc_id=None,
                related_limit=5,
                collection="articles",
                retrieval_policy="auto",
                tenant_id=None,
                source_tags=[],
                source_contains=None,
                exact_match_required=False,
                enable_corrective_rag=True,
                use_small_model_distillation=False,
            ),
            prompt_result=prompt_execution,
            article_search=article_search,
            related_articles=[],
            query_text=query_text,
            warnings=warnings,
            runtime_summary={
                "flow_mode": "article-analysis",
                "execution_path": "run-upload",
                "configured_provider": provider or settings.default_provider,
                "configured_llm_model": prompt_execution.model,
                "embedding_model": (
                    settings.gemini_embedding_model
                    if (provider or settings.default_provider).lower() == "gemini"
                    else settings.openai_embedding_model
                ),
                "retrieval": {
                    "external": store._qdrant_available(),
                    "graphrag": False,
                    "cascade": False,
                },
                "agentic": {
                    "planner": False,
                    "query_rewriter": False,
                    "reflection_memory": False,
                    "policy_loop": False,
                    "temporal_graphrag": False,
                },
                "reranker": False,
                "distiller": "simple",
                "planner_mode": settings.planner_mode,
                "query_rewriter_mode": settings.query_rewriter_mode,
                "reflection_mode": settings.reflection_mode,
                "policy_mode": settings.policy_mode,
                "temporal_graphrag_mode": settings.temporal_graphrag_mode,
                "confidentiality": settings.confidentiality_mode,
                "langgraph": False,
                "monkeyocr": settings.enable_monkeyocr_pdf_parser,
                "dspy_active": False,
                "ragas_active": False,
                "supported_runtime_nodes": [
                    "article-upload",
                    "prompt-catalog",
                    *([ "article-search" ] if article_search else []),
                    *([ "qdrant" ] if store._qdrant_available() else []),
                ],
                "ignored_nodes": [],
                "warnings": [],
                **runtime_payload,
            },
            graph_assessment=graph_assessment,
        )
        audit_file = Path(audit_path)
        result_id = f"{audit_file.parent.name}__{audit_file.stem}"
        return ArticlePromptUploadResponse(
            title=effective_title,
            source_files=saved_names,
            prompt_execution=prompt_execution,
            article_search=article_search,
            result_id=result_id,
            runtime=runtime_payload,
            warnings=warnings,
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@router.post(
    "/articles/ingest",
    response_model=list[ArticleIngestResponse],
    tags=["articles"],
    summary="Ingerir artigos (PDFs / TXTs)",
    description=(
        "Processa uma lista de arquivos PDF ou texto plano: extrai texto, divide em chunks, "
        "gera embeddings e indexa no Qdrant.\n\n"
        "Se `ENABLE_GRAPHRAG=true`, cria nós `(:Article)` e `(:Topic)` no Neo4j e "
        "recalcula arestas `SHARES_TOPIC` entre artigos com 2+ tópicos em comum.\n\n"
        "**Exemplo mínimo:**\n"
        "```json\n"
        '{\"paths\": [\"/data/artigos/transformer_review.pdf\", \"/data/artigos/rag_survey.pdf\"]}\n'
        "```"
    ),
)
def ingest_articles(
    request: ArticleIngestRequest,
    store: ArticleStore = Depends(get_article_store),
    settings: Settings = Depends(get_settings),
) -> list[ArticleIngestResponse]:
    # Esta rota lê caminhos do servidor: só aceita .pdf/.txt/.md e, se configurado,
    # apenas dentro de ARTICLE_INGEST_ALLOWED_ROOTS (evita ler .env, chaves etc.).
    allowed_roots = settings.article_ingest_allowed_roots()
    for raw_path in request.paths:
        candidate = Path(raw_path)
        if candidate.suffix.lower() not in _KNOWLEDGE_SUFFIXES:
            raise HTTPException(status_code=400, detail=f"Tipo não suportado: {raw_path}. Use .pdf, .txt ou .md.")
        if allowed_roots:
            resolved = candidate.resolve()
            if not any(resolved == root or root in resolved.parents for root in allowed_roots):
                raise HTTPException(status_code=403, detail=f"Caminho fora de ARTICLE_INGEST_ALLOWED_ROOTS: {raw_path}")
    return store.ingest(
        paths=request.paths,
        titles=request.titles,
        collection=request.collection,
        tenant_id=request.tenant_id,
        source_tags=request.source_tags,
        source_type=request.source_type,
    )


@router.post(
    "/articles/search",
    response_model=list[ArticleSearchResult],
    tags=["articles"],
    summary="Buscar nos artigos (semântica híbrida)",
    description=(
        "Busca em todos os artigos indexados combinando BM25 esparso + embeddings densos "
        "com Reciprocal Rank Fusion. Retorna os chunks mais relevantes com doc_id, título, "
        "trecho de texto e tópicos extraídos.\n\n"
        "Use o resultado como contexto para `POST /run-flow` passando os `content` dos chunks "
        "no campo `description` da issue."
    ),
)
def search_articles(
    request: ArticleSearchRequest,
    store: ArticleStore = Depends(get_article_store),
) -> list[ArticleSearchResult]:
    return store.search(
        query=request.query,
        top_k=request.top_k,
        collection=request.collection,
        retrieval_policy=request.retrieval_policy,
        tenant_id=request.tenant_id,
        source_tags=request.source_tags,
        source_contains=request.source_contains,
        exact_match_required=request.exact_match_required,
        enable_corrective_rag=request.enable_corrective_rag,
    )


@router.post(
    "/articles/benchmark",
    response_model=ArticleBenchmarkResponse,
    tags=["articles"],
    summary="Comparar modos de retrieval para artigos",
    description=(
        "Executa um benchmark operacional leve entre modos de retrieval para a query enviada. "
        "Retorna a recomendação do graph gate, tempos aproximados e os top docs por cenário "
        "para ajudar a decidir quando vale usar GraphRAG em vez de retrieval vetorial simples."
    ),
)
def benchmark_articles(
    request: ArticleBenchmarkRequest,
    store: ArticleStore = Depends(get_article_store),
) -> ArticleBenchmarkResponse:
    return store.benchmark_query_modes(
        query=request.query,
        top_k=request.top_k,
        collection=request.collection,
        tenant_id=request.tenant_id,
        source_tags=request.source_tags,
        source_contains=request.source_contains,
        exact_match_required=request.exact_match_required,
        enable_corrective_rag=request.enable_corrective_rag,
    )


@router.post(
    "/articles/evaluate",
    response_model=ArticleRetrievalEvaluationResponse,
    tags=["articles"],
    summary="Avaliar retrieval de artigos com dataset rotulado",
    description=(
        "Executa um benchmark reproduzível de retrieval para artigos a partir de um dataset JSON. "
        "Cada exemplo pode anotar documento esperado, página, tipo de chunk e termos obrigatórios."
    ),
)
def evaluate_articles(
    request: ArticleRetrievalEvaluationRequest,
    store: ArticleStore = Depends(get_article_store),
) -> ArticleRetrievalEvaluationResponse:
    return store.evaluate_retrieval(
        dataset_path=request.dataset_path,
        examples=request.examples,
    )


@router.post(
    "/articles/related/{doc_id}",
    response_model=list[dict],
    tags=["articles"],
    summary="Artigos relacionados por tópico",
    description=(
        "Retorna artigos com assuntos correlacionados ao `doc_id` informado.\n\n"
        "Com **Neo4j ativo**: navega arestas `SHARES_TOPIC` pesadas pelo número de tópicos em comum.\n\n"
        "Sem Neo4j: similaridade vetorial entre chunks (fallback Qdrant).\n\n"
        "O `doc_id` é retornado na resposta de `/articles/ingest` e n `/articles/search`."
    ),
)
def related_articles(
    doc_id: str,
    request: ArticleRelatedRequest,
    store: ArticleStore = Depends(get_article_store),
) -> list[dict]:
    return store.related_articles(
        doc_id=doc_id,
        limit=request.limit,
        tenant_id=request.tenant_id,
        collection=request.collection,
    )
