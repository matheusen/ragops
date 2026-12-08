"""Chunking de livros, fusão RRF e reranking do ArticleStore (sem serviços externos)."""
from __future__ import annotations

import unittest

from jira_issue_rag.core.config import Settings
from jira_issue_rag.knowledge.store import ArticleStore
from jira_issue_rag.shared.models import ArticleSearchResult, GraphUsefulnessAssessment

BODY = (
    "Leader based replication keeps copies of data on several machines connected by a network. "
    "A stable system must be predictable and suitable for production, so you configure the broker carefully. "
) * 4


def _book() -> str:
    pages = []
    for number in range(1, 9):
        header = f"{number} | Chapter 5: Replication" if number % 2 == 0 else "Designing Data-Intensive Applications"
        text = header + "\n"
        if number == 1:
            text += "CHAPTER 5\nReplication\n\nShort intro line here.\n" + BODY + "\n"
        elif number == 3:
            text += "Leaders and Followers\n" + BODY + "\nFigure 5-1. Leader-based replication.\n" + BODY + "the paragraph contin-\n"
        elif number == 4:
            text += "ues on the next page and finishes here. " + BODY
        else:
            text += BODY
        text += f"\n{100 + number}"
        pages.append(f"[[PAGE_BREAK:{number}]]\n{text}")
    return "\n\n".join(pages)


class ChunkingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.records = ArticleStore._chunk_document(_book())

    def test_no_text_is_lost(self) -> None:
        self.assertTrue(any("Short intro line here." in record.content for record in self.records))

    def test_running_headers_removed(self) -> None:
        joined = " ".join(record.content for record in self.records)
        self.assertNotIn("Designing Data-Intensive Applications", joined)
        self.assertNotIn("Chapter 5: Replication", joined)

    def test_paragraph_crosses_page_break(self) -> None:
        crossing = [record for record in self.records if "continues on the next page" in record.content]
        self.assertTrue(crossing)
        self.assertEqual(crossing[0].page_span, "3-4")

    def test_section_title_survives_page_breaks(self) -> None:
        page_seven = [record for record in self.records if record.page_number == 7]
        self.assertTrue(page_seven)
        self.assertEqual(page_seven[0].section_title, "Leaders and Followers")
        self.assertTrue(any(record.section_title == "CHAPTER 5 — Replication" for record in self.records))

    def test_kinds_by_structure_not_substring(self) -> None:
        kinds = {record.chunk_kind for record in self.records}
        self.assertEqual(kinds, {"text", "figure"})
        figure = next(record for record in self.records if record.chunk_kind == "figure")
        self.assertTrue(figure.figure_caption.startswith("Figure 5-1"))

    def test_chunks_respect_size_and_overlap(self) -> None:
        texts = [record for record in self.records if record.chunk_kind == "text"]
        self.assertTrue(all(len(record.content) <= 1200 * 1.3 for record in texts))
        # chunks consecutivos da mesma seção compartilham uma frase (overlap)
        same_section = [
            (left, right)
            for left, right in zip(texts, texts[1:])
            if left.section_title == right.section_title
        ]
        self.assertTrue(any(right.content[:60] in left.content for left, right in same_section))

    def test_content_has_no_legacy_prefixes(self) -> None:
        self.assertFalse(any(record.content.startswith("[") for record in self.records))
        self.assertEqual(
            ArticleStore.clean_chunk_text("[local_context] x\n[global_context] section=a | page=1\nbody"),
            "body",
        )


def _result(chunk_id: str, content: str, score: float = 0.0, **extra: object) -> ArticleSearchResult:
    return ArticleSearchResult(chunk_id=chunk_id, doc_id="d", title="T", chunk_index=0, content=content, score=score, **extra)


class RetrievalTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ArticleStore(Settings(EMBEDDING_PROVIDER="local", QDRANT_URL=None))
        self.assessment = GraphUsefulnessAssessment(mode="vector-global", score=0.0, rationale="", signals=[])

    def test_rrf_rewards_agreement_and_is_normalized(self) -> None:
        sparse = [_result("a", "x"), _result("b", "x")]
        dense = [_result("a", "x"), _result("c", "x")]
        fused = self.store._rrf_fuse([sparse, dense], top_k=5, retrieval_mode="vector-global", assessment=self.assessment)
        self.assertEqual(fused[0].chunk_id, "a")
        self.assertEqual(fused[0].score, 1.0)
        self.assertTrue(all(0 < item.score <= 1 for item in fused))

    def test_rrf_single_retriever_is_not_inflated(self) -> None:
        dense_only = [_result("a", "x")]
        fused = self.store._rrf_fuse([[], dense_only], top_k=5, retrieval_mode="v", assessment=self.assessment, attempted=2)
        self.assertEqual(fused[0].score, 0.5)

    def test_rerank_penalizes_irrelevant_results(self) -> None:
        relevant = _result("a", "followers apply the replication log", score=1.0)
        junk = _result("b", "bread dough rises in the oven", score=1.0)
        ranked = self.store._rerank_results("replication log followers", [junk, relevant])
        self.assertEqual(ranked[0].chunk_id, "a")
        self.assertLess(ranked[1].score, 0.4)

    def test_exact_query_detection(self) -> None:
        self.assertFalse(ArticleStore._looks_like_exact_query("what's a hash table?"))
        self.assertFalse(ArticleStore._looks_like_exact_query("section about replication"))
        self.assertTrue(ArticleStore._looks_like_exact_query('trecho "leader election"'))
        self.assertTrue(ArticleStore._looks_like_exact_query("o que diz a página 42?"))

    def test_corrective_gate_uses_coverage_not_raw_score(self) -> None:
        good = [_result("a", "leader election in raft clusters", score=0.01)]
        self.assertFalse(ArticleStore._needs_corrective_pass("raft leader election", good, exact_match_required=False))
        bad = [_result("a", "bread dough", score=0.99)]
        self.assertTrue(ArticleStore._needs_corrective_pass("raft leader election", bad, exact_match_required=False))

    def test_sparse_vector_has_no_stopwords_and_saturates_tf(self) -> None:
        vector = self.store._build_sparse_vector("the the the replication replication")
        self.assertEqual(len(vector["indices"]), 1)
        self.assertLess(vector["values"][0], 2.0)


if __name__ == "__main__":
    unittest.main()
