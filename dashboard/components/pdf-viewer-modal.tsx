"use client";

import Link from "next/link";
import { useEffect, useMemo, useState } from "react";

import { type DocumentDetail, type Passage, fileUrl, kindLabel, knowledgeApi, pageLabel, readerHref } from "@/lib/knowledge";
import "@/app/knowledge.css";

interface PdfViewerModalProps {
  docId: string;
  docTitle?: string;
  /** Abre direto na página do trecho indicado */
  initialChunkId?: string;
  initialPage?: number;
  onClose: () => void;
}

/**
 * Visualização rápida de um documento sem sair da tela atual: PDF à direita e trechos à esquerda.
 * Para ver as conexões com outros livros, "Abrir no leitor" leva ao leitor completo.
 */
export function PdfViewerModal({ docId, docTitle, initialPage, initialChunkId, onClose }: PdfViewerModalProps) {
  const [detail, setDetail] = useState<DocumentDetail | null>(null);
  const [error, setError] = useState("");
  const [activeChunk, setActiveChunk] = useState<string | null>(initialChunkId ?? null);
  const [page, setPage] = useState<number | null>(initialPage ?? null);

  useEffect(() => {
    const controller = new AbortController();
    knowledgeApi
      .document(docId, { signal: controller.signal })
      .then((data) => {
        setDetail(data);
        if (initialChunkId && !initialPage) {
          const passage = data.passages.find((p) => p.chunk_id === initialChunkId);
          if (passage?.page_number) setPage(passage.page_number);
        }
      })
      .catch((e: Error) => {
        if (e.name !== "AbortError") setError(e.message);
      });
    return () => controller.abort();
  }, [docId, initialChunkId, initialPage]);

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", handler);
    return () => document.removeEventListener("keydown", handler);
  }, [onClose]);

  const passages = useMemo(() => detail?.passages ?? [], [detail]);
  const select = (p: Passage) => {
    setActiveChunk(p.chunk_id);
    setPage(p.page_number ?? null);
  };

  return (
    <div className="pdfm-overlay" onClick={(e) => e.target === e.currentTarget && onClose()} role="dialog" aria-modal aria-label={docTitle ?? "Documento"}>
      <div className="pdfm">
        <header className="pdfm__header">
          <strong className="pdfm__title">{detail?.title ?? docTitle ?? docId}</strong>
          <div className="pdfm__actions">
            <Link className="kb-btn kb-btn--sm" href={readerHref(docId, { chunk: activeChunk, page })}>Abrir no leitor (conexões)</Link>
            <button type="button" className="kb-icon-btn" onClick={onClose} aria-label="Fechar">×</button>
          </div>
        </header>
        <div className="pdfm__body">
          <aside className="pdfm__list">
            <div className="pdfm__list-head">Trechos ({passages.length})</div>
            <div className="pdfm__list-body">
              {!detail && !error && <p className="kr-empty">Carregando…</p>}
              {error && <p className="kb-error">{error}</p>}
              {passages.map((p) => (
                <button
                  type="button"
                  key={p.chunk_id}
                  className={`kr-item${p.chunk_id === activeChunk ? " kr-item--active" : ""}`}
                  onClick={() => select(p)}
                >
                  <span className="kr-item__meta">
                    {[pageLabel(p.page_number, p.page_span), p.section_title].filter(Boolean).join(" · ") || "trecho"}
                    {kindLabel(p.chunk_kind) && <span className="kb-kind">{kindLabel(p.chunk_kind)}</span>}
                  </span>
                  <span className="kr-item__snippet">{p.snippet}</span>
                </button>
              ))}
            </div>
          </aside>
          <div className="pdfm__viewer">
            {detail && !detail.has_file && (
              <p className="kr-notice">O arquivo original não está disponível (nem no disco nem no MinIO). Reenvie o documento pela página de ingestão.</p>
            )}
            {(!detail || detail.has_file) && !error && (
              <iframe key={`${docId}:${page ?? 0}`} className="kr-frame" src={fileUrl(docId, page)} title={detail?.title ?? "PDF"} />
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
