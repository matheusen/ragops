"""Base de conhecimento (livros e artigos): upload, busca, perguntas, mindmap e PDFs."""
from __future__ import annotations

import hashlib
import math
import re
import unicodedata
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from ragops.api.deps import (
    _KNOWLEDGE_SUFFIXES,
    _format_knowledge_context,
    get_article_store,
    get_workflow,
)
from ragops.core.config import PROJECT_ROOT, Settings, get_settings
from ragops.knowledge.jobs import get_job_manager
from ragops.knowledge.store import ArticleStore, KnowledgeBackendUnavailable
from ragops.shared.models import (
    ArticleIngestResponse,
    ArticleSearchResult,
    DocumentConnectionsResponse,
    KnowledgeAskRequest,
    KnowledgeAskResponse,
    KnowledgeBridgesResponse,
    KnowledgeChunkResult,
    KnowledgeDocNode,
    KnowledgeDocumentDetail,
    KnowledgeGraphResponse,
    KnowledgeSearchResponse,
    KnowledgeUploadJob,
    PdfChunkItem,
    PdfChunksResponse,
    PdfPresignedResponse,
    PromptExecutionRequest,
    RelatedPassagesResponse,
)
from ragops.validation.workflow import ValidationWorkflow

router = APIRouter()


def _safe_upload_name(filename: str | None) -> str:
    """Nome de arquivo seguro: sem diretórios (../, C:\\), sem caracteres estranhos."""
    name = Path((filename or "").replace("\\", "/")).name
    name = unicodedata.normalize("NFKC", name)
    name = re.sub(r"[^\w.\- ()\[\]]+", "_", name).strip(" ._")
    stem, dot, suffix = name.rpartition(".")
    if not dot:
        stem, suffix = name, ""
    stem = (stem or "file")[:150]
    return f"{stem}.{suffix.lower()}" if suffix else stem


def _sha1_file(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _resolve_knowledge_collection(collection: str | None, settings: Settings) -> str:
    name = (collection or settings.knowledge_upload_collection or "books").strip()
    allowed = settings.knowledge_collections()
    if name not in allowed:
        raise HTTPException(status_code=400, detail=f"Coleção inválida: {name!r}. Use uma de: {', '.join(allowed)}.")
    return name


def _store_knowledge_uploads(files: list[UploadFile], settings: Settings) -> list[tuple[Path, str]]:
    """Salva uploads em KNOWLEDGE_DIR com nome seguro.

    O mesmo arquivo reenviado reaproveita o que já existe; um arquivo diferente com
    o mesmo nome ganha sufixo com o hash (antes sobrescrevia em silêncio).
    """
    knowledge_dir = Path(settings.knowledge_dir)
    knowledge_dir.mkdir(parents=True, exist_ok=True)
    root = knowledge_dir.resolve()
    max_bytes = max(1, int(settings.knowledge_max_upload_mb)) * 1024 * 1024
    saved: list[tuple[Path, str]] = []
    for upload in files:
        name = _safe_upload_name(upload.filename)
        suffix = Path(name).suffix.lower()
        if suffix not in _KNOWLEDGE_SUFFIXES:
            raise HTTPException(status_code=400, detail=f"Tipo não suportado: {name}. Envie .pdf, .txt ou .md.")
        tmp = knowledge_dir / f".upload-{uuid.uuid4().hex}{suffix}"
        size = 0
        digest = hashlib.sha1()
        try:
            with tmp.open("wb") as handle:
                while chunk := upload.file.read(1 << 20):
                    size += len(chunk)
                    if size > max_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail=f"{name} passa de {settings.knowledge_max_upload_mb} MB (KNOWLEDGE_MAX_UPLOAD_MB).",
                        )
                    digest.update(chunk)
                    handle.write(chunk)
            content_hash = digest.hexdigest()
            dest = knowledge_dir / name
            if dest.exists() and _sha1_file(dest) != content_hash:
                dest = knowledge_dir / f"{Path(name).stem}-{content_hash[:8]}{suffix}"
            if dest.resolve().parent != root:
                raise HTTPException(status_code=400, detail="Nome de arquivo inválido.")
            if dest.exists():
                tmp.unlink(missing_ok=True)
            else:
                tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
        saved.append((dest, ArticleStore._document_title(dest)))
    return saved


