"""GraphRAG no Neo4j (opcional): indexação em lote, arestas entre documentos e relacionados."""
from __future__ import annotations

import uuid
from typing import Any

import httpx

from jira_issue_rag.knowledge import text_processing as tp
from jira_issue_rag.knowledge._common import (
    _CACHE_LOCK,
    _NEO4J_BATCH,
    _NEO4J_DRIVERS,
    _NEO4J_SCHEMA_READY,
    _SENTENCE_SPLIT,
    ARTICLE_COLLECTION,
    _ChunkRecord,
    logger,
)


class Neo4jMixin:
    def related_articles(
        self,
        doc_id: str,
        limit: int = 5,
        tenant_id: str | None = None,
        collection: str = ARTICLE_COLLECTION,
    ) -> list[dict[str, Any]]:
        """Retorna artigos relacionados via grafo Neo4j (SHARES_TOPIC).
        Fallback: busca por tópicos do artigo no Qdrant caso Neo4j não esteja ativo.
        """
        self._ensure_article_tenant_scope(collection=collection, tenant_id=tenant_id, operation="related")
        if self.settings.enable_graphrag:
            return self._neo4j_related(doc_id, limit=limit, tenant_id=tenant_id, collection=collection)
        return self._qdrant_related(doc_id, limit=limit, tenant_id=tenant_id, collection=collection)

    # ── Neo4j helpers ─────────────────────────────────────────────────────────

    def _neo4j_driver(self) -> Any | None:
        """Driver compartilhado por processo (antes era criado e fechado a cada consulta)."""
        settings = self.settings
        if not settings.neo4j_url:
            return None
        try:
            import neo4j as _neo4j  # type: ignore[import-untyped]
        except ImportError:
            return None
        key = (settings.neo4j_url, settings.neo4j_user, settings.neo4j_password or "")
        with _CACHE_LOCK:
            driver = _NEO4J_DRIVERS.get(key)
            if driver is None:
                driver = _neo4j.GraphDatabase.driver(settings.neo4j_url, auth=(settings.neo4j_user, settings.neo4j_password))
                _NEO4J_DRIVERS[key] = driver
        schema_key = (*key, settings.neo4j_database)
        if schema_key not in _NEO4J_SCHEMA_READY:
            with driver.session(database=settings.neo4j_database) as session:
                for statement in (
                    "CREATE CONSTRAINT IF NOT EXISTS FOR (a:Article) REQUIRE a.id IS UNIQUE",
                    "CREATE CONSTRAINT IF NOT EXISTS FOR (c:Chunk) REQUIRE c.id IS UNIQUE",
                    "CREATE CONSTRAINT IF NOT EXISTS FOR (s:Sentence) REQUIRE s.id IS UNIQUE",
                    "CREATE CONSTRAINT IF NOT EXISTS FOR (e:Entity) REQUIRE e.key IS UNIQUE",
                    "CREATE CONSTRAINT IF NOT EXISTS FOR (t:Topic) REQUIRE t.name IS UNIQUE",
                    "CREATE INDEX IF NOT EXISTS FOR (a:Article) ON (a.canonical_title)",
                    "CREATE INDEX IF NOT EXISTS FOR (a:Article) ON (a.path)",
                ):
                    session.run(statement).consume()
            _NEO4J_SCHEMA_READY.add(schema_key)
        return driver

    @staticmethod
    def _run_batched(session: Any, query: str, rows: list[dict[str, Any]], **params: Any) -> None:
        for start in range(0, len(rows), _NEO4J_BATCH):
            session.run(query, rows=rows[start : start + _NEO4J_BATCH], **params).consume()

    def _neo4j_index_article(
        self,
        doc_id: str,
        title: str,
        path: str,
        topics: list[str],
        chunk_count: int,
        chunks: list[_ChunkRecord],
        entities_per_chunk: list[list[str]],
        temporal_meta: dict[str, Any],
        collection: str,
        tenant_id: str | None,
        source_tags: list[str],
        legacy_ids: list[str] | None = None,
        topics_per_chunk: list[list[str]] | None = None,
    ) -> None:
        """Grava o documento no Neo4j em lotes (UNWIND), substituindo a versão anterior.

        Antes era um session.run por chunk, por frase e por entidade — centenas de
        milhares de idas ao banco para um livro — e sem constraints (MERGE varria o grafo).
        """
        driver = self._neo4j_driver()
        if driver is None:
            return
        chunk_rows: list[dict[str, Any]] = []
        sentence_rows: list[dict[str, Any]] = []
        mention_rows: list[dict[str, Any]] = []
        for idx, chunk in enumerate(chunks):
            chunk_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc_id}:chunk:{idx}"))
            chunk_rows.append({
                "id": chunk_id,
                "props": {
                    "content": chunk.content,
                    "chunk_index": idx,
                    "chunk_kind": chunk.chunk_kind,
                    "page_number": chunk.page_number,
                    "section_title": chunk.section_title,
                    "page_span": chunk.page_span,
                    "table_title": chunk.table_title,
                    "figure_caption": chunk.figure_caption,
                    "local_context": chunk.local_context,
                    "global_context": chunk.global_context,
                    "topics": (topics_per_chunk[idx] if topics_per_chunk and idx < len(topics_per_chunk) else self._extract_topics(chunk.content)),
                    "entities": entities_per_chunk[idx] if idx < len(entities_per_chunk) else [],
                },
            })
            for sent_idx, sentence in enumerate(s.strip() for s in _SENTENCE_SPLIT.split(chunk.content) if s.strip()):
                sentence_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{chunk_id}:sentence:{sent_idx}"))
                sentence_rows.append({"chunk_id": chunk_id, "id": sentence_id, "text": sentence, "idx": sent_idx})
                for entity in self._extract_entities(sentence):
                    mention_rows.append({"sentence_id": sentence_id, "key": self._normalize_ascii(entity), "name": entity})

        with driver.session(database=self.settings.neo4j_database) as session:
            # 1. remove a versão anterior (mesmo id, id legado ou mesmo caminho)
            session.run(
                """
                MATCH (a:Article)
                WHERE a.id IN $ids OR a.path = $path
                OPTIONAL MATCH (a)-[:HAS_CHUNK]->(c:Chunk)
                OPTIONAL MATCH (c)-[:HAS_SENTENCE]->(s:Sentence)
                DETACH DELETE s, c
                WITH DISTINCT a
                OPTIONAL MATCH (a)-[r:HAS_TOPIC|HAS_ENTITY]->()
                DELETE r
                WITH DISTINCT a
                WHERE a.id <> $id
                DETACH DELETE a
                """,
                ids=[doc_id, *(legacy_ids or [])],
                id=doc_id,
                path=path,
            ).consume()
            # 2. artigo + tópicos do documento (top 25, não a união de todos os chunks)
            session.run(
                """
                MERGE (a:Article {id: $id})
                SET a.title = $title,
                    a.path = $path,
                    a.collection = $collection,
                    a.tenant_id = $tenant_id,
                    a.source_tags = $source_tags,
                    a.chunk_count = $chunk_count,
                    a.canonical_title = $canonical_title,
                    a.published_at = $published_at,
                    a.published_year = $published_year,
                    a.version_label = $version_label,
                    a.version_number = $version_number
                WITH a
                UNWIND $topics AS topic_name
                MERGE (t:Topic {name: topic_name})
                MERGE (a)-[:HAS_TOPIC]->(t)
                """,
                id=doc_id,
                title=title,
                path=path,
                collection=collection,
                tenant_id=tenant_id,
                source_tags=source_tags,
                chunk_count=chunk_count,
                canonical_title=temporal_meta.get("canonical_title"),
                published_at=temporal_meta.get("published_at"),
                published_year=temporal_meta.get("published_year"),
                version_label=temporal_meta.get("version_label"),
                version_number=temporal_meta.get("version_number"),
                topics=[tp.fold(topic) for topic in topics],
            ).consume()
            # 3. chunks, frases e menções em lote
            self._run_batched(
                session,
                """
                MATCH (a:Article {id: $doc_id})
                UNWIND $rows AS row
                MERGE (c:Chunk {id: row.id})
                SET c += row.props
                MERGE (a)-[:HAS_CHUNK]->(c)
                """,
                chunk_rows,
                doc_id=doc_id,
            )
            self._run_batched(
                session,
                """
                UNWIND $rows AS row
                MATCH (c:Chunk {id: row.chunk_id})
                MERGE (s:Sentence {id: row.id})
                SET s.text = row.text, s.sentence_index = row.idx
                MERGE (c)-[:HAS_SENTENCE]->(s)
                """,
                sentence_rows,
            )
            self._run_batched(
                session,
                """
                MATCH (a:Article {id: $doc_id})
                UNWIND $rows AS row
                MATCH (s:Sentence {id: row.sentence_id})
                MERGE (e:Entity {key: row.key})
                SET e.name = row.name
                MERGE (s)-[:MENTIONS_ENTITY]->(e)
                MERGE (a)-[:HAS_ENTITY]->(e)
                """,
                mention_rows,
                doc_id=doc_id,
            )

    def _refresh_temporal_version_edges(self) -> None:
        """Cria arestas temporais entre artigos da mesma família (mesmo título canônico)."""
        driver = self._neo4j_driver()
        if driver is None:
            return
        with driver.session(database=self.settings.neo4j_database) as session:
            session.run("MATCH ()-[r:EARLIER_VERSION_OF|LATER_VERSION_OF]->() DELETE r").consume()
            session.run(
                """
                MATCH (older:Article)
                WHERE coalesce(older.canonical_title, '') <> ''
                MATCH (newer:Article {canonical_title: older.canonical_title})
                WHERE older.id <> newer.id
                  AND (
                    (older.published_at IS NOT NULL AND newer.published_at IS NOT NULL AND older.published_at < newer.published_at)
                    OR (
                      older.published_at IS NULL AND newer.published_at IS NULL
                      AND older.published_year IS NOT NULL AND newer.published_year IS NOT NULL
                      AND older.published_year < newer.published_year
                    )
                    OR (
                      older.published_at IS NULL AND newer.published_at IS NULL
                      AND coalesce(older.published_year, 0) = coalesce(newer.published_year, 0)
                      AND older.version_number IS NOT NULL AND newer.version_number IS NOT NULL
                      AND older.version_number < newer.version_number
                    )
                  )
                MERGE (older)-[r:EARLIER_VERSION_OF]->(newer)
                SET r.weight = 1
                MERGE (newer)-[r2:LATER_VERSION_OF]->(older)
                SET r2.weight = 1
                """
            ).consume()

    def _refresh_shared_topics_edges(self, collection: str = ARTICLE_COLLECTION) -> None:
        """Recria arestas SHARES_TOPIC APENAS desta coleção (antes apagava as de todas)."""
        driver = self._neo4j_driver()
        if driver is None:
            return
        with driver.session(database=self.settings.neo4j_database) as session:
            session.run(
                """
                MATCH (a:Article)-[r:SHARES_TOPIC]->(b:Article)
                WHERE coalesce(a.collection, $collection) = $collection
                   OR coalesce(b.collection, $collection) = $collection
                DELETE r
                """,
                collection=collection,
            ).consume()
            session.run(
                """
                MATCH (a:Article)-[:HAS_TOPIC]->(t:Topic)<-[:HAS_TOPIC]-(b:Article)
                WHERE elementId(a) < elementId(b)
                  AND coalesce(a.collection, $collection) = $collection
                  AND coalesce(b.collection, $collection) = $collection
                WITH a, b, count(t) AS shared_topics
                WHERE shared_topics >= 2
                MERGE (a)-[r:SHARES_TOPIC]->(b)
                SET r.weight = shared_topics
                MERGE (b)-[r2:SHARES_TOPIC]->(a)
                SET r2.weight = shared_topics
                """,
                collection=collection,
            ).consume()

    def _cleanup_neo4j_orphans(self) -> None:
        """Remove chunks/frases/tópicos/entidades que ficaram soltos de versões anteriores."""
        driver = self._neo4j_driver()
        if driver is None:
            return
        with driver.session(database=self.settings.neo4j_database) as session:
            for statement in (
                "MATCH (c:Chunk) WHERE NOT ()-[:HAS_CHUNK]->(c) DETACH DELETE c",
                "MATCH (s:Sentence) WHERE NOT ()-[:HAS_SENTENCE]->(s) DETACH DELETE s",
                "MATCH (t:Topic) WHERE NOT ()-[:HAS_TOPIC]->(t) DELETE t",
                "MATCH (e:Entity) WHERE NOT ()--(e) DELETE e",
            ):
                session.run(statement).consume()

    def _neo4j_related(
        self,
        doc_id: str,
        limit: int,
        tenant_id: str | None,
        collection: str,
    ) -> list[dict[str, Any]]:
        try:
            driver = self._neo4j_driver()
        except Exception as exc:
            logger.warning("Neo4j indisponível: %s", exc)
            driver = None
        if driver is None:
            return self._qdrant_related(doc_id, limit=limit, tenant_id=tenant_id, collection=collection)
        merged: dict[str, dict[str, Any]] = {}
        try:
            with driver.session(database=self.settings.neo4j_database) as session:
                topic_records = session.run(
                    """
                    MATCH (a:Article {id: $id})-[r:SHARES_TOPIC]->(b:Article)
                    WHERE coalesce(a.collection, $collection) = $collection
                      AND coalesce(b.collection, $collection) = $collection
                      AND ($tenant_id IS NULL OR coalesce(a.tenant_id, '') = $tenant_id)
                      AND ($tenant_id IS NULL OR coalesce(b.tenant_id, '') = $tenant_id)
                    RETURN b.id AS doc_id, b.title AS title, r.weight AS shared_topics,
                           b.published_at AS published_at, b.published_year AS published_year,
                           b.version_label AS version_label
                    ORDER BY r.weight DESC
                    LIMIT $limit
                    """,
                    id=doc_id,
                    limit=limit,
                    tenant_id=tenant_id,
                    collection=collection,
                )
                for rec in topic_records:
                    did = rec["doc_id"]
                    merged[did] = {
                        "doc_id": did,
                        "title": rec["title"],
                        "shared_topics": rec["shared_topics"],
                        "relation": "SHARES_TOPIC",
                        "published_at": rec["published_at"],
                        "published_year": rec["published_year"],
                        "version_label": rec["version_label"],
                    }

                temporal_records = session.run(
                    """
                    MATCH (a:Article {id: $id})-[r:EARLIER_VERSION_OF|LATER_VERSION_OF]->(b:Article)
                    WHERE coalesce(a.collection, $collection) = $collection
                      AND coalesce(b.collection, $collection) = $collection
                      AND ($tenant_id IS NULL OR coalesce(a.tenant_id, '') = $tenant_id)
                      AND ($tenant_id IS NULL OR coalesce(b.tenant_id, '') = $tenant_id)
                    RETURN b.id AS doc_id, b.title AS title, type(r) AS relation,
                           b.published_at AS published_at, b.published_year AS published_year,
                           b.version_label AS version_label
                    LIMIT $limit
                    """,
                    id=doc_id,
                    limit=limit,
                    tenant_id=tenant_id,
                    collection=collection,
                )
                for rec in temporal_records:
                    did = rec["doc_id"]
                    existing = merged.get(did)
                    if existing is None:
                        merged[did] = {
                            "doc_id": did,
                            "title": rec["title"],
                            "shared_topics": 0,
                            "relation": rec["relation"],
                            "published_at": rec["published_at"],
                            "published_year": rec["published_year"],
                            "version_label": rec["version_label"],
                        }
                        continue
                    if rec["relation"] not in str(existing["relation"]).split("+"):
                        existing["relation"] = f"{existing['relation']}+{rec['relation']}"
        except Exception as exc:
            logger.warning("Consulta de relacionados no Neo4j falhou: %s", exc)
            return self._qdrant_related(doc_id, limit=limit, tenant_id=tenant_id, collection=collection)
        results = list(merged.values())
        results.sort(
            key=lambda item: (
                0 if "VERSION" in str(item.get("relation", "")) else 1,
                -int(item.get("shared_topics", 0) or 0),
                str(item.get("title", "")),
            )
        )
        return results[:limit]

    def _qdrant_related(
        self,
        doc_id: str,
        limit: int,
        tenant_id: str | None,
        collection: str,
    ) -> list[dict[str, Any]]:
        """Fallback when Neo4j is off: agrupa por doc_id nos chunks mais similares."""
        if not self._qdrant_available():
            return []
        try:
            must_filters: list[dict[str, Any]] = [{"key": "doc_id", "match": {"value": doc_id}}]
            if tenant_id:
                must_filters.append({"key": "tenant_id", "match": {"value": tenant_id}})
            # Busca os chunks do próprio artigo e usa o primeiro como query
            anchor_resp = self._qdrant(
                "POST",
                f"/collections/{collection}/points/query",
                json_body={
                    "filter": {"must": must_filters},
                    "using":  "dense",
                    "limit":  1,
                    "with_payload": True,
                    "with_vector": True,
                },
            )
            pts = self._qdrant_points(anchor_resp)
            if not pts:
                return []
            anchor_vector = pts[0].get("vector", {}).get("dense") or pts[0].get("vector")
            if not anchor_vector:
                return []
            similarity_filter: dict[str, Any] = {
                "must_not": [{"key": "doc_id", "match": {"value": doc_id}}],
            }
            if tenant_id:
                similarity_filter["must"] = [{"key": "tenant_id", "match": {"value": tenant_id}}]
            sim_resp = self._qdrant(
                "POST",
                f"/collections/{collection}/points/query",
                json_body={
                    "query":  anchor_vector,
                    "using":  "dense",
                    "limit":  limit * 5,
                    "with_payload": True,
                    "filter": similarity_filter,
                },
            )
        except httpx.HTTPError:
            return []
        seen: dict[str, float] = {}
        for pt in self._qdrant_points(sim_resp):
            pl  = pt.get("payload", {})
            did = pl.get("doc_id", "")
            sc  = float(pt.get("score", 0.0))
            if did and did not in seen:
                seen[did] = sc
        ranked = sorted(seen, key=lambda k: seen[k], reverse=True)[:limit]
        return [{"doc_id": d, "score": seen[d], "relation": "vector_similarity"} for d in ranked]
