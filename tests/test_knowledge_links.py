"""Testes das partes puras das conexões entre livros, da limpeza de PDFs e da reorganização."""
from __future__ import annotations

import pickle
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

from ragops.api.routes.knowledge import _diversify_by_document, _drop_weak
from ragops.knowledge import text_processing as tp
from ragops.knowledge.linking import LinkingMixin, chunk_point_id
from ragops.knowledge.store import ArticleStore
from ragops.shared.models import ArticleSearchResult


def _result(doc: str, score: float, idx: int = 0) -> ArticleSearchResult:
    return ArticleSearchResult(chunk_id=f"{doc}-{idx}", doc_id=doc, title=doc, chunk_index=idx, content="x", score=score)


class RunningFooterTest(unittest.TestCase):
    def test_long_footer_and_side_watermark_are_removed(self) -> None:
        body = [
            "Leader-based replication keeps a copy of the data on several machines.",
            "Followers apply the log in order and a failover elects a new leader.",
            "Partitioning splits the dataset so each node stores a subset of keys.",
            "Snapshot isolation lets a transaction read from a consistent snapshot.",
            "Compaction merges segments and discards overwritten values on disk.",
            "Bloom filters avoid disk reads for keys that are not in a segment.",
            "Consensus lets nodes agree on a value despite the failure of a minority.",
            "Range partitioning keeps keys sorted, which helps scans but risks hot spots.",
            "Two-phase commit coordinates an atomic commit across several partitions.",
            "A write-ahead log makes B-tree updates durable before pages change.",
            "Hash partitioning spreads keys evenly across the partitions of a cluster.",
            "Read-your-writes consistency routes reads to the leader after an update.",
        ]
        pages = [
            (n, "\n".join([
                body[n - 1],
                body[n % len(body)],
                f"et al. Page {n}",
                "Circulation. Author manuscript; available in PMC 2017 September 07.",
                "Author Manuscript Author Manuscript Author Manuscript Author Manuscript",
            ]))
            for n in range(1, 13)  # o critério de rodapé longo só vale com 10+ páginas
        ]
        cleaned = "\n".join(text for _, text in tp.clean_pages(pages))
        self.assertNotIn("Author Manuscript", cleaned)
        self.assertNotIn("available in PMC", cleaned)
        self.assertNotIn("et al. Page", cleaned)
        for line in body:
            self.assertIn(line, cleaned)

    def test_body_sentence_repeated_on_few_pages_is_kept(self) -> None:
        repeated = "When the leader fails, a failover elects a new leader among the followers."
        pages = [(n, f"Unique opening line number {n} about storage engines.\n{repeated if n <= 3 else 'Other text.'}") for n in range(1, 13)]
        cleaned = "\n".join(text for _, text in tp.clean_pages(pages))
        self.assertEqual(cleaned.count(repeated), 3)


class ReferenceBlockTest(unittest.TestCase):
    def test_bibliography_is_detected(self) -> None:
        refs = (
            "106. Arterburn DE, Olsen MK, Smith VA, Livingston EH, Van Scoyoc L. Bariatric surgery and survival. "
            "JAMA. 2015;313:62-70. [PubMed: 25562267] 107. Ng M, Fleming T, Robinson M, Thomson B. Global "
            "prevalence of overweight. Lancet. 2014;384:766-781. DOI: 10.1016/S0140-6736(14)60460-8"
        )
        self.assertTrue(tp.is_reference_block(refs))

    def test_explanatory_paragraph_citing_once_is_not_bibliography(self) -> None:
        text = (
            "Leader-based replication keeps a copy of the same data on several machines, as described by "
            "Kleppmann et al. (2017). One replica is the leader and receives all writes; followers apply the "
            "replication log in order. When the leader fails, a failover elects a new leader."
        )
        self.assertFalse(tp.is_reference_block(text))

    def test_chunker_marks_reference_chunks(self) -> None:
        refs = " ".join(
            f"{n}. Author{n} AB, Writer CD, Person EF. Title {n}. Journal. 20{n:02d};{n}:1-9. DOI: 10.1000/x{n}"
            for n in range(10, 40)
        )
        text = "\f".join([
            "CHAPTER 1\nReplication\n\n" + "Followers apply the replication log in order. " * 30,
            "References\n\n" + refs,
        ])
        kinds = {r.chunk_kind for r in ArticleStore._chunk_document(text)}
        self.assertIn("references", kinds)
        self.assertIn("text", kinds)


class DocumentTitleTest(unittest.TestCase):
    def test_filename_fallback_for_text_files(self) -> None:
        self.assertEqual(ArticleStore._document_title(Path("meu_livro-de-sistemas.txt")), "Meu livro de sistemas")

    def test_pdf_metadata_title_is_used(self) -> None:
        try:
            from reportlab.pdfgen import canvas
        except ImportError:
            self.skipTest("reportlab não instalado")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "10.1016_s0140-6736(20)30367-6.pdf"
            pdf = canvas.Canvas(str(path))
            pdf.setTitle("Dementia prevention, intervention, and care")
            pdf.drawString(50, 750, "Body")
            pdf.save()
            self.assertEqual(ArticleStore._document_title(path), "Dementia prevention, intervention, and care")