def _knowledge_chunk_result(result: ArticleSearchResult) -> KnowledgeChunkResult:
    return KnowledgeChunkResult(
        title=result.title or "",
        doc_id=result.doc_id or "",
        page_number=result.page_number,
        section_title=result.section_title,
        content=result.content,
        score=result.score,
        chunk_index=result.chunk_index,
        chunk_kind=result.chunk_kind or "text",
        image_path=result.image_path,
        topics=result.topics or [],
        minio_key=result.minio_key,
        chunk_id=result.chunk_id,
        page_span=result.page_span,
        collection=result.collection,
    )


_WEAK_RELATIVE_SCORE = 0.45


def _drop_weak(results: list[ArticleSearchResult], keep_at_least: int = 3) -> list[ArticleSearchResult]:
    """Tira do contexto do LLM trechos com relevância muito abaixo da melhor (< 45% do topo).

    A busca sempre devolve top_k itens; quando só um assunto é relevante, o fim da lista é
    ruído de outros livros, e ruído no contexto piora a resposta."""
    if not results:
        return results
    floor = results[0].score * _WEAK_RELATIVE_SCORE
    strong = [r for r in results if r.score >= floor]
    return strong if len(strong) >= keep_at_least else results[:keep_at_least]


def _diversify_by_document(results: list[ArticleSearchResult], top_k: int) -> list[ArticleSearchResult]:
    """Limita quantos trechos de um mesmo documento entram no contexto quando outros também são relevantes.

    Sem isso, o livro com mais páginas sobre o assunto ocupa todo o contexto e a resposta
    ignora o que os outros livros dizem. A ordem por relevância é mantida."""
    if len({r.doc_id for r in results}) <= 1:
        return results[:top_k]
    cap = max(2, math.ceil(top_k * 0.4))
    picked: list[ArticleSearchResult] = []
    overflow: list[ArticleSearchResult] = []
    per_doc: dict[str, int] = {}
    for result in results:
        if len(picked) >= top_k:
            break
        if per_doc.get(result.doc_id, 0) < cap:
            per_doc[result.doc_id] = per_doc.get(result.doc_id, 0) + 1
            picked.append(result)
        else:
            overflow.append(result)
    # Sem outros documentos suficientes: completa com o que sobrou, na ordem original.
    for result in overflow:
        if len(picked) >= top_k:
            break
        picked.append(result)
    order = {id(r): i for i, r in enumerate(results)}
    return sorted(picked, key=lambda r: order[id(r)])


@router.post(
    "/knowledge/upload",
    response_model=list[ArticleIngestResponse],
    tags=["knowledge"],
    summary="Upload de livros/PDFs para a base de conhecimento (síncrono)",
    description=(
        "Recebe arquivos via multipart/form-data, salva em `KNOWLEDGE_DIR` com nome seguro e ingere "
        "na coleção indicada (padrão `books`). Espera a ingestão terminar — para livros grandes use "
        "`POST /knowledge/upload-jobs`, que processa em segundo plano."
    ),
)
def upload_knowledge_files(
    files: list[UploadFile] = File(...),
    collection: str | None = Form(default=None),
    store: ArticleStore = Depends(get_article_store),
    settings: Settings = Depends(get_settings),
) -> list[ArticleIngestResponse]:
    target = _resolve_knowledge_collection(collection, settings)
    saved = _store_knowledge_uploads(files, settings)
    return store.ingest(
        paths=[str(path) for path, _ in saved],
        titles=[title for _, title in saved],
        collection=target,
    )


@router.post(
    "/knowledge/upload-jobs",
    response_model=KnowledgeUploadJob,
    tags=["knowledge"],
    summary="Upload de livros/PDFs com ingestão em segundo plano",
    description=(
        "Salva os arquivos e devolve um job na hora. A ingestão (extração, OCR, embeddings, Qdrant, Neo4j) "
        "roda em um worker, um arquivo por vez. Consulte `GET /knowledge/upload-jobs/{job_id}`."
    ),
)
def create_knowledge_upload_job(
    files: list[UploadFile] = File(...),
    collection: str | None = Form(default=None),
    settings: Settings = Depends(get_settings),
) -> KnowledgeUploadJob:
    target = _resolve_knowledge_collection(collection, settings)
    saved = _store_knowledge_uploads(files, settings)
    return get_job_manager().submit(settings, saved, target)


