"""Embeddings sem fallback silencioso e upload com nome de arquivo seguro."""
from __future__ import annotations

import unittest

from jira_issue_rag.core.config import Settings
from jira_issue_rag.infra.embeddings import EmbeddingError, EmbeddingService


class EmbeddingsTest(unittest.TestCase):
    def test_local_model_id_is_recorded(self) -> None:
        service = EmbeddingService(Settings(EMBEDDING_PROVIDER="local", EMBEDDING_DIMENSION=64))
        vectors, model_id = service.embed_texts(["a", "b"])
        self.assertEqual(model_id, "local-hash")
        self.assertEqual(len(vectors), 2)
        self.assertEqual(len(vectors[0]), 64)

    def test_explicit_provider_failure_raises_instead_of_falling_back(self) -> None:
        settings = Settings(EMBEDDING_PROVIDER="ollama", OLLAMA_BASE_URL="http://127.0.0.1:9", OLLAMA_TIMEOUT_SECONDS=2)
        with self.assertRaises(EmbeddingError):
            EmbeddingService(settings).embed_texts(["texto"])

    def test_external_provider_blocked_by_confidentiality(self) -> None:
        settings = Settings(EMBEDDING_PROVIDER="openai", CONFIDENTIALITY_MODE=True, ALLOW_THIRD_PARTY_EMBEDDINGS=False)
        with self.assertRaises(EmbeddingError):
            EmbeddingService(settings).resolve_provider()

    def test_dimension_padding_and_strict_truncation(self) -> None:
        service = EmbeddingService(Settings(EMBEDDING_PROVIDER="local", EMBEDDING_DIMENSION=4))
        self.assertEqual(service._fit_dimension([1.0, 2.0]), [1.0, 2.0, 0.0, 0.0])
        with self.assertRaises(EmbeddingError):
            service._fit_dimension([1.0] * 8, strict=True)

    def test_query_prefix_for_models_that_need_it(self) -> None:
        service = EmbeddingService(Settings(OLLAMA_EMBEDDING_MODEL="nomic-embed-text"))
        self.assertEqual(service._with_prefix(["x"], "query"), ["search_query: x"])
        self.assertEqual(service._with_prefix(["x"], "document"), ["search_document: x"])


class UploadNameTest(unittest.TestCase):
    def setUp(self) -> None:
        try:
            from jira_issue_rag.api.routes.knowledge import _safe_upload_name
        except ImportError as exc:  # dependências da API não instaladas
            self.skipTest(f"API indisponível: {exc}")
        self.safe = _safe_upload_name

    def test_strips_directories(self) -> None:
        self.assertEqual(self.safe("../../etc/passwd.txt"), "passwd.txt")
        self.assertEqual(self.safe("C:\\Users\\x\\Livro.PDF"), "Livro.pdf")

    def test_replaces_odd_characters(self) -> None:
        self.assertEqual(self.safe("my book?:*.pdf"), "my book_.pdf")
        self.assertEqual(self.safe(""), "file")


if __name__ == "__main__":
    unittest.main()
