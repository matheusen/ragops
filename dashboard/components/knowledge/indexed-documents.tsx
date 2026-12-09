"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";

import { type DocNode, collectionLabel, knowledgeApi, plural, readerHref, reindexDocument } from "@/lib/knowledge";
import "@/app/knowledge.css";

type RowState = { state: "queued" | "running" | "done" | "error"; message: string };

/** Documentos já indexados, com seleção para reindexar (ex.: depois de ligar a descrição de imagens). */
export function IndexedDocuments() {
  const [docs, setDocs] = useState<DocNode[] | null>(null);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [rows, setRows] = useState<Record<string, RowState>>({});
  const [running, setRunning] = useState(false);

  const load = useCallback(() => {
    knowledgeApi
      .documents()
      .then((list) => setDocs([...list].sort((a, b) => a.title.localeCompare(b.title))))
      .catch((e: Error) => setError(e.message));
  }, []);

  useEffect(load, [load]);

  const visible = useMemo(() => {
    const f = filter.trim().toLowerCase();
    return (docs ?? []).filter((d) => !f || d.title.toLowerCase().includes(f));
  }, [docs, filter]);
  const selectable = useMemo(() => visible.filter((d) => d.has_file), [visible]);

  const toggle = (docId: string) =>
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(docId)) next.delete(docId);
      else next.add(docId);
      return next;
    });

  const allSelected = selectable.length > 0 && selectable.every((d) => selected.has(d.doc_id));
  const toggleAll = () => setSelected(allSelected ? new Set() : new Set(selectable.map((d) => d.doc_id)));

  const runQueue = async (queue: DocNode[]) => {
    if (!queue.length || running) return;
    setRunning(true);
    setRows((prev) => {
      const next = { ...prev };
      for (const d of queue) next[d.doc_id] = { state: "queued", message: "Na fila" };
      return next;
    });
    // Um por vez: o backend processa em série (CPU/GPU/Ollama), então a fila local só mostra o andamento.
    for (const doc of queue) {
      setRows((prev) => ({ ...prev, [doc.doc_id]: { state: "running", message: "Reindexando…" } }));
      try {
        const result = await reindexDocument(doc.doc_id);
        const warning = result.warnings?.[0];
        setRows((prev) => ({
          ...prev,
          [doc.doc_id]: {
            state: "done",
            message: `${plural(result.chunks_indexed, "trecho", "trechos")}${warning ? ` · ⚠ ${warning}` : ""}`,
          },
        }));
        setSelected((prev) => {
          const next = new Set(prev);
          next.delete(doc.doc_id);
          return next;
        });
      } catch (e) {
        setRows((prev) => ({ ...prev, [doc.doc_id]: { state: "error", message: (e as Error).message } }));
      }
    }
    setRunning(false);
    load();
  };

  const reindexSelected = () => runQueue((docs ?? []).filter((d) => selected.has(d.doc_id) && d.has_file));

  return (
    <section className="kl-shelf" style={{ marginTop: "2rem" }}>
      <div className="kl-section-head">
        <h2>
          Já indexados {docs ? <span className="kr-count">{docs.length}</span> : null}
        </h2>
        <div className="kl-shelf__tools">
          {docs && docs.length > 6 && (
            <input
              className="kb-input kb-input--sm"
              placeholder="Filtrar por título"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
            />
          )}
          <button type="button" className="kb-btn kb-btn--ghost kb-btn--sm" onClick={toggleAll} disabled={running || !selectable.length}>
            {allSelected ? "Limpar seleção" : "Selecionar todos"}
          </button>
          <button
            type="button"
            className="kb-btn kb-btn--sm"
            onClick={() => void reindexSelected()}
            disabled={running || selected.size === 0}
            title="Reabre cada arquivo original e indexa de novo, incluindo as imagens"
          >
            {running ? "Reindexando…" : `Reindexar selecionados${selected.size ? ` (${selected.size})` : ""}`}
          </button>
        </div>
      </div>

      {error && <p className="kb-error">{error}</p>}
      {!docs && !error && (
        <div className="kr-loading">
          <div className="kb-spinner kb-spinner--sm" /> Carregando os documentos indexados…
        </div>
      )}
      {docs && docs.length === 0 && <p className="kl-hint">Nenhum documento indexado ainda.</p>}

      <div className="ingest__items">
        {visible.map((doc) => {
          const row = rows[doc.doc_id];
          return (
            <div key={doc.doc_id} className="ingest__item">
              <input
                type="checkbox"
                aria-label={`Selecionar ${doc.title}`}
                checked={selected.has(doc.doc_id)}
                disabled={running || !doc.has_file}
                onChange={() => toggle(doc.doc_id)}
              />
              <div className="ingest__item-info">
                <span className="ingest__item-name">
                  <Link href={readerHref(doc.doc_id)}>{doc.title}</Link>
                </span>
                <span className="ingest__item-meta">
                  {collectionLabel(doc.collection)} · {plural(doc.chunk_count, "trecho", "trechos")}
                  {doc.page_count ? ` · ${doc.page_count} págs` : ""}
                  {!doc.has_file && " · sem o arquivo original (reenvie para reindexar)"}
                  {row && (
                    <span className={row.state === "error" ? "ingest__item-error" : row.state === "done" ? "ingest__item-warning" : undefined}>
                      {" · "}
                      {row.state === "done" && !row.message.includes("⚠") ? "✓ " : ""}
                      {row.message}
                    </span>
                  )}
                </span>
              </div>
              <button
                type="button"
                className="kb-btn kb-btn--ghost kb-btn--sm"
                disabled={running || !doc.has_file}
                onClick={() => void runQueue([doc])}
              >
                Reindexar
              </button>
            </div>
          );
        })}
      </div>
    </section>
  );
}