@router.get(
    "/knowledge/upload-jobs",
    response_model=list[KnowledgeUploadJob],
    tags=["knowledge"],
    summary="Jobs de ingestão recentes",
)
def list_knowledge_upload_jobs(limit: int = Query(default=50, ge=1, le=200)) -> list[KnowledgeUploadJob]:
    return get_job_manager().list(limit=limit)


@router.get(
    "/knowledge/upload-jobs/{job_id}",
    response_model=KnowledgeUploadJob,
    tags=["knowledge"],
    summary="Status de um job de ingestão",
)
def get_knowledge_upload_job(job_id: str) -> KnowledgeUploadJob:
    job = get_job_manager().get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job não encontrado (a API pode ter sido reiniciada).")
    return job


@router.delete(
    "/knowledge/documents/{doc_id}",
    tags=["knowledge"],
    summary="Remover um documento da base de conhecimento",
    description="Apaga os chunks do documento em todas as coleções da base, o grafo no Neo4j e as imagens extraídas.",
)
def delete_knowledge_document(
    doc_id: str,
    store: ArticleStore = Depends(get_article_store),
) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", doc_id):
        raise HTTPException(status_code=400, detail="doc_id inválido")
    if not store._qdrant_available():
        raise HTTPException(status_code=503, detail="Qdrant indisponível")
    deleted = store.delete_document(doc_id)
    return {"doc_id": doc_id, "points_deleted": deleted}


