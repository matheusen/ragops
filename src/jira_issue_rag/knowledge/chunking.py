"""Divisão do texto em chunks: blocos que atravessam páginas, seções, tabelas, overlap."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import replace
from typing import Any

from jira_issue_rag.knowledge import text_processing as tp
from jira_issue_rag.knowledge._common import (
    _ENTITY_PATTERN,
    _LEGACY_PREFIX,
    _MULTISPACE,
    _NON_ENTITY_TERMS,
    _STOPWORDS,
    _TOKEN_PATTERN,
    _Block,
    _ChunkRecord,
)


class ChunkingMixin:
    @classmethod
    def _chunk_document(
        cls,
        text: str,
        max_chars: int = 1200,
        min_chars: int = 200,
        overlap_chars: int = 180,
    ) -> list[_ChunkRecord]:
        """Chunking para livros e artigos.

        * limpa cabeçalhos/rodapés repetidos, números de página e hifenização;
        * parágrafos atravessam páginas (page_span "12-13");
        * o título da seção vale até o próximo título (não é zerado a cada página);
        * tabela/figura só por estrutura (legenda "Tabela 3"/"Figure 5-1", tabela markdown,
          linhas numéricas) — nunca por substring ("stable" não é tabela);
        * chunks de texto da mesma seção têm overlap de frases inteiras;
        * nenhum texto é descartado por ser curto: sobra curta é anexada ao chunk anterior.
        """
        pages = [(number, body) for number, body in tp.clean_pages(tp.split_pages_all(text)) if body.strip()]
        blocks = cls._iter_blocks(pages)
        records = cls._assemble_chunks(blocks, max_chars=max_chars, min_chars=min_chars, overlap_chars=overlap_chars)
        # Bibliografia vira chunk_kind "references": continua buscável, mas não liga livros,
        # não define assuntos e perde peso no rerank (a lista de citações não explica nada).
        return [
            replace(record, chunk_kind="references")
            if record.chunk_kind == "text" and tp.is_reference_block(record.content)
            else record
            for record in records
        ]

    @staticmethod
    def _join_lines(lines: list[str]) -> str:
        joined = ""
        for line in lines:
            if not joined:
                joined = line
            elif joined.endswith("-") and len(joined) > 1 and joined[-2].isalpha() and line[:1].islower():
                joined = joined[:-1] + line  # hifenização que atravessou a página
            else:
                joined = f"{joined} {line}"
        return tp.normalize_spaces(joined)

    @classmethod
    def _iter_blocks(cls, pages: list[tuple[int | None, str]]) -> list[_Block]:
        blocks: list[_Block] = []
        para_lines: list[str] = []
        para_start: int | None = None
        para_end: int | None = None
        prev_ended = True

        def flush_para() -> None:
            nonlocal para_lines, para_start, para_end
            if para_lines:
                blocks.append(_Block("text", cls._join_lines(para_lines), para_start, para_end))
            para_lines, para_start, para_end = [], None, None

        for page_number, page_text in pages:
            lines = page_text.splitlines()
            index = 0
            while index < len(lines):
                stripped = lines[index].strip()
                if not stripped:
                    flush_para()
                    prev_ended = True
                    index += 1
                    continue

                # Tabela markdown (MonkeyOCR / Docling)
                if tp.is_markdown_table_line(stripped):
                    end = index
                    rows: list[str] = []
                    while end < len(lines) and tp.is_markdown_table_line(lines[end]):
                        rows.append(lines[end].strip())
                        end += 1
                    if len(rows) >= 2:
                        flush_para()
                        blocks.append(_Block("table", "\n".join(rows), page_number, page_number, lines=rows))
                        prev_ended = True
                        index = end
                        continue

                # Legenda "Tabela 3 ..." / "Figure 5-1. ..." (só no início de um parágrafo)
                kind = tp.caption_kind(stripped) if prev_ended else None
                if kind:
                    flush_para()
                    caption_lines = [stripped]
                    end = index + 1
                    while (
                        not tp.line_ends_sentence(caption_lines[-1])
                        and end < len(lines)
                        and lines[end].strip()
                        and len(caption_lines) < 3
                        and not tp.is_markdown_table_line(lines[end])
                    ):
                        caption_lines.append(lines[end].strip())
                        end += 1
                    caption = cls._join_lines(caption_lines)
                    rows = []
                    if kind == "table":
                        cursor = end
                        if cursor < len(lines) and tp.is_markdown_table_line(lines[cursor]):
                            while cursor < len(lines) and tp.is_markdown_table_line(lines[cursor]):
                                rows.append(lines[cursor].strip())
                                cursor += 1
                        else:
                            while (
                                cursor < len(lines)
                                and lines[cursor].strip()
                                and (tp.is_numeric_row(lines[cursor]) or len(lines[cursor].strip()) <= 60)
                                and len(rows) < 60
                            ):
                                rows.append(lines[cursor].strip())
                                cursor += 1
                            if len(rows) < 2:
                                rows, cursor = [], end
                        end = cursor
                    blocks.append(_Block(kind, "\n".join([caption, *rows]), page_number, page_number, caption=caption[:180], lines=rows))
                    prev_ended = True
                    index = end
                    continue

                # Sequência de linhas numéricas sem legenda (tabela extraída pelo pypdf)
                if tp.is_numeric_row(stripped):
                    end = index
                    rows = []
                    while end < len(lines) and tp.is_numeric_row(lines[end]):
                        rows.append(lines[end].strip())
                        end += 1
                    if len(rows) >= 3:
                        flush_para()
                        blocks.append(_Block("table", "\n".join(rows), page_number, page_number, lines=rows))
                        prev_ended = True
                        index = end
                        continue

                heading = tp.heading_text(stripped, prev_line_ended=prev_ended)
                if heading:
                    flush_para()
                    blocks.append(_Block("heading", heading, page_number, page_number))
                    prev_ended = True
                    index += 1
                    continue

                if not para_lines:
                    para_start = page_number
                para_lines.append(stripped)
                para_end = page_number
                prev_ended = tp.line_ends_sentence(stripped)
                index += 1

            # Fim da página: o parágrafo só continua na próxima se a frase não terminou.
            if prev_ended:
                flush_para()
        flush_para()
        return blocks

    @classmethod
    def _assemble_chunks(
        cls,
        blocks: list[_Block],
        *,
        max_chars: int,
        min_chars: int,
        overlap_chars: int,
    ) -> list[_ChunkRecord]:
        records: list[_ChunkRecord] = []
        section: str | None = None
        carry = ""
        pieces: list[str] = []
        start_page: int | None = None
        end_page: int | None = None

        def current_len() -> int:
            body = " ".join(pieces)
            return len(carry) + len(body) + (1 if carry and body else 0)

        def flush(*, keep_overlap: bool) -> None:
            nonlocal carry, pieces, start_page, end_page
            if not pieces:
                if not keep_overlap:
                    carry = ""
                return
            new_text = " ".join(pieces)
            previous = records[-1] if records else None
            if (
                not keep_overlap
                and len(new_text) < min_chars
                and previous is not None
                and previous.chunk_kind == "text"
                and previous.section_title == section
                and len(previous.content) + len(new_text) + 1 <= int(max_chars * 1.3)
            ):
                records[-1] = replace(
                    previous,
                    content=f"{previous.content} {new_text}",
                    page_span=cls._page_span_range(previous.page_number, end_page or previous.page_number),
                )
                text = records[-1].content
            else:
                text = f"{carry} {new_text}".strip() if carry else new_text
                records.append(_ChunkRecord(
                    content=text,
                    chunk_kind="text",
                    page_number=start_page,
                    page_span=cls._page_span_range(start_page, end_page),
                    section_title=section,
                    global_context=cls._build_global_context(start_page, section),
                ))
            carry = tp.tail_for_overlap(text, overlap_chars) if keep_overlap else ""
            pieces, start_page, end_page = [], None, None

        previous_kind: str | None = None
        for block in blocks:
            if block.kind == "heading":
                flush(keep_overlap=False)
                # "CHAPTER 5" seguido de "Replication" vira "CHAPTER 5 — Replication"
                if previous_kind == "heading" and section and len(section.split()) <= 3 and len(section) + len(block.text) < 170:
                    section = f"{section} — {block.text}"
                else:
                    section = block.text
                previous_kind = "heading"
                continue
            previous_kind = block.kind
            if block.kind in {"table", "figure"}:
                flush(keep_overlap=False)
                records.extend(cls._structured_records(block, section, max_chars))
                continue
            parts = [block.text] if len(block.text) <= max_chars else [
                piece
                for sentence in tp.split_sentences(block.text)
                for piece in tp.hard_wrap(sentence, max_chars)
            ]
            for part in parts:
                if pieces and current_len() + len(part) + 1 > max_chars and current_len() >= min_chars:
                    flush(keep_overlap=True)
                if not pieces and carry and len(carry) + len(part) + 1 > max_chars:
                    carry = ""
                if not pieces:
                    start_page = block.page_start
                pieces.append(part)
                end_page = block.page_end if block.page_end is not None else end_page
        flush(keep_overlap=False)
        return records

    @classmethod
    def _structured_records(cls, block: _Block, section: str | None, max_chars: int) -> list[_ChunkRecord]:
        caption = block.caption
        lines = [tp.normalize_spaces(line) for line in block.text.splitlines()]
        lines = [line for line in lines if line]
        base = {
            "chunk_kind": block.kind,
            "page_number": block.page_start,
            "page_span": cls._page_span_range(block.page_start, block.page_end),
            "section_title": section,
            "table_title": caption if block.kind == "table" else None,
            "figure_caption": caption if block.kind == "figure" else None,
            "local_context": caption,
            "global_context": cls._build_global_context(block.page_start, section),
        }
        body = "\n".join(lines)
        if len(body) <= max_chars:
            return [_ChunkRecord(content=body, **base)]
        header = [lines[0]] if caption and lines and lines[0] == tp.normalize_spaces(caption) else []
        rows = lines[len(header):]
        if block.kind == "table" and rows and tp.is_markdown_table_line(rows[0]):
            table_head = [rows[0]]
            if len(rows) > 1 and re.match(r"^\|?\s*:?-{3,}", rows[1]):
                table_head.append(rows[1])
            header = header + table_head  # repete o cabeçalho da tabela em cada parte
            rows = rows[len(table_head):]
        out: list[_ChunkRecord] = []
        current: list[str] = []
        for row in rows:
            if current and len("\n".join([*header, *current, row])) > max_chars:
                out.append(_ChunkRecord(content="\n".join([*header, *current]), **base))
                current = []
            current.append(row)
        if current or not out:
            out.append(_ChunkRecord(content="\n".join([*header, *current]), **base))
        return out

    @classmethod
    def _optimize_chunk_records(
        cls,
        records: list[_ChunkRecord],
        *,
        min_chars: int = 40,
        max_chars: int = 1200,
    ) -> tuple[list[_ChunkRecord], dict[str, Any], list[str]]:
        accepted: list[_ChunkRecord] = []
        exact_duplicates_removed = 0
        near_duplicates_removed = 0
        too_short_removed = 0
        exact_seen: set[tuple[str, int | None, str | None, str]] = set()
        buckets: dict[tuple[int | None, str | None, str], list[_ChunkRecord]] = {}

        for record in records:
            normalized = cls._normalize_chunk_text(record.content)
            threshold = 15 if record.chunk_kind in {"table", "figure"} else min_chars
            if len(normalized) < threshold:
                too_short_removed += 1
                continue
            exact_key = (normalized, record.page_number, record.section_title, record.chunk_kind)
            if exact_key in exact_seen:
                exact_duplicates_removed += 1
                continue

            bucket_key = (record.page_number, record.section_title, record.chunk_kind)
            siblings = buckets.setdefault(bucket_key, [])
            if any(cls._is_near_duplicate(record, existing) for existing in siblings[-4:]):
                near_duplicates_removed += 1
                continue

            exact_seen.add(exact_key)
            siblings.append(record)
            accepted.append(record)

        high_overlap_pairs = 0
        for left, right in zip(accepted, accepted[1:], strict=False):
            if (
                left.page_number == right.page_number
                and left.section_title == right.section_title
                and left.chunk_kind == right.chunk_kind
                and cls._overlap_ratio(left.content, right.content) >= 0.72
            ):
                high_overlap_pairs += 1

        lengths = [len(item.content) for item in accepted]
        short_chunks = sum(1 for size in lengths if size < 200)
        long_chunks = sum(1 for size in lengths if size > int(max_chars * 1.3))
        avg_chunk_chars = round(sum(lengths) / max(1, len(lengths)), 2)
        with_section = sum(1 for item in accepted if item.section_title)
        stats = {
            "raw_chunk_count": len(records),
            "deduped_chunk_count": len(accepted),
            "exact_duplicates_removed": exact_duplicates_removed,
            "near_duplicates_removed": near_duplicates_removed,
            "too_short_removed": too_short_removed,
            "high_overlap_pairs": high_overlap_pairs,
            "short_chunks": short_chunks,
            "long_chunks": long_chunks,
            "avg_chunk_chars": avg_chunk_chars,
            "chunk_kinds": dict(Counter(item.chunk_kind for item in accepted)),
            "section_coverage": round(with_section / max(1, len(accepted)), 4),
        }

        warnings: list[str] = []
        removed_ratio = (exact_duplicates_removed + near_duplicates_removed) / max(1, len(records))
        if removed_ratio >= 0.15:
            warnings.append(
                f"Deduplicação removeu {exact_duplicates_removed + near_duplicates_removed} chunks redundantes "
                f"de {len(records)} gerados."
            )
        if high_overlap_pairs >= max(2, len(accepted) // 6):
            warnings.append(
                f"Foram detectados {high_overlap_pairs} pares de chunks vizinhos com overlap alto; "
                "vale revisar o chunking deste documento."
            )
        if accepted and avg_chunk_chars < 220:
            warnings.append(
                f"O tamanho médio dos chunks ficou baixo ({avg_chunk_chars} chars), o que tende a prejudicar recall."
            )
        if len(accepted) >= 20 and stats["section_coverage"] < 0.2:
            warnings.append(
                "Poucos títulos de seção foram detectados; o mindmap deste documento usará faixas de páginas."
            )
        return accepted, stats, warnings

    @classmethod
    def _split_pages(cls, text: str) -> list[tuple[int | None, str]]:
        pages = [(number, body) for number, body in tp.split_pages_all(text) if body]
        return pages or [(None, text)]

    @staticmethod
    def _page_span(page_number: int | None) -> str | None:
        return str(page_number) if page_number is not None else None

    @staticmethod
    def _page_span_range(start: int | None, end: int | None) -> str | None:
        if start is None:
            return str(end) if end is not None else None
        if end is None or end == start:
            return str(start)
        return f"{start}-{end}"

    @classmethod
    def _build_global_context(cls, page_number: int | None, section_title: str | None) -> str | None:
        parts: list[str] = []
        if section_title:
            parts.append(f"section={section_title}")
        if page_number is not None:
            parts.append(f"page={page_number}")
        return " | ".join(parts) if parts else None

    @staticmethod
    def _context_header(title: str | None, record: _ChunkRecord) -> str:
        parts: list[str] = []
        if title:
            parts.append(title)
        if record.section_title:
            parts.append(record.section_title)
        if record.page_span:
            parts.append(f"p. {record.page_span}")
        if record.chunk_kind == "table" and record.table_title:
            parts.append(f"Tabela: {record.table_title}")
        elif record.chunk_kind == "figure" and record.figure_caption:
            parts.append(f"Figura: {record.figure_caption}")
        return " — ".join(parts)

    @classmethod
    def _index_text(cls, title: str | None, record: _ChunkRecord) -> str:
        """Texto usado para embedding e vetor esparso: cabeçalho de contexto + trecho."""
        header = cls._context_header(title, record)
        return f"{header}\n{record.content}".strip() if header else record.content

    @staticmethod
    def clean_chunk_text(content: str) -> str:
        """Remove prefixos [table_title]/[local_context]/[global_context] de chunks antigos."""
        return _LEGACY_PREFIX.sub("", content or "").strip()

    @classmethod
    def _normalize_chunk_text(cls, text: str) -> str:
        normalized = cls._normalize_ascii(text)
        normalized = _MULTISPACE.sub(" ", normalized).strip()
        return normalized

    @classmethod
    def _is_near_duplicate(cls, candidate: _ChunkRecord, existing: _ChunkRecord) -> bool:
        left = cls._normalize_chunk_text(candidate.content)
        right = cls._normalize_chunk_text(existing.content)
        if not left or not right:
            return False
        shorter, longer = sorted((left, right), key=len)
        length_ratio = len(shorter) / max(1, len(longer))
        if length_ratio >= 0.82 and shorter in longer:
            return True
        token_overlap = cls._overlap_ratio(left, right)
        return length_ratio >= 0.88 and token_overlap >= 0.9

    @classmethod
    def _overlap_ratio(cls, left: str, right: str) -> float:
        left_tokens = cls._token_set(left)
        right_tokens = cls._token_set(right)
        if not left_tokens or not right_tokens:
            return 0.0
        intersection = len(left_tokens & right_tokens)
        union = len(left_tokens | right_tokens)
        return intersection / max(1, union)

    @classmethod
    def _token_set(cls, text: str) -> set[str]:
        return set(_TOKEN_PATTERN.findall(cls._normalize_ascii(text)))

    @classmethod
    def _looks_like_heading(cls, text: str) -> bool:
        return tp.heading_text(text) is not None

    @classmethod
    def _classify_chunk_kind(cls, text: str) -> str:
        return tp.classify_block(text)

    @staticmethod
    def _extract_topics(text: str, top_n: int = 8) -> list[str]:
        """Palavras-chave do trecho (unigramas/bigramas sem stopwords PT/EN)."""
        return tp.extract_topics(ChunkingMixin.clean_chunk_text(text), top_n=top_n)

    @classmethod
    def _extract_entities(cls, text: str, top_n: int = 10) -> list[str]:
        candidates: Counter[str] = Counter()
        for match in _ENTITY_PATTERN.finditer(text):
            entity = " ".join(match.group(0).split())
            if len(entity) < 3 or entity in _NON_ENTITY_TERMS:
                continue
            parts = entity.split()
            if len(parts) == 1:
                token = parts[0]
                if token[1:].islower() and not token.isupper():
                    continue
            elif any(part in _NON_ENTITY_TERMS for part in parts):
                continue
            normalized = cls._normalize_ascii(entity)
            if normalized in _STOPWORDS or normalized.isdigit():
                continue
            candidates[entity] += 1
        ranked = sorted(
            candidates.items(),
            key=lambda item: (-item[1], -len(item[0]), item[0]),
        )
        return [entity for entity, _ in ranked[:top_n]]
