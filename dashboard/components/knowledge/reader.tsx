"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  type DocNode,
  type DocumentConnections,
  type DocumentDetail,
  type Passage,
  type ReaderTarget,
  type RelatedPassages,
  type SearchHit,
  collectionLabel,
  documentStrength,
  fileTabUrl,
  fileUrl,
  highlightParts,
  kindLabel,
  knowledgeApi,
  pageLabel,
  plural,
  queryTerms,
  readerHref,
  sectionPages,
  strengthLabel,
} from "@/lib/knowledge";
import "@/app/knowledge.css";

// ── Percurso entre livros (sessionStorage) ─────────────────────────────────

interface TrailStep {
  docId: string;
  title: string;
  page?: number | null;
  chunk?: string | null;
}

const TRAIL_KEY = "kb-reader-trail";

function readTrail(): TrailStep[] {
  try {
    return JSON.parse(sessionStorage.getItem(TRAIL_KEY) ?? "[]") as TrailStep[];
  } catch {
    return [];
  }
}

function writeTrail(trail: TrailStep[]) {
  try {
    sessionStorage.setItem(TRAIL_KEY, JSON.stringify(trail.slice(-8)));
  } catch {
    /* modo privado: sem percurso */
  }
}

// ── Peças pequenas ─────────────────────────────────────────────────────────

function Strength({ value }: { value?: number | null }) {
  const { label, tone } = strengthLabel(value);
  const pct = Math.round((value ?? 0) * 100);
  return (
    <span className={`kr-strength kr-strength--${tone}`} title={`Similaridade ${pct}% (${label})`}>
      <span className="kr-strength__bar"><span style={{ width: `${Math.max(8, pct)}%` }} /></span>
      {label}
    </span>
  );
}

function Terms({ terms }: { terms: string[] }) {
  if (!terms.length) return null;
  return (
    <div className="kr-terms" title="Termos que aparecem nos dois trechos">
      {terms.slice(0, 5).map((t) => (
        <span key={t} className="kr-term">{t}</span>
      ))}
    </div>
  );
}

function Highlighted({ text, terms }: { text: string; terms: string[] }) {
  const parts = useMemo(() => highlightParts(text, terms), [text, terms]);
  return (
    <>
      {parts.map((part, i) => (part.hit ? <mark key={i}>{part.text}</mark> : <span key={i}>{part.text}</span>))}
    </>
  );
}

function Empty({ children }: { children: React.ReactNode }) {
  return <p className="kr-empty">{children}</p>;
}

// ── Leitor ─────────────────────────────────────────────────────────────────

type LeftTab = "sections" | "passages" | "search";
type RightTab = "passage" | "book";