@router.post(
    "/knowledge/documents/{doc_id}/reindex",
    response_model=KnowledgeUploadJob,
    tags=["knowledge"],
    summary="Reindexar um documento já existente (em segundo plano)",
    description=(
        "Reabre o arquivo original (`source_path`) e ingere de novo, substituindo a versão anterior. "
        "Use depois de ligar a descrição de imagens (`ENABLE_IMAGE_DESCRIPTION`) ou de trocar o modelo de "
        "embeddings. Devolve um job; consulte `GET /knowledge/upload-jobs/{job_id}`."
    ),
)
def reindex_knowledge_document(
    doc_id: str,
    store: ArticleStore = Depends(get_article_store),
    settings: Settings = Depends(get_settings),
) -> KnowledgeUploadJob:
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", doc_id):
        raise HTTPException(status_code=400, detail="doc_id inválido")
    if not store._qdrant_available():
        raise HTTPException(status_code=503, detail="Qdrant indisponível")
    found = store.find_document(doc_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Documento não encontrado na base.")
    collection, payload = found
    source_path = str(payload.get("source_path") or "")
    path = Path(source_path) if source_path else None
    if path is not None and not path.is_absolute():
        path = PROJECT_ROOT / path
    if path is None or not path.is_file():
        raise HTTPException(
            status_code=409,
            detail="O arquivo original não está mais no disco: reenvie o documento pela página de ingestão.",
        )
    title = str(payload.get("title") or path.stem)
    return get_job_manager().submit(settings, [(path, title)], collection, replaces={path.name: doc_id})


@router.get(
    "/knowledge/graph",
    response_model=KnowledgeGraphResponse,
    tags=["knowledge"],
    summary="Grafo da base de conhecimento (mindmap)",
    description=(
        "Documentos indexados com até ~12 tópicos relevantes (TF-IDF), seções (capítulos ou faixas de páginas), "
        "arestas de similaridade entre documentos (vizinhos mais próximos) e clusters de tópicos. "
        "Lê só metadados do Qdrant e fica em cache até a próxima ingestão."
    ),
)
def knowledge_graph(
    store: ArticleStore = Depends(get_article_store),
) -> KnowledgeGraphResponse:
    try:
        return store.knowledge_graph()
    except KnowledgeBackendUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:  # Qdrant fora do ar no meio da leitura: erro explícito, não grafo parcial
        raise HTTPException(status_code=503, detail=f"Falha ao ler a base no Qdrant: {exc}") from exc


@router.get(
    "/pdf/{doc_id}/url",
    response_model=PdfPresignedResponse,
    tags=["knowledge"],
    summary="URL assinada para download do PDF original",
    description=(
        "Gera uma presigned URL temporária (padrão: 1 hora) para o PDF armazenado no MinIO. "
        "O frontend pode acrescentar `#page=N` para navegar ao ponto exato do chunk."
    ),
)
def pdf_presigned_url(
    doc_id: str,
    page: int | None = Query(default=None, description="Página destino — adicionada como fragment #page=N na URL"),
    expires: int = Query(default=3600, ge=60, le=86400),
    settings: Settings = Depends(get_settings),
    article_store: ArticleStore = Depends(get_article_store),
):
    from ragops.infra.minio_store import MinioStore
    minio = MinioStore(settings)

    # Procura o documento em todas as coleções da base (articles, books, ...)
    found = article_store.find_document(doc_id)
    minio_key = (found[1].get("minio_key") if found else None) or None

    if not minio_key:
        raise HTTPException(status_code=404, detail=f"PDF não encontrado no MinIO para doc_id={doc_id}")

    url = minio.pdf_url_at_page(minio_key, page=page, expires_seconds=expires)
    if not url:
        raise HTTPException(status_code=503, detail="MinIO indisponível")

    return PdfPresignedResponse(doc_id=doc_id, minio_key=minio_key, url=url, expires_seconds=expires)


@router.get(
    "/pdf/{doc_id}/chunks",
    response_model=PdfChunksResponse,
    tags=["knowledge"],
    summary="Lista chunks de um documento com número de página e URL do PDF",
    description=(
        "Retorna todos os chunks indexados para um documento, com `page_number`, preview de conteúdo "
        "e URL assinada apontando diretamente para a página exata no PDF original no MinIO. "
        "Sem `collection`, procura o documento em todas as coleções da base."
    ),
)
def pdf_chunks(
    doc_id: str,
    collection: str | None = Query(default=None),
    settings: Settings = Depends(get_settings),
    article_store: ArticleStore = Depends(get_article_store),
):
    from ragops.infra.minio_store import MinioStore
    minio = MinioStore(settings)

    chunks: list[PdfChunkItem] = []
    title = doc_id
    minio_key: str | None = None

    if not settings.qdrant_url:
        raise HTTPException(status_code=503, detail="Qdrant não configurado")

    if not collection:
        found = article_store.find_document(doc_id)
        if not found:
            raise HTTPException(status_code=404, detail=f"Documento não encontrado: {doc_id}")
        collection = found[0]

    try:
        offset = None
        while True:
            body: dict = {
                "filter": {"must": [{"key": "doc_id", "match": {"value": doc_id}}]},
                "limit": 250,
                "with_payload": True,
            }
            if offset:
                body["offset"] = offset
            resp = article_store._qdrant("POST", f"/collections/{collection}/points/scroll", json_body=body)
            result = (resp or {}).get("result", {})
            pts = result.get("points", [])
            next_offset = result.get("next_page_offset")
            for pt in pts:
                p = pt.get("payload", {})
                if not minio_key and p.get("minio_key"):
                    minio_key = p["minio_key"]
                if p.get("title"):
                    title = p["title"]
                page_num = p.get("page_number")
                chunks.append(PdfChunkItem(
                    chunk_id=pt.get("id", ""),
                    chunk_index=int(p.get("chunk_index", 0)),
                    chunk_kind=p.get("chunk_kind", "text"),
                    page_number=page_num,
                    section_title=p.get("section_title"),
                    content_preview=ArticleStore.clean_chunk_text(p.get("content", "") or "")[:200],
                    pdf_url=None,
                ))
            if not next_offset:
                break
            offset = next_offset
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    chunks.sort(key=lambda c: c.chunk_index)

    if minio_key:
        for c in chunks:
            c.pdf_url = minio.pdf_url_at_page(minio_key, page=c.page_number)

    return PdfChunksResponse(doc_id=doc_id, title=title, minio_key=minio_key, chunks=chunks)


@router.get(
    "/knowledge/image",
    tags=["knowledge"],
    summary="Servir imagem extraída de PDF",
    description=(
        "Retorna o arquivo de imagem salvo em `KNOWLEDGE_DIR/images/` dado o caminho "
        "armazenado no campo `image_path` do chunk Qdrant."
    ),
)
def serve_knowledge_image(
    path: str = Query(..., description="Caminho do arquivo de imagem (campo image_path do chunk)"),
    settings: Settings = Depends(get_settings),
) -> FileResponse:
    images_root = (Path(settings.knowledge_dir) / "images").resolve()
    image_path = Path(path).resolve()
    # Segurança primeiro: fora da pasta de imagens é 403 (sem revelar se o arquivo existe)
    if images_root not in image_path.parents:
        raise HTTPException(status_code=403, detail="Acesso negado: caminho fora da pasta de imagens da base.")
    suffix = image_path.suffix.lower()
    media_type_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
    if suffix not in media_type_map:
        raise HTTPException(status_code=403, detail="Tipo de arquivo não permitido.")
    if not image_path.is_file():
        raise HTTPException(status_code=404, detail="Imagem não encontrada.")
    return FileResponse(str(image_path), media_type=media_type_map[suffix])


@router.get(
    "/knowledge/images/{doc_id}",
    tags=["knowledge"],
    summary="Listar imagens de um documento",
    description="Retorna a lista de imagens extraídas e salvas para um `doc_id` específico.",
)
def list_knowledge_images(doc_id: str, settings: Settings = Depends(get_settings)) -> list[dict]:
    from urllib.parse import quote

    if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", doc_id):
        raise HTTPException(status_code=400, detail="doc_id inválido")
    images_dir = Path(settings.knowledge_dir) / "images" / doc_id
    if not images_dir.is_dir():
        return []
    _IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
    return [
        {
            "filename": f.name,
            "path": str(f),
            "size_bytes": f.stat().st_size,
            "url": f"{settings.api_prefix}/knowledge/image?path={quote(str(f))}",
        }
        for f in sorted(images_dir.iterdir())
        if f.suffix.lower() in _IMG_EXT
    ]


@router.get(
    "/knowledge/search",
    response_model=KnowledgeSearchResponse,
    tags=["knowledge"],
    summary="Buscar chunks na base de conhecimento",
    description=(
        "Busca híbrida (vetor denso + esparso com IDF, fundidos por RRF) em todas as coleções da base "
        "(`KNOWLEDGE_COLLECTIONS`, padrão `articles,books`), com reranking. Coleções vazias são puladas."
    ),
)
def knowledge_search(
    q: str = Query(..., description="Consulta de busca ou pergunta"),
    top_k: int = Query(default=12, ge=1, le=50),
    doc_id: list[str] = Query(default=[], description="Restringe a busca a estes documentos (repita o parâmetro)."),
    store: ArticleStore = Depends(get_article_store),
) -> KnowledgeSearchResponse:
    results = store.search_knowledge(query=q, top_k=top_k, doc_ids=doc_id or None)
    return KnowledgeSearchResponse(query=q, results=[_knowledge_chunk_result(r) for r in results])


_KNOWLEDGE_NOT_FOUND = "Esta informação não está disponível na base de conhecimento."


@router.post(
    "/knowledge/ask",
    response_model=KnowledgeAskResponse,
    tags=["knowledge"],
    summary="Perguntar à base de conhecimento (RAG)",
    description=(
        "Busca os trechos mais relevantes e usa um LLM para responder citando as fontes como [n], "
        "onde n é a posição na lista `sources`. O contexto é diversificado entre livros (no máximo "
        "~40% dos trechos de um mesmo documento quando há outros relevantes) e os primeiros trechos "
        "levam o início do trecho seguinte. `doc_ids` restringe a pergunta a documentos específicos. "
        "Sem trechos, responde que a informação não está na base sem chamar o LLM. Erros do LLM voltam como HTTP 502."
    ),
)
def knowledge_ask(
    request: KnowledgeAskRequest,
    store: ArticleStore = Depends(get_article_store),
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> KnowledgeAskResponse:
    candidates = store.search_knowledge(
        query=request.query, top_k=min(50, request.top_k * 2), doc_ids=request.doc_ids or None,
    )
    results = _diversify_by_document(_drop_weak(candidates), request.top_k)
    sources = [_knowledge_chunk_result(r) for r in results]
    if not results:
        return KnowledgeAskResponse(
            query=request.query,
            answer=_KNOWLEDGE_NOT_FOUND,
            sources=[],
            provider=request.provider,
            model="",
        )

    try:
        exec_result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="knowledge_ask",
                content=_format_knowledge_context(results, continuations=store.neighbor_context(results)),
                provider=request.provider,
                title=request.query,
            )
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Falha ao consultar o LLM ({request.provider}): {type(exc).__name__}: {exc}",
        ) from exc

    answer = (exec_result.output_text or "").strip()
    if not answer:
        raise HTTPException(status_code=502, detail=f"O LLM ({exec_result.provider}) devolveu uma resposta vazia.")
    return KnowledgeAskResponse(
        query=request.query,
        answer=answer,
        sources=sources,
        provider=exec_result.provider,
        model=exec_result.model,
        documents_consulted=len({r.doc_id for r in results}),
    )


