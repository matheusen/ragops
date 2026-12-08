"""Teste de integração da base de conhecimento contra um Qdrant real.

Roda só se RAGOPS_TEST_QDRANT_URL estiver definido (use um Qdrant descartável!):

    docker run -d --rm --name ragops-test-qdrant -p 127.0.0.1:6399:6333 qdrant/qdrant:v1.13.6
    RAGOPS_TEST_QDRANT_URL=http://127.0.0.1:6399 pytest tests/integration -q

ATENÇÃO: apaga as coleções `books` e `articles` desse Qdrant.
"""
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

QDRANT = os.environ.get("RAGOPS_TEST_QDRANT_URL", "")


@unittest.skipUnless(QDRANT, "defina RAGOPS_TEST_QDRANT_URL para rodar a integração")
class KnowledgeBaseIntegrationTest(unittest.TestCase):
    def test_end_to_end(self) -> None:
        try:
            import reportlab  # noqa: F401
        except ImportError:
            self.skipTest("reportlab não instalado (pip install reportlab)")
        failures = _run()
        self.assertEqual(failures, [], "\n".join(failures))


def _run() -> list[str]:
    SCRATCH = Path(tempfile.mkdtemp(prefix="ragops-it-"))
    KDIR = SCRATCH / "kb"
    shutil.rmtree(KDIR, ignore_errors=True)
    os.environ.update({
        "QDRANT_URL": QDRANT,
        "ALLOW_EXTERNAL_VECTOR_STORE": "true",
        "EMBEDDING_PROVIDER": "local",
        "ENABLE_GRAPHRAG": "false",
        "ENABLE_PDF_IMAGE_EXTRACTION": "false",
        "ENABLE_MONKEYOCR_PDF_PARSER": "false",
        "ENABLE_TESSERACT_PDF_OCR": "false",
        "KNOWLEDGE_DIR": str(KDIR),
        "MONGODB_URI": "mongodb://127.0.0.1:1",
        "MINIO_ENDPOINT": "http://127.0.0.1:1",
        "DEFAULT_PROVIDER": "mock",
    })

    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    from jira_issue_rag.core.config import get_settings
    from jira_issue_rag.knowledge.store import ArticleStore

    SRC = SCRATCH / "src_docs"
    shutil.rmtree(SRC, ignore_errors=True)
    SRC.mkdir()

    REPL = ("Leader-based replication keeps a copy of the same data on several machines. "
            "One replica is the leader and receives all writes; followers apply the replication log in order. "
            "When the leader fails, a failover elects a new leader among the followers. ")
    PART = ("Partitioning splits a large dataset into partitions so that each node stores a subset. "
            "Hash partitioning spreads keys evenly, while range partitioning keeps keys sorted. "
            "Rebalancing moves partitions between nodes when the cluster grows. ")


    def write_book(path: Path) -> None:
        pdf = canvas.Canvas(str(path), pagesize=A4)
        width, height = A4
        pages = [
            ["CHAPTER 5", "Replication", "", *([REPL] * 3)],
            ["Leaders and Followers", "", *([REPL] * 2), "", "Figure 5-1. Leader-based replication with two followers.", "", REPL, "the paragraph contin-"],
            ["ues on this page and finishes here. " + REPL, REPL],
            ["CHAPTER 6", "Partitioning", "", *([PART] * 3)],
            ["Table 6-1. Partitioning strategies", "Strategy   Nodes   Skew", "hash   12   0.1", "range   12   0.4", "", *([PART] * 2)],
            ["Rebalancing Partitions", "", *([PART] * 3)],
        ]
        for number, lines in enumerate(pages, start=1):
            header = "Designing Data Systems" if number % 2 else f"{number} | Distributed Data"
            pdf.setFont("Helvetica", 9)
            pdf.drawString(40, height - 30, header)
            y = height - 70
            pdf.setFont("Helvetica", 10)
            for line in lines:
                # quebra linhas longas como um livro
                words, current = line.split(), ""
                if not words:
                    y -= 14
                    continue
                for word in words:
                    if len(current) + len(word) > 90:
                        pdf.drawString(40, y, current)
                        y -= 14
                        current = word
                    else:
                        current = f"{current} {word}".strip()
                pdf.drawString(40, y, current)
                y -= 14
            pdf.drawString(width / 2, 30, str(100 + number))
            pdf.showPage()
        pdf.save()


    def write_scanned(path: Path) -> None:
        pdf = canvas.Canvas(str(path), pagesize=A4)
        for _ in range(3):
            pdf.rect(100, 100, 300, 300, fill=1)
            pdf.showPage()
        pdf.save()


    book = SRC / "ddia_sample.pdf"
    write_book(book)
    scanned = SRC / "scanned.pdf"
    write_scanned(scanned)
    notes = SRC / "cooking.txt"
    notes.write_text(
        "Bread baking\n\nFermentation lets the yeast produce gas so the dough rises. "
        "Kneading develops gluten, which traps the gas. Bake the loaf at a high temperature until the crust is golden.\n" * 3,
        encoding="utf-8",
    )

    import httpx
    for name in ("books", "articles"):
        httpx.delete(f"{QDRANT}/collections/{name}")
    settings = get_settings()
    store = ArticleStore(settings)
    failures: list[str] = []


    def check(label: str, condition: bool, detail: object = "") -> None:
        if not condition:
            failures.append(f"{label} -> {detail}")


    # 1. Ingestão
    r_book = store.ingest([str(book)], collection="books")[0]
    check("livro ingerido", r_book.ok and r_book.chunks_indexed > 0, (r_book.chunks_indexed, r_book.error))
    check("modelo de embedding gravado", r_book.embedding_model == "local-hash", r_book.embedding_model)
    check("seções detectadas", r_book.chunk_stats.get("section_coverage", 0) > 0.8, r_book.chunk_stats.get("section_coverage"))
    check("tipos de chunk", set(r_book.chunk_stats.get("chunk_kinds", {})) >= {"text", "figure", "table"}, r_book.chunk_stats.get("chunk_kinds"))
    check("tópicos do livro sem stopwords", not any(t in {"about", "when", "there", "this", "context", "global"} for t in r_book.topics), r_book.topics[:8])

    r_txt = store.ingest([str(notes)], collection="books")[0]
    check("txt ingerido", r_txt.ok, r_txt.error)

    r_scan = store.ingest([str(scanned)], collection="books")[0]
    check("pdf escaneado sem OCR -> erro explícito", not r_scan.ok and "escaneado" in (r_scan.error or ""), r_scan.error)
    check("relatório mostra camada de texto insuficiente", r_scan.extraction.get("text_layer", {}).get("usable") is False)

    count_before = store._collection_points_count("books")

    # 2. Reenvio do mesmo livro com outro nome: substitui, não duplica
    copy = SRC / "ddia_copia.pdf"
    shutil.copy(book, copy)
    r_copy = store.ingest([str(copy)], collection="books")[0]
    store._invalidate_collection_cache()
    count_after = store._collection_points_count("books")
    check("mesmo conteúdo -> mesmo doc_id", r_copy.doc_id == r_book.doc_id)
    check("sem pontos duplicados", count_after == count_before, (count_before, count_after))

    # 3. Chunks: cabeçalho corrido removido, parágrafo atravessando página, página certa
    points = store._scroll_payloads("books", ["doc_id", "content", "page_number", "page_span", "section_title", "chunk_kind"])
    book_points = [p for p in points if p["doc_id"] == r_book.doc_id]
    contents = " ".join(p["content"] for p in book_points)
    check("cabeçalho corrido removido", "Designing Data Systems" not in contents and "Distributed Data" not in contents)
    check("número de página removido", " 101 " not in f" {contents} ")
    check("hifenização entre páginas corrigida", "continues on this page" in contents)
    spans = {p.get("page_span") for p in book_points}
    check("chunk atravessando páginas tem page_span", any(s and "-" in s for s in spans), sorted(s for s in spans if s))
    sections = {p.get("section_title") for p in book_points}
    check("título 'CHAPTER 5 — Replication' combinado", any(s and "CHAPTER 5" in s and "Replication" in s for s in sections), sections)
    check("seção mantida na página seguinte", any(p.get("section_title") == "Leaders and Followers" and (p.get("page_span") or "").endswith("3") for p in book_points))
    check("título no topo da página 6 detectado", "Rebalancing Partitions" in sections, sections)

    # 4. Busca
    results = store.search_knowledge("how does a follower apply the replication log?", top_k=5)
    check("busca encontra o livro", results and results[0].doc_id == r_book.doc_id, [(r.title, r.score, r.section_title) for r in results[:3]])
    check("score em [0,1]", all(0 <= r.score <= 1 for r in results))
    results = store.search_knowledge("yeast fermentation makes the dough rise", top_k=3)
    check("busca encontra o txt", results and results[0].doc_id == r_txt.doc_id, [(r.title, r.score) for r in results[:2]])
    weak = store.search_knowledge("zzzqqq xxyyzz", top_k=3)
    check("resultado sem termos em comum tem score baixo", all(r.score <= 0.45 for r in weak), [r.score for r in weak])
    results = store.search_knowledge('"hash partitioning spreads keys evenly"', top_k=3)
    check("frase exata", results and "hash partitioning spreads keys evenly" in results[0].content.lower(), results[0].retrieval_mode if results else None)
    check("query com apóstrofo não vira busca exata", not ArticleStore._looks_like_exact_query("what's a hash table?"))
    check("coleção vazia pulada", store._collection_points_count("articles") in (None, 0))

    # 5. Grafo do mindmap
    graph = store.knowledge_graph()
    node = next(n for n in graph.nodes if n.doc_id == r_book.doc_id)
    check("nó do livro com <= 12 tópicos", 0 < len(node.topics) <= 12, node.topics)
    check("seções no mindmap", len(node.sections) >= 3, [(s.title, s.page_start, s.page_end) for s in node.sections])
    check("cache do grafo", store.knowledge_graph() is graph)

    # 6. API (upload job, segurança, ask)
    from fastapi.testclient import TestClient
    import jira_issue_rag.main as main

    client = TestClient(main.app)
    response = client.post(
        "/api/v1/knowledge/upload-jobs",
        files={"files": ("../../evil name?.txt", b"Kafka topics are split into partitions. Consumers read partitions in order. " * 5, "text/plain")},
    )
    check("upload-job aceito", response.status_code == 200, response.text[:200])
    job = response.json()
    for _ in range(60):
        job = client.get(f"/api/v1/knowledge/upload-jobs/{job['job_id']}").json()
        if job["status"] in {"done", "error"}:
            break
        time.sleep(0.25)
    check("job concluído", job["status"] == "done" and job["results"][0]["ok"], job.get("error") or job["status"])
    saved = job["results"][0]["path"]
    check("nome de arquivo saneado e dentro do KNOWLEDGE_DIR", Path(saved).resolve().parent == KDIR.resolve() and ".." not in Path(saved).name, saved)
    check("upload de .exe recusado", client.post("/api/v1/knowledge/upload-jobs", files={"files": ("x.exe", b"MZ", "application/octet-stream")}).status_code == 400)
    check("image path traversal -> 403", client.get("/api/v1/knowledge/image", params={"path": str(Path(".env").resolve())}).status_code == 403)
    check("articles/ingest recusa .env", client.post("/api/v1/articles/ingest", json={"paths": [str(Path(".env").resolve())]}).status_code == 400)
    graph_resp = client.get("/api/v1/knowledge/graph")
    check("GET /knowledge/graph", graph_resp.status_code == 200 and len(graph_resp.json()["nodes"]) >= 3, graph_resp.status_code)
    ask = client.post("/api/v1/knowledge/ask", json={"query": "what happens when the leader fails?", "provider": "mock", "top_k": 4})
    check("POST /knowledge/ask", ask.status_code in (200, 502), (ask.status_code, ask.text[:160]))
    if ask.status_code == 200:
        check("ask devolve fontes", len(ask.json()["sources"]) > 0)
    bad = client.post("/api/v1/knowledge/ask", json={"query": "leader failover", "provider": "openai", "top_k": 3})
    check("erro do LLM vira HTTP 502 (não resposta vazia)", bad.status_code in (200, 502) and (bad.status_code == 502 or bad.json()["answer"]), (bad.status_code, bad.text[:140]))

    # 7. Remoção
    deleted = client.delete(f"/api/v1/knowledge/documents/{r_txt.doc_id}")
    check("DELETE documento", deleted.status_code == 200 and deleted.json()["points_deleted"] > 0, deleted.json())

    # 8. Ollama explícito sem o modelo -> erro claro (não cai para hashing em silêncio)
    from jira_issue_rag.infra.embeddings import EmbeddingError, EmbeddingService

    strict = settings.model_copy(update={"embedding_provider": "ollama", "ollama_embedding_model": "modelo-que-nao-existe"})
    try:
        EmbeddingService(strict).embed_texts(["teste"])
        check("ollama sem modelo levanta erro", False)
    except EmbeddingError:
        pass  # esperado: erro explícito em vez de cair para hashing em silêncio

    shutil.rmtree(SCRATCH, ignore_errors=True)
    return failures


if __name__ == "__main__":
    unittest.main()
