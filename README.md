# RAG Ops

Duas aplicações sobre a mesma API FastAPI e o mesmo dashboard Next.js:

- **Base de conhecimento**: você envia livros e artigos (PDF, TXT, MD) e pode buscar em todos de uma vez ou fazer perguntas com citações. Cada trecho abre o PDF na página certa, com as passagens do mesmo assunto **no próprio livro e nos outros** ao lado, e o mapa mostra como os livros se ligam. Guia: [docs/knowledge-base.md](docs/knowledge-base.md).
- **Validação de issues do Jira**: um pipeline orientado a evidências (regras, recuperação vetorial, grafo e um juiz LLM) classifica bugs e avalia prontidão. Referência: [docs/validation-and-infrastructure.md](docs/validation-and-infrastructure.md).

Os provedores de LLM disponíveis são Ollama (local), OpenAI e Gemini. O modo confidencial vem ligado por padrão e não envia nada para terceiros sem liberação explícita no `.env`.

## Subir para desenvolvimento

Requisitos: Python 3.12+, Node.js 20+, Docker e [Ollama](https://ollama.com).

```powershell
# 1. Infraestrutura mínima da base de conhecimento (Qdrant + MinIO opcional)
docker compose up -d qdrant minio minio-init

# 2. Modelo de embeddings multilíngue (PT/EN), local
ollama pull bge-m3

# 3. API
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,storage]"
copy .env.example .env        # ajuste QDRANT_URL, EMBEDDING_PROVIDER=ollama, OLLAMA_MODEL...
.\.venv\Scripts\python.exe -m uvicorn jira_issue_rag.main:app --reload --port 8000

# 4. Dashboard (outro terminal)
cd dashboard
copy .env.example .env.local  # BACKEND_URL aponta para a API
npm install
npm run dev                   # http://localhost:3000
```

Se as portas 8000/3000 estiverem ocupadas, suba a API em outra porta (ex.: `--port 8004`), defina `BACKEND_URL=http://localhost:8004` em `dashboard/.env.local` e rode o dashboard com `npm run dev -- --port 3001`. O navegador sempre fala com a API pelo proxy do Next, então não há CORS para configurar.

Swagger: `http://localhost:8000/docs`. Mais comandos (testes, reindexação, Docker, smoke tests): [docs/commands.md](docs/commands.md).

## Onde ficam as coisas no dashboard

| Página | Para quê |
| --- | --- |
| `/knowledge` (Biblioteca) | buscar e perguntar em todos os livros; estante com os documentos |
| `/knowledge/<doc>` (Leitor) | PDF na página certa + conexões do trecho (no mesmo livro e nos outros) + "lado a lado" |
| `/mindmap` (Mapa de conexões) | livros ligados pelo conteúdo; clique numa ligação para ver os trechos em comum |
| `/ingest` (Adicionar livros) | upload com indexação em segundo plano |
| `/run`, `/results`, `/flow` … | validação de issues |

## Estrutura do repositório

```text
ragops/
├── src/jira_issue_rag/        # backend (pacote Python)
│   ├── main.py                # app FastAPI: middlewares, lifespan, handlers
│   ├── api/
│   │   ├── deps.py            # dependências compartilhadas (stores, workflow, MongoDB)
│   │   └── routes/            # um router por domínio (knowledge, validation, roadmap, ...)
│   ├── core/config.py         # Settings (.env + overrides do dashboard no MongoDB)
│   ├── shared/models.py       # modelos Pydantic da API
│   ├── providers/             # LLMs: mock, ollama, ollm, openai, gemini
│   ├── infra/                 # embeddings, MinIO, rerank, auditoria, catálogo de prompts
│   ├── knowledge/             # base de conhecimento
│   │   ├── store.py           #   fachada ArticleStore (compõe os módulos abaixo)
│   │   ├── extraction.py      #   texto e imagens de PDFs (pypdf, Docling, OCR, MonkeyOCR)
│   │   ├── text_processing.py #   limpeza de páginas, títulos, bibliografia, tópicos
│   │   ├── chunking.py        #   trechos por seção, atravessando páginas
│   │   ├── ingestion.py       #   arquivo → trechos → embeddings → Qdrant (+ Neo4j)
│   │   ├── retrieval.py       #   busca híbrida, rerank, corrective RAG
│   │   ├── linking.py         #   conexões entre trechos e livros (leitor e mapa)
│   │   ├── graph.py           #   tópicos e seções do mapa
│   │   ├── qdrant_backend.py / neo4j_backend.py / evaluation.py / jobs.py
│   ├── validation/            # pipeline de issues (workflow, LangGraph, regras, Qdrant, Neo4j)
│   ├── evaluation/            # golden set, comparação, DSPy
│   ├── flows/                 # execução dos flows do dashboard
│   └── roadmap/               # grafo de roadmaps e agendamento de posts
├── dashboard/                 # Next.js (App Router)
│   ├── app/                   # páginas; app/api/backend é o proxy para a API
│   ├── components/knowledge/  # biblioteca e leitor
│   └── lib/knowledge.ts       # tipos e chamadas da base de conhecimento
├── prompts/                   # prompts em Markdown (system + template)
├── scripts/                   # reindexação, migrações, scraper de artigos, scripts de ambiente
├── tests/                     # unitários; tests/integration roda contra um Qdrant descartável
├── docs/                      # documentação (índice em docs/README.md)
├── examples/                  # issues de exemplo e golden dataset
├── data/                      # auditoria, checkpoints, relatórios (gerados em runtime)
└── docker-compose.yml         # Qdrant, Neo4j, MongoDB, Ollama, MinIO, MonkeyOCR
```

## Testes

```powershell
.\.venv\Scripts\python.exe -m pytest -q                      # unitários, sem serviços externos
docker run -d --rm --name ragops-test-qdrant -p 127.0.0.1:6399:6333 qdrant/qdrant:v1.13.6
$env:RAGOPS_TEST_QDRANT_URL="http://127.0.0.1:6399"
.\.venv\Scripts\python.exe -m pytest tests/integration -q    # apaga as coleções books/articles desse Qdrant
```

## Documentação

Índice completo em [docs/README.md](docs/README.md).
