"""Integração das conexões entre livros (leitor + mindmap) contra um Qdrant real.

Roda só se RAGOPS_TEST_QDRANT_URL estiver definido (use um Qdrant descartável!):

    docker run -d --rm --name ragops-test-qdrant -p 127.0.0.1:6399:6333 qdrant/qdrant:v1.13.6
    RAGOPS_TEST_QDRANT_URL=http://127.0.0.1:6399 pytest tests/integration -q

ATENÇÃO: apaga as coleções `books` e `articles` desse Qdrant.

Cenário: três livros em PDF.
  A — "Sistemas de Dados": capítulo de replicação (cita "Chapter 6") e capítulo de particionamento.
  B — "Consenso Distribuído": também fala de replicação por líder e failover.
  C — "Culinária": controle negativo, não deve se conectar a nada.
"""
import os
import shutil
import tempfile
import unittest
from pathlib import Path

QDRANT = os.environ.get("RAGOPS_TEST_QDRANT_URL", "")

REPL = ("Leader-based replication keeps a copy of the same data on several machines. "
        "One replica is the leader and receives all writes; followers apply the replication log in order. "
        "When the leader fails, a failover elects a new leader among the followers. ")
REPL_B = ("In leader-based replication the leader receives every write and ships the replication log to followers. "
          "Followers apply the log in the same order. If the leader crashes, failover promotes a follower to leader. ")
PART = ("Partitioning splits a large dataset into partitions so that each node stores a subset. "
        "Hash partitioning spreads keys evenly, while range partitioning keeps keys sorted. "
        "Rebalancing moves partitions between nodes when the cluster grows. ")
CONS = ("Consensus algorithms such as Raft let nodes agree on a value despite crashes. "
        "A quorum of votes elects the leader for each term, and log entries commit once a majority stores them. ")
FOOD = ("Knead the dough for ten minutes until it becomes smooth and elastic. "
        "Let the bread rise in a warm kitchen, then bake it in a hot oven until the crust is golden. ")


def _write_pdf(path: Path, pages: list[list[str]]) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    pdf = canvas.Canvas(str(path), pagesize=A4)
    width, height = A4
    for lines in pages:
        y = height - 60
        for raw in lines:
            words, line = raw.split(), ""
            for word in words or [""]:
                if len(line) + len(word) > 90:
                    pdf.drawString(50, y, line)
                    y -= 14
                    line = ""
                line = f"{line} {word}".strip()
            pdf.drawString(50, y, line)
            y -= 18
        pdf.showPage()
    pdf.save()


