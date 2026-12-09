import { getApiBase } from "@/lib/api-base";

// Tipos e chamadas da base de conhecimento (biblioteca, leitor e mindmap).
// Espelham os modelos de src/ragops/shared/models.py.

export const API_BASE = getApiBase();

export interface DocSection {
  title: string;
  page_start: number | null;
  page_end: number | null;
  chunk_count: number;
  topics: string[];
  synthetic: boolean;
}

export interface DocNode {
  doc_id: string;
  title: string;
  topics: string[];
  chunk_count: number;
  source_path: string;
  minio_key?: string | null;
  collection?: string;
  page_count?: number | null;
  sections?: DocSection[];
  has_file?: boolean;
}

export interface GraphEdge {
  source: string;
  target: string;
  weight: number;
  shared_topics: string[];
}

export interface GraphData {
  nodes: DocNode[];
  edges: GraphEdge[];
  topic_clusters: Record<string, string[]>;
  generated_at?: string | null;
  warnings?: string[];
}

export interface Passage {
  chunk_id: string;
  doc_id: string;
  title: string;
  collection?: string | null;
  chunk_index: number;
  chunk_kind: string;
  page_number: number | null;
  page_span: string | null;
  section_title: string | null;
  snippet: string;
  content?: string | null;
  score?: number | null;
  strength?: number | null;
  shared_terms: string[];
}

export interface Reference {
  label: string;
  kind: "chapter" | "section" | "figure" | "table" | string;
  target: Passage;
}

export interface RelatedPassages {
  source: Passage;
  previous_chunk_id: string | null;
  next_chunk_id: string | null;
  references: Reference[];
  same_document: Passage[];
  other_documents: Passage[];
  embedding_model: string | null;
  warnings: string[];
}

export interface Bridge {
  source: Passage;
  target: Passage;
  strength: number;
  shared_terms: string[];
}

export interface DocumentLink {
  doc_id: string;
  title: string;
  collection?: string | null;
  strength: number;
  match_count: number;
  bridges: Bridge[];
}

export interface DocumentConnections {
  doc_id: string;
  title: string;
  sampled_passages: number;
  documents: DocumentLink[];
  internal: Bridge[];
  embedding_model: string | null;
  warnings: string[];
}

export interface BridgeEdge {
  source: string;
  target: string;
  strength: number;
  match_count: number;
  bridges: Bridge[];
}

export interface BridgesResponse {
  edges: BridgeEdge[];
  generated_at?: string | null;
  warnings: string[];
}

export interface DocumentDetail {
  doc_id: string;
  title: string;
  collection?: string | null;
  source_type?: string | null;
  page_count?: number | null;
  chunk_count: number;
  topics: string[];
  sections: DocSection[];
  passages: Passage[];
  has_file: boolean;
  embedding_model?: string | null;
}

export interface SearchHit {
  title: string;
  doc_id: string;
  page_number: number | null;
  section_title: string | null;
  content: string;
  score: number;
  chunk_index: number;
  chunk_kind: string;
  topics: string[];
  chunk_id: string | null;
  page_span: string | null;
  collection: string | null;
}

export interface SearchResponse {
  query: string;
  results: SearchHit[];
}

export interface AskResponse {
  query: string;
  answer: string;
  sources: SearchHit[];
  provider: string;
  model: string;
  documents_consulted: number;
}

// ── Chamadas ────────────────────────────────────────────────────────────────

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

async function errorDetail(response: Response): Promise<string> {
  const text = await response.text().catch(() => "");
  try {
    const body = JSON.parse(text) as { detail?: unknown };
    if (typeof body.detail === "string") return body.detail;
    if (body.detail) return JSON.stringify(body.detail);
  } catch {
    /* corpo não-JSON */
  }
  return text.slice(0, 300) || `HTTP ${response.status}`;
}

export async function apiGet<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, { cache: "no-store", ...init });
  if (!response.ok) throw new ApiError(await errorDetail(response), response.status);
  return (await response.json()) as T;
}

export async function apiPost<T>(path: string, body: unknown, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    ...init,
  });
  if (!response.ok) throw new ApiError(await errorDetail(response), response.status);
  return (await response.json()) as T;
}

export interface ReindexResult {
  doc_id: string;
  title: string;
  ok: boolean;
  chunks_indexed: number;
  topics?: string[];
  warnings?: string[];
  error?: string | null;
  path?: string;
  embedding_model?: string | null;
}

