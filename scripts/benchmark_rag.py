"""Compare retrieval modes against annotated documents and pages in Qdrant."""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from pathlib import Path

from jira_issue_rag.core.config import get_settings
from jira_issue_rag.infra.rerank import load_cross_encoder, reranker_status
from jira_issue_rag.knowledge.store import ArticleStore
from jira_issue_rag.shared.models import ArticleRetrievalEvaluationExample
from jira_issue_rag.validation.qdrant_store import QdrantStore


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path, help="JSON list of annotated retrieval questions")
    parser.add_argument("--neural", action="store_true", help="Also run the local multilingual cross-encoder")
    args = parser.parse_args()
    examples = [ArticleRetrievalEvaluationExample.model_validate(item)
                for item in json.loads(args.dataset.read_text(encoding="utf-8"))]
    if not examples:
        parser.error("The benchmark dataset is empty.")
    settings = get_settings()
    qdrant = QdrantStore(settings)
    if not qdrant.is_available():
        parser.error("Qdrant retrieval must be configured and enabled.")
    embedding_model = qdrant.embeddings.model_id()
    for collection in sorted({item.collection for item in examples}):
        index = qdrant.inspect_collection(collection, embedding_model, "embedding_model")
        if index["status"] != "ready" or not index.get("compatible_model"):
            parser.error(f"Index '{collection}' has no compatible evidence for '{embedding_model}'.")
    qdrant.embeddings.embed_text("warmup")
    scenarios = [("sparse", "off"), ("dense", "off"), ("hybrid", "off"), ("hybrid", "heuristic")]
    if args.neural:
        model, fallback = reranker_status("multilingual", settings.multilingual_reranker_model)
        if fallback:
            parser.error(fallback)
        # Warm up before measuring the queries. A model-load error cannot silently become a baseline.
        load_cross_encoder(model).predict([["warmup", "warmup"]])
        scenarios.append(("hybrid", "multilingual"))

    for policy, reranker in scenarios:
        store = ArticleStore(settings.model_copy(update={"knowledge_reranker": reranker, "enable_graphrag": False}))
        result = store.evaluate_retrieval(examples=[
            item.model_copy(update={"retrieval_policy": policy, "enable_corrective_rag": False})
            for item in examples
        ])
        times = sorted(item.latency_ms for item in result.examples)
        print(json.dumps({
            "policy": policy,
            "reranker_requested": reranker,
            "reranker_used": dict(Counter(item.reranker_used or "off-or-empty" for item in result.examples)),
            "questions": result.total_examples,
            "latency_p95_ms": times[math.ceil(len(times) * 0.95) - 1],
            **{metric.name: round(metric.value, 4) for metric in result.metrics},
        }), flush=True)


if __name__ == "__main__":
    main()