@unittest.skipUnless(QDRANT, "defina RAGOPS_TEST_QDRANT_URL para rodar a integração")
class KnowledgeLinksIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        try:
            import reportlab  # noqa: F401
        except ImportError:
            raise unittest.SkipTest("reportlab não instalado (pip install reportlab)")
        cls.scratch = Path(tempfile.mkdtemp(prefix="ragops-links-"))
        kdir = cls.scratch / "kb"
        kdir.mkdir()
        os.environ.update({
            "QDRANT_URL": QDRANT,
            "ALLOW_EXTERNAL_VECTOR_STORE": "true",
            "EMBEDDING_PROVIDER": "local",
            "ENABLE_GRAPHRAG": "false",
            "ENABLE_PDF_IMAGE_EXTRACTION": "false",
            "ENABLE_MONKEYOCR_PDF_PARSER": "false",
            "ENABLE_TESSERACT_PDF_OCR": "false",
            "ENABLE_DOCLING_PDF_PARSER": "false",
            "KNOWLEDGE_DIR": str(kdir),
            "MONGODB_URI": "mongodb://127.0.0.1:1",
            "MINIO_ENDPOINT": "http://127.0.0.1:1",
            "DEFAULT_PROVIDER": "mock",
            "API_AUTH_TOKEN": "",
        })
        from jira_issue_rag.core.config import get_settings
        from jira_issue_rag.knowledge.store import ArticleStore

        cls.settings = get_settings()
        cls.store = ArticleStore(cls.settings)
        import httpx
        for name in ("books", "articles"):
            httpx.delete(f"{QDRANT}/collections/{name}")
        cls.store._invalidate_collection_cache()
        from jira_issue_rag.knowledge import _common
        _common._ENSURED_COLLECTIONS.clear()

        book_a = kdir / "sistemas-de-dados.pdf"
        _write_pdf(book_a, [
            ["CHAPTER 5", "Replication", "", REPL, REPL, "Sharding the data is covered in Chapter 6."],
            ["Leaders and Followers", "", REPL, REPL],
            ["Handling Node Outages", "", REPL, REPL],
            ["CHAPTER 6", "Partitioning", "", PART, PART],
            ["Rebalancing Partitions", "", PART, PART],
            ["Partitioning and Replication", "", PART, REPL],
        ])
        book_b = kdir / "consenso-distribuido.pdf"
        _write_pdf(book_b, [
            ["CHAPTER 1", "Consensus", "", CONS, CONS],
            ["CHAPTER 2", "Replicated Logs", "", REPL_B, REPL_B],
            ["Failover", "", REPL_B, CONS],
        ])
        book_c = kdir / "culinaria.pdf"
        _write_pdf(book_c, [
            ["CHAPTER 1", "Bread", "", FOOD, FOOD],
            ["CHAPTER 2", "Baking", "", FOOD, FOOD],
        ])
        reports = cls.store.ingest(
            paths=[str(book_a), str(book_b), str(book_c)],
            titles=["Sistemas de Dados", "Consenso Distribuído", "Culinária"],
            collection="books",
        )
        assert all(r.ok for r in reports), [r.warnings for r in reports]
        cls.doc = {r.title: r.doc_id for r in reports}

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.scratch, ignore_errors=True)

    def _chunk_of(self, title: str, needle: str) -> str:
        detail = self.store.document_detail(self.doc[title])
        for passage in detail.passages:
            if needle.lower() in passage.snippet.lower():
                return passage.chunk_id
        self.fail(f"nenhum trecho de {title} contém {needle!r}")

    def test_document_detail_lists_passages_and_file(self) -> None:
        detail = self.store.document_detail(self.doc["Sistemas de Dados"])
        self.assertTrue(detail.has_file)
        self.assertEqual(detail.source_type, "pdf")
        self.assertGreaterEqual(detail.chunk_count, 3)
        self.assertEqual([p.chunk_index for p in detail.passages], sorted(p.chunk_index for p in detail.passages))
        self.assertTrue(all(p.page_number for p in detail.passages))

    def test_related_passages_cross_book_and_references(self) -> None:
        chunk_id = self._chunk_of("Sistemas de Dados", "leader-based replication")
        related = self.store.related_passages(chunk_id)
        other_titles = {p.title for p in related.other_documents}
        self.assertIn("Consenso Distribuído", other_titles)
        self.assertNotIn("Culinária", other_titles)
        bridge = next(p for p in related.other_documents if p.title == "Consenso Distribuído")
        self.assertTrue(bridge.page_number)
        self.assertTrue(bridge.shared_terms, "deveria explicar a ligação com termos em comum")
        self.assertIsNotNone(related.next_chunk_id)
        # "Sharding the data is covered in Chapter 6." → resolve para o capítulo de particionamento
        refs = {r.label: r for r in related.references}
        self.assertIn("Capítulo 6", refs)
        self.assertIn("partition", refs["Capítulo 6"].target.snippet.lower())

    def test_document_connections_rank_related_books(self) -> None:
        conn = self.store.document_connections(self.doc["Sistemas de Dados"])
        titles = [d.title for d in conn.documents]
        self.assertIn("Consenso Distribuído", titles)
        self.assertNotIn("Culinária", titles)
        link = conn.documents[titles.index("Consenso Distribuído")]
        self.assertGreater(link.match_count, 0)
        self.assertTrue(link.bridges)
        self.assertTrue(all(b.source.doc_id == self.doc["Sistemas de Dados"] for b in link.bridges))
        self.assertTrue(all(b.target.doc_id == self.doc["Consenso Distribuído"] for b in link.bridges))
        # O próprio livro retoma replicação no último capítulo ("Partitioning and Replication").
        self.assertTrue(conn.internal, "deveria achar partes distantes do mesmo livro sobre o mesmo assunto")

    def test_library_bridges_for_mindmap(self) -> None:
        bridges = self.store.library_bridges()
        pairs = {frozenset((e.source, e.target)) for e in bridges.edges}
        self.assertIn(frozenset((self.doc["Sistemas de Dados"], self.doc["Consenso Distribuído"])), pairs)
        food = self.doc["Culinária"]
        self.assertFalse(any(food in pair for pair in pairs))

    def test_search_scoped_to_document(self) -> None:
        scoped = self.store.search_knowledge("leader failover replication", top_k=8, doc_ids=[self.doc["Consenso Distribuído"]])
        self.assertTrue(scoped)
        self.assertEqual({r.doc_id for r in scoped}, {self.doc["Consenso Distribuído"]})
        everywhere = self.store.search_knowledge("leader failover replication", top_k=8)
        self.assertGreaterEqual(len({r.doc_id for r in everywhere}), 2)

    def test_api_routes(self) -> None:
        from fastapi.testclient import TestClient

        from jira_issue_rag.main import app

        client = TestClient(app)
        prefix = self.settings.api_prefix
        docs = client.get(f"{prefix}/knowledge/documents").json()
        self.assertEqual({d["title"] for d in docs}, set(self.doc))
        self.assertTrue(all(d["has_file"] for d in docs))

        doc_a = self.doc["Sistemas de Dados"]
        pdf = client.get(f"{prefix}/knowledge/documents/{doc_a}/file", headers={"Range": "bytes=0-99"})
        self.assertEqual(pdf.status_code, 206)
        self.assertTrue(pdf.content.startswith(b"%PDF"))
        self.assertIn("inline", pdf.headers.get("content-disposition", ""))

        detail = client.get(f"{prefix}/knowledge/documents/{doc_a}").json()
        chunk_id = detail["passages"][0]["chunk_id"]
        related = client.get(f"{prefix}/knowledge/chunks/{chunk_id}/related")
        self.assertEqual(related.status_code, 200, related.text)
        self.assertIn("source", related.json())

        self.assertEqual(client.get(f"{prefix}/knowledge/documents/{doc_a}/connections").status_code, 200)
        self.assertEqual(client.get(f"{prefix}/knowledge/bridges").status_code, 200)
        self.assertEqual(client.get(f"{prefix}/knowledge/documents/naoexiste123").status_code, 404)
        self.assertEqual(client.get(f"{prefix}/knowledge/chunks/../../etc/related").status_code, 404)

        search = client.get(f"{prefix}/knowledge/search", params={"q": "replication leader", "doc_id": doc_a}).json()
        self.assertTrue(search["results"])
        self.assertEqual({r["doc_id"] for r in search["results"]}, {doc_a})

        ask = client.post(f"{prefix}/knowledge/ask", json={"query": "How does leader-based replication handle failover?", "provider": "mock"})
        self.assertEqual(ask.status_code, 200, ask.text)
        body = ask.json()
        self.assertGreaterEqual(body["documents_consulted"], 2)


if __name__ == "__main__":
    unittest.main()
