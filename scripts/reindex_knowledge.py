"""Reindexa a base de conhecimento (livros/artigos) já existente no Qdrant.

Use depois de trocar o modelo de embedding (ex.: de hashing local para `ollama:bge-m3`)
ou para aplicar o novo chunking/tópicos a documentos antigos. Lê os documentos de cada
coleção, reabre o arquivo original (`source_path`) e ingere de novo. A versão anterior
de cada documento é substituída (não duplica).

Exemplos (na raiz do repo, com o .venv ativado):

    python scripts/reindex_knowledge.py --dry-run
    python scripts/reindex_knowledge.py --only-stale          # só o que não usa o modelo atual
    python scripts/reindex_knowledge.py --collections books
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jira_issue_rag.core.config import PROJECT_ROOT, get_settings  # noqa: E402
from jira_issue_rag.knowledge.store import ArticleStore  # noqa: E402
from jira_issue_rag.infra.embeddings import EmbeddingError  # noqa: E402


def _resolve(source_path: str) -> Path:
    path = Path(source_path)
    return path if path.is_absolute() else (PROJECT_ROOT / path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--collections", nargs="*", help="Coleções (padrão: KNOWLEDGE_COLLECTIONS)")
    parser.add_argument("--only-stale", action="store_true", help="Só documentos indexados com outro modelo de embedding")
    parser.add_argument("--dry-run", action="store_true", help="Lista o que seria reindexado, sem alterar nada")
    args = parser.parse_args()

    settings = get_settings()
    store = ArticleStore(settings)
    if not store._qdrant_available():
        print("Qdrant indisponível (QDRANT_URL / ALLOW_EXTERNAL_VECTOR_STORE).")
        return 2
    try:
        current_model = store.embeddings.model_id()
    except EmbeddingError as exc:
        print(f"Embeddings indisponíveis: {exc}")
        return 2
    if current_model == "local-hash":
        print("AVISO: o modelo atual é 'local-hash' (sem semântica). Configure EMBEDDING_PROVIDER=ollama "
              f"e rode `ollama pull {settings.ollama_embedding_model}` antes de reindexar.")
    print(f"Modelo de embedding atual: {current_model}\n")

    total = reindexed = failed = missing = skipped = 0
    for collection in args.collections or settings.knowledge_collections():
        if not store._collection_points_count(collection):
            continue
        docs: dict[str, dict] = defaultdict(lambda: {"title": "", "source_path": "", "models": set()})
        for payload in store._scroll_payloads(collection, ["doc_id", "title", "source_path", "embedding_model"]):
            doc_id = payload.get("doc_id")
            if not doc_id:
                continue
            doc = docs[doc_id]
            doc["title"] = doc["title"] or payload.get("title") or ""
            doc["source_path"] = doc["source_path"] or payload.get("source_path") or ""
            doc["models"].add(payload.get("embedding_model") or "(legado)")

        print(f"== {collection}: {len(docs)} documentos")
        for doc_id, doc in sorted(docs.items(), key=lambda item: item[1]["title"].lower()):
            total += 1
            label = f"  {doc['title'] or doc_id} [{', '.join(sorted(doc['models']))}]"
            if args.only_stale and doc["models"] == {current_model}:
                skipped += 1
                continue
            path = _resolve(doc["source_path"]) if doc["source_path"] else None
            if path is None or not path.is_file():
                missing += 1
                print(f"{label}\n    ! arquivo original não encontrado ({doc['source_path'] or 'sem caminho'}) — reenvie pelo dashboard")
                continue
            if args.dry_run:
                print(f"{label}\n    -> reindexaria {path}")
                continue
            result = store.ingest([str(path)], titles=[doc["title"] or None], collection=collection)[0]
            if result.ok:
                reindexed += 1
                if result.doc_id != doc_id:
                    # doc_id agora é o hash do conteúdo; a versão antiga (hash do caminho) é removida
                    store.delete_document(doc_id, collections=[collection])
                print(f"{label}\n    ok: {result.chunks_indexed} trechos, {result.embedding_model}")
            else:
                failed += 1
                print(f"{label}\n    ERRO: {result.error}")

    print(f"\nTotal {total} | reindexados {reindexed} | falhas {failed} | sem arquivo {missing} | já atualizados {skipped}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
