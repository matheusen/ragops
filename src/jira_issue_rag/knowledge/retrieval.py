"""Busca: híbrida (denso + esparso, RRF), exata por página/frase, grafo, corrective RAG e rerank."""
from __future__ import annotations

import math
import re
from typing import Any

import httpx

from jira_issue_rag.infra.embeddings import EmbeddingError
from jira_issue_rag.infra.rerank import load_cross_encoder, reranker_status
from jira_issue_rag.knowledge import text_processing as tp
from jira_issue_rag.knowledge._common import (
    _GRAPH_CONNECTORS,
    _RRF_K,
    ARTICLE_COLLECTION,
    _SearchFilters,
    logger,
)
from jira_issue_rag.shared.models import (
    ArticleEvidencePath,
    ArticleSearchResult,
    GraphUsefulnessAssessment,
)

_REFERENCE_QUERY = re.compile(
    r"\b(?:refer[eê]ncias?|references?|bibliograf\w*|cita[cç][aã]o|cita[cç][oõ]es|citations?|doi|autor(?:es)?|authors?|et al)\b",
    re.IGNORECASE,
)


class RetrievalMixin:
    def search_knowledge(
        self,
        query: str,
        top_k: int = 8,
        collections: list[str] | None = None,
        **kwargs: Any,
    ) -> list[ArticleSearchResult]:
        """Busca em todas as coleções da base de conhecimento (articles + books) e funde os resultados.

        Coleções inexistentes ou vazias são puladas (sem rodar o corrective RAG à toa).
        """
        merged: list[ArticleSearchResult] = []
        seen_chunks: set[str] = set()
        seen_text: set[tuple[str, str]] = set()
        for collection in collections or self.settings.knowledge_collections():
            if self._qdrant_available() and not self._collection_points_count(collection):
                continue
            for item in self.search(query=query, top_k=top_k, collection=collection, **kwargs):
                text_key = (item.doc_id, tp.normalize_spaces(tp.fold(item.content))[:160])
                if item.chunk_id in seen_chunks or text_key in seen_text:
                    continue
                seen_chunks.add(item.chunk_id)
                seen_text.add(text_key)
                merged.append(item)
        merged.sort(key=lambda item: item.score, reverse=True)
        return merged[:top_k]

    def search(
        self,
        query: str,
        top_k: int = 8,
        collection: str = ARTICLE_COLLECTION,
        retrieval_policy: str = "auto",
        tenant_id: str | None = None,
        source_tags: list[str] | None = None,
        source_contains: str | None = None,
        exact_match_required: bool = False,
        enable_corrective_rag: bool = True,
        doc_ids: list[str] | None = None,
    ) -> list[ArticleSearchResult]:
        """Busca adaptativa: híbrida (RRF) por padrão, grafo quando a query pede, exata quando há aspas.

        `doc_ids` restringe a busca a documentos específicos (filtro aplicado no Qdrant)."""
        self.reranker_used = None
        self.reranker_fallback = None
        self._ensure_article_tenant_scope(collection=collection, tenant_id=tenant_id, operation="search")
        if self._qdrant_available() and not self._collection_points_count(collection):
            # Coleção inexistente ou vazia: nada a buscar, e não vale rodar o corrective RAG.
            if not self.settings.enable_graphrag:
                return []
        assessment = self.assess_graph_usefulness(query)
        filters = _SearchFilters(
            collection=collection,
            tenant_id=tenant_id,
            source_tags=tuple(sorted(set(source_tags or []))),
            source_contains=source_contains.strip() if source_contains else None,
            doc_ids=tuple(sorted({d for d in (doc_ids or []) if d})),
        )
        resolved_policy = self._resolve_retrieval_policy(
            query=query,
            requested_policy=retrieval_policy,
            assessment=assessment,
            exact_match_required=exact_match_required,
        )
        rerank_mode = self.settings.knowledge_reranker.strip().lower()
        candidate_limit = top_k if rerank_mode == "off" else min(50, top_k * 3)
        results = self._run_search_policy(
            query=query,
            top_k=candidate_limit,
            filters=filters,
            assessment=assessment,
            policy=resolved_policy,
        )
        if resolved_policy not in {"dense", "sparse"} and enable_corrective_rag and self._needs_corrective_pass(
            query, results[:top_k], exact_match_required=exact_match_required,
        ):
            corrected = self._run_corrective_search(
                query=query,
                top_k=top_k,
                filters=filters,
                assessment=assessment,
            )
            if corrected:
                results = self._rrf_fuse(
                    [results, corrected],
                    top_k=max(top_k * 2, 10),
                    retrieval_mode="corrective" if not results else results[0].retrieval_mode,
                    assessment=assessment,
                )
        return self._rerank_results(query, results)[:top_k]

    @classmethod
    def assess_graph_usefulness(cls, query: str) -> GraphUsefulnessAssessment:
        entities = cls._extract_entities(query, top_n=8)
        lowered = cls._normalize_ascii(query)
        signals: list[str] = []
        score = 0.0
        connector_hits = sorted(token for token in _GRAPH_CONNECTORS if token in lowered)
        if len(entities) >= 2:
            score += 0.35
            signals.append(f"{len(entities)} named entities in query")
        if len(entities) >= 3:
            score += 0.15
        if connector_hits:
            score += min(0.35, 0.08 * len(connector_hits))
            signals.append("graph-oriented connectors: " + ", ".join(connector_hits[:5]))
        if "multi-hop" in lowered or "multi hop" in lowered:
            score += 0.2
            signals.append("explicit multi-hop reasoning requested")
        if any(term in lowered for term in ("version", "versao", "versoes", "timeline", "before", "after", "conflict", "conflit", "contradict")):
            score += 0.15
            signals.append("temporal or conflict reasoning requested")
        if any(term in lowered for term in ("count", "sum", "aggregate", "across", "all", "evidenc", "dispers", "hidden", "oculta")):
            score += 0.1
            signals.append("aggregation or corpus-wide reasoning requested")
        score = min(score, 1.0)
        if score >= 0.8:
            mode = "graph-multi-hop"
            rationale = "query likely needs chained evidence across multiple entities"
        elif score >= 0.6:
            mode = "graph-bridge"
            rationale = "query benefits from relation-aware bridging between entities and chunks"
        elif score >= 0.4:
            mode = "graph-local"
            rationale = "query has enough explicit entities for graph-local expansion"
        else:
            mode = "vector-global"
            rationale = "query is broad or single-hop, so hybrid vector search is cheaper and safer"
        if not signals:
            signals.append("no strong multi-hop signal detected")
        return GraphUsefulnessAssessment(
            mode=mode,
            score=round(score, 4),
            rationale=rationale,
            signals=signals,
        )

    def retrieval_requires_human_review(
        self,
        query: str,
        results: list[ArticleSearchResult],
        *,
        exact_match_required: bool = False,
    ) -> bool:
        return self._needs_corrective_pass(query, results, exact_match_required=exact_match_required)

    @classmethod
    def _resolve_retrieval_policy(
        cls,
        *,
        query: str,
        requested_policy: str,
        assessment: GraphUsefulnessAssessment,
        exact_match_required: bool,
    ) -> str:
        policy = (requested_policy or "auto").strip().lower()
        if policy in {"adaptive", "auto"}:
            if exact_match_required or cls._looks_like_exact_query(query):
                return "exact-page"
            return assessment.mode
        if policy in {"vector", "vector-global", "hybrid"}:
            return "vector-global"
        if policy in {"dense", "dense-only"}:
            return "dense"
        if policy == "sparse":
            return "sparse"
        if policy in {"graph", "graph-local", "graph-bridge", "graph-multi-hop"}:
            return policy
        if policy in {"exact", "exact-page", "page-level"}:
            return "exact-page"
        if policy == "corrective":
            return "corrective"
        return assessment.mode

    @classmethod
    def _looks_like_exact_query(cls, query: str) -> bool:
        """Só pede busca exata quando o usuário realmente pede: aspas, página explícita ou "trecho exato".

        Antes qualquer apóstrofo ("what's") ou as palavras table/section/figure disparavam
        a busca exata, que olhava só os primeiros pontos da coleção.
        """
        if re.search(r"\"[^\"]{3,}\"|“[^”]{3,}”", query):
            return True
        lowered = cls._normalize_ascii(query)
        if re.search(r"\b(?:pagina|pag\.?|page|p\.)\s*\d{1,4}\b", lowered):
            return True
        if any(
            phrase in lowered
            for phrase in ("trecho exato", "texto exato", "frase exata", "citacao exata", "verbatim", "exact quote", "exact phrase", "literal quote")
        ):
            return True
        return bool(re.search(r"\b[A-Z]{2,}-\d{2,}\b", query))

    @classmethod
    def _rewrite_query_variants(cls, query: str, limit: int = 3) -> list[str]:
        variants = [query.strip()]
        entities = cls._extract_entities(query, top_n=5)
        if entities:
            variants.append(" ".join(entities))
        keywords = tp.query_terms(query, limit=6)
        if keywords:
            variants.append(" ".join(keywords))
        return list(dict.fromkeys(variant for variant in variants if variant))[: max(1, limit)]

    @classmethod
    def _needs_corrective_pass(
        cls,
        query: str,
        results: list[ArticleSearchResult],
        *,
        exact_match_required: bool,
    ) -> bool:
        """Decide se vale uma segunda rodada. Usa cobertura dos termos (calibrada em [0,1]),
        não o score bruto — scores de RRF/esparso não têm escala absoluta."""
        if not results:
            return True
        if exact_match_required and results[0].retrieval_mode != "exact-page":
            return True
        terms = cls._query_terms(query)
        coverage = cls._query_coverage(query, results)
        if len(terms) >= 2 and coverage < 0.5:
            return True
        entities = cls._extract_entities(query, top_n=5)
        if entities:
            corpus = cls._normalize_ascii(" ".join(item.content for item in results[:3]))
            if not any(cls._normalize_ascii(entity) in corpus for entity in entities):
                return True
        return False

    @classmethod
    def _query_terms(cls, query: str) -> list[str]:
        return tp.query_terms(query)

    @classmethod
    def _query_coverage(cls, query: str, results: list[ArticleSearchResult]) -> float:
        terms = cls._query_terms(query)[:8]
        if not terms or not results:
            return 0.0
        corpus = " ".join(f"{item.title} {item.section_title or ''} {item.content}" for item in results[:3])
        return tp.term_coverage(terms, corpus)

    def _run_search_policy(
        self,
        *,
        query: str,
        top_k: int,
        filters: _SearchFilters,
        assessment: GraphUsefulnessAssessment,
        policy: str,
    ) -> list[ArticleSearchResult]:
        if policy == "dense":
            return self._search_dense_only(query, top_k=top_k, filters=filters, assessment=assessment)
        if policy == "sparse":
            return self._search_qdrant(query, top_k=top_k, filters=filters, assessment=assessment, sparse_only=True)
        if policy == "exact-page":
            exact = self._search_exact_page(query, top_k=top_k, filters=filters, assessment=assessment)
            if exact:
                return exact
            return self._search_qdrant(query, top_k=top_k, filters=filters, assessment=assessment)
        if policy == "vector-global":
            vector_results = self._search_qdrant(query, top_k=top_k, filters=filters, assessment=assessment)
            if vector_results or not self.settings.enable_graphrag:
                return vector_results
            return self._search_graph_entities(query, top_k=top_k, filters=filters, assessment=assessment)
        if policy == "corrective":
            return self._run_corrective_search(query=query, top_k=top_k, filters=filters, assessment=assessment)

        graph_results = self._search_graph_entities(query, top_k=top_k, filters=filters, assessment=assessment)
        vector_results = self._search_qdrant(query, top_k=max(top_k, 4), filters=filters, assessment=assessment)
        if not graph_results:
            return vector_results[:top_k]
        return self._rrf_fuse(
            [graph_results, vector_results],
            top_k=top_k,
            retrieval_mode=policy,
            assessment=assessment,
        )

    def _run_corrective_search(
        self,
        *,
        query: str,
        top_k: int,
        filters: _SearchFilters,
        assessment: GraphUsefulnessAssessment,
    ) -> list[ArticleSearchResult]:
        ranked_lists: list[list[ArticleSearchResult]] = []
        for variant in self._rewrite_query_variants(query, limit=self.settings.retrieval_query_variants_limit):
            ranked_lists.append(self._search_qdrant(variant, top_k=max(top_k, 4), filters=filters, assessment=assessment))
            ranked_lists.append(self._search_exact_page(variant, top_k=max(top_k, 3), filters=filters, assessment=assessment))
            if self.settings.enable_graphrag:
                ranked_lists.append(self._search_graph_entities(variant, top_k=max(top_k, 3), filters=filters, assessment=assessment))
        return self._rrf_fuse(ranked_lists, top_k=max(top_k, 8), retrieval_mode="corrective", assessment=assessment)

    def _rrf_fuse(
        self,
        ranked_lists: list[list[ArticleSearchResult]],
        *,
        top_k: int,
        retrieval_mode: str,
        assessment: GraphUsefulnessAssessment,
        k: int = _RRF_K,
        attempted: int | None = None,
    ) -> list[ArticleSearchResult]:
        """Reciprocal Rank Fusion. Score normalizado em (0, 1]: 1.0 = 1º lugar em todas as listas.

        Substitui a antiga soma 0.5*esparso + 0.5*denso, que misturava escalas
        incompatíveis (produto escalar de contagens vs. cosseno).

        `attempted` = quantos buscadores rodaram. Normalizar por eles (e não só pelas
        listas não vazias) evita que o 1º lugar de um único buscador vire 1.0 quando o
        outro não achou nada — sinal de que o resultado é fraco."""
        non_empty = [ranked for ranked in ranked_lists if ranked]
        if not non_empty:
            return []
        scores: dict[str, float] = {}
        items: dict[str, ArticleSearchResult] = {}
        for ranked in non_empty:
            seen_here: set[str] = set()
            for rank, item in enumerate(ranked, start=1):
                key = item.chunk_id
                if key in seen_here:
                    continue
                seen_here.add(key)
                scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
                existing = items.get(key)
                if existing is None:
                    items[key] = item
                    continue
                dense_scores = [value for value in (existing.dense_score, item.dense_score) if value is not None]
                items[key] = existing.model_copy(update={
                    "entities": sorted(set([*existing.entities, *item.entities])),
                    "topics": list(dict.fromkeys([*existing.topics, *item.topics])),
                    "evidence_paths": [*existing.evidence_paths, *item.evidence_paths][:4],
                    "dense_score": max(dense_scores) if dense_scores else None,
                })
        max_possible = max(len(non_empty), attempted or 0) / (k + 1)
        fused = [
            items[key].model_copy(update={
                "score": round(min(1.0, scores[key] / max_possible), 4),
                "retrieval_mode": retrieval_mode,
                "graph_usefulness": assessment,
            })
            for key in scores
        ]
        fused.sort(key=lambda item: item.score, reverse=True)
        return fused[:top_k]

    @staticmethod
    def _semantic_relevance(item: ArticleSearchResult) -> float:
        """Cosseno do denso calibrado para [0,1]. Modelos semânticos dão ~0.3 para texto
        sem relação; o hashing local é lexical e já começa perto de zero."""
        if item.dense_score is None:
            return 0.0
        if (item.embedding_model or "").startswith("local"):
            return max(0.0, min(1.0, item.dense_score))
        return max(0.0, min(1.0, (item.dense_score - 0.3) / 0.5))

    def _rerank_results(self, query: str, results: list[ArticleSearchResult]) -> list[ArticleSearchResult]:
        """Reordena com um score comparável entre coleções e com significado absoluto.

        O RRF só diz a posição relativa: o 1º lugar de uma busca sem nada relevante
        também vira 1.0. Por isso o score final multiplica a fusão pela relevância
        absoluta (cobertura dos termos ou similaridade semântica, o que for maior):

        heuristic     : fusão * (0.35 + 0.65 * max(cobertura, semântica))
        cross-encoder : 0.7 * relevância neural + 0.3 * fusão
        off           : mantém a ordem da fusão
        """
        model, fallback = reranker_status(
            self.settings.knowledge_reranker.strip().lower(), self.settings.multilingual_reranker_model,
        )
        self.reranker_used = None
        self.reranker_fallback = fallback
        if model == "off" or not results:
            return results
        if model != "heuristic":
            try:
                scores = load_cross_encoder(model).predict([[query, item.content[:2000]] for item in results])
                reranked = [
                    item.model_copy(update={"score": round(0.7 * float(score) + 0.3 * item.score, 4)})
                    for item, score in zip(results, scores, strict=True)
                ]
                reranked.sort(key=lambda item: item.score, reverse=True)
                self.reranker_used = model
                return reranked
            except Exception as exc:
                self.reranker_fallback = f"Falha no reranker {model}. Foi usada a heurística."
                logger.warning("%s %s", self.reranker_fallback, exc)
        self.reranker_used = "heuristic"
        terms = self._query_terms(query)
        wants_references = bool(_REFERENCE_QUERY.search(query))
        reranked = []
        for item in results:
            coverage = tp.term_coverage(terms, f"{item.title} {item.section_title or ''} {item.content}") if terms else 0.0
            relevance = max(coverage, self._semantic_relevance(item))
            score = item.score * (0.35 + 0.65 * relevance)
            if item.chunk_kind == "references" and not wants_references:
                score *= 0.4  # lista de citações casa com muitos termos, mas não explica o assunto
            reranked.append(item.model_copy(update={"score": round(min(1.0, score), 4)}))
        reranked.sort(key=lambda item: item.score, reverse=True)
        return reranked

    def _quality_proxies(self, query: str, results: list[ArticleSearchResult]) -> dict[str, float]:
        if not results:
            return {
                "avg_score": 0.0,
                "precision_proxy": 0.0,
                "recall_proxy": 0.0,
                "faithfulness_proxy": 0.0,
            }
        top = results[: min(5, len(results))]
        avg_score = round(sum(item.score for item in top) / len(top), 4)
        coverage = self._query_coverage(query, top)
        faithfulness = round(
            sum(1 for item in top if coverage > 0 and self._normalize_ascii(query[:80]).split(" ")[0] in self._normalize_ascii(item.content))
            / len(top),
            4,
        )
        return {
            "avg_score": avg_score,
            "precision_proxy": min(1.0, round(avg_score, 4)),
            "recall_proxy": coverage,
            "faithfulness_proxy": faithfulness,
        }

    # ── Retrieval helpers ────────────────────────────────────────────────────

    def _qdrant_filter(
        self,
        filters: _SearchFilters,
        *,
        extra_must: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Filtro aplicado NO Qdrant (antes era em Python, depois do limit, e sumia com resultados)."""
        must: list[dict[str, Any]] = []
        if filters.tenant_id:
            must.append({"key": "tenant_id", "match": {"value": filters.tenant_id}})
        for tag in filters.source_tags:
            must.append({"key": "source_tags", "match": {"value": tag}})
        if filters.doc_ids:
            must.append({"key": "doc_id", "match": {"any": list(filters.doc_ids)}})
        must.extend(extra_must or [])
        return {"must": must} if must else None

    def _embed_query(self, query: str) -> tuple[list[float] | None, str | None]:
        """Embedding da query (com cache). Em falha, a busca segue só com o vetor esparso."""
        if query in self._query_vector_cache:
            return self._query_vector_cache[query]
        try:
            vector, model_id = self.embeddings.embed_text(query, purpose="query")
            result: tuple[list[float] | None, str | None] = (vector, model_id)
        except EmbeddingError as exc:
            logger.warning("Embedding da query falhou; usando só busca esparsa: %s", exc)
            result = (None, None)
        self._query_vector_cache[query] = result
        return result

    def _points_to_results(
        self,
        points: list[dict[str, Any]],
        *,
        filters: _SearchFilters,
        retrieval_mode: str,
        assessment: GraphUsefulnessAssessment,
        dense: bool = False,
    ) -> list[ArticleSearchResult]:
        results: list[ArticleSearchResult] = []
        for point in points:
            payload = point.get("payload") or {}
            if not self._payload_matches_filters(payload, filters):
                continue
            score = round(float(point.get("score", 0.0)), 4)
            result = self._result_from_payload(
                chunk_id=str(point.get("id")),
                payload=payload,
                score=score,
                retrieval_mode=retrieval_mode,
                assessment=assessment,
                evidence_paths=[],
            )
            if dense:
                result.dense_score = score
            results.append(result)
        return results

    def _query_points(self, collection: str, body: dict[str, Any]) -> list[dict[str, Any]]:
        return self._qdrant_points(self._qdrant("POST", f"/collections/{collection}/points/query", json_body=body))

    def _search_qdrant(
        self,
        query: str,
        *,
        top_k: int,
        filters: _SearchFilters,
        assessment: GraphUsefulnessAssessment,
        sparse_only: bool = False,
    ) -> list[ArticleSearchResult]:
        """Híbrida: esparso (IDF) + denso (só pontos do mesmo modelo de embedding), fundidos por RRF."""
        if not self._qdrant_available():
            return []
        candidate_limit = max(top_k * 6, 30) * (3 if filters.source_contains else 1)
        base_filter = self._qdrant_filter(filters)
        ranked_lists: list[list[ArticleSearchResult]] = []
        attempted = 0
        mode = "sparse" if sparse_only else "vector-global"
        try:
            sparse = self._build_sparse_vector(query, query_mode=True)
            if sparse["indices"]:
                attempted += 1
                body: dict[str, Any] = {"query": sparse, "using": "text", "limit": candidate_limit, "with_payload": True}
                if base_filter:
                    body["filter"] = base_filter
                ranked_lists.append(self._points_to_results(
                    self._query_points(filters.collection, body),
                    filters=filters, retrieval_mode=mode, assessment=assessment,
                ))
            dense_vector, model_id = (None, None) if sparse_only else self._embed_query(query)
            if dense_vector is not None:
                attempted += 1
                dense_filter = self._qdrant_filter(
                    filters,
                    extra_must=[{"key": "embedding_model", "match": {"value": model_id}}],
                )
                body = {"query": dense_vector, "using": "dense", "limit": candidate_limit, "with_payload": True, "filter": dense_filter}
                ranked_lists.append(self._points_to_results(
                    self._query_points(filters.collection, body),
                    filters=filters, retrieval_mode="vector-global", assessment=assessment, dense=True,
                ))
        except httpx.HTTPError as exc:
            logger.warning("Busca no Qdrant falhou (%s): %s", filters.collection, exc)
            if not ranked_lists:
                return []
        return self._rrf_fuse(
            ranked_lists,
            top_k=top_k,
            retrieval_mode=mode,
            assessment=assessment,
            attempted=attempted,
        )

    def _search_dense_only(
        self,
        query: str,
        *,
        top_k: int,
        filters: _SearchFilters,
        assessment: GraphUsefulnessAssessment,
    ) -> list[ArticleSearchResult]:
        if not self._qdrant_available():
            return []
        dense_vector, model_id = self._embed_query(query)
        if dense_vector is None:
            return []
        try:
            points = self._query_points(filters.collection, {
                "query": dense_vector,
                "using": "dense",
                "limit": max(top_k * 6, 30),
                "with_payload": True,
                "filter": self._qdrant_filter(
                    filters,
                    extra_must=[{"key": "embedding_model", "match": {"value": model_id}}],
                ),
            })
        except httpx.HTTPError:
            return []
        return self._points_to_results(points, filters=filters, retrieval_mode="dense", assessment=assessment, dense=True)[:top_k]

    def _search_exact_page(
        self,
        query: str,
        *,
        top_k: int,
        filters: _SearchFilters,
        assessment: GraphUsefulnessAssessment,
    ) -> list[ArticleSearchResult]:
        """Busca exata: frases entre aspas, página citada e termos (com limite de palavra).

        Candidatos vêm de filtros do próprio Qdrant (texto e página) + busca esparsa —
        não mais dos primeiros 250 pontos da coleção.
        """
        if not self._qdrant_available():
            return []
        phrases = [
            part.strip()
            for match in re.findall(r"\"([^\"]+)\"|“([^”]+)”", query)
            for part in match
            if part.strip()
        ]
        page_refs = sorted({int(number) for number in re.findall(
            r"\b(?:p[aá]gina|p[aá]g\.?|page|p\.)\s*(\d{1,4})\b", query, flags=re.IGNORECASE,
        )})
        terms = self._query_terms(query)[:10]
        base_filter = self._qdrant_filter(filters) or {"must": []}
        candidates: dict[str, dict[str, Any]] = {}

        def scroll(extra: list[dict[str, Any]], limit: int = 200) -> None:
            body = {
                "filter": {"must": [*base_filter.get("must", []), *extra]},
                "limit": limit,
                "with_payload": True,
                "with_vector": False,
            }
            try:
                response = self._qdrant("POST", f"/collections/{filters.collection}/points/scroll", json_body=body)
            except httpx.HTTPError:
                return
            for point in (response.get("result") or {}).get("points") or []:
                candidates.setdefault(str(point.get("id")), point)

        for phrase in phrases[:3]:
            scroll([{"key": "content", "match": {"text": phrase}}])
        if page_refs:
            scroll([{"key": "page_number", "match": {"any": page_refs}}])
        sparse = self._build_sparse_vector(query, query_mode=True)
        if sparse["indices"]:
            body: dict[str, Any] = {"query": sparse, "using": "text", "limit": max(100, top_k * 20), "with_payload": True}
            if base_filter.get("must"):
                body["filter"] = base_filter
            try:
                for point in self._query_points(filters.collection, body):
                    candidates.setdefault(str(point.get("id")), point)
            except httpx.HTTPError:
                pass

        normalized_phrases = [tp.normalize_spaces(self._normalize_ascii(phrase)) for phrase in phrases]
        results: list[ArticleSearchResult] = []
        for point_id, point in candidates.items():
            payload = point.get("payload") or {}
            if not self._payload_matches_filters(payload, filters):
                continue
            haystack = tp.normalize_spaces(self._normalize_ascii(
                f"{payload.get('title', '')}\n{payload.get('section_title', '')}\n{payload.get('content', '')}"
            ))
            phrase_ratio = (
                sum(1 for phrase in normalized_phrases if phrase in haystack) / len(normalized_phrases)
                if normalized_phrases else 0.0
            )
            coverage = tp.term_coverage(terms, haystack) if terms else 0.0
            page_hit = bool(page_refs) and payload.get("page_number") in page_refs
            if not phrase_ratio and coverage < 0.5 and not page_hit:
                continue
            exactness = min(1.0, 0.55 * phrase_ratio + 0.35 * coverage + (0.1 if page_hit else 0.0))
            results.append(
                self._result_from_payload(
                    chunk_id=point_id,
                    payload=payload,
                    score=round(exactness, 4),
                    retrieval_mode="exact-page",
                    assessment=assessment,
                    evidence_paths=[],
                )
            )
        results.sort(key=lambda item: item.score, reverse=True)
        return results[:top_k]

    def _search_graph_entities(
        self,
        query: str,
        *,
        top_k: int,
        filters: _SearchFilters,
        assessment: GraphUsefulnessAssessment,
    ) -> list[ArticleSearchResult]:
        if not self.settings.enable_graphrag or not self.settings.neo4j_url:
            return []
        entities = self._extract_entities(query, top_n=8)
        if not entities:
            return []
        driver = self._neo4j_driver()
        if driver is None:
            return []
        entity_keys = [self._normalize_ascii(entity) for entity in entities]
        records: list[ArticleSearchResult] = []
        try:
            with driver.session(database=self.settings.neo4j_database) as session:
                rows = session.run(
                    """
                    MATCH (e:Entity)
                    WHERE e.key IN $entity_keys
                    MATCH (e)<-[:MENTIONS_ENTITY]-(s:Sentence)<-[:HAS_SENTENCE]-(c:Chunk)<-[:HAS_CHUNK]-(a:Article)
                    WHERE coalesce(a.collection, $collection) = $collection
                    WITH a, c,
                         collect(DISTINCT e.name) AS matched_entities,
                         collect(DISTINCT s.text)[0..2] AS matched_sentences,
                         count(DISTINCT e) AS entity_hits
                    RETURN a.id AS doc_id,
                           a.title AS title,
                           a.path AS source_path,
                           a.collection AS collection,
                           a.tenant_id AS tenant_id,
                           coalesce(a.source_tags, []) AS source_tags,
                           a.canonical_title AS canonical_title,
                           a.published_at AS published_at,
                           a.published_year AS published_year,
                           a.version_label AS version_label,
                           c.id AS chunk_id,
                           c.chunk_index AS chunk_index,
                           c.content AS content,
                           c.chunk_kind AS chunk_kind,
                           c.page_number AS page_number,
                           c.section_title AS section_title,
                           c.page_span AS page_span,
                           c.table_title AS table_title,
                           c.figure_caption AS figure_caption,
                           c.local_context AS local_context,
                           c.global_context AS global_context,
                           coalesce(c.topics, []) AS topics,
                           coalesce(c.entities, []) AS entities,
                           matched_entities,
                           matched_sentences,
                           entity_hits
                    ORDER BY entity_hits DESC, c.chunk_index ASC
                    LIMIT $limit
                    """,
                    entity_keys=entity_keys,
                    collection=filters.collection,
                    limit=max(top_k * 2, 6),
                )
                for row in rows:
                    row_data = dict(row)
                    matched_entities = list(row_data.get("matched_entities") or [])
                    chunk_entities = list(row_data.get("entities") or [])
                    bridge_entities = [entity for entity in chunk_entities if entity not in matched_entities][:1]
                    path_nodes = [*matched_entities[:2], *bridge_entities, row_data.get("title", "")]
                    summary_text = " | ".join((row_data.get("matched_sentences") or [])[:2])
                    path = ArticleEvidencePath(
                        path_id=f"path:{row_data.get('chunk_id')}",
                        relation=assessment.mode,
                        nodes=[node for node in path_nodes if node],
                        score=float(row_data.get("entity_hits", 0.0)),
                        summary=summary_text[:320],
                    )
                    payload = {
                        key: row_data.get(key)
                        for key in (
                            "doc_id", "tenant_id", "title", "source_path", "chunk_index", "content", "chunk_kind",
                            "page_number", "section_title", "page_span", "table_title", "figure_caption",
                            "local_context", "global_context", "topics", "entities", "canonical_title",
                            "published_at", "published_year", "version_label", "source_tags",
                        )
                    }
                    payload["collection"] = row_data.get("collection") or filters.collection
                    records.append(
                        self._result_from_payload(
                            chunk_id=row_data.get("chunk_id", ""),
                            payload={key: value for key, value in payload.items() if value is not None},
                            score=round(float(row_data.get("entity_hits", 0.0)) + 0.25, 4),
                            retrieval_mode=assessment.mode,
                            assessment=assessment,
                            evidence_paths=[path],
                        )
                    )
        except Exception as exc:
            logger.warning("Busca no grafo falhou: %s", exc)
            return []
        records = [record for record in records if self._payload_matches_filters(record.model_dump(mode="json"), filters)]
        records.sort(key=lambda item: item.score, reverse=True)
        return records[:top_k]

    def _merge_ranked_results(
        self,
        primary: list[ArticleSearchResult],
        secondary: list[ArticleSearchResult],
        *,
        top_k: int,
        retrieval_mode: str,
        assessment: GraphUsefulnessAssessment,
    ) -> list[ArticleSearchResult]:
        """Mantido por compatibilidade: agora é RRF."""
        return self._rrf_fuse([primary, secondary], top_k=top_k, retrieval_mode=retrieval_mode, assessment=assessment)

    @classmethod
    def _result_from_payload(
        cls,
        *,
        chunk_id: str,
        payload: dict[str, Any],
        score: float,
        retrieval_mode: str,
        assessment: GraphUsefulnessAssessment,
        evidence_paths: list[ArticleEvidencePath],
    ) -> ArticleSearchResult:
        return ArticleSearchResult(
            chunk_id=chunk_id,
            doc_id=payload.get("doc_id", ""),
            title=payload.get("title", ""),
            chunk_index=int(payload.get("chunk_index", 0) or 0),
            content=cls.clean_chunk_text(payload.get("content", "")),
            topics=list(payload.get("topics") or []),
            entities=list(payload.get("entities") or []),
            score=score,
            collection=payload.get("collection", ARTICLE_COLLECTION),
            tenant_id=payload.get("tenant_id"),
            source_tags=list(payload.get("source_tags") or []),
            source_path=payload.get("source_path", ""),
            canonical_title=payload.get("canonical_title"),
            published_at=payload.get("published_at"),
            published_year=payload.get("published_year"),
            version_label=payload.get("version_label"),
            chunk_kind=payload.get("chunk_kind", "text"),
            page_number=payload.get("page_number"),
            section_title=payload.get("section_title"),
            page_span=payload.get("page_span"),
            table_title=payload.get("table_title"),
            figure_caption=payload.get("figure_caption"),
            local_context=payload.get("local_context"),
            global_context=payload.get("global_context"),
            retrieval_mode=retrieval_mode,
            graph_usefulness=assessment,
            evidence_paths=evidence_paths,
            image_path=payload.get("image_path") or None,
            minio_key=payload.get("minio_key") or None,
            embedding_model=payload.get("embedding_model"),
        )

    @classmethod
    def _payload_matches_filters(cls, payload: dict[str, Any], filters: _SearchFilters) -> bool:
        if filters.tenant_id and payload.get("tenant_id") != filters.tenant_id:
            return False
        if filters.doc_ids and payload.get("doc_id") not in filters.doc_ids:
            return False
        if filters.source_tags:
            payload_tags = {str(tag) for tag in payload.get("source_tags", [])}
            if not set(filters.source_tags).issubset(payload_tags):
                return False
        if filters.source_contains:
            haystack = cls._normalize_ascii(
                f"{payload.get('source_path', '')} {payload.get('title', '')} {payload.get('section_title', '')}"
            )
            if cls._normalize_ascii(filters.source_contains) not in haystack:
                return False
        return True
