"""Benchmark de modos de busca, avaliação de recuperação e destilação para modelos pequenos."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from jira_issue_rag.knowledge._common import (
    ARTICLE_COLLECTION,
    _SearchFilters,
)
from jira_issue_rag.shared.models import (
    ArticleBenchmarkResponse,
    ArticleBenchmarkScenarioResult,
    ArticleDistillation,
    ArticleRetrievalEvaluationExample,
    ArticleRetrievalEvaluationExampleResult,
    ArticleRetrievalEvaluationResponse,
    ArticleSearchResult,
    EvaluationMetric,
    GraphUsefulnessAssessment,
)


class EvaluationMixin:
    def benchmark_query_modes(
        self,
        query: str,
        top_k: int = 6,
        collection: str = ARTICLE_COLLECTION,
        tenant_id: str | None = None,
        source_tags: list[str] | None = None,
        source_contains: str | None = None,
        exact_match_required: bool = False,
        enable_corrective_rag: bool = True,
    ) -> ArticleBenchmarkResponse:
        self._ensure_article_tenant_scope(collection=collection, tenant_id=tenant_id, operation="benchmark")
        assessment = self.assess_graph_usefulness(query)
        filters = _SearchFilters(
            collection=collection,
            tenant_id=tenant_id,
            source_tags=tuple(sorted(set(source_tags or []))),
            source_contains=source_contains.strip() if source_contains else None,
        )
        scenarios: list[ArticleBenchmarkScenarioResult] = []
        for label, runner in [
            ("sparse", lambda: self._search_qdrant(query, top_k=top_k, filters=filters, assessment=assessment, sparse_only=True)),
            ("dense", lambda: self._search_dense_only(query, top_k=top_k, filters=filters, assessment=assessment)),
            ("hybrid", lambda: self._search_qdrant(query, top_k=top_k, filters=filters, assessment=assessment)),
            ("graph", lambda: self._search_graph_entities(query, top_k=top_k, filters=filters, assessment=assessment)),
            ("exact-page", lambda: self._search_exact_page(query, top_k=top_k, filters=filters, assessment=assessment)),
            ("adaptive", lambda: self.search(query, top_k=top_k, collection=collection, tenant_id=tenant_id, source_tags=source_tags, source_contains=source_contains, exact_match_required=exact_match_required, enable_corrective_rag=False)),
            ("corrective", lambda: self._run_corrective_search(query=query, top_k=top_k, filters=filters, assessment=assessment) if enable_corrective_rag else []),
        ]:
            started = time.perf_counter()
            try:
                results = runner()
            except Exception:
                results = []
            elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            metrics = self._quality_proxies(query, results)
            scenarios.append(
                ArticleBenchmarkScenarioResult(
                    mode=label,
                    retrieval_mode=(results[0].retrieval_mode if results else label),
                    latency_ms=elapsed_ms,
                    result_count=len(results),
                    avg_score=metrics["avg_score"],
                    precision_proxy=metrics["precision_proxy"],
                    recall_proxy=metrics["recall_proxy"],
                    faithfulness_proxy=metrics["faithfulness_proxy"],
                    top_doc_ids=[item.doc_id for item in results[:top_k]],
                    top_titles=[item.title for item in results[:top_k]],
                )
            )
        return ArticleBenchmarkResponse(
            query=query,
            recommended_mode=self._resolve_retrieval_policy(
                query=query,
                requested_policy="auto",
                assessment=assessment,
                exact_match_required=exact_match_required,
            ),
            graph_usefulness=assessment,
            scenarios=scenarios,
            provider_options=self._provider_benchmark_options(),
        )

    def evaluate_retrieval(
        self,
        *,
        dataset_path: str | None = None,
        examples: list[ArticleRetrievalEvaluationExample] | None = None,
    ) -> ArticleRetrievalEvaluationResponse:
        loaded_examples = list(examples or [])
        if dataset_path:
            payload = Path(dataset_path).read_text(encoding="utf-8")
            loaded_examples = [
                ArticleRetrievalEvaluationExample.model_validate(item)
                for item in self._load_json_list(payload)
            ]

        results: list[ArticleRetrievalEvaluationExampleResult] = []
        doc_hits = 0
        page_hits = 0
        page_annotated = 0
        chunk_hits = 0
        chunk_annotated = 0
        term_hits = 0
        term_annotated = 0
        reciprocal_rank_total = 0.0
        avg_score_total = 0.0

        for example in loaded_examples:
            self._ensure_article_tenant_scope(
                collection=example.collection,
                tenant_id=example.tenant_id,
                operation="evaluate",
            )
            started = time.perf_counter()
            ranked = self.search(
                query=example.query,
                top_k=example.top_k,
                collection=example.collection,
                retrieval_policy=example.retrieval_policy,
                tenant_id=example.tenant_id,
                source_tags=example.source_tags,
                source_contains=example.source_contains,
                exact_match_required=example.exact_match_required,
                enable_corrective_rag=example.enable_corrective_rag,
            )
            latency_ms = round((time.perf_counter() - started) * 1000, 2)
            doc_hit, reciprocal_rank = self._doc_match_metrics(example, ranked)
            page_hit = self._page_match(example, ranked)
            chunk_kind_hit = self._chunk_kind_match(example, ranked)
            must_include_terms_hit = self._required_terms_match(example, ranked)
            avg_score = round(sum(item.score for item in ranked[: min(5, len(ranked))]) / max(1, min(5, len(ranked))), 4)
            results.append(
                ArticleRetrievalEvaluationExampleResult(
                    query=example.query,
                    retrieval_policy=example.retrieval_policy,
                    result_count=len(ranked),
                    top_doc_ids=[item.doc_id for item in ranked[: example.top_k]],
                    top_titles=[item.title for item in ranked[: example.top_k]],
                    top_page_numbers=[item.page_number for item in ranked[: example.top_k] if item.page_number is not None],
                    top_chunk_kinds=[item.chunk_kind for item in ranked[: example.top_k]],
                    doc_hit=doc_hit,
                    page_hit=page_hit,
                    chunk_kind_hit=chunk_kind_hit,
                    must_include_terms_hit=must_include_terms_hit,
                    reciprocal_rank=reciprocal_rank,
                    avg_score=avg_score,
                    latency_ms=latency_ms,
                    reranker_used=self.reranker_used,
                )
            )
            doc_hits += int(doc_hit)
            reciprocal_rank_total += reciprocal_rank
            avg_score_total += avg_score
            if example.expected_page_numbers:
                page_annotated += 1
                page_hits += int(page_hit)
            if example.expected_chunk_kind:
                chunk_annotated += 1
                chunk_hits += int(chunk_kind_hit)
            if example.must_include_terms:
                term_annotated += 1
                term_hits += int(must_include_terms_hit)

        total = max(1, len(results))
        metrics = [
            EvaluationMetric(name="doc_hit_rate", value=doc_hits / total),
            EvaluationMetric(name="mrr", value=reciprocal_rank_total / total),
            EvaluationMetric(name="avg_top_score", value=avg_score_total / total),
        ]
        if page_annotated:
            metrics.append(EvaluationMetric(name="page_hit_rate", value=page_hits / page_annotated))
        if chunk_annotated:
            metrics.append(EvaluationMetric(name="chunk_kind_hit_rate", value=chunk_hits / chunk_annotated))
        if term_annotated:
            metrics.append(EvaluationMetric(name="must_include_terms_hit_rate", value=term_hits / term_annotated))

        return ArticleRetrievalEvaluationResponse(
            dataset_path=dataset_path,
            total_examples=len(results),
            metrics=metrics,
            examples=results,
        )

    def distill_for_small_model(
        self,
        query: str,
        results: list[ArticleSearchResult],
        assessment: GraphUsefulnessAssessment | None = None,
    ) -> ArticleDistillation:
        effective_assessment = assessment or self.assess_graph_usefulness(query)
        top_results = results[:4]
        key_entities = sorted({entity for item in top_results for entity in item.entities})[:10]
        key_topics = sorted({topic for item in top_results for topic in item.topics})[:10]
        evidence_paths = [path for item in top_results for path in item.evidence_paths][:4]
        bullets = [
            f"- Query intent: {effective_assessment.mode} ({effective_assessment.rationale})",
        ]
        if key_entities:
            bullets.append(f"- Entities: {', '.join(key_entities[:8])}")
        if key_topics:
            bullets.append(f"- Topics: {', '.join(key_topics[:8])}")
        for item in top_results:
            snippet = " ".join(item.content.split())[:260]
            bullets.append(
                f"- Evidence [{item.title} #{item.chunk_index}] score={item.score:.3f}: {snippet}"
            )
        if evidence_paths:
            for path in evidence_paths[:3]:
                bullets.append(f"- Path {path.relation}: {' -> '.join(path.nodes[:6])}")
        return ArticleDistillation(
            mode="small-model-graph-distilled",
            context_text="\n".join(bullets).strip(),
            key_entities=key_entities,
            key_topics=key_topics,
            evidence_paths=evidence_paths,
        )

    @staticmethod
    def _load_json_list(payload: str) -> list[dict[str, Any]]:
        loaded = json.loads(payload)
        if not isinstance(loaded, list):
            raise ValueError("Article retrieval dataset must be a JSON list.")
        return loaded

    @classmethod
    def _doc_match_metrics(
        cls,
        example: ArticleRetrievalEvaluationExample,
        results: list[ArticleSearchResult],
    ) -> tuple[bool, float]:
        for index, item in enumerate(results, start=1):
            if cls._matches_expected_document(example, item):
                return True, round(1.0 / index, 4)
        return False, 0.0

    @classmethod
    def _matches_expected_document(
        cls,
        example: ArticleRetrievalEvaluationExample,
        result: ArticleSearchResult,
    ) -> bool:
        if example.expected_doc_ids and result.doc_id in set(example.expected_doc_ids):
            return True
        if example.expected_title_contains:
            title = cls._normalize_ascii(result.title)
            if any(cls._normalize_ascii(term) in title for term in example.expected_title_contains):
                return True
        if example.expected_source_contains:
            source_path = cls._normalize_ascii(result.source_path)
            if any(cls._normalize_ascii(term) in source_path for term in example.expected_source_contains):
                return True
        return False

    @classmethod
    def _page_match(
        cls,
        example: ArticleRetrievalEvaluationExample,
        results: list[ArticleSearchResult],
    ) -> bool:
        if not example.expected_page_numbers:
            return False
        expected = set(example.expected_page_numbers)
        document_labeled = example.expected_doc_ids or example.expected_title_contains or example.expected_source_contains
        return any(
            item.page_number in expected
            and (not document_labeled or cls._matches_expected_document(example, item))
            for item in results
        )

    @staticmethod
    def _chunk_kind_match(
        example: ArticleRetrievalEvaluationExample,
        results: list[ArticleSearchResult],
    ) -> bool:
        if not example.expected_chunk_kind:
            return False
        expected = example.expected_chunk_kind.strip().lower()
        return any(item.chunk_kind.strip().lower() == expected for item in results)

    @classmethod
    def _required_terms_match(
        cls,
        example: ArticleRetrievalEvaluationExample,
        results: list[ArticleSearchResult],
    ) -> bool:
        if not example.must_include_terms:
            return False
        haystack = cls._normalize_ascii(" ".join(item.content for item in results[: min(3, len(results))]))
        return all(cls._normalize_ascii(term) in haystack for term in example.must_include_terms)

    def _provider_benchmark_options(self) -> list[dict[str, Any]]:
        options = [
            ("openai", self.settings.openai_model, 900, "$$$", False),
            ("gemini", self.settings.gemini_model, 700, "$$", False),
            ("ollama", self.settings.ollama_model, 1400, "$", True),
            ("ollm", self.settings.ollm_model, 1800, "$", True),
            ("mock", self.settings.primary_model, 50, "free", True),
        ]
        return [
            {
                "provider": provider,
                "model": model,
                "estimated_latency_ms": latency,
                "estimated_relative_cost": cost,
                "local": local,
            }
            for provider, model, latency, cost, local in options
        ]
