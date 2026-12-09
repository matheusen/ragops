# RAG Ops

Duas aplicações sobre a mesma API FastAPI e o mesmo dashboard Next.js:

- **Base de conhecimento**: você envia livros e artigos (PDF, TXT, MD) e pode buscar em todos de uma vez ou fazer perguntas com citações. Cada trecho abre o PDF na página certa, com as passagens do mesmo assunto **no próprio livro e nos outros** ao lado, e o mapa mostra como os livros se ligam. Guia: [docs/knowledge-base.md](docs/knowledge-base.md).
- **Validação orientada a evidências** (caso de referência: issues do Jira, via conector opcional): um pipeline orientado a evidências (regras, recuperação vetorial, grafo e um juiz LLM) classifica bugs e avalia prontidão. Referência: [docs/validation-and-infrastructure.md](docs/validation-and-infrastructure.md).

Os provedores de LLM disponíveis são Ollama (local), OpenAI e Gemini. O modo confidencial vem ligado por padrão e não envia nada para terceiros sem liberação explícita no `.env`.

## Subir para desenvolvimento

No Windows, execute **`iniciar-app.bat`** na raiz do projeto (duplo clique).
Ele instala ferramentas ausentes via winget (Node.js LTS, uv, Docker Desktop e Ollama),
prepara Python 3.12 e `.venv`, instala dependências Python/npm e os CLIs Codex/Claude,
cria os arquivos de configuração ausentes e inicia Qdrant, MongoDB, Ollama, API e dashboard.
O `bge-m3` é baixado automaticamente se necessário. MinIO é opcional; Neo4j inicia quando
`ENABLE_GRAPHRAG=true`. Os arquivos `.env` existentes são preservados.

Uma instalação nova usa Qdrant e embeddings locais, com Codex CLI como LLM padrão.
O Codex/Claude envia os trechos recuperados para a nuvem. O primeiro login é manual:
`codex login` e, para usar Claude, `claude auth login`.
O Windows precisa ter winget; a instalação do Docker pode pedir elevação, configuração inicial
e reinicialização. Nesse caso, conclua a etapa indicada e execute o `.bat` novamente.

Opções: `iniciar-app.bat -NoBrowser`, `iniciar-app.bat -ApiPort 8004 -DashboardPort 3001`
ou `iniciar-app.bat -DryRun` (simulação sem alterações).
Os processos iniciam em segundo plano, com logs em `tmp/runtime`.

Requisitos: Python 3.12+, Node.js 20+, Docker e [Ollama](https://ollama.com).

```powershell
# 1. Infraestrutura mínima da base de conhecimento (Qdrant + MinIO opcional)
docker compose up -d qdrant minio minio-init

# 2. Modelo de embeddings multilíngue (PT/EN), local
ollama pull bge-m3
# Se der "pull access denied ... ai/bge-m3", o Docker Model Runner está na porta 11434 no lugar do Ollama.
# Desative-o em Docker Desktop > Settings > AI (ou troque a porta) ou aponte o comando para o Ollama real:
#   $env:OLLAMA_HOST = "127.0.0.1:11435"; ollama serve   (e, noutro terminal, o mesmo OLLAMA_HOST + ollama pull bge-m3)
# e defina OLLAMA_BASE_URL=http://localhost:11435 no .env. O iniciar-app.bat já faz isso sozinho.

# 3. API
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,storage]"
copy .env.example .env        # ajuste QDRANT_URL, EMBEDDING_PROVIDER=ollama, OLLAMA_MODEL...
.\.venv\Scripts\python.exe -m uvicorn ragops.main:app --reload --port 8000

# 4. Dashboard (outro terminal)
cd dashboard
copy .env.example .env.local  # BACKEND_URL aponta para a API
npm install
npm run dev                   # http://localhost:3000
```

Se as portas 8000/3000 estiverem ocupadas, suba a API em outra porta (ex.: `--port 8004`), defina `BACKEND_URL=http://localhost:8004` em `dashboard/.env.local` e rode o dashboard com `npm run dev -- --port 3001`. O navegador sempre fala com a API pelo proxy do Next, então não há CORS para configurar.

Swagger: `http://localhost:8000/docs`. Mais comandos (testes, reindexação, Docker, smoke tests): [docs/commands.md](docs/commands.md).

### Conversar com a base via Codex CLI ou Claude Code CLI

Os provedores `codex_cli` e `claude_code` usam o login dos CLIs instalados na máquina do backend
(`codex login` / `claude auth login`). Selecione o provedor em Biblioteca → Perguntar ou em Settings.
Eles enviam o contexto recuperado para a nuvem e exigem `ALLOW_THIRD_PARTY_LLM=true` no modo confidencial.
Os embeddings continuam independentes (por exemplo, `ollama:bge-m3`).

Configure `DEFAULT_PROVIDER=codex_cli`, `CODEX_CLI_MODEL` (modelo habilitado na sua conta),
`CLAUDE_CODE_MODEL=sonnet` e `CLI_TIMEOUT_SECONDS=300` no `.env` e reinicie a API.
`CODEX_CLI_COMMAND` e `CLAUDE_CODE_COMMAND` aceitam o caminho do executável caso não esteja no PATH.
Cada chamada usa uma sessão temporária em uma pasta isolada; o contexto passa por stdin.
Codex usa sandbox somente leitura com shell, patches e busca web desativados; Claude usa ferramentas,
hooks e MCP desativados. Falhas de login, timeout e respostas vazias são exibidas como erros.

## Avaliar a recuperação no Flow

O **Flow** mostra o modelo de embedding, a dimensão, a coleção e o reranker
previstos. Ao executar, a API bloqueia buscas densas incompatíveis com o
índice. O reranker multilíngue usa `BAAI/bge-reranker-v2-m3` por padrão e
requer o extra `.[rerank]`. É possível escolher o modelo com
`MULTILINGUAL_RERANKER_MODEL` e ativá-lo na Biblioteca com `KNOWLEDGE_RERANKER=multilingual`.

Para comparar busca lexical, densa e híbrida usando as perguntas anotadas sobre
os artigos de tablatura já indexados na coleção `books`, execute:

```powershell
.\.venv\Scripts\python.exe scripts/benchmark_rag.py data/eval_datasets/guitar_retrieval.pilot.json
```

Passe `--neural` para incluir o reranker multilíngue. Cada cenário informa
acerto de documento e página, MRR, latência p95 e o reranker realmente usado.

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
├── src/ragops/        # backend (pacote Python)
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
