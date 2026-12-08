"""Conexões entre trechos e livros — o que liga o livro A aos livros B, C, …

Tudo parte dos vetores densos já gravados no Qdrant (não chama o modelo de embedding de novo):

  - related_passages(chunk_id): trechos parecidos no MESMO livro (fora da vizinhança imediata),
    trechos parecidos nos OUTROS livros e referências explícitas do texto ("ver Capítulo 5",
    "Figura 3.2") resolvidas para o trecho certo.
  - document_connections(doc_id): amostra trechos do livro, procura correspondências nos outros
    e agrega por livro (força, nº de trechos conectados e as melhores "pontes" trecho↔trecho).
  - library_bridges(): as mesmas conexões para a base inteira, em forma de arestas para o mindmap.

Só pontos do mesmo modelo de embedding são comparados (vetores de modelos diferentes não são
comparáveis). Os resultados ficam em cache até a próxima ingestão.
"""
from __future__ import annotations

import math
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from jira_issue_rag.core.config import PROJECT_ROOT
from jira_issue_rag.knowledge import text_processing as tp
from jira_issue_rag.knowledge._common import _GRAPH_VERSION, logger
from jira_issue_rag.shared.models import (
    DocumentConnectionsResponse,
    KnowledgeBridge,
    KnowledgeBridgeEdge,
    KnowledgeBridgesResponse,
    KnowledgeDocumentDetail,
    KnowledgeDocumentLink,
    KnowledgePassage,
    KnowledgeReference,
    RelatedPassagesResponse,
)

# Campos lidos do payload para montar um KnowledgePassage (sem vetores).
_PASSAGE_FIELDS = [
    "doc_id", "title", "collection", "chunk_index", "chunk_kind", "page_number", "page_span",
    "section_title", "content", "embedding_model",
]
_META_FIELDS = [f for f in _PASSAGE_FIELDS if f != "content"]
_NON_TEXT_KINDS = {"figure", "image", "references"}

# Limiares de força (0..1, ver _link_strength). Trechos abaixo não viram conexão.
_MIN_PASSAGE_STRENGTH = 0.35
_MIN_BRIDGE_STRENGTH = 0.45
_INTERNAL_MIN_DISTANCE = 4  # chunks: abaixo disso é só continuação do mesmo trecho

_XREF = re.compile(
    r"\b(?P<kind>cap[ií]tulos?|chapters?|se[cç](?:[aã]o|[oõ]es)|sections?|figuras?|figures?|fig\.|tabelas?|tables?)"
    r"\s+(?P<num>\d{1,3}(?:\.\d{1,3})*)",
    re.IGNORECASE,
)
_XREF_KIND = {
    "cap": "chapter", "chap": "chapter", "se": "section", "sec": "section",
    "fig": "figure", "tab": "table",
}
_XREF_LABEL = {"chapter": "Capítulo", "section": "Seção", "figure": "Figura", "table": "Tabela"}

_LINK_CACHE: dict[tuple, Any] = {}
_LINK_CACHE_LOCK = threading.Lock()
_LINK_CACHE_MAX = 256