# ── Leitor e conexões entre livros ───────────────────────────────────────────

_DOC_ID = re.compile(r"[A-Za-z0-9_-]{4,64}")
_CHUNK_ID = re.compile(r"[0-9a-fA-F-]{32,36}")
_MEDIA_TYPES = {".pdf": "application/pdf", ".txt": "text/plain; charset=utf-8", ".md": "text/markdown; charset=utf-8"}


def _require_qdrant(store: ArticleStore) -> None:
    if not store._qdrant_available():
        raise HTTPException(
            status_code=503,
            detail="Qdrant indisponível: configure QDRANT_URL (e ALLOW_EXTERNAL_VECTOR_STORE=true em CONFIDENTIALITY_MODE).",
        )


def _check_doc_id(doc_id: str) -> None:
    if not _DOC_ID.fullmatch(doc_id):
        raise HTTPException(status_code=400, detail="doc_id inválido")


def _check_chunk_id(chunk_id: str) -> None:
    if not _CHUNK_ID.fullmatch(chunk_id):
        raise HTTPException(status_code=400, detail="chunk_id inválido")


@router.get(
    "/knowledge/documents",
    response_model=list[KnowledgeDocNode],
    tags=["knowledge"],
    summary="Livros e artigos da base (biblioteca)",
    description="Documentos indexados com tópicos, seções, nº de páginas e `has_file` (o original abre no leitor).",
)
def list_knowledge_documents(store: ArticleStore = Depends(get_article_store)) -> list[KnowledgeDocNode]:
    _require_qdrant(store)
    try:
        nodes = store.knowledge_graph().nodes
    except KnowledgeBackendUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return sorted(nodes, key=lambda n: n.title.lower())


