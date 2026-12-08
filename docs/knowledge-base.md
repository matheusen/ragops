# Base de conhecimento: livros, leitor e mapa de conexões

Você envia livros e artigos; a base os divide em trechos, indexa no Qdrant e liga cada trecho aos trechos do mesmo assunto **no próprio livro e nos outros**. O dashboard usa isso em três lugares:

| Tela | O que faz |
| --- | --- |
| **Biblioteca** (`/knowledge`) | Busca e perguntas em todos os livros (ou num só). Os resultados vêm agrupados por livro. Na resposta, cada citação `[n]` abre o trecho no leitor. |
| **Leitor** (`/knowledge/<doc_id>`) | O PDF abre na página do trecho. À direita ficam as **conexões do trecho**: referências do texto ("ver Capítulo 5"), partes do mesmo livro sobre o assunto e trechos de outros livros, com termos em comum e a força da ligação. **Lado a lado** abre o outro livro na página correspondente. **Conexões do livro** lista os livros relacionados com os pares de trechos "aqui p. X ↔ lá p. Y". O percurso entre livros fica no topo (A p. 3 → B p. 88). |
| **Mapa de conexões** (`/mindmap`) | Cada linha liga dois livros com conteúdo em comum (a espessura indica a força). Clicar na linha mostra os pares de trechos. A busca leva aos livros onde o assunto aparece. Há também a visão por assuntos (tópicos TF-IDF) e o mapa de um documento (livro → seções). |

## Pré-requisito: embeddings semânticos

```powershell
ollama pull bge-m3
```

```ini
EMBEDDING_PROVIDER=ollama
OLLAMA_EMBEDDING_MODEL=bge-m3
```

O `bge-m3` é multilíngue: um livro em português e outro em inglês sobre o mesmo assunto se conectam. Sem ele, o vetor denso é um hashing lexical (`local-hash`), útil só para testes: as conexões passam a depender de palavras iguais. Cada ponto grava `embedding_model`, e a busca e as conexões só comparam vetores do mesmo modelo. Depois de trocar de modelo, reindexe:

```powershell
python scripts/reindex_knowledge.py --dry-run      # mostra o que seria reindexado
python scripts/reindex_knowledge.py --only-stale   # só o que não usa o modelo atual
```

## Ingestão

1. **Upload** (`/ingest` ou `POST /knowledge/upload-jobs`): o arquivo é salvo em `KNOWLEDGE_DIR` com nome seguro e processado em segundo plano, um por vez. O título vem do metadado do PDF quando ele existe (artigos baixados como `10.1016_….pdf` ganham o título real) e, senão, do nome do arquivo.
2. **Extração**: MonkeyOCR (se habilitado) → pypdf, **se a camada de texto for utilizável** → Docling → Tesseract.
3. **Limpeza**:
   - Saem números de página, hifenização de quebra de linha e cabeçalhos/rodapés repetidos.
   - Em documentos com 10 páginas ou mais, também sai qualquer linha das bordas que se repita em 40% das páginas. Isso remove rodapés longos ("Circulation. Author manuscript; available in PMC…") e marcas d'água laterais.
4. **Trechos** (`ARTICLE_CHUNK_MAX_CHARS=1200`, overlap de frases inteiras `ARTICLE_CHUNK_OVERLAP_CHARS=180`):
   - Seguem os títulos do livro e atravessam páginas (`page_span` "12-13").
   - Linhas de citação ou de lista não viram título.
   - Tabelas e figuras são reconhecidas pela estrutura.
   - **Bibliografia** é marcada como `chunk_kind=references`. Continua buscável, mas não liga livros, não define assuntos e perde peso no rerank, a menos que a pergunta seja sobre referências.
5. **Indexação**:
   - `doc_id` é o hash do conteúdo: reenviar não duplica, e a versão anterior é substituída.
   - O id de cada trecho é determinístico (`uuid5(doc_id:chunk:n)`), o que permite ao leitor navegar pelos vizinhos sem nova busca.
   - Se os embeddings falharem, nada é alterado.
