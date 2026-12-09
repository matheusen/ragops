"""Ingestão: arquivo -> texto -> chunks -> embeddings -> Qdrant (+ Neo4j)."""
from __future__ import annotations

import hashlib
import re
import unicodedata
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from ragops.infra.embeddings import EmbeddingError
from ragops.knowledge import text_processing as tp
from ragops.knowledge._common import (
    _DAY_MONTH_YEAR,
    _GRAPH_VERSION,
    _ISO_DATE,
    _MONTH_YEAR,
    _MONTHS,
    _MULTISPACE,
    _QDRANT_BATCH,
    _SUPPORTED_SUFFIXES,
    _VERSION_PATTERN,
    _YEAR_ONLY,
    ARTICLE_COLLECTION,
    logger,
)
from ragops.shared.models import (
    ArticleIngestResponse,
)


class IngestionMixin:
    # ── Public API ────────────────────────────────────────────────────────────

    def ingest(
        self,
        paths: list[str],
        titles: list[str] | None = None,
        collection: str = ARTICLE_COLLECTION,
        tenant_id: str | None = None,
        source_tags: list[str] | None = None,
        source_type: str | None = None,
    ) -> list[ArticleIngestResponse]:
        """Ingere uma lista de PDFs (ou txt/md). Retorna um relatório por arquivo."""
        self._ensure_article_tenant_scope(collection=collection, tenant_id=tenant_id, operation="ingest")
        results: list[ArticleIngestResponse] = []
        for i, raw_path in enumerate(paths):
            title = (titles or [])[i] if titles and i < len(titles) else None
            results.append(
                self._ingest_one(
                    Path(raw_path),
                    title=title,
                    collection=collection,
                    tenant_id=tenant_id,
                    source_tags=source_tags or [],
                    source_type=source_type,
                )
            )
        _GRAPH_VERSION[0] += 1
        self._invalidate_collection_cache()
        # Após ingerir todos, recalcula arestas SHARES_TOPIC no Neo4j (só desta coleção)
        if self.settings.enable_graphrag and any(item.ok for item in results):
            try:
                self._refresh_shared_topics_edges(collection=collection)
                self._refresh_temporal_version_edges()
                self._cleanup_neo4j_orphans()
            except Exception as exc:  # grafo é opcional: não derruba a ingestão
                logger.warning("Falha ao atualizar arestas do Neo4j: %s", exc)
                for item in results:
                    item.warnings.append(f"Neo4j: falha ao recalcular arestas ({type(exc).__name__}: {exc}).")
        return results

    # ── Ingestão individual ───────────────────────────────────────────────────

    def _ingest_one(
        self,
        path: Path,
        title: str | None,
        collection: str,
        tenant_id: str | None = None,
        source_tags: list[str] | None = None,
        source_type: str | None = None,
    ) -> ArticleIngestResponse:
        path = Path(path)
        source_tags = sorted(set(source_tags or []))
        title = title or self._document_title(path)

        def failure(error: str, **extra: Any) -> ArticleIngestResponse:
            return ArticleIngestResponse(
                doc_id=extra.pop("doc_id", self._legacy_doc_id(path)),
                title=title,
                path=str(path),
                collection=collection,
                tenant_id=tenant_id,
                source_tags=source_tags,
                chunks_indexed=0,
                topics=[],
                ok=False,
                error=error,
                **extra,
            )

        if not path.is_file():
            return failure(f"Arquivo não encontrado: {path}")
        if path.suffix.lower() not in _SUPPORTED_SUFFIXES:
            return failure(f"Tipo de arquivo não suportado: {path.suffix or '(sem extensão)'}")
        if not self._qdrant_available():
            return failure(
                "Qdrant indisponível: configure QDRANT_URL e permita o vector store "
                "(ALLOW_EXTERNAL_VECTOR_STORE=true em CONFIDENTIALITY_MODE). Nada foi indexado."
            )

        doc_id = self._doc_id(path)
        legacy_ids = sorted({self._legacy_doc_id(path)} - {doc_id})

        raw_text, extraction_report = self._extract_text_with_report(path)
        if not raw_text.strip():
            return failure(
                "Não foi possível extrair texto do arquivo (PDF escaneado sem OCR disponível?).",
                doc_id=doc_id,
                extraction=extraction_report,
            )

        temporal_meta = self._extract_temporal_metadata(path=path, title=title, raw_text=raw_text)
        max_chars = max(400, int(self.settings.article_chunk_max_chars))
        raw_chunk_records = self._chunk_document(
            raw_text,
            max_chars=max_chars,
            overlap_chars=max(0, int(self.settings.article_chunk_overlap_chars)),
        )
        chunk_records, chunk_stats, chunk_warnings = self._optimize_chunk_records(raw_chunk_records, max_chars=max_chars)
        if not chunk_records:
            return failure(
                "Chunking inválido ou texto insuficiente após deduplicação.",
                doc_id=doc_id,
                extraction=extraction_report,
                chunk_stats=chunk_stats,
                warnings=[*chunk_warnings, "Nenhum chunk válido restou após a validação do documento."],
            )

        topics_per_chunk = [self._extract_topics(record.content) for record in chunk_records]
        entities_per_chunk = [self._extract_entities(record.content) for record in chunk_records]
        doc_topics = tp.document_topics(topics_per_chunk, top_n=25)
        entity_counts = Counter(entity for entities in entities_per_chunk for entity in entities)
        top_entities = [entity for entity, _ in entity_counts.most_common(8)]
        warnings = list(chunk_warnings)

        # ── 1. Embeddings primeiro: se falhar, o índice antigo continua intacto ──
        index_texts = [self._index_text(title, record) for record in chunk_records]
        try:
            dense_vectors, embedding_model = self.embeddings.embed_texts(index_texts, purpose="document")
        except EmbeddingError as exc:
            return failure(
                f"Falha ao gerar embeddings: {exc}. Nada foi alterado no índice.",
                doc_id=doc_id,
                extraction=extraction_report,
                chunk_stats=chunk_stats,
                warnings=warnings,
            )

        # ── 2. MinIO — PDF original (para abrir na página exata) ─────────────
        minio_key: str | None = None
        if path.suffix.lower() == ".pdf":
            minio_key = self.minio.upload_pdf(path, doc_id)

        ingested_at = datetime.now(timezone.utc).isoformat()
        base_payload = {
            "doc_type": "book" if collection == "books" else "article",
            "doc_id": doc_id,
            "collection": collection,
            "tenant_id": tenant_id,
            "source_tags": source_tags,
            "source_type": source_type or path.suffix.lower().lstrip("."),
            "title": title,
            "source_path": str(path),
            "canonical_title": temporal_meta["canonical_title"],
            "published_at": temporal_meta["published_at"],
            "published_year": temporal_meta["published_year"],
            "version_label": temporal_meta["version_label"],
            "minio_key": minio_key,
            "embedding_model": embedding_model,
            "ingested_at": ingested_at,
        }
        points: list[dict[str, Any]] = []
        for idx, (record, dense, index_text) in enumerate(zip(chunk_records, dense_vectors, index_texts, strict=True)):
            points.append({
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc_id}:chunk:{idx}")),
                "vector": {"dense": dense, "text": self._build_sparse_vector(index_text)},
                "payload": {
                    **base_payload,
                    "chunk_index": idx,
                    "content": record.content,
                    "context_header": self._context_header(title, record),
                    "chunk_kind": record.chunk_kind,
                    "page_number": record.page_number,
                    "section_title": record.section_title,
                    "page_span": record.page_span,
                    "table_title": record.table_title,
                    "figure_caption": record.figure_caption,
                    "local_context": record.local_context,
                    "global_context": record.global_context,
                    "topics": topics_per_chunk[idx],
                    "entities": entities_per_chunk[idx],
                },
            })

        # ── 3. Imagens (opcional) — filtradas, deduplicadas e com limite ─────
        image_points: list[dict[str, Any]] = []
        if self.settings.enable_pdf_image_extraction and path.suffix.lower() == ".pdf":
            image_notes: list[str] = []
            try:
                image_records = self._extract_pdf_images(
                    pdf_path=path,
                    doc_id=doc_id,
                    monkeyocr_output_dir=extraction_report.get("output_dir", ""),
                    markdown_text=raw_text if extraction_report.get("selected_engine") == "monkeyocr" else "",
                    notes=image_notes,
                )
            except Exception as exc:
                image_records = []
                warnings.append(f"Extração de imagens falhou: {exc}")
            warnings.extend(image_notes)
            searchable = [record for record in image_records if record.figure_caption or record.table_title]
            skipped = len(image_records) - len(searchable)
            if skipped:
                warnings.append(f"{skipped} imagens sem legenda/descrição foram salvas, mas não indexadas.")
            if searchable:
                try:
                    image_texts = [self._index_text(title, record) for record in searchable]
                    image_vectors, _ = self.embeddings.embed_texts(image_texts, purpose="document")
                    for img_idx, (record, dense, index_text) in enumerate(zip(searchable, image_vectors, image_texts, strict=True)):
                        saved_image_path = ""
                        if record.local_context and record.local_context.startswith("image_path:"):
                            saved_image_path = record.local_context[len("image_path:"):]
                        image_points.append({
                            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc_id}:img:{img_idx}")),
                            "vector": {"dense": dense, "text": self._build_sparse_vector(index_text)},
                            "payload": {
                                **base_payload,
                                "chunk_index": len(points) + img_idx,
                                "content": record.content,
                                "context_header": self._context_header(title, record),
                                "chunk_kind": "figure",
                                "page_number": record.page_number,
                                "section_title": None,
                                "page_span": record.page_span,
                                "table_title": None,
                                "figure_caption": record.figure_caption,
                                "local_context": None,
                                "global_context": None,
                                "image_path": saved_image_path,
                                "topics": self._extract_topics(record.content),
                                "entities": [],
                            },
                        })
                except EmbeddingError as exc:
                    warnings.append(f"Imagens não indexadas (embeddings): {exc}")

        # ── 4. Qdrant: remove a versão anterior (mesmo conteúdo ou mesmo caminho) e grava ──
        try:
            self._ensure_collection(collection)
            self._delete_document_points(
                doc_ids=[doc_id, *legacy_ids],
                source_paths=sorted({str(path), str(path.resolve())}),
                collections=self._collections_for_replacement(collection),
            )
            all_points = points + image_points
            for batch_start in range(0, len(all_points), _QDRANT_BATCH):
                self._qdrant(
                    "PUT",
                    f"/collections/{collection}/points?wait=true",
                    json_body={"points": all_points[batch_start : batch_start + _QDRANT_BATCH]},
                )
        except (httpx.HTTPError, RuntimeError) as exc:
            detail = exc.response.text[:300] if isinstance(exc, httpx.HTTPStatusError) else str(exc)
            return failure(
                f"Falha ao indexar no Qdrant ({type(exc).__name__}): {detail}",
                doc_id=doc_id,
                extraction=extraction_report,
                chunk_stats=chunk_stats,
                warnings=warnings,
                minio_key=minio_key,
            )
        finally:
            self._invalidate_collection_cache(collection)

        # ── 5. Neo4j (opcional) ──────────────────────────────────────────────
        if self.settings.enable_graphrag:
            try:
                self._neo4j_index_article(
                    doc_id=doc_id,
                    legacy_ids=legacy_ids,
                    title=title,
                    path=str(path),
                    topics=doc_topics,
                    chunk_count=len(chunk_records),
                    chunks=chunk_records,
                    entities_per_chunk=entities_per_chunk,
                    topics_per_chunk=topics_per_chunk,
                    temporal_meta=temporal_meta,
                    collection=collection,
                    tenant_id=tenant_id,
                    source_tags=source_tags,
                )
            except Exception as exc:
                warnings.append(f"Neo4j: indexação do grafo falhou ({type(exc).__name__}: {exc}).")

        return ArticleIngestResponse(
            doc_id=doc_id,
            title=title,
            path=str(path),
            collection=collection,
            tenant_id=tenant_id,
            source_tags=source_tags,
            chunks_indexed=len(points) + len(image_points),
            images_indexed=len(image_points),
            topics=list(dict.fromkeys([*doc_topics[:15], *top_entities[:5]])),
            canonical_title=temporal_meta["canonical_title"],
            published_at=temporal_meta["published_at"],
            published_year=temporal_meta["published_year"],
            version_label=temporal_meta["version_label"],
            extraction=extraction_report,
            chunk_stats=chunk_stats,
            warnings=warnings,
            ok=True,
            minio_key=minio_key,
            embedding_model=embedding_model,
        )

    @staticmethod
    def _doc_id(path: Path) -> str:
        """Hash do conteúdo: o mesmo livro com outro nome/caminho vira o mesmo documento."""
        try:
            digest = hashlib.sha1()
            with open(path, "rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(block)
            return digest.hexdigest()[:16]
        except OSError:
            return IngestionMixin._legacy_doc_id(path)

    @staticmethod
    def _document_title(path: Path) -> str:
        """Título do PDF (metadado /Title) quando parece um título de verdade; senão, o nome do arquivo.

        Artigos baixados costumam ter nomes como "10.1016_s0140-6736(20)30367-6.pdf", mas o
        metadado traz "Dementia prevention, intervention, and care: 2020 report…"."""
        fallback = path.stem.replace("_", " ").replace("-", " ").strip()
        fallback = (fallback[:1].upper() + fallback[1:]) if fallback else path.name
        if path.suffix.lower() != ".pdf":
            return fallback
        try:
            from pypdf import PdfReader

            metadata = PdfReader(str(path)).metadata
            raw = str((metadata.title if metadata else "") or "")
        except Exception:
            return fallback
        title = re.sub(r"\s+", " ", raw).strip()
        title = re.sub(r"^microsoft (?:word|powerpoint) - ", "", title, flags=re.IGNORECASE)
        title = re.sub(r"\.(?:docx?|pptx?|pdf|tex)$", "", title, flags=re.IGNORECASE).strip()
        if (
            not 6 <= len(title) <= 200
            or not re.search(r"[^\W\d_]{3}", title)
            or title.lower() in {"untitled", "sem título", "title", "document"}
        ):
            return fallback
        return title

    @staticmethod
    def _legacy_doc_id(path: Path) -> str:
        """doc_id antigo (hash do caminho) — usado para apagar a versão anterior na reindexação."""
        return hashlib.sha1(str(Path(path).resolve()).encode()).hexdigest()[:16]

    @staticmethod
    def _normalize_ascii(text: str) -> str:
        text = unicodedata.normalize("NFKD", text)
        text = "".join(ch for ch in text if not unicodedata.combining(ch))
        return text.lower()

    @classmethod
    def _extract_temporal_metadata(
        cls,
        *,
        path: Path,
        title: str,
        raw_text: str,
    ) -> dict[str, Any]:
        probe = cls._normalize_ascii(f"{title}\n{path.stem}\n{raw_text[:1800]}")
        published_at: str | None = None
        published_year: int | None = None

        if match := _ISO_DATE.search(probe):
            year, month, day = (int(part) for part in match.groups())
            published_at = f"{year:04d}-{month:02d}-{day:02d}"
            published_year = year
        elif match := _DAY_MONTH_YEAR.search(probe):
            day = int(match.group(1))
            month = _MONTHS.get(match.group(2))
            year = int(match.group(3))
            if month is not None:
                published_at = f"{year:04d}-{month:02d}-{day:02d}"
                published_year = year
        elif match := _MONTH_YEAR.search(probe):
            month = _MONTHS.get(match.group(1))
            year = int(match.group(2))
            if month is not None:
                published_at = f"{year:04d}-{month:02d}-01"
                published_year = year
        elif match := _YEAR_ONLY.search(probe):
            published_year = int(match.group(1))
            published_at = f"{published_year:04d}-01-01"

        version_label: str | None = None
        version_number: float | None = None
        if match := _VERSION_PATTERN.search(probe):
            version_label = f"v{match.group(1)}"
            try:
                version_number = float(match.group(1))
            except ValueError:
                version_number = None

        canonical_title = cls._canonicalize_title(title or path.stem)
        return {
            "canonical_title": canonical_title or None,
            "published_at": published_at,
            "published_year": published_year,
            "version_label": version_label,
            "version_number": version_number,
        }

    @classmethod
    def _canonicalize_title(cls, title: str) -> str:
        raw = title.replace("_", " | ")
        raw = re.split(r"\s[|]\s", raw, maxsplit=1)[0]
        normalized = cls._normalize_ascii(raw)
        normalized = re.sub(r"\b(por|by)\s+[a-z0-9].*$", " ", normalized)
        normalized = re.sub(r"\b(level up coding|medium)\b", " ", normalized)
        normalized = _VERSION_PATTERN.sub(" ", normalized)
        normalized = _ISO_DATE.sub(" ", normalized)
        normalized = _DAY_MONTH_YEAR.sub(" ", normalized)
        normalized = _MONTH_YEAR.sub(" ", normalized)
        normalized = _YEAR_ONLY.sub(" ", normalized)
        normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
        normalized = _MULTISPACE.sub(" ", normalized).strip()
        return normalized