@router.get(
    "/knowledge/documents/{doc_id}",
    response_model=KnowledgeDocumentDetail,
    tags=["knowledge"],
    summary="Documento para o leitor: seções e trechos na ordem",
)
def get_knowledge_document(doc_id: str, store: ArticleStore = Depends(get_article_store)) -> KnowledgeDocumentDetail:
    _check_doc_id(doc_id)
    _require_qdrant(store)
    detail = store.document_detail(doc_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"Documento não encontrado: {doc_id}")
    return detail


@router.get(
    "/knowledge/documents/{doc_id}/file",
    tags=["knowledge"],
    summary="Arquivo original (PDF/TXT/MD) para abrir no navegador",
    description=(
        "Serve o original pela própria API: do disco (`source_path`) ou, se não estiver lá, do MinIO. "
        "Funciona sem MinIO e pelo proxy do dashboard (mesma origem). Suporta Range, então o visualizador "
        "de PDF do navegador abre livros grandes sem baixar tudo. Use `#page=N` na URL para abrir numa página."
    ),
    response_class=FileResponse,
)
def get_knowledge_document_file(doc_id: str, store: ArticleStore = Depends(get_article_store)):
    _check_doc_id(doc_id)
    _require_qdrant(store)
    resolved = store.resolve_document_file(doc_id)
    if resolved is None:
        raise HTTPException(status_code=404, detail=f"Documento não encontrado: {doc_id}")
    local, minio_key, payload = resolved
    filename = Path(payload.get("source_path") or minio_key or f"{doc_id}.pdf").name
    headers = {"Cache-Control": "private, max-age=3600"}
    if local is not None:
        return FileResponse(
            local,
            media_type=_MEDIA_TYPES.get(local.suffix.lower(), "application/octet-stream"),
            filename=filename,
            content_disposition_type="inline",
            headers=headers,
        )
    if minio_key:
        stream = store.minio.open_object(minio_key)
        if stream is not None:
            suffix = Path(minio_key).suffix.lower()
            return StreamingResponse(
                stream,
                media_type=_MEDIA_TYPES.get(suffix, "application/pdf"),
                headers={**headers, "Content-Disposition": f'inline; filename="{filename}"'},
            )
    raise HTTPException(
        status_code=404,
        detail="O arquivo original não está mais no disco (KNOWLEDGE_DIR) nem no MinIO. Reenvie o documento.",
    )