6. **Neo4j** (opcional, `ENABLE_GRAPHRAG=true`): grafo de artigos, trechos, entidades e tópicos, escrito em lote.

## Busca e perguntas

- **Busca híbrida**: vetor esparso (BM25 com IDF) + vetor denso do mesmo modelo, fundidos por RRF. O rerank leva o score para `[0,1]` usando a relevância absoluta (cobertura dos termos ou similaridade semântica). `KNOWLEDGE_RERANKER=heuristic | cross-encoder | off`.
- **Escopo**: `GET /knowledge/search?q=…&doc_id=<id>` (repita `doc_id` para vários) busca só nesses livros; no leitor, a aba "Buscar" faz isso.
- **Perguntas** (`POST /knowledge/ask`):
  1. Tira do contexto os trechos com relevância abaixo de 45% da melhor. A busca sempre devolve `top_k` itens, e o fim da lista costuma ser ruído de outros livros.
  2. **Diversifica as fontes**: um livro ocupa no máximo cerca de 40% do contexto quando há outros relevantes. Assim a resposta junta o que cada livro diz, em vez de repetir o livro mais longo.
  3. Inclui o **início do trecho seguinte** dos primeiros resultados (small-to-big), para que o LLM não veja a explicação cortada.
  4. Numera os trechos `[1]..[n]`. O prompt (`prompts/knowledge_ask.md`) exige citação por número e pede que o LLM diga o que cada livro acrescenta.
  5. A resposta informa `documents_consulted`. Erro do LLM volta como HTTP 502.

## Como as conexões são calculadas

Tudo sai dos vetores densos já gravados (o modelo de embedding não é chamado de novo) e fica em cache até a próxima ingestão.

- **Trecho → trechos** (`GET /knowledge/chunks/{chunk_id}/related`):
  - **No mesmo livro**: trechos parecidos fora da vizinhança imediata (±2 trechos).
  - **Em outros livros**: os mais parecidos da base, no máximo 2 por livro, para a lista mostrar vários livros.
  - **Referências do texto**: "Capítulo 5", "Seção 3.2", "Figura 4", "Tabela 2" (PT/EN) são resolvidas para o trecho onde a seção começa ou onde a legenda aparece.
  - Cada ligação traz a **força** e os **termos em comum**. A força é o cosseno calibrado para 0..1: modelos semânticos dão cerca de 0,3 para textos sem relação. Ligações com força abaixo de 0,35 são descartadas.
  - Imagens e bibliografia ficam fora: citações ligariam qualquer livro a qualquer outro.
- **Livro → livros** (`GET /knowledge/documents/{doc_id}/connections`):
  - Amostra até 40 trechos espalhados pelo livro e procura correspondências nos outros (busca em lote no Qdrant).
  - Agrega por livro: `força = qualidade média × √cobertura`, onde cobertura é a fração dos trechos amostrados com correspondência. Um livro que trata do assunto de ponta a ponta fica acima de outro que só tem um parágrafo parecido.
  - Traz até 4 pontes trecho↔trecho com página e, em `internal`, as partes distantes do próprio livro que voltam ao mesmo assunto.
- **Base inteira** (`GET /knowledge/bridges`): as mesmas conexões para todos os livros, simetrizadas e limitadas às 4 mais fortes por livro. São as linhas do mapa.

## Endpoints

