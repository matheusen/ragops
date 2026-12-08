"""Grafo do mindmap: tópicos por TF-IDF, seções e vizinhos mais próximos."""
from __future__ import annotations

import unittest

from jira_issue_rag.knowledge.graph import build_knowledge_graph


def _payloads(doc_id: str, title: str, sections: list[tuple[str, list[str]]], chunks_per_section: int = 4) -> list[dict]:
    payloads = []
    index = 0
    for section_number, (section, topics) in enumerate(sections):
        for offset in range(chunks_per_section):
            payloads.append({
                "doc_id": doc_id,
                "title": title,
                "collection": "books",
                # tópicos de chunks antigos traziam lixo como "context"/"global"/"from"
                "topics": [*topics, "context", "global", "from"],
                "section_title": section,
                "page_number": section_number * 10 + offset + 1,
                "chunk_index": index,
            })
            index += 1
    return payloads


class KnowledgeGraphTest(unittest.TestCase):
    def setUp(self) -> None:
        payloads = (
            _payloads("ddia", "Data-Intensive", [("Replication", ["replication", "leader"]), ("Partitioning", ["partitioning", "hashing"])])
            + _payloads("kafka", "Kafka Guide", [("Topics", ["partitioning", "consumers"]), ("Replication", ["replication", "brokers"])])
            + _payloads("bread", "Bread Baking", [("Dough", ["dough", "yeast"]), ("Oven", ["oven", "crust"])])
        )
        self.graph = build_knowledge_graph(payloads)
        self.nodes = {node["doc_id"]: node for node in self.graph["nodes"]}

    def test_noise_topics_are_filtered(self) -> None:
        for node in self.nodes.values():
            self.assertTrue(set(node["topics"]).isdisjoint({"context", "global", "from"}))
            self.assertLessEqual(len(node["topics"]), 12)

    def test_related_documents_are_connected_and_unrelated_are_not(self) -> None:
        pairs = {frozenset((edge["source"], edge["target"])) for edge in self.graph["edges"]}
        self.assertIn(frozenset(("ddia", "kafka")), pairs)
        self.assertNotIn(frozenset(("ddia", "bread")), pairs)
        edge = next(edge for edge in self.graph["edges"] if {edge["source"], edge["target"]} == {"ddia", "kafka"})
        self.assertTrue(set(edge["shared_topics"]) & {"replication", "partitioning"})

    def test_sections_keep_order_and_pages(self) -> None:
        sections = self.nodes["ddia"]["sections"]
        self.assertEqual([section["title"] for section in sections], ["Replication", "Partitioning"])
        self.assertEqual((sections[1]["page_start"], sections[1]["page_end"]), (11, 14))
        self.assertIn("partitioning", sections[1]["topics"])

    def test_topic_clusters_group_documents(self) -> None:
        self.assertEqual(sorted(self.graph["topic_clusters"]["replication"]), ["ddia", "kafka"])

    def test_documents_without_headings_get_page_ranges(self) -> None:
        payloads = [
            {"doc_id": "x", "title": "X", "topics": ["replication"], "page_number": page, "chunk_index": page}
            for page in range(1, 41)
        ]
        node = build_knowledge_graph(payloads)["nodes"][0]
        self.assertTrue(all(section["synthetic"] for section in node["sections"]))
        self.assertTrue(node["sections"][0]["title"].startswith("Páginas"))


if __name__ == "__main__":
    unittest.main()