class AskContextTest(unittest.TestCase):
    def test_weak_results_are_dropped(self) -> None:
        results = [_result("a", 0.8), _result("b", 0.7), _result("b", 0.6, 1), _result("c", 0.3), _result("c", 0.2, 1)]
        self.assertEqual([r.doc_id for r in _drop_weak(results)], ["a", "b", "b"])  # corte em 45% de 0.8 = 0.36

    def test_some_context_always_remains(self) -> None:
        few = [_result("a", 0.9), _result("b", 0.1), _result("c", 0.05)]
        self.assertEqual(len(_drop_weak(few)), 3)

    def test_one_book_cannot_take_the_whole_context(self) -> None:
        results = [_result("big", 0.9 - i * 0.01, i) for i in range(10)] + [_result("other", 0.6, 99), _result("third", 0.55, 98)]
        picked = _diversify_by_document(results, top_k=6)
        self.assertEqual(len(picked), 6)
        self.assertEqual({r.doc_id for r in picked}, {"big", "other", "third"})
        # 1ª passada: no máximo 40% (3) do livro principal; sem outros livros, completa com ele.
        self.assertEqual(sum(1 for r in picked if r.doc_id == "big"), 4)
        self.assertEqual(picked, sorted(picked, key=lambda r: -r.score))

    def test_single_document_keeps_order(self) -> None:
        results = [_result("only", 0.9 - i * 0.1, i) for i in range(5)]
        self.assertEqual(_diversify_by_document(results, top_k=3), results[:3])


class LinkStrengthTest(unittest.TestCase):
    def test_semantic_model_calibration(self) -> None:
        self.assertEqual(LinkingMixin._link_strength(0.3, "ollama:bge-m3"), 0.0)
        self.assertEqual(LinkingMixin._link_strength(0.8, "ollama:bge-m3"), 1.0)
        self.assertAlmostEqual(LinkingMixin._strength_threshold(0.35, "ollama:bge-m3"), 0.475)

    def test_lexical_model_has_higher_floor(self) -> None:
        self.assertEqual(LinkingMixin._link_strength(0.36, "local-hash"), 0.0)
        self.assertGreater(LinkingMixin._link_strength(0.69, "local-hash"), 0.6)
        self.assertTrue(LinkingMixin._lexical_only("local-hash"))
        self.assertFalse(LinkingMixin._lexical_only("openai:text-embedding-3-large"))

    def test_shared_terms_explain_the_link(self) -> None:
        terms = LinkingMixin._shared_terms(
            "When the leader crashes, failover promotes a follower.",
            "Failover promotes one follower to leader after the crash.",
        )
        self.assertIn("failover", terms)
        self.assertNotIn("the", terms)

    def test_chunk_point_id_matches_ingestion(self) -> None:
        import uuid

        self.assertEqual(chunk_point_id("abc123", 7), str(uuid.uuid5(uuid.NAMESPACE_URL, "abc123:chunk:7")))


class LegacyCheckpointTest(unittest.TestCase):
    def _assert_legacy_module_loads(self, legacy_name: str) -> None:
        import sys
        import types

        from ragops.validation import file_checkpoint

        # Grava o checkpoint como a versão antiga gravava: a fábrica do defaultdict
        # morava num módulo do pacote antigo (jira_issue_rag), que não existe mais.
        parts = legacy_name.split(".")
        registered = []
        for idx in range(1, len(parts) + 1):
            name = ".".join(parts[:idx])
            sys.modules[name] = types.ModuleType(name)
            registered.append(name)

        def _thread_store():
            return defaultdict(dict)

        _thread_store.__module__ = legacy_name
        _thread_store.__qualname__ = "_thread_store"
        sys.modules[legacy_name]._thread_store = _thread_store
        try:
            raw = pickle.dumps({"storage": defaultdict(_thread_store), "writes": {}, "blobs": {}})
        finally:
            for name in registered:
                del sys.modules[name]
        self.assertIn(legacy_name.encode(), raw)
        with self.assertRaises(ModuleNotFoundError):
            pickle.loads(raw)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "threads.pkl"
            path.write_bytes(raw)
            saver = file_checkpoint.PersistentFileSaver(path)
            self.assertIsInstance(saver.storage, defaultdict)
            self.assertIs(saver.storage.default_factory, file_checkpoint._thread_store)

    def test_checkpoint_pickled_with_old_services_path_still_loads(self) -> None:
        self._assert_legacy_module_loads("jira_issue_rag.services.file_checkpoint")

    def test_checkpoint_pickled_with_old_package_name_still_loads(self) -> None:
        self._assert_legacy_module_loads("jira_issue_rag.validation.file_checkpoint")


if __name__ == "__main__":
    unittest.main()