| Método | Rota | Uso |
| --- | --- | --- |
| POST | `/knowledge/upload-jobs` | upload com ingestão em segundo plano (`collection` opcional) |
| GET | `/knowledge/upload-jobs/{job_id}` | status do job |
| POST | `/knowledge/upload` | upload síncrono |
| GET | `/knowledge/documents` | biblioteca (com `has_file`) |
| GET | `/knowledge/documents/{doc_id}` | seções e trechos na ordem, para o leitor |
| GET | `/knowledge/documents/{doc_id}/file` | original (PDF/TXT/MD) do disco ou do MinIO, com suporte a Range |
| GET | `/knowledge/documents/{doc_id}/connections` | livros conectados e pontes |
| DELETE | `/knowledge/documents/{doc_id}` | remove o documento de todas as coleções |
| GET | `/knowledge/chunks/{chunk_id}/related` | conexões de um trecho |
| GET | `/knowledge/bridges` | conexões da base inteira (mapa) |
| GET | `/knowledge/search?q=&doc_id=` | busca híbrida |
| POST | `/knowledge/ask` | resposta com citações `[n]` (`doc_ids` opcional) |
| GET | `/knowledge/graph` | tópicos, seções e arestas por palavras-chave |

O PDF é servido pela própria API (e pelo proxy do dashboard): funciona sem MinIO e sem expor o storage ao navegador. O MinIO continua opcional, como cópia do original.

## Configuração

| Variável | Padrão | Observação |
| --- | --- | --- |
| `QDRANT_URL` | — | obrigatório |
| `ALLOW_EXTERNAL_VECTOR_STORE` | `false` | precisa ser `true` em `CONFIDENTIALITY_MODE` para usar o Qdrant |
| `EMBEDDING_PROVIDER` / `OLLAMA_EMBEDDING_MODEL` | `ollama` / `bge-m3` | ver acima |
| `EMBEDDING_DIMENSION` | `1536` | ≥ dimensão do modelo; mudar exige recriar as coleções |
| `KNOWLEDGE_DIR` | `data/knowledge` | onde os uploads ficam (o leitor abre o PDF daqui) |
| `KNOWLEDGE_COLLECTIONS` | `articles,books` | coleções consultadas |
| `KNOWLEDGE_UPLOAD_COLLECTION` | `books` | coleção dos uploads |
| `KNOWLEDGE_RERANKER` | `heuristic` | `heuristic`, `cross-encoder` ou `off` |
| `ARTICLE_CHUNK_MAX_CHARS` / `ARTICLE_CHUNK_OVERLAP_CHARS` | `1200` / `180` | tamanho e overlap dos trechos |

No dashboard (`dashboard/.env.local`): `BACKEND_URL` (endereço da API) e, se a API exigir token, `BACKEND_API_TOKEN` (fica só no servidor do Next).

## Problemas comuns

- **O mapa não mostra ligações entre livros em idiomas diferentes**: confira se `EMBEDDING_PROVIDER=ollama` com `bge-m3` está ativo e reindexe.
- **"O arquivo original não está mais no disco nem no MinIO"**: o PDF saiu de `KNOWLEDGE_DIR`. Reenvie o arquivo; como o conteúdo é o mesmo, o `doc_id` também é.
- **Livros indexados antes destas mudanças**: reindexe (`scripts/reindex_knowledge.py`) para ganhar a nova limpeza, a marcação de bibliografia e os títulos do PDF.
- **A API responde 404 pelo dashboard**: outro serviço pode estar na porta. Defina `BACKEND_URL` em `dashboard/.env.local`.

## Testes

```powershell
pytest -q tests/test_text_processing.py tests/test_chunking_and_retrieval.py tests/test_knowledge_graph.py tests/test_knowledge_links.py
# integração (Qdrant descartável; apaga books/articles dele):
docker run -d --rm --name ragops-test-qdrant -p 127.0.0.1:6399:6333 qdrant/qdrant:v1.13.6
$env:RAGOPS_TEST_QDRANT_URL="http://127.0.0.1:6399"; pytest tests/integration -q
```

`tests/integration/test_knowledge_links_e2e.py` cria três livros: dois sobre replicação e consenso, e um de culinária como controle negativo. Ele verifica:

- a ligação entre os dois livros relacionados, e a ausência de ligação com o de culinária;
- a resolução de "Chapter 6" para o trecho certo;
- a busca restrita a um livro;
- o PDF servido com Range (206);
- uma pergunta que consulta mais de um livro.
