"""knowledge_graph.py
Monta o grafo do mindmap da base de conhecimento a partir dos metadados dos chunks.

Entrada: payloads do Qdrant (doc_id, title, topics, section_title, page_number, ...),
sem o texto. Saída: documentos com tópicos relevantes, seções (livro -> capítulos),
arestas de similaridade entre documentos e clusters de tópicos.

Por que não a abordagem antiga:
  * tópicos eram a união das palavras mais frequentes de cada chunk (milhares por livro,
    incluindo "about", "when", "context"); todo documento se ligava a todos;
  * agora cada documento tem no máximo ~12 tópicos escolhidos por TF-IDF suave, as
    arestas são a similaridade de cosseno entre perfis e cada documento mantém só os
    vizinhos mais próximos.
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Any, Iterable

from jira_issue_rag.knowledge import text_processing as tp

_CHAPTER_LEVEL = re.compile(
    r"^(?:#\s*)?(?:chapter|cap[ií]tulo|part|parte|appendix|ap[eê]ndice|\d{1,2}\.?\s+\S)",
    re.IGNORECASE,
)


def _idf(df: int, total_docs: int) -> float:
    # Suave: termos presentes em todos os docs pesam 1.0, raros chegam a ~1 + ln(N).
    return 1.0 + math.log((total_docs + 1) / (df + 1))


def _cosine(left: dict[str, float], right: dict[str, float]) -> float:
    if not left or not right:
        return 0.0
    if len(left) > len(right):
        left, right = right, left
    dot = sum(weight * right.get(term, 0.0) for term, weight in left.items())
    norm_left = math.sqrt(sum(weight * weight for weight in left.values()))
    norm_right = math.sqrt(sum(weight * weight for weight in right.values()))
    if not norm_left or not norm_right:
        return 0.0
    return dot / (norm_left * norm_right)


def _page_label(start: int | None, end: int | None) -> str:
    if start is None:
        return "sem página"
    if end is None or end == start:
        return f"p. {start}"
    return f"p. {start}–{end}"


def _select_sections(sections: list[dict[str, Any]], max_sections: int) -> list[dict[str, Any]]:
    if len(sections) <= max_sections:
        return sections
    chapter_level = [section for section in sections if _CHAPTER_LEVEL.match(section["title"] or "")]
    if 3 <= len(chapter_level) <= max_sections:
        return chapter_level
    step = len(sections) / max_sections
    return [sections[int(index * step)] for index in range(max_sections)]


def build_knowledge_graph(
    payloads: Iterable[dict[str, Any]],
    *,
    max_doc_topics: int = 12,
    max_neighbors: int = 4,
    min_similarity: float = 0.05,
    max_sections: int = 40,
    section_topics: int = 4,
    profile_size: int = 150,
    max_clusters: int = 300,
) -> dict[str, Any]:
    docs: dict[str, dict[str, Any]] = {}
    for payload in payloads:
        doc_id = str(payload.get("doc_id") or "")
        if not doc_id:
            continue
        doc = docs.get(doc_id)
        if doc is None:
            doc = docs[doc_id] = {
                "title": "",
                "collection": payload.get("collection") or "articles",
                "source_path": "",
                "minio_key": None,
                "chunk_count": 0,
                "terms": Counter(),
                "display": {},
                "chunks": [],
                "max_page": None,
            }
        title = payload.get("title") or payload.get("canonical_title")
        if title and not doc["title"]:
            doc["title"] = str(title)
        if not doc["source_path"] and payload.get("source_path"):
            doc["source_path"] = str(payload["source_path"])
        if not doc["minio_key"] and payload.get("minio_key"):
            doc["minio_key"] = payload["minio_key"]
        doc["chunk_count"] += 1
        keys: list[str] = []
        topics = [] if payload.get("chunk_kind") == "references" else (payload.get("topics") or [])
        for topic in topics:
            if not isinstance(topic, str) or not tp.is_meaningful_topic(topic):
                continue
            key = tp.fold(topic).strip()
            keys.append(key)
            doc["display"].setdefault(key, topic.strip().lower())
        doc["terms"].update(set(keys))
        page = payload.get("page_number")
        page = int(page) if isinstance(page, (int, float)) else None
        if page is not None:
            doc["max_page"] = page if doc["max_page"] is None else max(doc["max_page"], page)
        section_title = payload.get("section_title")
        doc["chunks"].append((
            int(payload.get("chunk_index") or 0),
            page,
            str(section_title).strip() if section_title else None,
            keys,
        ))

    total_docs = len(docs)
    document_frequency: Counter[str] = Counter()
    for doc in docs.values():
        document_frequency.update(doc["terms"].keys())

    def weight(doc: dict[str, Any], term: str, count: int) -> float:
        return (1.0 + math.log(count)) * _idf(document_frequency[term], total_docs)

    profiles: dict[str, dict[str, float]] = {}
    doc_topics: dict[str, list[str]] = {}
    for doc_id, doc in docs.items():
        min_count = 2 if doc["chunk_count"] >= 10 else 1
        scored = {
            term: weight(doc, term, count)
            for term, count in doc["terms"].items()
            if count >= min_count
        }
        ranked = sorted(scored, key=lambda term: (-scored[term], term))
        doc_topics[doc_id] = ranked[:max_doc_topics]
        profiles[doc_id] = {term: scored[term] for term in ranked[:profile_size]}

    # Arestas: vizinhos mais próximos por similaridade de cosseno
    candidate_edges: dict[tuple[str, str], float] = {}
    doc_ids = list(docs)
    neighbors: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for index, left in enumerate(doc_ids):
        for right in doc_ids[index + 1 :]:
            similarity = _cosine(profiles[left], profiles[right])
            if similarity >= min_similarity:
                neighbors[left].append((similarity, right))
                neighbors[right].append((similarity, left))
    for doc_id, items in neighbors.items():
        for similarity, other in sorted(items, reverse=True)[:max_neighbors]:
            pair = (doc_id, other) if doc_id < other else (other, doc_id)
            candidate_edges[pair] = similarity

    edges: list[dict[str, Any]] = []
    for (left, right), similarity in sorted(candidate_edges.items(), key=lambda item: -item[1]):
        shared = set(profiles[left]) & set(profiles[right])
        shared_ranked = sorted(shared, key=lambda term: -min(profiles[left][term], profiles[right][term]))[:5]
        edges.append({
            "source": left,
            "target": right,
            "weight": round(similarity, 4),
            "shared_topics": [docs[left]["display"].get(term, term) for term in shared_ranked],
        })

    # Clusters: tópico -> documentos que o têm entre seus tópicos principais
    clusters: dict[str, list[str]] = defaultdict(list)
    cluster_weight: Counter[str] = Counter()
    display_global: dict[str, str] = {}
    for doc_id, topics in doc_topics.items():
        for term in topics:
            clusters[term].append(doc_id)
            cluster_weight[term] += profiles[doc_id].get(term, 0.0)
            display_global.setdefault(term, docs[doc_id]["display"].get(term, term))
    ordered_clusters = sorted(clusters, key=lambda term: (-len(clusters[term]), -cluster_weight[term], term))
    topic_clusters = {display_global[term]: clusters[term] for term in ordered_clusters[:max_clusters]}

    nodes: list[dict[str, Any]] = []
    for doc_id, doc in docs.items():
        nodes.append({
            "doc_id": doc_id,
            "title": doc["title"] or doc_id,
            "topics": [doc["display"].get(term, term) for term in doc_topics[doc_id]],
            "chunk_count": doc["chunk_count"],
            "source_path": doc["source_path"],
            "minio_key": doc["minio_key"],
            "collection": doc["collection"],
            "page_count": doc["max_page"],
            "sections": _build_sections(doc, document_frequency, total_docs, max_sections, section_topics),
        })
    nodes.sort(key=lambda node: node["title"].lower())

    warnings: list[str] = []
    no_topic_docs = [node["title"] for node in nodes if not node["topics"]]
    if no_topic_docs:
        warnings.append(f"{len(no_topic_docs)} documento(s) sem tópicos relevantes (texto curto ou só figuras).")

    return {"nodes": nodes, "edges": edges, "topic_clusters": topic_clusters, "warnings": warnings}


def _build_sections(
    doc: dict[str, Any],
    document_frequency: Counter[str],
    total_docs: int,
    max_sections: int,
    section_topics: int,
) -> list[dict[str, Any]]:
    chunks = sorted(doc["chunks"], key=lambda item: item[0])
    if not chunks:
        return []
    with_title = sum(1 for _, _, title, _ in chunks if title)
    sections: list[dict[str, Any]] = []

    def new_section(title: str, synthetic: bool) -> dict[str, Any]:
        return {"title": title, "page_start": None, "page_end": None, "chunk_count": 0, "terms": Counter(), "synthetic": synthetic}

    if with_title / len(chunks) >= 0.3:
        current: dict[str, Any] | None = None
        for _, page, title, keys in chunks:
            label = title or (current["title"] if current else "Início")
            if current is None or label != current["title"]:
                current = new_section(label, False)
                sections.append(current)
            current["chunk_count"] += 1
            current["terms"].update(keys)
            if page is not None:
                current["page_start"] = page if current["page_start"] is None else min(current["page_start"], page)
                current["page_end"] = page if current["page_end"] is None else max(current["page_end"], page)
    else:
        # Sem títulos detectados: agrupa em faixas de páginas (ou de trechos)
        group_count = max(1, min(12, math.ceil(len(chunks) / 8)))
        size = math.ceil(len(chunks) / group_count)
        for start in range(0, len(chunks), size):
            group = chunks[start : start + size]
            pages = [page for _, page, _, _ in group if page is not None]
            section = new_section("", True)
            section["chunk_count"] = len(group)
            for _, _, _, keys in group:
                section["terms"].update(keys)
            if pages:
                section["page_start"], section["page_end"] = min(pages), max(pages)
                section["title"] = "Páginas " + _page_label(min(pages), max(pages)).removeprefix("p. ")
            else:
                section["title"] = f"Trechos {start + 1}–{start + len(group)}"
            sections.append(section)

    # Junta seções consecutivas com o mesmo título
    merged: list[dict[str, Any]] = []
    for section in sections:
        if merged and merged[-1]["title"] == section["title"]:
            target = merged[-1]
            target["chunk_count"] += section["chunk_count"]
            target["terms"].update(section["terms"])
            for key, pick in (("page_start", min), ("page_end", max)):
                values = [value for value in (target[key], section[key]) if value is not None]
                target[key] = pick(values) if values else None
            continue
        merged.append(section)

    selected = _select_sections(merged, max_sections)
    output: list[dict[str, Any]] = []
    for section in selected:
        terms: Counter[str] = section["terms"]
        ranked = sorted(
            terms,
            key=lambda term: (-(terms[term] * _idf(document_frequency[term], total_docs)), term),
        )[:section_topics]
        output.append({
            "title": section["title"][:180],
            "page_start": section["page_start"],
            "page_end": section["page_end"],
            "chunk_count": section["chunk_count"],
            "topics": [doc["display"].get(term, term) for term in ranked],
            "synthetic": section["synthetic"],
        })
    return output
