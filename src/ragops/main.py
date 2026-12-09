from __future__ import annotations

import hmac
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from ragops.api.routes import router
from ragops.core.config import get_settings
from ragops.infra.embeddings import EmbeddingError

settings = get_settings()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    from ragops.roadmap.linkedin_scheduler import load_crons_from_db

    load_crons_from_db()
    yield


app = FastAPI(
    lifespan=_lifespan,
    title=settings.app_name,
    version="1.0.0",
    description=(
        "## RAG Ops\n\n"
        "Duas frentes na mesma API:\n\n"
        "- **Base de conhecimento** (livros e artigos): ingestão de PDFs, busca híbrida, perguntas com "
        "citações, leitor com trechos conectados entre livros e mindmap.\n"
        "- **Validação orientada a evidências** (caso de referência: issues do Jira, via conector opcional): pipeline orientado a evidências com recuperação vetorial (Qdrant), "
        "grafo (Neo4j), reranking e um juiz LLM para classificar bugs e avaliar prontidão.\n\n"
        "### Providers suportados\n"
        "| Provider | Requer API key | Funciona em CONFIDENTIALITY_MODE |\n"
        "|----------|---------------|----------------------------------|\n"
        "| `mock`   | Não           | ✅ Sim                           |\n"
        "| `ollama` | Não           | ✅ Sim                           |\n"
        "| `ollm`   | Não           | ✅ Sim                           |\n"
        "| `openai` | Sim           | ⛔ Não (a menos que ALLOW_THIRD_PARTY_LLM=true) |\n"
        "| `gemini` | Sim (Vertex)  | ⛔ Não (a menos que ALLOW_THIRD_PARTY_LLM=true) |\n\n"
        "### Links úteis\n"
        "- [Repositório](https://github.com/matheusen/ragflow)\n"
        "- [Dashboard Next.js](http://localhost:3000)\n"
    ),
    contact={"name": "Matheus", "url": "https://github.com/matheusen/ragflow"},
    license_info={"name": "MIT"},
    openapi_tags=[
        {
            "name": "core",
            "description": "Saúde e estado da aplicação.",
        },
        {
            "name": "validation",
            "description": "Validação de issues via LangGraph + LLM. Aceita issue em JSON, pasta de artefatos ou issue key do Jira.",
        },
        {
            "name": "jira",
            "description": "Integração com a API do Jira: busca, indexação e validação direta por issue key.",
        },
        {
            "name": "indexing",
            "description": "Indexação de artefatos no Qdrant para recuperação vetorial.",
        },
        {
            "name": "prompts",
            "description": "Catálogo de prompts em disco (.md). Listagem e execução ad-hoc.",
        },
        {
            "name": "evaluation",
            "description": "Avaliação de qualidade: golden dataset, comparação de cenários e replay de auditorias salvas.",
        },
        {
            "name": "knowledge",
            "description": "Base de conhecimento: upload, busca, perguntas, leitor, conexões entre livros e mindmap.",
        },
        {
            "name": "articles",
            "description": "API de artigos por coleção (ingestão, busca, benchmark e relacionados).",
        },
    ],
)


async def _require_api_token(request: Request, call_next):
    """Se API_AUTH_TOKEN estiver definido, exige X-API-Key (ou Authorization: Bearer) nas rotas da API.

    O dashboard envia o token pelo proxy server-side (BACKEND_API_TOKEN), sem expô-lo ao navegador.
    """
    token = settings.api_auth_token
    path = request.url.path
    if (
        token
        and request.method != "OPTIONS"
        and path.startswith(settings.api_prefix)
        and path != f"{settings.api_prefix}/health"
    ):
        provided = request.headers.get("x-api-key", "")
        authorization = request.headers.get("authorization", "")
        if not provided and authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip()
        if not hmac.compare_digest(provided.encode(), token.encode()):
            return JSONResponse(status_code=401, content={"detail": "Token da API ausente ou inválido."})
    return await call_next(request)


# Ordem importa: o último middleware adicionado é o mais externo. CORS fica por fora
# para que até as respostas 401 tenham os cabeçalhos CORS.
app.add_middleware(BaseHTTPMiddleware, dispatch=_require_api_token)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(router, prefix=settings.api_prefix)


@app.exception_handler(EmbeddingError)
async def _embedding_error_handler(_request: Request, exc: EmbeddingError) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": f"Serviço de embeddings indisponível: {exc}"},
    )