interface ReindexJob {
  job_id: string;
  status: "queued" | "running" | "done" | "error";
  results: ReindexResult[];
  error?: string | null;
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Reindexa um documento já existente: o backend reabre o arquivo original e ingere de novo
 * (inclusive as imagens, se a descrição estiver ligada). Roda em segundo plano; aqui só acompanhamos o job.
 */
export async function reindexDocument(docId: string): Promise<ReindexResult> {
  const job = await apiPost<ReindexJob>(`/knowledge/documents/${encodeURIComponent(docId)}/reindex`, {});
  for (;;) {
    await sleep(2000);
    const current = await apiGet<ReindexJob>(`/knowledge/upload-jobs/${job.job_id}`);
    if (current.status === "queued" || current.status === "running") continue;
    const result = current.results[0];
    if (!result) throw new ApiError(current.error || "A reindexação terminou sem resultado.", 500);
    if (!result.ok) throw new ApiError(result.error || "Falha ao reindexar.", 500);
    return result;
  }
}

export const knowledgeApi = {
  graph: (init?: RequestInit) => apiGet<GraphData>("/knowledge/graph", init),
  documents: (init?: RequestInit) => apiGet<DocNode[]>("/knowledge/documents", init),
  document: (docId: string, init?: RequestInit) =>
    apiGet<DocumentDetail>(`/knowledge/documents/${encodeURIComponent(docId)}`, init),
  connections: (docId: string, init?: RequestInit) =>
    apiGet<DocumentConnections>(`/knowledge/documents/${encodeURIComponent(docId)}/connections`, init),
  related: (chunkId: string, init?: RequestInit) =>
    apiGet<RelatedPassages>(`/knowledge/chunks/${encodeURIComponent(chunkId)}/related`, init),
  bridges: (init?: RequestInit) => apiGet<BridgesResponse>("/knowledge/bridges", init),
  search: (q: string, opts: { topK?: number; docIds?: string[] } = {}, init?: RequestInit) => {
    const params = new URLSearchParams({ q, top_k: String(opts.topK ?? 12) });
    for (const id of opts.docIds ?? []) params.append("doc_id", id);
    return apiGet<SearchResponse>(`/knowledge/search?${params}`, init);
  },
  ask: (query: string, provider: string, opts: { topK?: number; docIds?: string[] } = {}, init?: RequestInit) =>
    apiPost<AskResponse>("/knowledge/ask", { query, provider, top_k: opts.topK ?? 10, doc_ids: opts.docIds ?? [] }, init),
  defaultProvider: () => apiGet<{ provider?: string; default_provider?: string }>("/settings/default-provider"),
};

/**
 * Corte de relevância relativo ao melhor resultado (o mesmo do /knowledge/ask no backend).
 * A busca sempre devolve top_k itens; quando o assunto está em poucos livros, o fim da lista
 * é ruído de outros documentos.
 */
export const WEAK_RELATIVE_SCORE = 0.45;

export function splitByRelevance<T extends { score: number }>(results: T[]): { strong: T[]; weak: T[] } {
  const floor = (results[0]?.score ?? 0) * WEAK_RELATIVE_SCORE;
  return {
    strong: results.filter((r) => r.score >= floor),
    weak: results.filter((r) => r.score < floor),
  };
}

// ── URLs ────────────────────────────────────────────────────────────────────

/** Arquivo original servido pela API (via proxy do Next). `#page=N` abre o visualizador na página. */
export function fileUrl(docId: string, page?: number | null): string {
  const base = `${API_BASE}/knowledge/documents/${encodeURIComponent(docId)}/file`;
  // view=FitH: a página ocupa a largura do painel (legível sem zoom manual).
  return `${base}#${page ? `page=${page}&` : ""}navpanes=0&view=FitH`;
}

/** URL para abrir o arquivo numa aba nova (sem o ajuste de largura do painel). */
export function fileTabUrl(docId: string, page?: number | null): string {
  const base = `${API_BASE}/knowledge/documents/${encodeURIComponent(docId)}/file`;
  return page ? `${base}#page=${page}` : base;
}

export interface ReaderTarget {
  page?: number | null;
  chunk?: string | null;
  compare?: { docId: string; page?: number | null; chunk?: string | null } | null;
}

/** Link para o leitor: /knowledge/<doc>?page=&chunk=&with=<doc>:<page>:<chunk> */
export function readerHref(docId: string, target: ReaderTarget = {}): string {
  const params = new URLSearchParams();
  if (target.chunk) params.set("chunk", target.chunk);
  if (target.page) params.set("page", String(target.page));
  if (target.compare) {
    const c = target.compare;
    params.set("with", [c.docId, c.page ?? "", c.chunk ?? ""].join(":"));
  }
  const query = params.toString();
  return `/knowledge/${encodeURIComponent(docId)}${query ? `?${query}` : ""}`;
}

export function parseCompare(raw: string | null): ReaderTarget["compare"] {
  if (!raw) return null;
  const [docId, page, chunk] = raw.split(":");
  if (!docId) return null;
  return { docId, page: page ? Number(page) || null : null, chunk: chunk || null };
}

// ── Formatação ─────────────────────────────────────────────────────────────

/** "1 trecho", "3 trechos". */
export function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

export function pageLabel(page: number | null | undefined, span?: string | null): string {
  if (span && span.includes("-")) return `p. ${span.replace("-", "–")}`;
  if (page) return `p. ${page}`;
  return "";
}

export function sectionPages(start: number | null | undefined, end: number | null | undefined): string {
  if (start == null) return "";
  if (end == null || end === start) return `p. ${start}`;
  return `p. ${start}–${end}`;
}

const KIND_LABELS: Record<string, string> = {
  table: "tabela",
  figure: "figura",
  image: "imagem",
  references: "bibliografia",
};

/** Rótulo do tipo de trecho ("" para texto comum). */
export function kindLabel(kind: string | null | undefined): string {
  return kind && kind !== "text" ? KIND_LABELS[kind] ?? kind : "";
}

export function collectionLabel(collection?: string | null): string {
  if (collection === "books") return "livro";
  if (collection === "articles") return "artigo";
  return collection ?? "";
}

export function strengthLabel(strength: number | null | undefined): { label: string; tone: "strong" | "medium" | "weak" } {
  const s = strength ?? 0;
  if (s >= 0.6) return { label: "forte", tone: "strong" };
  if (s >= 0.4) return { label: "média", tone: "medium" };
  return { label: "fraca", tone: "weak" };
}

/**
 * Força de uma conexão livro↔livro na mesma escala dos trechos.
 * O backend calcula qualidade × √cobertura, que fica menor que a força de um par de trechos
 * (um livro inteiro raramente coincide com outro); 1.6 aproxima as duas escalas.
 */
export function documentStrength(strength: number): number {
  return Math.min(1, strength * 1.6);
}

/** Divide o texto em partes, marcando os termos (sem acento/maiúsculas) para destacar. */
export function highlightParts(text: string, terms: string[]): { text: string; hit: boolean }[] {
  const clean = terms.map((t) => t.trim()).filter((t) => t.length >= 3);
  if (!clean.length) return [{ text, hit: false }];
  const fold = (s: string) => s.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
  const folded = fold(text);
  const marks: [number, number][] = [];
  for (const term of clean) {
    const needle = fold(term);
    let from = 0;
    while (needle && (from = folded.indexOf(needle, from)) !== -1) {
      marks.push([from, from + needle.length]);
      from += needle.length;
    }
  }
  if (!marks.length) return [{ text, hit: false }];
  marks.sort((a, b) => a[0] - b[0]);
  const parts: { text: string; hit: boolean }[] = [];
  let cursor = 0;
  for (const [start, end] of marks) {
    if (start < cursor) continue;
    if (start > cursor) parts.push({ text: text.slice(cursor, start), hit: false });
    parts.push({ text: text.slice(start, end), hit: true });
    cursor = end;
  }
  if (cursor < text.length) parts.push({ text: text.slice(cursor), hit: false });
  return parts;
}

export function queryTerms(query: string): string[] {
  const stop = new Set(["como", "para", "que", "uma", "the", "and", "what", "how", "com", "dos", "das", "por", "with", "does", "qual", "quais", "sobre", "entre"]);
  return query
    .split(/[^\p{L}\p{N}]+/u)
    .filter((w) => w.length >= 3 && !stop.has(w.toLowerCase()));
}
