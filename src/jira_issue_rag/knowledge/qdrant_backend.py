"""Acesso ao Qdrant via REST: coleções, cache de metadados, scroll, exclusão e vetores esparsos."""
from __future__ import annotations

import hashlib
import math
import threading
import time
from collections import Counter
from typing import Any

import httpx

from jira_issue_rag.knowledge import text_processing as tp
from jira_issue_rag.knowledge._common import (
    _CACHE_LOCK,
    _COLLECTION_INFO_CACHE,
    _ENSURED_COLLECTIONS,
    logger,
)

_HTTP_CLIENT: httpx.Client | None = None
_HTTP_CLIENT_LOCK = threading.Lock()


def _http_client() -> httpx.Client:
    """Cliente HTTP compartilhado (pool de conexões): o leitor e o mindmap fazem dezenas
    de chamadas curtas ao Qdrant, e abrir uma conexão nova por chamada custava caro."""
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None:
        with _HTTP_CLIENT_LOCK:
            if _HTTP_CLIENT is None:
                _HTTP_CLIENT = httpx.Client(timeout=120.0, limits=httpx.Limits(max_connections=32, max_keepalive_connections=16))
    return _HTTP_CLIENT

class QdrantMixin:
    # ── Qdrant helpers ────────────────────────────────────────────────────────

    def _qdrant_available(self) -> bool:
        return bool(
            self.settings.qdrant_url and self.settings.external_vector_store_enabled()
        )

    def _collection_info(self, collection: str, *, max_age: float = 15.0) -> dict[str, Any] | None:
        """Info da coleção (com cache curto). None = não existe ou Qdrant indisponível."""
        if not self._qdrant_available():
            return None
        key = (self.settings.qdrant_url or "", collection)
        now = time.monotonic()
        with _CACHE_LOCK:
            cached = _COLLECTION_INFO_CACHE.get(key)
        if cached is not None and now - cached[0] <= max_age:
            return cached[1]
        info: dict[str, Any] | None
        try:
            info = (self._qdrant("GET", f"/collections/{collection}") or {}).get("result") or {}
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                logger.warning("Qdrant: falha ao ler a coleção %s: %s", collection, exc)
            info = None
        except httpx.HTTPError as exc:
            logger.warning("Qdrant indisponível: %s", exc)
            info = None
        with _CACHE_LOCK:
            _COLLECTION_INFO_CACHE[key] = (now, info)
        return info

    def _collection_points_count(self, collection: str) -> int | None:
        """0/None = coleção vazia ou inexistente. Se o Qdrant não informar a contagem, assume 1."""
        info = self._collection_info(collection)
        if info is None:
            return None
        count = info.get("points_count")
        return 1 if count is None else int(count)

    def _invalidate_collection_cache(self, collection: str | None = None) -> None:
        with _CACHE_LOCK:
            for key in list(_COLLECTION_INFO_CACHE):
                if collection is None or key[1] == collection:
                    _COLLECTION_INFO_CACHE.pop(key, None)

    def _ensure_collection(self, collection: str) -> None:
        """Cria a coleção (denso + esparso com IDF) ou ajusta uma existente, e cria índices de payload."""
        key = (self.settings.qdrant_url or "", collection)
        if key in _ENSURED_COLLECTIONS:
            return
        dimension = self.settings.embedding_dimension
        info = self._collection_info(collection, max_age=0)
        if info is None:
            body: dict[str, Any] = {
                "vectors": {"dense": {"size": dimension, "distance": "Cosine"}},
                "sparse_vectors": {"text": {"modifier": "idf"}},
            }
            try:
                self._qdrant("PUT", f"/collections/{collection}", json_body=body)
            except httpx.HTTPStatusError as err:
                if err.response.status_code != 409:
                    raise
        else:
            params = (info.get("config") or {}).get("params") or {}
            vectors = params.get("vectors") or {}
            dense = vectors.get("dense") if isinstance(vectors, dict) else None
            size = (dense or {}).get("size")
            if size and int(size) != int(dimension):
                raise RuntimeError(
                    f"A coleção '{collection}' tem vetores de {size} dimensões, mas EMBEDDING_DIMENSION={dimension}. "
                    f"Use EMBEDDING_DIMENSION={size} ou recrie a coleção e reindexe."
                )
            sparse = ((params.get("sparse_vectors") or {}).get("text")) or {}
            if str(sparse.get("modifier", "")).lower() != "idf":
                try:
                    self._qdrant("PATCH", f"/collections/{collection}", json_body={"sparse_vectors": {"text": {"modifier": "idf"}}})
                except httpx.HTTPError as exc:
                    logger.warning("Não foi possível ativar IDF no vetor esparso de %s: %s", collection, exc)
        for field_name, schema in (
            ("doc_id", "keyword"),
            ("source_path", "keyword"),
            ("embedding_model", "keyword"),
            ("tenant_id", "keyword"),
            ("source_tags", "keyword"),
            ("page_number", "integer"),
            ("chunk_index", "integer"),
            ("chunk_kind", "keyword"),
            ("content", {"type": "text", "tokenizer": "word", "lowercase": True, "min_token_len": 2, "max_token_len": 40}),
        ):
            try:
                self._qdrant(
                    "PUT",
                    f"/collections/{collection}/index?wait=false",
                    json_body={"field_name": field_name, "field_schema": schema},
                )
            except httpx.HTTPError as exc:
                logger.debug("Índice de payload %s.%s não criado: %s", collection, field_name, exc)
        _ENSURED_COLLECTIONS.add(key)
        self._invalidate_collection_cache(collection)

    def _collections_for_replacement(self, collection: str) -> list[str]:
        """Ao reindexar, o documento sai das outras coleções da base (vira um "move")."""
        names = [collection]
        knowledge = self.settings.knowledge_collections()
        if collection in knowledge:
            names.extend(name for name in knowledge if name != collection)
        return names

    def _delete_document_points(
        self,
        *,
        doc_ids: list[str],
        source_paths: list[str],
        collections: list[str],
    ) -> None:
        conditions: list[dict[str, Any]] = []
        if doc_ids:
            conditions.append({"key": "doc_id", "match": {"any": list(dict.fromkeys(doc_ids))}})
        if source_paths:
            conditions.append({"key": "source_path", "match": {"any": list(dict.fromkeys(source_paths))}})
        if not conditions:
            return
        for name in collections:
            if self._collection_info(name, max_age=0) is None:
                continue
            self._qdrant(
                "POST",
                f"/collections/{name}/points/delete?wait=true",
                json_body={"filter": {"should": conditions}},
            )
            self._invalidate_collection_cache(name)

    def _build_sparse_vector(self, text: str, *, query_mode: bool = False) -> dict[str, Any]:
        """Vetor esparso BM25-like. A coleção usa modifier=idf, então o Qdrant aplica o IDF;
        aqui vai só o TF saturado (1 + log tf) — e sem stopwords."""
        counts = Counter(tp.sparse_tokens(text))
        weights: dict[int, float] = {}
        for token, count in counts.items():
            index = int(hashlib.sha1(token.encode()).hexdigest()[:8], 16) % (2**16)
            weight = 1.0 if query_mode else 1.0 + math.log(count)
            weights[index] = weights.get(index, 0.0) + weight
        indices = sorted(weights)
        return {"indices": indices, "values": [round(weights[index], 4) for index in indices]}

    def _qdrant(
        self, method: str, path: str, json_body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        base = (self.settings.qdrant_url or "").rstrip("/")
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.settings.qdrant_api_key:
            headers["api-key"] = self.settings.qdrant_api_key
        resp = _http_client().request(method, f"{base}{path}", headers=headers, json=json_body)
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    @staticmethod
    def _qdrant_points(resp: dict[str, Any]) -> list[dict[str, Any]]:
        result = resp.get("result")
        if isinstance(result, dict):
            return result.get("points") or []
        if isinstance(result, list):
            return result
        return []

    def _scroll_collection_points(self, collection: str, limit: int = 500) -> list[dict[str, Any]]:
        if not self._qdrant_available() or self._collection_info(collection) is None:
            return []
        try:
            gathered: list[dict[str, Any]] = []
            offset: Any | None = None
            remaining = limit
            while remaining > 0:
                batch_size = min(100, remaining)
                body: dict[str, Any] = {"limit": batch_size, "with_payload": True}
                if offset is not None:
                    body["offset"] = offset
                resp = self._qdrant("POST", f"/collections/{collection}/points/scroll", json_body=body)
                result = resp.get("result") or {}
                points = result.get("points") or []
                if not points:
                    break
                gathered.extend(points)
                remaining -= len(points)
                offset = result.get("next_page_offset")
                if offset is None:
                    break
        except httpx.HTTPError:
            return []
        return gathered[:limit]

    def _scroll_payloads(
        self,
        collection: str,
        fields: list[str],
        page_size: int = 1000,
        *,
        query_filter: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Payloads da coleção (ou só os que passam em `query_filter`), com os campos pedidos e sem vetores.

        Erros sobem: o mindmap não deve mostrar um grafo pela metade sem avisar."""
        payloads: list[dict[str, Any]] = []
        offset: Any | None = None
        while True:
            body: dict[str, Any] = {"limit": page_size, "with_payload": fields, "with_vector": False}
            if query_filter:
                body["filter"] = query_filter
            if offset is not None:
                body["offset"] = offset
            result = (self._qdrant("POST", f"/collections/{collection}/points/scroll", json_body=body) or {}).get("result") or {}
            points = result.get("points") or []
            payloads.extend(point.get("payload") or {} for point in points)
            offset = result.get("next_page_offset")
            if offset is None or not points:
                break
        return payloads