def chunk_point_id(doc_id: str, chunk_index: int) -> str:
    """Id do ponto no Qdrant: determinístico, igual ao gerado na ingestão."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc_id}:chunk:{chunk_index}"))


def _xref_kind(raw: str) -> str | None:
    folded = tp.fold(raw)
    for prefix in ("chap", "cap", "sec", "se", "fig", "tab"):
        if folded.startswith(prefix):
            return _XREF_KIND[prefix]
    return None


def _snippet(text: str, limit: int = 320) -> str:
    clean = tp.normalize_spaces(text or "")
    if len(clean) <= limit:
        return clean
    cut = clean[:limit].rsplit(" ", 1)[0]
    return cut + " …"


class LinkingMixin:
    # ── Utilidades ───────────────────────────────────────────────────────────

    @staticmethod
    def _calibration(model_id: str | None) -> tuple[float, float]:
        """(piso, faixa) do cosseno trecho↔trecho. Modelos semânticos dão ~0.3 para textos sem
        relação. O hashing local é lexical e as palavras comuns já levam dois trechos quaisquer
        a ~0.35, então o piso é mais alto."""
        if (model_id or "").startswith("local"):
            return 0.4, 0.45
        return 0.3, 0.5

    @classmethod
    def _link_strength(cls, score: float | None, model_id: str | None) -> float:
        """Cosseno calibrado para 0..1: 0 = sem relação, ~0.6+ = mesmo assunto."""
        if score is None:
            return 0.0
        floor, span = cls._calibration(model_id)
        return round(max(0.0, min(1.0, (score - floor) / span)), 4)

    @classmethod
    def _strength_threshold(cls, strength: float, model_id: str | None) -> float:
        """Inverso de _link_strength: o cosseno mínimo para atingir `strength` (vai como score_threshold)."""
        floor, span = cls._calibration(model_id)
        return floor + span * strength

    @staticmethod
    def _lexical_only(model_id: str | None) -> bool:
        return (model_id or "").startswith("local")

    @staticmethod
    def _shared_terms(left: str, right: str, limit: int = 5) -> list[str]:
        """Termos de conteúdo que aparecem nos dois trechos — mostrados como 'por que estão ligados'."""
        left_terms = tp.query_terms(left)
        right_set = set(tp.query_terms(right))
        shared: list[str] = []
        for term in left_terms:
            if term in right_set and term not in shared and tp.is_meaningful_topic(term):
                shared.append(term)
            if len(shared) >= limit:
                break
        return shared

    def _passage(
        self,
        point_id: str,
        payload: dict[str, Any],
        *,
        score: float | None = None,
        with_content: bool = False,
        shared_with: str | None = None,
    ) -> KnowledgePassage:
        content = self.clean_chunk_text(payload.get("content") or "")
        model_id = payload.get("embedding_model")
        return KnowledgePassage(
            chunk_id=str(point_id),
            doc_id=payload.get("doc_id", ""),
            title=payload.get("title") or "",
            collection=payload.get("collection"),
            chunk_index=int(payload.get("chunk_index") or 0),
            chunk_kind=payload.get("chunk_kind") or "text",
            page_number=payload.get("page_number"),
            page_span=payload.get("page_span"),
            section_title=payload.get("section_title"),
            snippet=_snippet(content),
            content=content if with_content else None,
            score=None if score is None else round(float(score), 4),
            strength=None if score is None else self._link_strength(float(score), model_id),
            shared_terms=self._shared_terms(shared_with, content) if shared_with else [],
        )

    def _retrieve_points(
        self,
        collection: str,
        ids: list[str],
        *,
        with_vector: bool = False,
        fields: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        if not ids:
            return []
        body: dict[str, Any] = {
            "ids": ids,
            "with_payload": fields if fields else True,
            "with_vector": ["dense"] if with_vector else False,
        }
        try:
            response = self._qdrant("POST", f"/collections/{collection}/points", json_body=body)
        except httpx.HTTPStatusError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return []
            raise
        return list(response.get("result") or [])

    @staticmethod
    def _dense_of(point: dict[str, Any]) -> list[float] | None:
        vector = point.get("vector")
        if isinstance(vector, dict):
            vector = vector.get("dense")
        return vector if isinstance(vector, list) and vector else None

    def _populated_collections(self) -> list[str]:
        return [name for name in self.settings.knowledge_collections() if self._collection_points_count(name)]

    def _locate_chunk(self, chunk_id: str) -> tuple[str, dict[str, Any]] | None:
        """Acha o ponto (com o vetor denso) em alguma coleção da base."""
        for collection in self._populated_collections():
            points = self._retrieve_points(collection, [chunk_id], with_vector=True)
            if points:
                return collection, points[0]
        return None

    def _cache_signature(self) -> tuple:
        names = self.settings.knowledge_collections()
        counts = tuple(
            (name, (self._collection_info(name, max_age=5.0) or {}).get("points_count")) for name in names
        )
        return (self.settings.qdrant_url, counts, _GRAPH_VERSION[0])

    def _cached(self, key: tuple, compute):
        full_key = (*key, self._cache_signature())
        with _LINK_CACHE_LOCK:
            if full_key in _LINK_CACHE:
                return _LINK_CACHE[full_key]
        value = compute()
        with _LINK_CACHE_LOCK:
            if len(_LINK_CACHE) >= _LINK_CACHE_MAX:
                _LINK_CACHE.clear()
            _LINK_CACHE[full_key] = value
        return value

    @staticmethod
    def _model_filter(model_id: str | None) -> list[dict[str, Any]]:
        return [{"key": "embedding_model", "match": {"value": model_id}}] if model_id else []

    @staticmethod
    def _content_only() -> dict[str, Any]:
        """must_not para deixar de fora imagens e bibliografia (citações ligariam qualquer livro a qualquer outro)."""
        return {"key": "chunk_kind", "match": {"any": sorted(_NON_TEXT_KINDS)}}

    def _batch_query(self, collection: str, searches: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        """Várias buscas por vetor numa chamada só (Query API em lote)."""
        if not searches:
            return []
        out: list[list[dict[str, Any]]] = []
        for start in range(0, len(searches), 64):
            chunk = searches[start:start + 64]
            response = self._qdrant(
                "POST", f"/collections/{collection}/points/query/batch", json_body={"searches": chunk},
            )
            for item in response.get("result") or []:
                out.append(list((item or {}).get("points") or []))
        return out

    # ── Documento (leitor) ───────────────────────────────────────────────────

    def document_payloads(self, doc_id: str, *, with_content: bool = False) -> tuple[str, list[tuple[str, dict[str, Any]]]] | None:
        """(coleção, [(point_id, payload)]) de um documento, na ordem dos chunks."""
        found = self.find_document(doc_id)
        if not found:
            return None
        collection = found[0]
        fields = _PASSAGE_FIELDS if with_content else _META_FIELDS
        points: list[tuple[str, dict[str, Any]]] = []
        offset: Any | None = None
        while True:
            body: dict[str, Any] = {
                "filter": {"must": [{"key": "doc_id", "match": {"value": doc_id}}]},
                "limit": 1000,
                "with_payload": fields,
                "with_vector": False,
            }
            if offset is not None:
                body["offset"] = offset
            result = (self._qdrant("POST", f"/collections/{collection}/points/scroll", json_body=body) or {}).get("result") or {}
            batch = result.get("points") or []
            points.extend((str(p.get("id")), p.get("payload") or {}) for p in batch)
            offset = result.get("next_page_offset")
            if offset is None or not batch:
                break
        points.sort(key=lambda item: int(item[1].get("chunk_index") or 0))
        return collection, points

    def resolve_document_file(self, doc_id: str) -> tuple[Path | None, str | None, dict[str, Any]] | None:
        """Onde está o original do documento: arquivo local (source_path) e/ou objeto no MinIO."""
        found = self.find_document(doc_id)
        if not found:
            return None
        payload = found[1]
        local: Path | None = None
        raw = payload.get("source_path") or ""
        if raw:
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = PROJECT_ROOT / candidate
            if candidate.is_file() and candidate.suffix.lower() in {".pdf", ".txt", ".md"}:
                local = candidate
        return local, payload.get("minio_key") or None, payload

    def document_detail(self, doc_id: str) -> KnowledgeDocumentDetail | None:
        """Tudo que o leitor precisa: seções, lista de trechos (com prévia) e se o original abre."""
        loaded = self.document_payloads(doc_id, with_content=True)
        if not loaded:
            return None
        collection, points = loaded
        file_info = self.resolve_document_file(doc_id)
        local, minio_key, first = file_info if file_info else (None, None, {})
        graph = self.knowledge_graph()
        node = next((n for n in graph.nodes if n.doc_id == doc_id), None)
        passages = [
            self._passage(point_id, payload).model_copy(update={"snippet": _snippet(self.clean_chunk_text(payload.get("content") or ""), 220)})
            for point_id, payload in points
        ]
        pages = [p.page_number for p in passages if p.page_number]
        return KnowledgeDocumentDetail(
            doc_id=doc_id,
            title=(node.title if node else None) or first.get("title") or doc_id,
            collection=collection,
            source_type=(Path(first.get("source_path") or "").suffix.lower().lstrip(".") or None),
            page_count=(node.page_count if node else None) or (max(pages) if pages else None),
            chunk_count=len(points),
            topics=list(node.topics) if node else [],
            sections=list(node.sections) if node else [],
            passages=passages,
            has_file=bool(local or minio_key),
            embedding_model=first.get("embedding_model"),
        )

    # ── Referências explícitas no texto ──────────────────────────────────────

    @staticmethod
    def _reference_matches(kind: str, number: str, payload: dict[str, Any]) -> bool:
        num = re.escape(number)
        if kind in {"chapter", "section"}:
            title = tp.fold(payload.get("section_title") or "")
            if not title:
                return False
            if kind == "chapter":
                return bool(re.match(rf"^(?:capitulo|chapter|cap\.?|parte|part)\s*{num}\b", title)) or bool(
                    re.match(rf"^{num}(?:\s|[.:\-–—]\s?)(?!\d)", title)
                )
            return bool(re.match(rf"^(?:secao|section|§)?\s*{num}(?:\s|[.:\-–—]|$)(?!\d)", title))
        label = "|".join(["figura", "figure", r"fig\."] if kind == "figure" else ["tabela", "table", "quadro"])
        haystack = tp.fold(" ".join(
            str(payload.get(field) or "") for field in ("figure_caption", "table_title")
        ) + "\n" + (payload.get("content") or "")[:4000])
        return bool(re.search(rf"(?:^|\n)\s*(?:{label})\s*{num}(?![\d.]\d)", haystack))

    def _resolve_references(
        self,
        text: str,
        source_index: int,
        points: list[tuple[str, dict[str, Any]]],
    ) -> list[KnowledgeReference]:
        wanted: list[tuple[str, str]] = []
        for match in _XREF.finditer(text or ""):
            kind = _xref_kind(match.group("kind"))
            if kind and (kind, match.group("num")) not in wanted:
                wanted.append((kind, match.group("num")))
        references: list[KnowledgeReference] = []
        for kind, number in wanted[:8]:
            # Capítulo/seção: o primeiro trecho da seção. Figura/tabela: onde a legenda aparece.
            target = next(
                ((pid, payload) for pid, payload in points if self._reference_matches(kind, number, payload)),
                None,
            )
            if target is None or int(target[1].get("chunk_index") or 0) == source_index:
                continue
            references.append(KnowledgeReference(
                label=f"{_XREF_LABEL[kind]} {number}",
                kind=kind,
                target=self._passage(target[0], target[1]),
            ))
        return references

    # ── Trecho → trechos relacionados ────────────────────────────────────────

    def related_passages(
        self,
        chunk_id: str,
        *,
        limit: int = 6,
        min_strength: float = _MIN_PASSAGE_STRENGTH,
    ) -> RelatedPassagesResponse | None:
        located = self._locate_chunk(chunk_id)
        if located is None:
            return None
        collection, point = located
        payload = point.get("payload") or {}
        doc_id = payload.get("doc_id", "")
        index = int(payload.get("chunk_index") or 0)
        model_id = payload.get("embedding_model")
        vector = self._dense_of(point)
        source = self._passage(chunk_id, payload, with_content=True)
        source_text = source.content or ""
        warnings: list[str] = []

        def compute() -> RelatedPassagesResponse:
            # Vizinhos para navegar trecho a trecho.
            neighbor_ids = [chunk_point_id(doc_id, index - 1), chunk_point_id(doc_id, index + 1)] if index > 0 else [chunk_point_id(doc_id, index + 1)]
            existing = {str(p.get("id")) for p in self._retrieve_points(collection, neighbor_ids, fields=["chunk_index"])}
            previous_id = chunk_point_id(doc_id, index - 1) if index > 0 else None
            next_id = chunk_point_id(doc_id, index + 1)

            same: list[KnowledgePassage] = []
            others: list[KnowledgePassage] = []
            threshold = self._strength_threshold(min_strength, model_id)
            if vector is None:
                warnings.append("Trecho sem vetor denso: só as referências explícitas foram resolvidas.")
            else:
                try:
                    hits = self._query_points(collection, {
                        "query": vector,
                        "using": "dense",
                        "limit": limit,
                        "with_payload": _PASSAGE_FIELDS,
                        "score_threshold": threshold,
                        "filter": {
                            "must": [{"key": "doc_id", "match": {"value": doc_id}}, *self._model_filter(model_id)],
                            "must_not": [
                                {"key": "chunk_index", "range": {"gte": index - 2, "lte": index + 2}},
                                self._content_only(),
                            ],
                        },
                    })
                    same = [self._passage(h["id"], h.get("payload") or {}, score=h.get("score"), shared_with=source_text) for h in hits]
                    per_doc: dict[str, int] = {}
                    candidates: list[KnowledgePassage] = []
                    for target in self._populated_collections():
                        for hit in self._query_points(target, {
                            "query": vector,
                            "using": "dense",
                            "limit": limit * 4,
                            "with_payload": _PASSAGE_FIELDS,
                            "score_threshold": threshold,
                            "filter": {
                                "must": self._model_filter(model_id),
                                "must_not": [{"key": "doc_id", "match": {"value": doc_id}}, self._content_only()],
                            },
                        }):
                            candidates.append(self._passage(hit["id"], hit.get("payload") or {}, score=hit.get("score"), shared_with=source_text))
                    candidates.sort(key=lambda p: p.score or 0.0, reverse=True)
                    if self._lexical_only(model_id):
                        same = [p for p in same if p.shared_terms]
                        candidates = [p for p in candidates if p.shared_terms]
                    for candidate in candidates:
                        # No máximo 2 trechos por livro: a lista deve mostrar vários livros, não um só.
                        if per_doc.get(candidate.doc_id, 0) >= 2:
                            continue
                        per_doc[candidate.doc_id] = per_doc.get(candidate.doc_id, 0) + 1
                        others.append(candidate)
                        if len(others) >= limit:
                            break
                except httpx.HTTPError as exc:
                    logger.warning("Busca de trechos relacionados falhou: %s", exc)
                    warnings.append(f"Falha ao consultar o Qdrant: {type(exc).__name__}.")

            references: list[KnowledgeReference] = []
            if _XREF.search(source_text):
                loaded = self.document_payloads(doc_id, with_content=True)
                if loaded:
                    references = self._resolve_references(source_text, index, loaded[1])

            return RelatedPassagesResponse(
                source=source,
                previous_chunk_id=previous_id if previous_id in existing else None,
                next_chunk_id=next_id if next_id in existing else None,
                references=references,
                same_document=same,
                other_documents=others,
                embedding_model=model_id,
                warnings=warnings,
            )

        return self._cached(("related", chunk_id, limit, min_strength), compute)

    # ── Livro → livros ───────────────────────────────────────────────────────

    def document_connections(
        self,
        doc_id: str,
        *,
        sample: int = 40,
        per_passage: int = 3,
        max_documents: int = 10,
        min_strength: float = _MIN_BRIDGE_STRENGTH,
        include_internal: bool = True,
    ) -> DocumentConnectionsResponse | None:
        """Amostra trechos do documento e agrega as correspondências encontradas em cada outro documento.

        strength(B) = média da força das melhores correspondências × √(cobertura), onde cobertura é a
        fração dos trechos amostrados de A que têm correspondência em B. Um livro que trata do
        assunto de A de ponta a ponta fica acima de outro que só cita um parágrafo parecido."""

        def compute() -> DocumentConnectionsResponse | None:
            loaded = self.document_payloads(doc_id)
            if not loaded:
                return None
            collection, points = loaded
            title = next((p.get("title") for _, p in points if p.get("title")), doc_id)
            text_points = [(pid, p) for pid, p in points if (p.get("chunk_kind") or "text") not in _NON_TEXT_KINDS]
            if not text_points:
                return DocumentConnectionsResponse(doc_id=doc_id, title=title, warnings=["Documento sem trechos de texto."])
            step = max(1, len(text_points) / max(1, sample))
            sampled_ids = list(dict.fromkeys(text_points[min(len(text_points) - 1, int(i * step))][0] for i in range(min(sample, len(text_points)))))
            sampled = [
                p for p in self._retrieve_points(collection, sampled_ids, with_vector=True, fields=_PASSAGE_FIELDS)
                if self._dense_of(p)
            ]
            if not sampled:
                return DocumentConnectionsResponse(doc_id=doc_id, title=title, warnings=["Trechos sem vetor denso."])
            model_id = (sampled[0].get("payload") or {}).get("embedding_model")
            threshold = self._strength_threshold(min_strength, model_id)
            fields = _PASSAGE_FIELDS
            warnings: list[str] = []

            # best[(target_doc)][source_id] = (score, hit)
            best: dict[str, dict[str, tuple[float, dict[str, Any]]]] = {}
            internal_pairs: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
            try:
                for target in self._populated_collections():
                    searches = [{
                        "query": self._dense_of(p),
                        "using": "dense",
                        "limit": per_passage,
                        "with_payload": fields,
                        "score_threshold": threshold,
                        "filter": {
                            "must": self._model_filter(model_id),
                            "must_not": [{"key": "doc_id", "match": {"value": doc_id}}, self._content_only()],
                        },
                    } for p in sampled]
                    for source_point, hits in zip(sampled, self._batch_query(target, searches)):
                        for hit in hits:
                            target_doc = (hit.get("payload") or {}).get("doc_id")
                            if not target_doc:
                                continue
                            if self._lexical_only(model_id) and not self._shared_terms(
                                (source_point.get("payload") or {}).get("content") or "",
                                (hit.get("payload") or {}).get("content") or "",
                                limit=1,
                            ):
                                continue
                            slot = best.setdefault(target_doc, {})
                            sid = str(source_point.get("id"))
                            if sid not in slot or float(hit.get("score", 0)) > slot[sid][0]:
                                slot[sid] = (float(hit.get("score", 0)), hit)
                if include_internal:
                    searches = []
                    for p in sampled:
                        idx = int((p.get("payload") or {}).get("chunk_index") or 0)
                        searches.append({
                            "query": self._dense_of(p),
                            "using": "dense",
                            "limit": 2,
                            "with_payload": fields,
                            "score_threshold": threshold,
                            "filter": {
                                "must": [{"key": "doc_id", "match": {"value": doc_id}}, *self._model_filter(model_id)],
                                "must_not": [
                                    {"key": "chunk_index", "range": {
                                        "gte": idx - _INTERNAL_MIN_DISTANCE, "lte": idx + _INTERNAL_MIN_DISTANCE,
                                    }},
                                    self._content_only(),
                                ],
                            },
                        })
                    for source_point, hits in zip(sampled, self._batch_query(collection, searches)):
                        for hit in hits:
                            if self._lexical_only(model_id) and not self._shared_terms(
                                (source_point.get("payload") or {}).get("content") or "",
                                (hit.get("payload") or {}).get("content") or "",
                                limit=1,
                            ):
                                continue
                            internal_pairs.append((float(hit.get("score", 0)), source_point, hit))
            except httpx.HTTPError as exc:
                logger.warning("Conexões de %s: falha no Qdrant: %s", doc_id, exc)
                warnings.append(f"Falha ao consultar o Qdrant: {type(exc).__name__}.")

            sampled_by_id = {str(p.get("id")): p for p in sampled}
            documents: list[KnowledgeDocumentLink] = []
            for target_doc, matches in best.items():
                strengths = [self._link_strength(score, model_id) for score, _ in matches.values()]
                quality = sum(strengths) / len(strengths)
                coverage = len(matches) / len(sampled)
                if len(matches) < 2 and max(strengths) < 0.6:
                    continue  # uma única correspondência fraca é ruído, não conexão
                ranked = sorted(matches.items(), key=lambda item: item[1][0], reverse=True)
                bridges: list[KnowledgeBridge] = []
                used_targets: set[str] = set()
                for sid, (score, hit) in ranked:
                    if str(hit.get("id")) in used_targets:
                        continue
                    used_targets.add(str(hit.get("id")))
                    src_payload = sampled_by_id[sid].get("payload") or {}
                    src = self._passage(sid, src_payload)
                    tgt = self._passage(str(hit.get("id")), hit.get("payload") or {}, score=score,
                                        shared_with=src_payload.get("content") or "")
                    bridges.append(KnowledgeBridge(source=src, target=tgt, strength=tgt.strength or 0.0,
                                                   shared_terms=tgt.shared_terms))
                    if len(bridges) >= 4:
                        break
                first_payload = ranked[0][1][1].get("payload") or {}
                documents.append(KnowledgeDocumentLink(
                    doc_id=target_doc,
                    title=first_payload.get("title") or target_doc,
                    collection=first_payload.get("collection"),
                    strength=round(quality * math.sqrt(coverage), 4),
                    match_count=len(matches),
                    bridges=bridges,
                ))
            documents.sort(key=lambda d: (d.strength, d.match_count), reverse=True)

            internal: list[KnowledgeBridge] = []
            seen_pairs: set[tuple[int, int]] = set()
            for score, source_point, hit in sorted(internal_pairs, key=lambda item: item[0], reverse=True):
                a = int((source_point.get("payload") or {}).get("chunk_index") or 0)
                b = int((hit.get("payload") or {}).get("chunk_index") or 0)
                pair = (min(a, b), max(a, b))
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                src_payload = source_point.get("payload") or {}
                tgt = self._passage(str(hit.get("id")), hit.get("payload") or {}, score=score,
                                    shared_with=src_payload.get("content") or "")
                internal.append(KnowledgeBridge(
                    source=self._passage(str(source_point.get("id")), src_payload),
                    target=tgt, strength=tgt.strength or 0.0, shared_terms=tgt.shared_terms,
                ))
                if len(internal) >= 8:
                    break

            return DocumentConnectionsResponse(
                doc_id=doc_id,
                title=title,
                sampled_passages=len(sampled),
                documents=documents[:max_documents],
                internal=internal,
                embedding_model=model_id,
                warnings=warnings,
            )

        return self._cached(("connections", doc_id, sample, per_passage, max_documents, min_strength, include_internal), compute)

    # ── Base inteira → arestas do mindmap ────────────────────────────────────

    def library_bridges(self, *, max_neighbors: int = 4, sample: int = 24) -> KnowledgeBridgesResponse:
        """Conexões semânticas entre todos os documentos, simetrizadas, para desenhar no mindmap."""

        def compute() -> KnowledgeBridgesResponse:
            graph = self.knowledge_graph()
            doc_ids = [node.doc_id for node in graph.nodes]
            warnings: list[str] = []
            if len(doc_ids) < 2:
                return KnowledgeBridgesResponse(generated_at=datetime.now(timezone.utc).isoformat())

            def connections_of(doc_id: str) -> DocumentConnectionsResponse | None:
                try:
                    return self.document_connections(
                        doc_id, sample=sample, per_passage=2, max_documents=max_neighbors * 2, include_internal=False,
                    )
                except Exception as exc:  # um documento com problema não derruba o mapa inteiro
                    logger.warning("Conexões de %s falharam: %s", doc_id, exc)
                    warnings.append(f"{doc_id}: {type(exc).__name__}")
                    return None

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(connections_of, doc_ids))

            pairs: dict[tuple[str, str], KnowledgeBridgeEdge] = {}
            for result in results:
                if result is None:
                    continue
                for link in result.documents:
                    key = tuple(sorted((result.doc_id, link.doc_id)))
                    edge = pairs.get(key)
                    if edge is None:
                        pairs[key] = KnowledgeBridgeEdge(
                            source=key[0], target=key[1], strength=link.strength,
                            match_count=link.match_count, bridges=list(link.bridges[:3]),
                        )
                        continue
                    # A→B e B→A: fica a direção mais forte; as pontes das duas somam.
                    edge.strength = max(edge.strength, link.strength)
                    edge.match_count += link.match_count
                    edge.bridges = sorted(edge.bridges + link.bridges[:3], key=lambda b: b.strength, reverse=True)[:3]

            # Até `max_neighbors` arestas por documento (as mais fortes), para o mapa não virar novelo.
            by_doc: dict[str, list[KnowledgeBridgeEdge]] = {}
            for edge in pairs.values():
                by_doc.setdefault(edge.source, []).append(edge)
                by_doc.setdefault(edge.target, []).append(edge)
            keep: set[tuple[str, str]] = set()
            for edges in by_doc.values():
                for edge in sorted(edges, key=lambda e: e.strength, reverse=True)[:max_neighbors]:
                    keep.add((edge.source, edge.target))
            edges = sorted(
                (e for e in pairs.values() if (e.source, e.target) in keep),
                key=lambda e: e.strength, reverse=True,
            )
            return KnowledgeBridgesResponse(
                edges=edges,
                generated_at=datetime.now(timezone.utc).isoformat(),
                warnings=warnings,
            )

        return self._cached(("library", max_neighbors, sample), compute)

    # ── Expansão de contexto para o /knowledge/ask ───────────────────────────

    def neighbor_context(self, results: list[Any], *, count: int = 4, chars: int = 600) -> dict[str, str]:
        """Início do trecho seguinte de cada um dos `count` primeiros resultados ("small-to-big").

        O chunk recuperado costuma cortar a explicação no meio; o começo do próximo dá ao LLM
        a continuação sem precisar aumentar o tamanho dos chunks."""
        wanted: dict[str, list[tuple[str, str]]] = {}
        for result in results[:count]:
            if not getattr(result, "doc_id", None) or getattr(result, "chunk_kind", "text") in _NON_TEXT_KINDS:
                continue
            next_id = chunk_point_id(result.doc_id, int(result.chunk_index) + 1)
            wanted.setdefault(result.collection, []).append((result.chunk_id, next_id))
        out: dict[str, str] = {}
        for collection, pairs in wanted.items():
            try:
                found = {
                    str(p.get("id")): (p.get("payload") or {})
                    for p in self._retrieve_points(collection, [n for _, n in pairs], fields=["content", "chunk_kind"])
                }
            except httpx.HTTPError:
                continue
            for chunk_id, next_id in pairs:
                payload = found.get(next_id)
                if not payload or (payload.get("chunk_kind") or "text") in _NON_TEXT_KINDS:
                    continue
                text = self.clean_chunk_text(payload.get("content") or "")
                if text:
                    out[chunk_id] = text[:chars].rsplit(" ", 1)[0] + (" […]" if len(text) > chars else "")
        return out
