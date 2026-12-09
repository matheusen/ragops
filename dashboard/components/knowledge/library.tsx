"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  type AskResponse,
  type DocNode,
  type SearchHit,
  collectionLabel,
  highlightParts,
  knowledgeApi,
  pageLabel,
  plural,
  queryTerms,
  readerHref,
  reindexDocument,
  splitByRelevance,
} from "@/lib/knowledge";
import "@/app/knowledge.css";

type Mode = "search" | "ask";
const PROVIDERS = [
  { id: "codex_cli", label: "Codex CLI" },
  { id: "claude_code", label: "Claude Code CLI" },
  { id: "ollama", label: "Ollama (local)" },
  { id: "openai", label: "OpenAI" },
  { id: "gemini", label: "Gemini" },
  { id: "mock", label: "Mock (teste)" },
];

// A última busca/pergunta fica guardada na sessão do navegador: ao voltar do leitor (botão
// "← Biblioteca" ou o voltar do navegador) o resultado reaparece sem repetir a chamada ao LLM.
const SAVED_KEY = "knowledge:last-result";
interface SavedResult {
  query: string;
  mode: Mode;
  scope: string;
  provider: string;
  hits: SearchHit[] | null;
  answer: AskResponse | null;
}

function loadSaved(): SavedResult | null {
  try {
    const raw = window.sessionStorage.getItem(SAVED_KEY);
    return raw ? (JSON.parse(raw) as SavedResult) : null;
  } catch {
    return null;
  }
}

function persist(result: SavedResult) {
  try {
    window.sessionStorage.setItem(SAVED_KEY, JSON.stringify(result));
  } catch {
    // sessionStorage cheio ou indisponível: só perde a restauração.
  }
}

function Highlighted({ text, terms }: { text: string; terms: string[] }) {
  const parts = useMemo(() => highlightParts(text, terms), [text, terms]);
  return <>{parts.map((p, i) => (p.hit ? <mark key={i}>{p.text}</mark> : <span key={i}>{p.text}</span>))}</>;
}

function groupHits(hits: SearchHit[]): { docId: string; title: string; hits: SearchHit[] }[] {
  const groups = new Map<string, { docId: string; title: string; hits: SearchHit[] }>();
  for (const hit of hits) {
    const group = groups.get(hit.doc_id) ?? { docId: hit.doc_id, title: hit.title, hits: [] };
    group.hits.push(hit);
    groups.set(hit.doc_id, group);
  }
  return [...groups.values()];
}

/** Resposta com marcadores [n] clicáveis, que abrem a fonte no leitor. */
function AnswerText({ answer, sources }: { answer: string; sources: SearchHit[] }) {
  const pieces = answer.split(/(\[\d+(?:\s*,\s*\d+)*\])/g);
  return (
    <div className="kl-answer__text">
      {pieces.map((piece, i) => {
        const match = piece.match(/^\[(\d+(?:\s*,\s*\d+)*)\]$/);
        if (!match) return <span key={i}>{piece}</span>;
        return (
          <span key={i} className="kl-cites">
            {match[1].split(",").map((raw) => {
              const n = Number(raw.trim());
              const source = sources[n - 1];
              if (!source) return <span key={raw} className="kl-cite kl-cite--missing">{n}</span>;
              return (
                <Link
                  key={raw}
                  className="kl-cite"
                  href={readerHref(source.doc_id, { chunk: source.chunk_id, page: source.page_number })}
                  title={`${source.title} — ${pageLabel(source.page_number, source.page_span)}`}
                >
                  {n}
                </Link>
              );
            })}
          </span>
        );
      })}
    </div>
  );
}