export function KnowledgeReader({
  docId,
  initialChunk,
  initialPage,
  compare,
}: {
  docId: string;
  initialChunk?: string | null;
  initialPage?: number | null;
  compare?: ReaderTarget["compare"];
}) {
  const router = useRouter();
  const [detail, setDetail] = useState<DocumentDetail | null>(null);
  const [error, setError] = useState("");
  const [library, setLibrary] = useState<DocNode[]>([]);
  const [chunkId, setChunkId] = useState<string | null>(initialChunk ?? null);
  const [page, setPage] = useState<number | null>(initialPage ?? null);
  const [related, setRelated] = useState<RelatedPassages | null>(null);
  const [relatedLoading, setRelatedLoading] = useState(false);
  const [relatedError, setRelatedError] = useState("");
  const [connections, setConnections] = useState<DocumentConnections | null>(null);
  const [connectionsLoading, setConnectionsLoading] = useState(false);
  const [connectionsError, setConnectionsError] = useState("");
  const [leftTab, setLeftTab] = useState<LeftTab>("sections");
  const [rightTab, setRightTab] = useState<RightTab>(initialChunk ? "passage" : "book");
  const [view, setView] = useState<"pdf" | "text">("pdf");
  const [leftOpen, setLeftOpen] = useState(!compare);
  const [expandedText, setExpandedText] = useState(false);
  const [openLinks, setOpenLinks] = useState<Set<string>>(new Set());
  const [searchQuery, setSearchQuery] = useState("");
  const [searchHits, setSearchHits] = useState<SearchHit[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [trail, setTrail] = useState<TrailStep[]>([]);
  const activeItemRef = useRef<HTMLButtonElement | null>(null);

  const titles = useMemo(() => new Map(library.map((d) => [d.doc_id, d.title])), [library]);
  const passageById = useMemo(() => new Map((detail?.passages ?? []).map((p) => [p.chunk_id, p])), [detail]);
  const selected = chunkId ? passageById.get(chunkId) ?? null : null;

  // ── Carregamento ──
  useEffect(() => {
    const controller = new AbortController();
    knowledgeApi
      .document(docId, { signal: controller.signal })
      .then((data) => {
        setDetail(data);
        if (!data.sections.length) setLeftTab("passages");
        if (!initialChunk && initialPage) {
          // Abre no primeiro trecho de conteúdo da página (bibliografia, figuras e tabelas só se não houver).
          const onPage = data.passages.filter((p) => (p.page_number ?? 0) >= initialPage);
          const first = onPage.find((p) => p.chunk_kind === "text") ?? onPage[0];
          if (first) setChunkId(first.chunk_id);
        }
      })
      .catch((e: Error) => {
        if (e.name !== "AbortError") setError(e.message);
      });
    knowledgeApi.documents({ signal: controller.signal }).then(setLibrary).catch(() => {});
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- carrega uma vez por documento
  }, [docId]);

  // Voltar/avançar do navegador dentro do mesmo livro: a URL manda.
  useEffect(() => {
    if (initialChunk && initialChunk !== chunkId) {
      setChunkId(initialChunk);
      setPage(initialPage ?? null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- só reage à URL
  }, [initialChunk, initialPage]);

  useEffect(() => {
    if (!chunkId) {
      setRelated(null);
      return;
    }
    const controller = new AbortController();
    setRelatedLoading(true);
    setRelatedError("");
    setExpandedText(false);
    knowledgeApi
      .related(chunkId, { signal: controller.signal })
      .then(setRelated)
      .catch((e: Error) => {
        if (e.name !== "AbortError") setRelatedError(e.message);
      })
      .finally(() => setRelatedLoading(false));
    return () => controller.abort();
  }, [chunkId]);

  const loadConnections = useCallback(() => {
    if (connections || connectionsLoading) return;
    setConnectionsLoading(true);
    setConnectionsError("");
    knowledgeApi
      .connections(docId)
      .then(setConnections)
      .catch((e: Error) => setConnectionsError(e.message))
      .finally(() => setConnectionsLoading(false));
  }, [docId, connections, connectionsLoading]);

  useEffect(() => {
    if (rightTab === "book") loadConnections();
  }, [rightTab, loadConnections]);

  // Percurso: registra a chegada neste livro e atualiza a página dentro dele.
  useEffect(() => {
    if (!detail) return;
    const current = readTrail();
    const last = current[current.length - 1];
    const step: TrailStep = { docId, title: detail.title, page, chunk: chunkId };
    const next = last && last.docId === docId ? [...current.slice(0, -1), step] : [...current, step];
    writeTrail(next);
    setTrail(next.slice(-6));
  }, [detail, docId, page, chunkId]);

  useEffect(() => {
    activeItemRef.current?.scrollIntoView({ block: "nearest" });
  }, [chunkId, leftTab]);

  // ── Navegação ──
  const syncUrl = useCallback(
    (nextChunk: string | null, nextPage: number | null, nextCompare = compare) => {
      router.replace(readerHref(docId, { chunk: nextChunk, page: nextPage, compare: nextCompare }), { scroll: false });
    },
    [router, docId, compare],
  );

  const selectPassage = useCallback(
    (passage: Pick<Passage, "chunk_id" | "page_number">) => {
      setChunkId(passage.chunk_id);
      setPage(passage.page_number ?? null);
      setRightTab("passage");
      syncUrl(passage.chunk_id, passage.page_number ?? null);
    },
    [syncUrl],
  );

  const selectById = useCallback(
    (id: string | null) => {
      if (!id) return;
      const passage = passageById.get(id);
      if (passage) selectPassage(passage);
    },
    [passageById, selectPassage],
  );

  const openElsewhere = useCallback(
    (passage: Passage) => {
      if (passage.doc_id === docId) {
        selectPassage(passage);
        return;
      }
      router.push(readerHref(passage.doc_id, { chunk: passage.chunk_id, page: passage.page_number }));
    },
    [docId, router, selectPassage],
  );

  const openSideBySide = useCallback(
    (passage: Passage) => {
      setLeftOpen(false);
      syncUrl(chunkId, page, { docId: passage.doc_id, page: passage.page_number, chunk: passage.chunk_id });
    },
    [syncUrl, chunkId, page],
  );

  const closeCompare = useCallback(() => syncUrl(chunkId, page, null), [syncUrl, chunkId, page]);

  const runSearch = useCallback(async () => {
    const q = searchQuery.trim();
    if (!q) return;
    setSearching(true);
    try {
      const data = await knowledgeApi.search(q, { topK: 20, docIds: [docId] });
      setSearchHits(data.results);
    } catch (e) {
      setSearchHits([]);
      setRelatedError((e as Error).message);
    } finally {
      setSearching(false);
    }
  }, [searchQuery, docId]);

  // Teclado: ←/→ navegam entre trechos (fora de campos de texto).
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement;
      if (target.closest("input, textarea, select")) return;
      if (e.key === "ArrowRight" && related?.next_chunk_id) selectById(related.next_chunk_id);
      if (e.key === "ArrowLeft" && related?.previous_chunk_id) selectById(related.previous_chunk_id);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [related, selectById]);

  // ── Estados de carregamento/erro ──
  if (error) {
    return (
      <div className="kr-state">
        <h2>Não foi possível abrir o documento</h2>
        <p>{error}</p>
        <Link href="/knowledge" className="kb-btn">← Voltar à biblioteca</Link>
      </div>
    );
  }
  if (!detail) {
    return (
      <div className="kr-state">
        <div className="kb-spinner" />
        <p>Abrindo o documento…</p>
      </div>
    );
  }

  const sourceTerms = related?.source.content ? queryTerms(searchQuery) : [];
  const compareTitle = compare ? titles.get(compare.docId) ?? "Documento" : "";
  const isPdf = (detail.source_type ?? "pdf") === "pdf";
  const groupedOthers = groupByDoc(related?.other_documents ?? []);

  return (
    <div className={`kr${leftOpen ? "" : " kr--left-closed"}${compare ? " kr--compare" : ""}`}>
      {/* ── Barra superior ── */}
      <header className="kr-top">
        <div className="kr-top__crumbs">
          <Link href="/knowledge" className="kr-top__back" title="Biblioteca">← Biblioteca</Link>
          {trail.length > 1 && (
            <nav className="kr-trail" aria-label="Percurso entre livros">
              {trail.map((step, i) => {
                const current = i === trail.length - 1;
                return (
                  <span key={`${step.docId}-${i}`} className="kr-trail__step">
                    {i > 0 && <span className="kr-trail__arrow">→</span>}
                    {current ? (
                      <strong title={step.title}>{step.title}{step.page ? ` · p. ${step.page}` : ""}</strong>
                    ) : (
                      <Link href={readerHref(step.docId, { chunk: step.chunk, page: step.page })} title={step.title}>
                        {step.title}{step.page ? ` · p. ${step.page}` : ""}
                      </Link>
                    )}
                  </span>
                );
              })}
            </nav>
          )}
        </div>
        <div className="kr-top__actions">
          <button type="button" className="kb-btn kb-btn--ghost kb-btn--sm" onClick={() => setLeftOpen((v) => !v)}>
            {leftOpen ? "Ocultar índice" : "Mostrar índice"}
          </button>
          <Link href={`/mindmap?doc=${encodeURIComponent(docId)}`} className="kb-btn kb-btn--ghost kb-btn--sm">Ver no mapa</Link>
        </div>
      </header>

      {/* ── Índice (esquerda) ── */}
      {leftOpen && (
        <aside className="kr-left">
          <div className="kr-book">
            <span className="kb-badge">{collectionLabel(detail.collection)}</span>
            <h1 className="kr-book__title">{detail.title}</h1>
            <p className="kr-book__meta">
              {detail.page_count ? `${detail.page_count} págs · ` : ""}{plural(detail.chunk_count, "trecho", "trechos")}
            </p>
          </div>
          <div className="kb-tabs" role="tablist">
            {detail.sections.length > 0 && (
              <button type="button" role="tab" aria-selected={leftTab === "sections"} className={`kb-tab${leftTab === "sections" ? " kb-tab--active" : ""}`} onClick={() => setLeftTab("sections")}>Seções</button>
            )}
            <button type="button" role="tab" aria-selected={leftTab === "passages"} className={`kb-tab${leftTab === "passages" ? " kb-tab--active" : ""}`} onClick={() => setLeftTab("passages")}>Trechos</button>
            <button type="button" role="tab" aria-selected={leftTab === "search"} className={`kb-tab${leftTab === "search" ? " kb-tab--active" : ""}`} onClick={() => setLeftTab("search")}>Buscar</button>
          </div>
          <div className="kr-left__body">
            {leftTab === "sections" &&
              detail.sections.map((section, i) => {
                const first =
                  detail.passages.find((p) => p.section_title === section.title) ??
                  detail.passages.find((p) => section.page_start != null && (p.page_number ?? 0) >= section.page_start);
                const active = !!selected && !!first && selected.section_title === section.title;
                return (
                  <button
                    type="button"
                    key={`${section.title}-${i}`}
                    className={`kr-item${active ? " kr-item--active" : ""}`}
                    onClick={() => first && selectPassage(first)}
                    disabled={!first}
                  >
                    <span className={`kr-item__title${section.synthetic ? " kr-item__title--muted" : ""}`}>{section.title}</span>
                    <span className="kr-item__meta">{[sectionPages(section.page_start, section.page_end), plural(section.chunk_count, "trecho", "trechos")].filter(Boolean).join(" · ")}</span>
                  </button>
                );
              })}
            {leftTab === "passages" &&
              detail.passages.map((p) => {
                const active = p.chunk_id === chunkId;
                return (
                  <button
                    type="button"
                    key={p.chunk_id}
                    ref={active ? activeItemRef : undefined}
                    className={`kr-item${active ? " kr-item--active" : ""}`}
                    onClick={() => selectPassage(p)}
                  >
                    <span className="kr-item__meta">
                      {[pageLabel(p.page_number, p.page_span), p.section_title].filter(Boolean).join(" · ")}
                      {kindLabel(p.chunk_kind) && <span className="kb-kind">{kindLabel(p.chunk_kind)}</span>}
                    </span>
                    <span className="kr-item__snippet">{p.snippet}</span>
                  </button>
                );
              })}
            {leftTab === "search" && (
              <div className="kr-search">
                <form
                  className="kr-search__form"
                  onSubmit={(e) => {
                    e.preventDefault();
                    void runSearch();
                  }}
                >
                  <input
                    className="kb-input"
                    placeholder="Buscar neste livro…"
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    autoFocus
                  />
                  <button type="submit" className="kb-btn kb-btn--sm" disabled={searching || !searchQuery.trim()}>
                    {searching ? "…" : "Buscar"}
                  </button>
                </form>
                {searchHits && searchHits.length === 0 && <Empty>Nada encontrado neste livro.</Empty>}
                {searchHits?.map((hit) => (
                  <button
                    type="button"
                    key={hit.chunk_id ?? `${hit.chunk_index}`}
                    className={`kr-item${hit.chunk_id === chunkId ? " kr-item--active" : ""}`}
                    onClick={() => hit.chunk_id && selectPassage({ chunk_id: hit.chunk_id, page_number: hit.page_number })}
                  >
                    <span className="kr-item__meta">{[pageLabel(hit.page_number, hit.page_span), hit.section_title].filter(Boolean).join(" · ")}</span>
                    <span className="kr-item__snippet">
                      <Highlighted text={hit.content.slice(0, 220)} terms={queryTerms(searchQuery)} />
                    </span>
                  </button>
                ))}
                {searchHits && searchHits.length > 0 && (
                  <Link className="kr-search__all" href={`/knowledge?q=${encodeURIComponent(searchQuery)}`}>
                    Buscar “{searchQuery}” em todos os livros →
                  </Link>
                )}
              </div>
            )}
          </div>
        </aside>
      )}

      {/* ── Documento (centro) ── */}
      <section className="kr-center">
        <div className="kr-pane">
          <div className="kr-pane__bar">
            <div className="kr-pane__info">
              <strong>{selected ? pageLabel(selected.page_number, selected.page_span) || "Trecho" : "Início"}</strong>
              {selected?.section_title && <span className="kr-pane__section">{selected.section_title}</span>}
            </div>
            <div className="kr-pane__actions">
              <button type="button" className="kb-icon-btn" disabled={!related?.previous_chunk_id} onClick={() => selectById(related?.previous_chunk_id ?? null)} title="Trecho anterior (←)">‹</button>
              <button type="button" className="kb-icon-btn" disabled={!related?.next_chunk_id} onClick={() => selectById(related?.next_chunk_id ?? null)} title="Próximo trecho (→)">›</button>
              {isPdf && detail.has_file && (
                <div className="kb-segmented" role="group" aria-label="Modo de leitura">
                  <button type="button" className={view === "pdf" ? "is-active" : ""} onClick={() => setView("pdf")}>PDF</button>
                  <button type="button" className={view === "text" ? "is-active" : ""} onClick={() => setView("text")}>Texto</button>
                </div>
              )}
              {detail.has_file && (
                <a className="kb-btn kb-btn--ghost kb-btn--sm" href={fileTabUrl(docId, page)} target="_blank" rel="noreferrer">Nova aba ↗</a>
              )}
            </div>
          </div>
          {detail.has_file && view === "pdf" ? (
            <iframe key={`${docId}:${page ?? 0}`} className="kr-frame" src={fileUrl(docId, page)} title={detail.title} />
          ) : (
            <article className="kr-text">
              {!detail.has_file && (
                <p className="kr-notice">O arquivo original não está disponível (nem no disco nem no MinIO). Mostrando o texto indexado.</p>
              )}
              {related?.source.content ? (
                <>
                  <h2 className="kr-text__title">{[pageLabel(related.source.page_number, related.source.page_span), related.source.section_title].filter(Boolean).join(" · ")}</h2>
                  <p className="kr-text__body"><Highlighted text={related.source.content} terms={sourceTerms} /></p>
                </>
              ) : (
                <Empty>Escolha um trecho no índice à esquerda para ler o texto.</Empty>
              )}
            </article>
          )}
        </div>

        {compare && (
          <div className="kr-pane kr-pane--compare">
            <div className="kr-pane__bar">
              <div className="kr-pane__info">
                <span className="kb-badge kb-badge--accent">comparando</span>
                <strong title={compareTitle}>{compareTitle}</strong>
                {compare.page && <span className="kr-pane__section">p. {compare.page}</span>}
              </div>
              <div className="kr-pane__actions">
                <Link className="kb-btn kb-btn--ghost kb-btn--sm" href={readerHref(compare.docId, { page: compare.page, chunk: compare.chunk })}>Ir para este livro</Link>
                <button type="button" className="kb-icon-btn" onClick={closeCompare} title="Fechar comparação">×</button>
              </div>
            </div>
            <iframe key={`${compare.docId}:${compare.page ?? 0}`} className="kr-frame" src={fileUrl(compare.docId, compare.page)} title={compareTitle} />
          </div>
        )}
      </section>

      {/* ── Conexões (direita) ── */}
      <aside className="kr-right">
        <div className="kb-tabs" role="tablist">
          <button type="button" role="tab" aria-selected={rightTab === "passage"} className={`kb-tab${rightTab === "passage" ? " kb-tab--active" : ""}`} onClick={() => setRightTab("passage")}>
            Conexões do trecho
          </button>
          <button type="button" role="tab" aria-selected={rightTab === "book"} className={`kb-tab${rightTab === "book" ? " kb-tab--active" : ""}`} onClick={() => setRightTab("book")}>
            Conexões do livro
          </button>
        </div>
        <div className="kr-right__body">
          {rightTab === "passage" && (
            <>
              {!chunkId && <Empty>Escolha um trecho (no índice, na busca ou numa conexão) para ver onde o assunto aparece neste e nos outros livros.</Empty>}
              {chunkId && relatedLoading && <div className="kr-loading"><div className="kb-spinner kb-spinner--sm" /> Procurando conexões…</div>}
              {chunkId && relatedError && <p className="kb-error">{relatedError}</p>}
              {related && !relatedLoading && (
                <>
                  <div className="kr-source">
                    <div className="kr-source__meta">
                      {[pageLabel(related.source.page_number, related.source.page_span), related.source.section_title].filter(Boolean).join(" · ")}
                    </div>
                    <p className={`kr-source__text${expandedText ? " kr-source__text--open" : ""}`}>{related.source.content}</p>
                    <button type="button" className="kr-link" onClick={() => setExpandedText((v) => !v)}>
                      {expandedText ? "Recolher" : "Ler trecho completo"}
                    </button>
                  </div>

                  {related.references.length > 0 && (
                    <div className="kr-block">
                      <h3 className="kr-block__title">Referências no texto</h3>
                      <div className="kr-refs">
                        {related.references.map((ref) => (
                          <button type="button" key={ref.label} className="kr-ref" onClick={() => selectPassage(ref.target)} title={ref.target.snippet}>
                            {ref.label} <span>{pageLabel(ref.target.page_number, ref.target.page_span)}</span>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  <div className="kr-block">
                    <h3 className="kr-block__title">
                      Em outros livros <span className="kr-count">{related.other_documents.length}</span>
                    </h3>
                    {groupedOthers.length === 0 && <Empty>Nenhum trecho parecido nos outros livros da base.</Empty>}
                    {groupedOthers.map(([otherDoc, passages]) => (
                      <div key={otherDoc} className="kr-group">
                        <div className="kr-group__title">{passages[0].title}</div>
                        {passages.map((p) => (
                          <div key={p.chunk_id} className="kr-card">
                            <div className="kr-card__head">
                              <span>{[pageLabel(p.page_number, p.page_span), p.section_title].filter(Boolean).join(" · ")}</span>
                              <Strength value={p.strength} />
                            </div>
                            <p className="kr-card__snippet"><Highlighted text={p.snippet} terms={p.shared_terms} /></p>
                            <Terms terms={p.shared_terms} />
                            <div className="kr-card__actions">
                              <button type="button" className="kb-btn kb-btn--sm" onClick={() => openSideBySide(p)}>Lado a lado</button>
                              <button type="button" className="kb-btn kb-btn--ghost kb-btn--sm" onClick={() => openElsewhere(p)}>Abrir livro</button>
                            </div>
                          </div>
                        ))}
                      </div>
                    ))}
                  </div>

                  <div className="kr-block">
                    <h3 className="kr-block__title">
                      Neste livro <span className="kr-count">{related.same_document.length}</span>
                    </h3>
                    {related.same_document.length === 0 && <Empty>O assunto não reaparece em outras partes deste livro.</Empty>}
                    {related.same_document.map((p) => (
                      <button type="button" key={p.chunk_id} className="kr-card kr-card--button" onClick={() => selectPassage(p)}>
                        <div className="kr-card__head">
                          <span>{[pageLabel(p.page_number, p.page_span), p.section_title].filter(Boolean).join(" · ")}</span>
                          <Strength value={p.strength} />
                        </div>
                        <p className="kr-card__snippet"><Highlighted text={p.snippet} terms={p.shared_terms} /></p>
                      </button>
                    ))}
                  </div>
                  {related.warnings.map((w) => <p key={w} className="kr-notice">{w}</p>)}
                </>
              )}
            </>
          )}

          {rightTab === "book" && (
            <>
              {connectionsLoading && <div className="kr-loading"><div className="kb-spinner kb-spinner--sm" /> Comparando este livro com a base…</div>}
              {connectionsError && <p className="kb-error">{connectionsError}</p>}
              {connections && (
                <>
                  <div className="kr-block">
                    <h3 className="kr-block__title">
                      Livros conectados <span className="kr-count">{connections.documents.length}</span>
                    </h3>
                    {connections.documents.length === 0 && <Empty>Nenhum outro livro trata dos mesmos assuntos (ou só há este na base).</Empty>}
                    {connections.documents.map((link) => {
                      const open = openLinks.has(link.doc_id);
                      return (
                        <div key={link.doc_id} className="kr-link-card">
                          <button
                            type="button"
                            className="kr-link-card__head"
                            onClick={() => setOpenLinks((prev) => {
                              const next = new Set(prev);
                              if (next.has(link.doc_id)) next.delete(link.doc_id);
                              else next.add(link.doc_id);
                              return next;
                            })}
                            aria-expanded={open}
                          >
                            <span className="kr-link-card__title">{link.title}</span>
                            <span className="kr-link-card__meta">
                              <Strength value={documentStrength(link.strength)} />
                              {plural(link.match_count, "trecho", "trechos")} em comum
                            </span>
                          </button>
                          {open && (
                            <div className="kr-bridges">
                              {link.bridges.map((b) => (
                                <div key={`${b.source.chunk_id}-${b.target.chunk_id}`} className="kr-bridge">
                                  <button type="button" className="kr-bridge__side" onClick={() => selectPassage(b.source)} title="Ver este trecho aqui">
                                    <span className="kr-bridge__page">aqui · {pageLabel(b.source.page_number, b.source.page_span) || "trecho"}</span>
                                    <span className="kr-bridge__text">{b.source.snippet}</span>
                                  </button>
                                  <span className="kr-bridge__link" aria-hidden>↔</span>
                                  <button type="button" className="kr-bridge__side" onClick={() => openElsewhere(b.target)} title="Abrir no outro livro">
                                    <span className="kr-bridge__page">lá · {pageLabel(b.target.page_number, b.target.page_span) || "trecho"}</span>
                                    <span className="kr-bridge__text">{b.target.snippet}</span>
                                  </button>
                                  <div className="kr-bridge__foot">
                                    <Terms terms={b.shared_terms} />
                                    <button type="button" className="kr-link" onClick={() => { selectPassage(b.source); openSideBySide(b.target); }}>Lado a lado</button>
                                  </div>
                                </div>
                              ))}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>

                  {connections.internal.length > 0 && (
                    <div className="kr-block">
                      <h3 className="kr-block__title">O livro retoma o assunto</h3>
                      {connections.internal.map((b) => (
                        <div key={`${b.source.chunk_id}-${b.target.chunk_id}`} className="kr-internal">
                          <button type="button" className="kr-ref" onClick={() => selectPassage(b.source)}>{pageLabel(b.source.page_number, b.source.page_span) || "trecho"}</button>
                          <span className="kr-bridge__link">↔</span>
                          <button type="button" className="kr-ref" onClick={() => selectPassage(b.target)}>{pageLabel(b.target.page_number, b.target.page_span) || "trecho"}</button>
                          <Terms terms={b.shared_terms} />
                        </div>
                      ))}
                    </div>
                  )}

                  {detail.topics.length > 0 && (
                    <div className="kr-block">
                      <h3 className="kr-block__title">Assuntos do livro</h3>
                      <div className="kr-terms">
                        {detail.topics.map((t) => (
                          <Link key={t} className="kr-term kr-term--link" href={`/knowledge?q=${encodeURIComponent(t)}`}>{t}</Link>
                        ))}
                      </div>
                    </div>
                  )}
                  {connections.warnings.map((w) => <p key={w} className="kr-notice">{w}</p>)}
                </>
              )}
            </>
          )}
        </div>
      </aside>
    </div>
  );
}

function groupByDoc(passages: Passage[]): [string, Passage[]][] {
  const groups = new Map<string, Passage[]>();
  for (const p of passages) {
    const list = groups.get(p.doc_id) ?? [];
    list.push(p);
    groups.set(p.doc_id, list);
  }
  return [...groups.entries()];
}
