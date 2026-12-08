# Comandos do dia a dia

Todos os comandos rodam no PowerShell, a partir da raiz do repositório, salvo indicação.

## 1. Ambiente Python

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,storage]"
copy .env.example .env

# extras conforme o uso (providers, OCR, reranker, avaliação, GraphRAG...)
.\.venv\Scripts\python.exe -m pip install -e ".[providers,retrieval,rerank,parsing,ocr,eval,graphrag,dev,storage]"
```

## 2. Infraestrutura (Docker)

```powershell
# mínimo da base de conhecimento: Qdrant (+ MinIO para cópia dos PDFs, opcional)
docker compose up -d qdrant minio minio-init

# outros serviços, conforme o uso
docker compose up -d neo4j      # ENABLE_GRAPHRAG=true
docker compose up -d mongodb    # configurações/flows do dashboard, roadmaps, LinkedIn
docker compose up -d ollama     # só se não houver Ollama instalado na máquina (porta 11434)
docker compose --profile gpu up -d --build monkeyocr   # PDFs complexos, requer GPU NVIDIA

docker compose down             # para tudo
docker compose down -v          # para e APAGA os dados dos volumes (irreversível)
```

Antes de subir tudo com `docker compose up -d`, confira se as portas 11434 (Ollama) e 27017 (MongoDB) já não estão em uso por outra instalação.

## 3. Modelos locais (Ollama)

```powershell
ollama pull bge-m3      # embeddings multilíngues (EMBEDDING_PROVIDER=ollama)
ollama pull qwen3:8b    # respostas (OLLAMA_MODEL=qwen3:8b), ou outro modelo de sua escolha
```

## 4. API (FastAPI)

```powershell
.\.venv\Scripts\python.exe -m uvicorn jira_issue_rag.main:app --reload --port 8000
```

- Swagger: `http://localhost:8000/docs` · Redoc: `http://localhost:8000/redoc`
- Porta ocupada? Use outra (`--port 8004`) e aponte o dashboard para ela com `BACKEND_URL`.

## 5. Dashboard (Next.js)

```powershell
cd dashboard
copy .env.example .env.local   # BACKEND_URL=http://localhost:8000 (ou a porta da API)
npm install
npm run dev                    # http://localhost:3000  (outra porta: npm run dev -- --port 3001)
```

## 6. Base de conhecimento

```powershell
# reindexar depois de trocar o modelo de embeddings ou atualizar a limpeza/chunking
.\.venv\Scripts\python.exe scripts\reindex_knowledge.py --dry-run
.\.venv\Scripts\python.exe scripts\reindex_knowledge.py --only-stale
.\.venv\Scripts\python.exe scripts\reindex_knowledge.py            # tudo

# busca e conexões direto na API
curl.exe "http://localhost:8000/api/v1/knowledge/search?q=replication%20failover"
curl.exe "http://localhost:8000/api/v1/knowledge/bridges"
```

## 7. Testes

```powershell
.\.venv\Scripts\python.exe -m pytest -q          # unitários (sem serviços externos)

# integração contra um Qdrant descartável (apaga as coleções books/articles dele)
docker run -d --rm --name ragops-test-qdrant -p 127.0.0.1:6399:6333 qdrant/qdrant:v1.13.6
$env:RAGOPS_TEST_QDRANT_URL="http://127.0.0.1:6399"
.\.venv\Scripts\python.exe -m pytest tests/integration -q
docker stop ragops-test-qdrant
```

## 8. Smoke test da validação de issues

```powershell
curl.exe -i -sS -X POST "http://localhost:8000/api/v1/validate/upload" `
  -F "issue_key=PAY-1421" `
  -F "summary=upload test" `
  -F "description=test" `
  -F "issue_type=Bug" `
  -F "provider=mock" `
  -F "files=@examples/input/PAY-1421/payment_logs.txt"
```

## 9. Outros

```powershell
# scraper de artigos (ver scripts/article_scraper/README.md)
python scripts/article_scraper/kafka_consumer.py --from-beginning
python scripts/article_scraper/batch_download.py --unpaywall-email <seu-email>

# tradução local para o artigo/IEEE
docker run -d -p 5000:5000 libretranslate/libretranslate --load-only en,pt
```