export function KnowledgeLibrary() {
  const router = useRouter();
  const params = useSearchParams();
  const [docs, setDocs] = useState<DocNode[] | null>(null);
  const [docsError, setDocsError] = useState("");
  const [query, setQuery] = useState(params.get("q") ?? "");
  const [mode, setMode] = useState<Mode>((params.get("mode") as Mode) || "search");
  const [scope, setScope] = useState<string>(params.get("doc") ?? "");
  const [provider, setProvider] = useState("ollama");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [hits, setHits] = useState<SearchHit[] | null>(null);
  const [answer, setAnswer] = useState<AskResponse | null>(null);
  const [lastQuery, setLastQuery] = useState("");
  const [filter, setFilter] = useState("");
  const [showWeak, setShowWeak] = useState(false);
  const restoredProvider = useRef(false);
  const [reindexing, setReindexing] = useState<Record<string, { state: "running" | "done" | "error"; message: string }>>({});

  useEffect(() => {
    knowledgeApi.documents().then(setDocs).catch((e: Error) => setDocsError(e.message));
    knowledgeApi
      .defaultProvider()
      .then((d) => {
        const p = d.provider ?? d.default_provider;
        if (p && PROVIDERS.some((x) => x.id === p) && !restoredProvider.current) setProvider(p);
      })
      .catch(() => {});
  }, []);

  const run = useCallback(
    async (q: string, m: Mode) => {
      const text = q.trim();
      if (!text) return;
      setBusy(true);
      setError("");
      setLastQuery(text);
      const docIds = scope ? [scope] : [];
      const search = new URLSearchParams({ q: text, mode: m });
      if (scope) search.set("doc", scope);
      router.replace(`/knowledge?${search}`, { scroll: false });
      try {
        if (m === "search") {
          setAnswer(null);
          const data = await knowledgeApi.search(text, { topK: 24, docIds });
          setShowWeak(false);
          setHits(data.results);
          persist({ query: text, mode: m, scope, provider, hits: data.results, answer: null });
        } else {
          setHits(null);
          const response = await knowledgeApi.ask(text, provider, { topK: 10, docIds });
          setAnswer(response);
          persist({ query: text, mode: m, scope, provider, hits: null, answer: response });
        }
      } catch (e) {
        setError((e as Error).message);
      } finally {
        setBusy(false);
      }
    },
    [scope, provider, router],
  );

  const reindex = useCallback(async (doc: DocNode) => {
    setReindexing((prev) => ({ ...prev, [doc.doc_id]: { state: "running", message: "Reindexando… pode levar alguns minutos" } }));
    try {
      const result = await reindexDocument(doc.doc_id);
      const warning = result.warnings?.[0];
      setReindexing((prev) => ({
        ...prev,
        [doc.doc_id]: {
          state: "done",
          message: `${plural(result.chunks_indexed, "trecho", "trechos")} indexados${warning ? ` · ⚠ ${warning}` : ""}`,
        },
      }));
      knowledgeApi.documents().then(setDocs).catch(() => {});
    } catch (e) {
      setReindexing((prev) => ({ ...prev, [doc.doc_id]: { state: "error", message: (e as Error).message } }));
    }
  }, []);

  // Na chegada: restaura a última busca/pergunta (voltando do leitor, com ou sem ?q= na URL) ou,
  // se a URL pede outra consulta (ex.: "Buscar em todos os livros" no leitor, assuntos do mapa), executa.
  useEffect(() => {
    const q = params.get("q");
    const urlMode = (params.get("mode") as Mode) || "search";
    const urlScope = params.get("doc") ?? "";
    const saved = loadSaved();
    if (saved && (!q || (saved.query === q && saved.mode === urlMode && saved.scope === urlScope))) {
      restoredProvider.current = true;
      setQuery(saved.query);
      setMode(saved.mode);
      setScope(saved.scope);
      setProvider(saved.provider);
      setLastQuery(saved.query);
      setHits(saved.hits);
      setAnswer(saved.answer);
      if (!q) {
        const search = new URLSearchParams({ q: saved.query, mode: saved.mode });
        if (saved.scope) search.set("doc", saved.scope);
        router.replace(`/knowledge?${search}`, { scroll: false });
      }
      return;
    }
    if (q && !lastQuery) void run(q, urlMode);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- só na chegada
  }, []);

  const terms = useMemo(() => queryTerms(lastQuery), [lastQuery]);
  // Trechos com relevância bem abaixo do melhor ficam recolhidos (o mesmo corte do /knowledge/ask).
  const { strongHits, weakCount } = useMemo(() => {
    const list = hits ?? [];
    const { strong, weak } = splitByRelevance(list);
    return { strongHits: showWeak ? list : strong, weakCount: weak.length };
  }, [hits, showWeak]);
  const groups = useMemo(() => groupHits(strongHits), [strongHits]);
  const visibleDocs = useMemo(() => {
    const f = filter.trim().toLowerCase();
    return (docs ?? []).filter(
      (d) => !f || d.title.toLowerCase().includes(f) || d.topics.some((t) => t.toLowerCase().includes(f)),
    );
  }, [docs, filter]);
  const answerDocs = useMemo(() => groupHits(answer?.sources ?? []), [answer]);

  return (
    <div className="kl">
      {/* ── Busca / pergunta ── */}
      <section className="kl-hero">
        <div className="kb-segmented kb-segmented--lg" role="group" aria-label="Modo">
          <button type="button" className={mode === "search" ? "is-active" : ""} onClick={() => setMode("search")}>Buscar trechos</button>
          <button type="button" className={mode === "ask" ? "is-active" : ""} onClick={() => setMode("ask")}>Perguntar à base</button>
        </div>
        <form
          className="kl-hero__form"
          onSubmit={(e) => {
            e.preventDefault();
            void run(query, mode);
          }}
        >
          <input
            className="kb-input kb-input--lg"
            placeholder={mode === "search" ? "Ex.: replicação com líder, consistência eventual…" : "Ex.: Como os livros explicam o failover de um líder?"}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            aria-label="Consulta"
          />
          <button type="submit" className="kb-btn kb-btn--lg" disabled={busy || !query.trim()}>
            {busy ? "Procurando…" : mode === "search" ? "Buscar" : "Perguntar"}
          </button>
        </form>
        <div className="kl-hero__options">
          <label>
            Em
            <select className="kb-select" value={scope} onChange={(e) => setScope(e.target.value)}>
              <option value="">todos os livros e artigos</option>
              {(docs ?? []).map((d) => (
                <option key={d.doc_id} value={d.doc_id}>{d.title}</option>
              ))}
            </select>
          </label>
          {mode === "ask" && (
            <label>
              Modelo
              <select className="kb-select" value={provider} onChange={(e) => setProvider(e.target.value)}>
                {PROVIDERS.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
              </select>
            </label>
          )}
        </div>
      </section>

      {error && <p className="kb-error">{error}</p>}

      {/* ── Resposta ── */}
      {answer && (
        <section className="kl-answer">
          <div className="kl-answer__head">
            <h2>Resposta</h2>
            <span className="kl-answer__meta">
              {answer.provider}{answer.model ? ` · ${answer.model}` : ""} · {answer.documents_consulted}{" "}
              {answer.documents_consulted === 1 ? "documento consultado" : "documentos consultados"}
            </span>
          </div>
          <AnswerText answer={answer.answer} sources={answer.sources} />
          {answer.sources.length > 0 && (
            <div className="kl-sources">
              <h3>Fontes</h3>
              {answerDocs.map((group) => (
                <div key={group.docId} className="kl-sources__doc">
                  <strong>{group.title}</strong>
                  <div className="kl-sources__list">
                    {group.hits.map((s) => {
                      const n = answer.sources.indexOf(s) + 1;
                      return (
                        <Link key={s.chunk_id ?? n} className="kl-source" href={readerHref(s.doc_id, { chunk: s.chunk_id, page: s.page_number })}>
                          <span className="kl-cite">{n}</span>
                          {[pageLabel(s.page_number, s.page_span), s.section_title].filter(Boolean).join(" · ") || "trecho"}
                        </Link>
                      );
                    })}
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {/* ── Resultados da busca, por livro ── */}
      {hits && (
        <section className="kl-results">
          <div className="kl-section-head">
            <h2>{hits.length ? `${plural(strongHits.length, "trecho", "trechos")} em ${plural(groups.length, "documento", "documentos")}` : "Nenhum trecho encontrado"}</h2>
            {hits.length > 0 && groups.length > 1 && <span className="kl-hint">Os mesmos assuntos aparecem em mais de um livro: abra um trecho para ver as conexões.</span>}
          </div>
          {groups.map((group) => (
            <article key={group.docId} className="kl-group">
              <header className="kl-group__head">
                <h3>{group.title}</h3>
                <Link className="kb-btn kb-btn--ghost kb-btn--sm" href={readerHref(group.docId, { chunk: group.hits[0].chunk_id, page: group.hits[0].page_number })}>
                  Abrir livro
                </Link>
              </header>
              {group.hits.map((hit) => (
                <Link
                  key={hit.chunk_id ?? hit.chunk_index}
                  className="kl-hit"
                  href={readerHref(hit.doc_id, { chunk: hit.chunk_id, page: hit.page_number })}
                >
                  <span className="kl-hit__meta">
                    {[pageLabel(hit.page_number, hit.page_span), hit.section_title].filter(Boolean).join(" · ") || "trecho"}
                    <span className="kl-hit__score" title="Relevância">{Math.round(hit.score * 100)}%</span>
                  </span>
                  <span className="kl-hit__text"><Highlighted text={hit.content.slice(0, 360)} terms={terms} />{hit.content.length > 360 ? "…" : ""}</span>
                  <span className="kl-hit__cta">Ler e ver conexões →</span>
                </Link>
              ))}
            </article>
          ))}
          {weakCount > 0 && (
            <button type="button" className="kb-btn kb-btn--ghost kl-more" onClick={() => setShowWeak((v) => !v)}>
              {showWeak ? "Ocultar trechos pouco relevantes" : `Mostrar mais ${weakCount} ${weakCount === 1 ? "trecho pouco relevante" : "trechos pouco relevantes"}`}
            </button>
          )}
        </section>
      )}

      {/* ── Estante ── */}
      <section className="kl-shelf">
        <div className="kl-section-head">
          <h2>Biblioteca {docs ? <span className="kr-count">{docs.length}</span> : null}</h2>
          <div className="kl-shelf__tools">
            {docs && docs.length > 6 && (
              <input className="kb-input kb-input--sm" placeholder="Filtrar por título ou assunto" value={filter} onChange={(e) => setFilter(e.target.value)} />
            )}
            <Link className="kb-btn kb-btn--ghost kb-btn--sm" href="/mindmap">Mapa de conexões</Link>
            <Link className="kb-btn kb-btn--sm" href="/ingest">+ Adicionar livros</Link>
          </div>
        </div>
        {docsError && <p className="kb-error">{docsError}</p>}
        {!docs && !docsError && <div className="kr-loading"><div className="kb-spinner kb-spinner--sm" /> Carregando a biblioteca…</div>}
        {docs && docs.length === 0 && (
          <div className="kl-empty">
            <p>Nenhum livro indexado ainda.</p>
            <Link className="kb-btn" href="/ingest">Enviar os primeiros PDFs</Link>
          </div>
        )}
        <div className="kl-books">
          {visibleDocs.map((doc) => (
            <article key={doc.doc_id} className="kl-book">
              <div className="kl-book__top">
                <span className="kb-badge">{collectionLabel(doc.collection)}</span>
                {!doc.has_file && <span className="kb-badge kb-badge--muted" title="O original não está no disco nem no MinIO">sem PDF</span>}
              </div>
              <h3 className="kl-book__title">
                <Link href={readerHref(doc.doc_id)}>{doc.title}</Link>
              </h3>
              <p className="kl-book__meta">
                {doc.page_count ? `${doc.page_count} págs · ` : ""}{plural(doc.chunk_count, "trecho", "trechos")}{doc.sections?.length ? ` · ${plural(doc.sections.length, "seção", "seções")}` : ""}
              </p>
              <div className="kr-terms">
                {doc.topics.slice(0, 5).map((t) => (
                  <button type="button" key={t} className="kr-term kr-term--link" onClick={() => { setQuery(t); setMode("search"); void run(t, "search"); }}>
                    {t}
                  </button>
                ))}
              </div>
              <div className="kl-book__actions">
                <Link className="kb-btn kb-btn--sm" href={readerHref(doc.doc_id)}>Ler</Link>
                <Link className="kb-btn kb-btn--ghost kb-btn--sm" href={`/mindmap?doc=${encodeURIComponent(doc.doc_id)}`}>Conexões no mapa</Link>
                <button
                  type="button"
                  className="kb-btn kb-btn--ghost kb-btn--sm"
                  disabled={!doc.has_file || reindexing[doc.doc_id]?.state === "running"}
                  title={doc.has_file
                    ? "Reabre o PDF original e indexa de novo, incluindo as imagens descritas pelo modelo de visão"
                    : "O arquivo original não está no disco: reenvie o documento pela página de ingestão"}
                  onClick={() => void reindex(doc)}
                >
                  {reindexing[doc.doc_id]?.state === "running" ? "Reindexando…" : "Reindexar"}
                </button>
              </div>
              {reindexing[doc.doc_id] && (
                <p className={reindexing[doc.doc_id].state === "error" ? "kb-error" : "kl-hint"} role="status">
                  {reindexing[doc.doc_id].message}
                </p>
              )}
            </article>
          ))}
        </div>
      </section>
    </div>
  );
}
