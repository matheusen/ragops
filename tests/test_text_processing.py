"""Testes das funções puras de texto (sem Qdrant/Neo4j)."""
from __future__ import annotations

import unittest

from jira_issue_rag.knowledge import text_processing as tp


class StopwordsAndTopicsTest(unittest.TestCase):
    def test_topics_skip_function_words_and_legacy_prefixes(self) -> None:
        text = (
            "This is about how the system works when there are more than these which have been used. "
            "[global_context] section=Intro | page=3"
        )
        topics = tp.extract_topics(text)
        for noise in ("about", "when", "there", "these", "which", "global", "context", "section"):
            self.assertNotIn(noise, topics)

    def test_bigrams_do_not_cross_punctuation(self) -> None:
        text = "We tune it carefully. Leader election matters. Leader election is hard."
        topics = tp.extract_topics(text)
        self.assertIn("leader election", topics)
        self.assertNotIn("carefully leader", topics)

    def test_document_topics_use_frequency_across_chunks(self) -> None:
        chunks = [["replication", "leader"], ["replication", "kafka"], ["replication", "leader"]] * 4
        self.assertEqual(tp.document_topics(chunks, top_n=2), ["replication", "leader"])

    def test_meaningful_topic(self) -> None:
        self.assertTrue(tp.is_meaningful_topic("consistent hashing"))
        self.assertFalse(tp.is_meaningful_topic("context"))
        self.assertFalse(tp.is_meaningful_topic("from"))
        self.assertFalse(tp.is_meaningful_topic("v1.2"))

    def test_sparse_tokens_fold_accents_and_drop_stopwords(self) -> None:
        tokens = tp.sparse_tokens("A replicação de dados, read_committed e api/v1.")
        self.assertIn("replicacao", tokens)
        self.assertIn("read_committed", tokens)
        self.assertIn("api/v1", tokens)
        self.assertNotIn("de", tokens)

    def test_term_coverage_handles_plurals(self) -> None:
        self.assertEqual(tp.term_coverage(["replicas", "leader"], "a replica and its leader"), 1.0)


class ClassificationTest(unittest.TestCase):
    def test_words_containing_table_or_figure_are_text(self) -> None:
        self.assertEqual(tp.classify_block("A stable system must be predictable and suitable."), "text")
        self.assertEqual(tp.classify_block("You can configure the broker to retry three times."), "text")

    def test_captions_and_tables(self) -> None:
        self.assertEqual(tp.classify_block("Table 6-1. Partitioning strategies\nhash 12 0.1"), "table")
        self.assertEqual(tp.classify_block("Figure 5-1. Leader-based replication."), "figure")
        self.assertEqual(tp.classify_block("| a | b |\n|---|---|\n| 1 | 2 |"), "table")
        self.assertIsNone(tp.caption_kind("Table 1 shows that the leader is slow."))

    def test_headings(self) -> None:
        self.assertEqual(tp.heading_text("3.2 Leader Election"), "3.2 Leader Election")
        self.assertEqual(tp.heading_text("CHAPTER 5"), "CHAPTER 5")
        self.assertEqual(tp.heading_text("## Replication Lag"), "Replication Lag")
        self.assertIsNone(tp.heading_text("Leaders and Followers", prev_line_ended=False))
        self.assertIsNone(tp.heading_text("This sentence ends with a period."))
        self.assertIsNone(tp.heading_text("1.2 Leader Election .......... 45"))
        self.assertIsNone(tp.heading_text("• Apache Kafka"))


class PagesTest(unittest.TestCase):
    def test_scanned_pdf_text_layer_is_not_usable(self) -> None:
        quality = tp.text_layer_quality("[[PAGE_BREAK:1]]\n\n[[PAGE_BREAK:2]]\n")
        self.assertFalse(quality["usable"])

    def test_born_digital_text_layer_is_usable(self) -> None:
        page = "Leader based replication keeps copies of data on several machines. " * 5
        quality = tp.text_layer_quality(f"[[PAGE_BREAK:1]]\n{page}\n[[PAGE_BREAK:2]]\n{page}")
        self.assertTrue(quality["usable"])

    def test_clean_pages_removes_running_headers_and_page_numbers(self) -> None:
        body = "Replication keeps copies of the data.\nFollowers apply the log in order."
        pages = [
            (n, f"{n} | Chapter 5: Replication\n{body} Line {n}.\n{100 + n}")
            for n in range(1, 7)
        ]
        cleaned = tp.clean_pages(pages)
        for _, text in cleaned:
            self.assertNotIn("Chapter 5: Replication", text)
            self.assertNotRegex(text, r"^\d+$")
            self.assertIn("Followers apply the log", text)

    def test_repeated_body_sentence_is_not_a_footer(self) -> None:
        pages = [(n, f"Header {n}\nSome body text.\nThe cluster grows.") for n in range(1, 7)]
        cleaned = tp.clean_pages(pages)
        self.assertTrue(all("The cluster grows." in text for _, text in cleaned))

    def test_hyphenation_is_fixed(self) -> None:
        cleaned = tp.clean_pages([(1, "the replica-\ntion log")])
        self.assertIn("replication log", cleaned[0][1])


if __name__ == "__main__":
    unittest.main()
