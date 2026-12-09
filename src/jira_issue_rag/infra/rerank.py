from __future__ import annotations

import logging
import os
from functools import lru_cache
from importlib.util import find_spec
from inspect import signature

from jira_issue_rag.shared.models import RetrievedEvidence

logger = logging.getLogger(__name__)
MINILM_RERANKER = "cross-encoder/ms-marco-MiniLM-L-6-v2"


@lru_cache(maxsize=2)
def load_cross_encoder(model: str = MINILM_RERANKER):
    # Windows can restrict the optional Xet native extension. Hub downloads also support HTTP.
    if os.name == "nt":
        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    from sentence_transformers import CrossEncoder
    from torch.nn import Sigmoid

    # sentence-transformers 3 uses a different keyword for the same activation.
    activation_key = "activation_fn" if "activation_fn" in signature(CrossEncoder).parameters else "default_activation_function"
    return CrossEncoder(model, max_length=512, **{activation_key: Sigmoid()})


def reranker_status(mode: str, multilingual_model: str) -> tuple[str, str | None]:
    mode = mode.strip().lower()
    if mode == "off":
        return "off", None
    if mode in {"cross-encoder", "multilingual"}:
        if find_spec("sentence_transformers") is None:
            return "heuristic", "sentence-transformers ausente. Instale o extra [rerank] para usar o modelo neural."
        return (multilingual_model if mode == "multilingual" else MINILM_RERANKER), None
    return "heuristic", None


class Reranker:
    def __init__(self, mode: str = "cross-encoder", multilingual_model: str = "BAAI/bge-reranker-v2-m3") -> None:
        self.model, self.fallback = reranker_status(mode, multilingual_model)
        self.used_model: str | None = None

    def rerank(self, query: str, evidence: list[RetrievedEvidence]) -> list[RetrievedEvidence]:
        if not evidence or self.model == "off":
            return evidence
        if self.model != "heuristic":
            try:
                ranked = self._rerank_cross_encoder(query, evidence)
                self.used_model = self.model
                return ranked
            except Exception as exc:
                self.fallback = f"Falha no reranker {self.model}. Foi usada a heurística."
                logger.warning("%s %s", self.fallback, exc)
        self.used_model = "heuristic"
        return self._rerank_heuristic(query, evidence)

    def _rerank_cross_encoder(self, query: str, evidence: list[RetrievedEvidence]) -> list[RetrievedEvidence]:
        pairs = [[query, item.content] for item in evidence]
        scores = load_cross_encoder(self.model).predict(pairs).tolist()
        ranked: list[RetrievedEvidence] = []
        for item, score in zip(evidence, scores, strict=True):
            updated = item.model_copy()
            updated.final_score = round(float(score), 4)
            ranked.append(updated)
        return sorted(ranked, key=lambda item: item.final_score, reverse=True)

    def _rerank_heuristic(self, query: str, evidence: list[RetrievedEvidence]) -> list[RetrievedEvidence]:
        query_tokens = set(self._tokenize(query))
        ranked: list[RetrievedEvidence] = []
        for item in evidence:
            boost = 0.0
            content_tokens = set(self._tokenize(item.content))
            if item.metadata.get("backend") == "qdrant":
                boost += 0.06
            if item.metadata.get("category") == "policy":
                boost -= 0.03
            exact_overlap = len(query_tokens & content_tokens)
            boost += min(exact_overlap * 0.015, 0.12)
            if any(token in item.content for token in ("PAY-", "req_", "Exception", "timeout")):
                boost += 0.04
            if item.metadata.get("category") == "artifact":
                boost += 0.03
            updated = item.model_copy()
            updated.final_score = round(updated.final_score + boost, 4)
            ranked.append(updated)
        return sorted(ranked, key=lambda item: item.final_score, reverse=True)

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        token = []
        tokens = []
        for char in text.lower():
            if char.isalnum() or char in {"-", "_", "/", ".", ":"}:
                token.append(char)
                continue
            if token:
                tokens.append("".join(token))
                token = []
        if token:
            tokens.append("".join(token))
        return tokens