@router.get(
    "/knowledge/documents/{doc_id}/connections",
    response_model=DocumentConnectionsResponse,
    tags=["knowledge"],
    summary="Livros conectados a este (e onde o próprio livro retoma o assunto)",
    description=(
        "Amostra até `sample` trechos do documento, procura trechos parecidos (vetor denso, mesmo modelo de "
        "embedding) nos outros documentos e agrega por documento: força, nº de trechos conectados e as melhores "
        "pontes trecho↔trecho (com páginas). `internal` lista partes distantes do mesmo livro sobre o mesmo assunto."
    ),
)
def get_document_connections(
    doc_id: str,
    sample: int = Query(default=40, ge=4, le=120),
    max_documents: int = Query(default=10, ge=1, le=50),
    store: ArticleStore = Depends(get_article_store),
) -> DocumentConnectionsResponse:
    _check_doc_id(doc_id)
    _require_qdrant(store)
    result = store.document_connections(doc_id, sample=sample, max_documents=max_documents)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Documento não encontrado: {doc_id}")
    return result


@router.get(
    "/knowledge/chunks/{chunk_id}/related",
    response_model=RelatedPassagesResponse,
    tags=["knowledge"],
    summary="Trechos relacionados a um trecho: no mesmo livro, nos outros e referências internas",
    description=(
        "Devolve o trecho completo, os vizinhos (anterior/próximo), referências explícitas do texto resolvidas "
        "(\"ver Capítulo 5\", \"Figura 3.2\"), trechos parecidos em outras partes do mesmo livro e trechos "
        "parecidos em outros livros (no máximo 2 por livro). Cada trecho traz página e termos em comum."
    ),
)
def get_related_passages(
    chunk_id: str,
    limit: int = Query(default=6, ge=1, le=20),
    store: ArticleStore = Depends(get_article_store),
) -> RelatedPassagesResponse:
    _check_chunk_id(chunk_id)
    _require_qdrant(store)
    result = store.related_passages(chunk_id, limit=limit)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Trecho não encontrado: {chunk_id}")
    return result


@router.get(
    "/knowledge/bridges",
    response_model=KnowledgeBridgesResponse,
    tags=["knowledge"],
    summary="Conexões semânticas entre todos os documentos (arestas do mindmap)",
    description=(
        "Para cada par de documentos, a força da conexão e até 3 pontes trecho↔trecho. Diferente das arestas "
        "de `/knowledge/graph` (palavras-chave em comum), estas vêm dos vetores: ligam livros sobre o mesmo "
        "assunto mesmo em idiomas diferentes (com um modelo multilíngue como o bge-m3). Fica em cache até a próxima ingestão."
    ),
)
def get_knowledge_bridges(
    max_neighbors: int = Query(default=4, ge=1, le=12),
    store: ArticleStore = Depends(get_article_store),
) -> KnowledgeBridgesResponse:
    _require_qdrant(store)
    try:
        return store.library_bridges(max_neighbors=max_neighbors)
    except KnowledgeBackendUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
