"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  ReactFlow,
  Background,
  Controls,
  MiniMap,
  useNodesState,
  useEdgesState,
  type Node,
  type Edge,
  type NodeTypes,
  Handle,
  Position,
  MarkerType,
  BaseEdge,
  EdgeLabelRenderer,
  getStraightPath,
  useInternalNode,
  type EdgeProps,
  type EdgeTypes,
  type ReactFlowInstance,
  type InternalNode,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";

import {
  type BridgeEdge,
  type DocNode,
  type GraphData,
  type GraphEdge,
  type SearchHit,
  collectionLabel,
  documentStrength,
  knowledgeApi,
  pageLabel,
  plural,
  readerHref,
  sectionPages,
  splitByRelevance,
  strengthLabel,
} from "@/lib/knowledge";
import "@/app/knowledge.css";

// ── Nós ────────────────────────────────────────────────────────────────────

type DocCardData = {
  label: string;
  topics: string[];
  chunks: number;
  color: string;
  highlighted: boolean;
  dimmed: boolean;
  hasFile: boolean;
  kind: string;
  root?: boolean;
  hits?: number;
  onRead: () => void;
  onFocus: () => void;
};

function DocCardNode({ data }: { data: DocCardData }) {
  const color = data.color || "#4f7df3";
  const border = data.highlighted ? `2px solid ${color}` : data.dimmed ? `1.5px solid var(--border)` : `1.5px solid ${color}`;

  return (
    <div
      className={`rmn rmn--topic mm-doc-card${data.root ? " mm-doc-card--root" : ""}${data.highlighted ? " mm-doc-card--hl" : ""}${data.dimmed ? " mm-doc-card--dim" : ""}`}
      style={{ border, boxShadow: data.highlighted ? `0 0 0 3px ${color}22` : undefined, opacity: data.dimmed ? 0.45 : 1 }}
    >
      <Handle type="target" position={Position.Left} style={{ opacity: 0 }} />
      <div className="mm-doc-card__top">
        {data.kind && <div className="rmn__kind" style={{ color }}>{data.kind}</div>}
        {data.hits ? <span className="mm-hits" title="Trechos encontrados pela busca">{data.hits} na busca</span> : null}
      </div>
      <div className="rmn__topic-title">{data.label}</div>
      <div className="rmn__res-list">
        {data.topics.slice(0, 4).map((t) => (
          <span key={t} className="rmn__res-badge" style={{ borderColor: color + "55" }}>
            {t}
          </span>
        ))}
      </div>
      <div className="rmn__node-actions">
        <span style={{ fontSize: "0.7rem", color: "var(--text-tertiary)" }}>{plural(data.chunks, "trecho", "trechos")}</span>
        <span style={{ display: "flex", gap: 4 }}>
          {!data.root && (
            <button
              type="button"
              className="rmn__expand-btn nodrag"
              style={{ borderColor: color + "88", color }}
              onClick={(e) => { e.stopPropagation(); data.onFocus(); }}
              title="Mapa deste documento: seções e livros conectados"
            >
              mapa
            </button>
          )}
          <button
            type="button"
            className="rmn__expand-btn nodrag"
            style={{ borderColor: color + "88", color }}
            onClick={(e) => { e.stopPropagation(); data.onRead(); }}
            title={data.hasFile ? "Abrir no leitor (PDF + conexões)" : "Abrir no leitor (texto indexado)"}
          >
            ler
          </button>
        </span>
      </div>
      <Handle type="source" position={Position.Right} style={{ opacity: 0 }} />
    </div>
  );
}

function TopicHubNode({ data }: { data: { label: string; count: number; color: string; highlighted: boolean; dimmed: boolean; expanded: boolean } }) {
  const color = data.color || "#4f7df3";
  return (
    <div
      className={`rmn rmn--phase mm-hub${data.dimmed ? " mm-hub--dim" : ""}`}
      style={{
        borderColor: data.highlighted ? color : color + "55",
        opacity: data.dimmed ? 0.35 : 1,
        background: data.highlighted ? color + "11" : "var(--surface)",
        boxShadow: data.highlighted ? `0 0 0 3px ${color}33` : undefined,
        cursor: "pointer",
      }}
    >
      <div className="rmn__phase-num" style={{ background: color }}>{data.count}</div>
      <div className="rmn__phase-info">
        <div className="rmn__phase-title">{data.label}</div>
        <div className="rmn__phase-dur">{data.expanded ? "▼ recolher" : "▶ expandir"}</div>
      </div>
      <Handle type="source" position={Position.Right} style={{ opacity: 0 }} />
    </div>
  );
}

function SectionNode({ data }: { data: { title: string; pages: string; topics: string[]; chunks: number; color: string; synthetic: boolean } }) {
  return (
    <div className="rmn mm-section" style={{ borderColor: data.color + "77" }} title="Abrir esta seção no leitor">
      <Handle type="target" position={Position.Left} style={{ opacity: 0 }} />
      <div className="mm-section__title" style={{ fontStyle: data.synthetic ? "italic" : undefined }}>{data.title}</div>
      <div className="mm-section__meta">
        {data.pages && <span>{data.pages}</span>}
        <span>{plural(data.chunks, "trecho", "trechos")}</span>
      </div>
      {data.topics.length > 0 && (
        <div className="rmn__res-list" style={{ marginBottom: 0 }}>
          {data.topics.slice(0, 4).map((t) => (
            <span key={t} className="rmn__res-badge" style={{ borderColor: data.color + "44" }}>{t}</span>
          ))}
        </div>
      )}
    </div>
  );
}

// ── Aresta "flutuante": linha reta entre as bordas dos cartões ─────────────
// As alças fixas (saída à direita, entrada à esquerda) faziam laços quando os cartões
// ficavam um embaixo do outro ou invertidos no círculo.

type Box = { cx: number; cy: number; w: number; h: number };

function boxOf(node: InternalNode): Box {
  const w = node.measured?.width ?? 0;
  const h = node.measured?.height ?? 0;
  const { x, y } = node.internals.positionAbsolute;
  return { cx: x + w / 2, cy: y + h / 2, w, h };
}

/** Ponto onde a reta entre os centros cruza a borda do retângulo `from`. */
function borderPoint(from: Box, to: Box): { x: number; y: number } {
  const dx = to.cx - from.cx;
  const dy = to.cy - from.cy;
  if (!dx && !dy) return { x: from.cx, y: from.cy };
  const scale = Math.min(
    dx ? from.w / 2 / Math.abs(dx) : Number.POSITIVE_INFINITY,
    dy ? from.h / 2 / Math.abs(dy) : Number.POSITIVE_INFINITY,
  );
  return { x: from.cx + dx * scale, y: from.cy + dy * scale };
}

function FloatingEdge({ id, source, target, style, label, markerEnd, interactionWidth }: EdgeProps) {
  const sourceNode = useInternalNode(source);
  const targetNode = useInternalNode(target);
  if (!sourceNode || !targetNode) return null;
  const a = boxOf(sourceNode);
  const b = boxOf(targetNode);
  const start = borderPoint(a, b);
  const end = borderPoint(b, a);
  const [path, labelX, labelY] = getStraightPath({ sourceX: start.x, sourceY: start.y, targetX: end.x, targetY: end.y });
  return (
    <>
      <BaseEdge id={id} path={path} style={style} markerEnd={markerEnd} interactionWidth={interactionWidth ?? 18} />
      {label ? (
        <EdgeLabelRenderer>
          <div className="mm-edge-label" style={{ transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)` }}>
            {label}
          </div>
        </EdgeLabelRenderer>
      ) : null}
    </>
  );
}

const EDGE_TYPES: EdgeTypes = { floating: FloatingEdge };

// ── Layout e arestas ───────────────────────────────────────────────────────

const PALETTE = ["#4f7df3", "#22a06b", "#e57c2f", "#9c6ef8", "#0ea5e9", "#f43f5e", "#14b8a6", "#f59e0b"];
const MAX_HUBS = 14;
const HUB_X = 60;
const HUB_SPACING_Y = 90;
const DOC_OFFSET_X = 290;
const COLS = 3;
const COL_GAP = 270;
const ROW_GAP = 175;
const SECTION_ROWS = 10;

type View = "network" | "topics";

function getSignificantTopics(clusters: Record<string, string[]>): [string, string[]][] {
  return Object.entries(clusters)
    .filter(([, ids]) => ids.length >= 2)
    .sort(([, a], [, b]) => b.length - a.length)
    .slice(0, MAX_HUBS);
}

/** Posições em círculo (até ~30 documentos) ou em grade. */
function ringLayout(count: number): { x: number; y: number }[] {
  if (count <= 1) return [{ x: 0, y: 0 }];
  if (count > 30) {
    const cols = Math.ceil(Math.sqrt(count * 1.6));
    return Array.from({ length: count }, (_, i) => ({ x: (i % cols) * COL_GAP, y: Math.floor(i / cols) * ROW_GAP }));
  }
  const radius = Math.max(240, (count * 270) / (2 * Math.PI));
  return Array.from({ length: count }, (_, i) => {
    const angle = (2 * Math.PI * i) / count - Math.PI / 2;
    return { x: radius * Math.cos(angle), y: radius * Math.sin(angle) };
  });
}

function bridgeColor(strength: number): string {
  const { tone } = strengthLabel(documentStrength(strength));
  return tone === "strong" ? "#22a06b" : tone === "medium" ? "#4f7df3" : "#94a3b8";
}

/** Arestas de conteúdo (pontes semânticas): sólidas, clicáveis. */
function bridgeEdges(bridges: BridgeEdge[], visible: Set<string>): Edge[] {
  return bridges
    .filter((b) => visible.has(b.source) && visible.has(b.target))
    .map((b) => ({
      id: `bridge-${b.source}-${b.target}`,
      type: "floating",
      source: b.source,
      target: b.target,
      label: plural(b.match_count, "trecho", "trechos"),
      labelStyle: { fontSize: 10, fill: "var(--text-secondary)", fontWeight: 600 },
      labelBgStyle: { fill: "var(--surface)" },
      style: { stroke: bridgeColor(b.strength), strokeWidth: 1.5 + documentStrength(b.strength) * 4 },
      interactionWidth: 18,
      data: { kind: "bridge", bridge: b },
    }));
}

/** Arestas por palavras-chave (TF-IDF): tracejadas, só onde não há ponte de conteúdo. */
function keywordEdges(edges: GraphEdge[], visible: Set<string>, color: string, skip: Set<string>): Edge[] {
  return edges
    .filter((e) => visible.has(e.source) && visible.has(e.target) && !skip.has(pairKey(e.source, e.target)))
    .map((e) => ({
      id: `sim-${e.source}-${e.target}`,
      type: "floating",
      source: e.source,
      target: e.target,
      label: e.shared_topics.slice(0, 2).join(", ") || `${Math.round(e.weight * 100)}%`,
      labelStyle: { fontSize: 10, fill: "var(--text-tertiary)" },
      style: { stroke: color + "66", strokeWidth: 1 + e.weight * 3, strokeDasharray: "5 4" },
      interactionWidth: 14,
      data: { kind: "keywords", edge: e },
    }));
}

function pairKey(a: string, b: string): string {
  return a < b ? `${a}|${b}` : `${b}|${a}`;
}

/** A aresta sai do cartão mais à esquerda (alça de saída à direita, de entrada à esquerda): sem laços. */
function orientEdges(edges: Edge[], nodes: Node[]): Edge[] {
  const x = new Map(nodes.map((n) => [n.id, n.position.x]));
  return edges.map((e) => {
    const sx = x.get(e.source);
    const tx = x.get(e.target);
    if (sx == null || tx == null || sx <= tx) return e;
    return { ...e, source: e.target, target: e.source };
  });
}

/**
 * Ordem no círculo: cada documento entra ao lado do já posicionado com quem tem a conexão
 * mais forte. Livros ligados ficam vizinhos e as linhas não atravessam o mapa.
 */
function orderByConnections(docs: DocNode[], bridges: BridgeEdge[]): DocNode[] {
  const weight = new Map(bridges.map((b) => [pairKey(b.source, b.target), b.strength]));
  const w = (a: string, b: string) => weight.get(pairKey(a, b)) ?? 0;
  const degree = (id: string) => bridges.reduce((sum, b) => sum + (b.source === id || b.target === id ? b.strength : 0), 0);
  const remaining = [...docs].sort((a, b) => degree(b.doc_id) - degree(a.doc_id) || a.title.localeCompare(b.title));
  const out: DocNode[] = remaining.length ? [remaining.shift()!] : [];
  while (remaining.length) {
    const last = out[out.length - 1];
    let bestIndex = 0;
    let best = -1;
    remaining.forEach((doc, i) => {
      const score = 2 * w(last.doc_id, doc.doc_id) + Math.max(...out.map((o) => w(o.doc_id, doc.doc_id)));
      if (score > best) {
        best = score;
        bestIndex = i;
      }
    });
    out.push(remaining.splice(bestIndex, 1)[0]);
  }
  return out;
}

const NODE_TYPES: NodeTypes = {
  docCard: DocCardNode,
  topicHub: TopicHubNode,
  section: SectionNode,
};

// ── Componente ─────────────────────────────────────────────────────────────

export function KnowledgeMindmap() {
  const router = useRouter();
  const [graph, setGraph] = useState<GraphData | null>(null);
  const [bridges, setBridges] = useState<BridgeEdge[] | null>(null);
  const [bridgesError, setBridgesError] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [view, setView] = useState<View>("network");
  const [search, setSearch] = useState("");
  const [searching, setSearching] = useState(false);
  const [hits, setHits] = useState<SearchHit[] | null>(null);
  const [expandedTopic, setExpandedTopic] = useState<string | null>(null);
  const [selectedDocId, setSelectedDocId] = useState<string | null>(null);
  const [selectedEdge, setSelectedEdge] = useState<BridgeEdge | null>(null);
  const [focusDocId, setFocusDocId] = useState<string | null>(null);
  const [nodes, setNodes, onNodesChange] = useNodesState<Node>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([]);
  const [flow, setFlow] = useState<ReactFlowInstance | null>(null);

  const openReader = useCallback(
    (docId: string, page?: number | null, chunk?: string | null) => router.push(readerHref(docId, { page, chunk })),
    [router],
  );

  const focusDoc = useCallback((docId: string | null) => {
    setFocusDocId(docId);
    setSelectedDocId(docId);
    setSelectedEdge(null);
    if (docId) setExpandedTopic(null);
  }, []);

  const significantTopics = useMemo(() => (graph ? getSignificantTopics(graph.topic_clusters) : []), [graph]);
  const docById = useMemo(() => new Map((graph?.nodes ?? []).map((d) => [d.doc_id, d])), [graph]);
  const bridgePairs = useMemo(() => new Set((bridges ?? []).map((b) => pairKey(b.source, b.target))), [bridges]);
  const hitsByDoc = useMemo(() => {
    const map = new Map<string, SearchHit[]>();
    for (const hit of hits ?? []) map.set(hit.doc_id, [...(map.get(hit.doc_id) ?? []), hit]);
    return map;
  }, [hits]);

  // ── Dados ──
  useEffect(() => {
    setLoading(true);
    knowledgeApi
      .graph()
      .then((data) => {
        setGraph(data);
        // ?doc=<id> (vindo da biblioteca/leitor): abre o mapa daquele documento.
        const docParam = new URLSearchParams(window.location.search).get("doc");
        if (docParam && data.nodes.some((n) => n.doc_id === docParam)) {
          setFocusDocId(docParam);
          setSelectedDocId(docParam);
        }
        if (data.nodes.length > 1) {
          knowledgeApi
            .bridges()
            .then((b) => setBridges(b.edges))
            .catch((e: Error) => { setBridges([]); setBridgesError(e.message); });
        } else {
          setBridges([]);
        }
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, []);

  const docCard = useCallback(
    (doc: DocNode, position: { x: number; y: number }, color: string, extra: Partial<DocCardData> = {}): Node => ({
      id: doc.doc_id,
      type: "docCard",
      position,
      data: {
        label: doc.title,
        topics: doc.topics,
        chunks: doc.chunk_count,
        color,
        highlighted: false,
        dimmed: false,
        hasFile: !!doc.has_file,
        kind: collectionLabel(doc.collection),
        hits: hitsByDoc.get(doc.doc_id)?.length,
        onRead: () => openReader(doc.doc_id),
        onFocus: () => focusDoc(doc.doc_id),
        ...extra,
      } satisfies DocCardData,
    }),
    [openReader, focusDoc, hitsByDoc],
  );

  // ── Montagem do mapa conforme a visão ──
  useEffect(() => {
    if (!graph) return;
    const allBridges = bridges ?? [];

    // Mapa de um documento: livro → seções; livros conectados à esquerda.
    if (focusDocId) {
      const doc = docById.get(focusDocId);
      if (doc) {
        const color = PALETTE[0];
        const sections = doc.sections ?? [];
        const rootY = Math.max(0, (Math.min(sections.length, SECTION_ROWS) * 110) / 2 - 60);
        const rootX = 380;
        const out: Node[] = [docCard(doc, { x: rootX, y: rootY }, color, { root: true, highlighted: true })];
        const outEdges: Edge[] = [];
        sections.forEach((s, i) => {
          const id = `section::${doc.doc_id}::${i}`;
          out.push({
            id,
            type: "section",
            position: { x: rootX + 320 + Math.floor(i / SECTION_ROWS) * 300, y: (i % SECTION_ROWS) * 110 },
            data: {
              title: s.title,
              pages: sectionPages(s.page_start, s.page_end),
              topics: s.topics,
              chunks: s.chunk_count,
              color,
              synthetic: s.synthetic,
              docId: doc.doc_id,
              page: s.page_start ?? undefined,
            },
          });
          if (i < SECTION_ROWS) {
            outEdges.push({ id: `e-${doc.doc_id}-${id}`, source: doc.doc_id, target: id, style: { stroke: color + "77", strokeWidth: 1.3 } });
          }
        });
        // Conectados por conteúdo primeiro; completa com palavras-chave.
        const neighbors: { id: string; edge: Edge }[] = [];
        for (const b of allBridges.filter((b) => b.source === doc.doc_id || b.target === doc.doc_id).slice(0, 6)) {
          const other = b.source === doc.doc_id ? b.target : b.source;
          neighbors.push({ id: other, edge: bridgeEdges([b], new Set([b.source, b.target]))[0] });
        }
        const keyword = graph.edges
          .filter((e) => (e.source === doc.doc_id || e.target === doc.doc_id) && !bridgePairs.has(pairKey(e.source, e.target)))
          .sort((a, b) => b.weight - a.weight);
        for (const e of keyword) {
          if (neighbors.length >= 7) break;
          const other = e.source === doc.doc_id ? e.target : e.source;
          neighbors.push({ id: other, edge: keywordEdges([e], new Set([e.source, e.target]), "#64748b", new Set())[0] });
        }
        neighbors.forEach(({ id, edge }, i) => {
          const other = docById.get(id);
          if (!other) return;
          out.push(docCard(other, { x: 0, y: i * 180 }, PALETTE[(i + 1) % PALETTE.length]));
          outEdges.push(edge);
        });
        setNodes(out);
        setEdges(orientEdges(outEdges, out));
        return;
      }
    }

    // Resultado de busca: documentos com trechos encontrados, ligados entre si.
    if (hits && hits.length > 0 && !expandedTopic) {
      const docs = [...hitsByDoc.entries()]
        .map(([id, list]) => ({ doc: docById.get(id), best: Math.max(...list.map((h) => h.score)) }))
        .filter((x): x is { doc: DocNode; best: number } => !!x.doc)
        .sort((a, b) => b.best - a.best)
        .map((x) => x.doc);
      const positions = ringLayout(docs.length);
      const ids = new Set(docs.map((d) => d.doc_id));
      const out = docs.map((d, i) => docCard(d, positions[i], PALETTE[i % PALETTE.length], { highlighted: i === 0 }));
      setNodes(out);
      setEdges(orientEdges([...bridgeEdges(allBridges, ids), ...keywordEdges(graph.edges, ids, "#64748b", bridgePairs)], out));
      return;
    }

    // Conexões entre livros: todos os documentos, ligados pelo conteúdo.
    if (view === "network" || significantTopics.length === 0) {
      const docs = orderByConnections(graph.nodes, allBridges);
      const positions = ringLayout(docs.length);
      const ids = new Set(docs.map((d) => d.doc_id));
      const out = docs.map((d, i) => docCard(d, positions[i], PALETTE[i % PALETTE.length], { highlighted: selectedDocId === d.doc_id }));
      setNodes(out);
      setEdges(orientEdges([...bridgeEdges(allBridges, ids), ...keywordEdges(graph.edges, ids, "#64748b", bridgePairs)], out));
      return;
    }

    // Assuntos: hubs de tópicos (+ documentos do tópico expandido).
    const hubNodes: Node[] = significantTopics.map(([topic, docIds], i) => ({
      id: `topic::${topic}`,
      type: "topicHub",
      position: { x: HUB_X, y: i * HUB_SPACING_Y + 40 },
      data: {
        label: topic,
        count: docIds.length,
        color: PALETTE[i % PALETTE.length],
        highlighted: expandedTopic === topic,
        dimmed: expandedTopic !== null && expandedTopic !== topic,
        expanded: expandedTopic === topic,
      },
    }));
    const hubIdx = expandedTopic ? significantTopics.findIndex(([t]) => t === expandedTopic) : -1;
    if (hubIdx === -1) {
      setNodes(hubNodes);
      setEdges([]);
      return;
    }
    const [, docIds] = significantTopics[hubIdx];
    const color = PALETTE[hubIdx % PALETTE.length];
    const clusterDocs = docIds.map((id) => docById.get(id)).filter((d): d is DocNode => !!d);
    const hubY = hubIdx * HUB_SPACING_Y + 40;
    const gridH = Math.ceil(clusterDocs.length / COLS) * ROW_GAP;
    const startY = Math.max(0, hubY - gridH / 2 + ROW_GAP / 2);
    const hubId = `topic::${expandedTopic}`;
    const docNodes = clusterDocs.map((doc, i) =>
      docCard(
        doc,
        { x: HUB_X + DOC_OFFSET_X + (i % COLS) * COL_GAP, y: startY + Math.floor(i / COLS) * ROW_GAP },
        color,
        { highlighted: selectedDocId === doc.doc_id },
      ),
    );
    const docEdges: Edge[] = clusterDocs.map((doc) => ({
      id: `e-${hubId}-${doc.doc_id}`,
      source: hubId,
      target: doc.doc_id,
      style: { stroke: color + "88", strokeWidth: 1.5 },
      markerEnd: { type: MarkerType.Arrow, color: color + "aa" },
    }));
    const ids = new Set(docIds);
    setNodes([...hubNodes, ...docNodes]);
    setEdges(orientEdges([...docEdges, ...bridgeEdges(allBridges, ids), ...keywordEdges(graph.edges, ids, color, bridgePairs)], docNodes));
  }, [graph, bridges, bridgePairs, docById, hits, hitsByDoc, view, significantTopics, expandedTopic, focusDocId, selectedDocId, docCard, setNodes, setEdges]);

  const panelOpen = !!selectedEdge || !!(selectedDocId && graph?.nodes.some((n) => n.doc_id === selectedDocId));
  useEffect(() => {
    if (!flow) return;
    const timer = window.setTimeout(() => flow.fitView({ padding: 0.2, duration: 250 }), 60);
    return () => window.clearTimeout(timer);
  }, [flow, panelOpen, nodes.length]);

  // ── Interação ──
  const onNodeClick = useCallback(
    (_: unknown, node: Node) => {
      setSelectedEdge(null);
      if (node.type === "topicHub") {
        const topic = node.id.replace("topic::", "");
        setExpandedTopic((prev) => (prev === topic ? null : topic));
        setSelectedDocId(null);
        return;
      }
      if (node.type === "section") {
        const d = node.data as { docId: string; page?: number };
        openReader(d.docId, d.page);
        return;
      }
      setSelectedDocId((prev) => (prev === node.id ? null : node.id));
    },
    [openReader],
  );

  const onEdgeClick = useCallback((_: unknown, edge: Edge) => {
    const data = edge.data as { kind?: string; bridge?: BridgeEdge } | undefined;
    if (data?.kind === "bridge" && data.bridge) {
      setSelectedEdge(data.bridge);
      setSelectedDocId(null);
    }
  }, []);

  const handleSearch = useCallback(async () => {
    if (!graph) return;
    const q = search.trim();
    if (!q) {
      setHits(null);
      return;
    }
    setSelectedEdge(null);
    const lower = q.toLowerCase();
    const matchTopic = significantTopics.find(([t]) => t.toLowerCase() === lower);
    if (matchTopic) {
      setFocusDocId(null);
      setView("topics");
      setHits(null);
      setExpandedTopic(matchTopic[0]);
      return;
    }
    const matchDoc = graph.nodes.find((d) => d.title.toLowerCase() === lower);
    if (matchDoc) {
      setHits(null);
      focusDoc(matchDoc.doc_id);
      return;
    }
    // Busca no conteúdo: leva ao mapa dos documentos onde o assunto aparece.
    setSearching(true);
    try {
      const data = await knowledgeApi.search(q, { topK: 30 });
      setFocusDocId(null);
      setExpandedTopic(null);
      const { strong } = splitByRelevance(data.results);
      setHits(strong);
      setSelectedDocId(strong[0]?.doc_id ?? null);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSearching(false);
    }
  }, [search, graph, significantTopics, focusDoc]);

  const resetView = useCallback(() => {
    setExpandedTopic(null);
    setSelectedDocId(null);
    setSelectedEdge(null);
    setFocusDocId(null);
    setHits(null);
  }, []);

  // ── Estados ──
  if (loading) {
    return <div className="mm-state">Carregando o mapa da base de conhecimento…</div>;
  }

  if (error && !graph) {
    const isConn = /fetch|Failed|network|502|API/i.test(error);
    return (
      <div className="mm-error">
        <div className="mm-error__title">{isConn ? "A API não respondeu" : "Erro ao carregar o mapa"}</div>
        <div className="mm-error__text">{error}</div>
        {isConn && (
          <pre className="mm-error__cmd">{`.\\.venv\\Scripts\\python.exe -m uvicorn jira_issue_rag.main:app --reload --port 8000\n# porta diferente? defina BACKEND_URL em dashboard/.env.local`}</pre>
        )}
      </div>
    );
  }

  if (!graph || graph.nodes.length === 0) {
    return (
      <div className="mm-state">
        <p>Nenhum documento indexado ainda.</p>
        <Link href="/ingest" className="kb-btn">Enviar livros e PDFs</Link>
      </div>
    );
  }

  const focusDocNode = focusDocId ? docById.get(focusDocId) : undefined;
  const selectedDoc = selectedDocId ? docById.get(selectedDocId) ?? null : null;
  const selectedBridges = selectedDoc
    ? (bridges ?? [])
        .filter((b) => b.source === selectedDoc.doc_id || b.target === selectedDoc.doc_id)
        .sort((a, b) => b.strength - a.strength)
    : [];
  const keywordRelated = selectedDoc
    ? graph.edges
        .filter((e) => (e.source === selectedDoc.doc_id || e.target === selectedDoc.doc_id) && !bridgePairs.has(pairKey(e.source, e.target)))
        .sort((a, b) => b.weight - a.weight)
        .slice(0, 4)
    : [];
  const selectedHits = selectedDoc ? hitsByDoc.get(selectedDoc.doc_id) ?? [] : [];
  const canvasKey = focusDocId ? `doc:${focusDocId}` : hits ? `search:${hits.length}` : view === "network" ? "network" : `topics:${expandedTopic ?? ""}`;

  return (
    <div className="mindmap">
      {/* Barra */}
      <div className="mindmap__toolbar">
        <form
          className="mindmap__search"
          onSubmit={(e) => {
            e.preventDefault();
            void handleSearch();
          }}
        >
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" style={{ color: "var(--text-tertiary)" }}>
            <circle cx="11" cy="11" r="8" /><line x1="21" y1="21" x2="16.65" y2="16.65" />
          </svg>
          <input
            className="mindmap__search-input"
            placeholder="Buscar um assunto no conteúdo dos livros…"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
          {(search || hits) && (
            <button type="button" className="mindmap__search-clear" onClick={() => { setSearch(""); setHits(null); }} aria-label="Limpar busca">×</button>
          )}
          <button type="submit" className="mindmap__search-btn" disabled={searching}>{searching ? "Buscando…" : "Buscar"}</button>
        </form>
        <div className="kb-segmented" role="group" aria-label="Visão do mapa">
          <button type="button" className={view === "network" && !focusDocId && !hits ? "is-active" : ""} onClick={() => { resetView(); setView("network"); }}>
            Conexões entre livros
          </button>
          <button
            type="button"
            className={view === "topics" && !focusDocId && !hits ? "is-active" : ""}
            onClick={() => { resetView(); setView("topics"); }}
            disabled={significantTopics.length === 0}
            title={significantTopics.length === 0 ? "Nenhum assunto em comum entre documentos ainda" : undefined}
          >
            Assuntos
          </button>
        </div>
        <select className="mindmap__doc-select" value={focusDocId ?? ""} onChange={(e) => focusDoc(e.target.value || null)} title="Abrir o mapa de um documento">
          <option value="">Mapa de um documento…</option>
          {graph.nodes.map((d) => (
            <option key={d.doc_id} value={d.doc_id}>{d.title}</option>
          ))}
        </select>
        <div className="mindmap__stats">
          <span>{graph.nodes.length} docs</span>
          <span>{bridges === null ? "calculando conexões…" : `${bridges.length} conexões`}</span>
        </div>
      </div>

      {(graph.warnings ?? []).length > 0 && <div className="mindmap__warning">{graph.warnings!.join(" ")}</div>}
      {bridgesError && <div className="mindmap__warning">Conexões por conteúdo indisponíveis: {bridgesError}</div>}
      {error && graph && <p className="kb-error">{error}</p>}

      {/* Filtros */}
      <div className="mindmap__pills">
        {(focusDocNode || hits || expandedTopic) && (
          <button type="button" className="mindmap__pill" onClick={resetView}>← Visão geral</button>
        )}
        {focusDocNode && (
          <span className="mindmap__pill mindmap__pill--active" style={{ borderColor: PALETTE[0], color: PALETTE[0] }}>
            Mapa: {focusDocNode.title}
          </span>
        )}
        {hits && (
          <span className="mindmap__pill mindmap__pill--active">
            “{search}”: {plural(hits.length, "trecho", "trechos")} em {plural(hitsByDoc.size, "documento", "documentos")}
          </span>
        )}
        {view === "topics" && !focusDocNode && !hits &&
          significantTopics.map(([topic, docIds], i) => {
            const color = PALETTE[i % PALETTE.length];
            const isActive = expandedTopic === topic;
            return (
              <button
                key={topic}
                type="button"
                className={`mindmap__pill${isActive ? " mindmap__pill--active" : ""}`}
                style={isActive ? { borderColor: color, color, background: color + "18" } : {}}
                onClick={() => { setExpandedTopic(isActive ? null : topic); setSelectedDocId(null); }}
              >
                <span className="mindmap__pill-dot" style={{ background: color }} />
                {topic}
                <span className="mindmap__pill-count">{docIds.length}</span>
              </button>
            );
          })}
        <span className="mm-legend">
          <span className="mm-legend__solid" /> mesmo conteúdo (clique na linha)
          <span className="mm-legend__dashed" /> palavras-chave
        </span>
      </div>

      <div className="mm-body">
        {/* Mapa */}
        <div className="mindmap__canvas">
          <ReactFlow
            key={canvasKey}
            nodes={nodes}
            edges={edges}
            onNodesChange={onNodesChange}
            onEdgesChange={onEdgesChange}
            nodeTypes={NODE_TYPES}
            edgeTypes={EDGE_TYPES}
            onNodeClick={onNodeClick}
            onEdgeClick={onEdgeClick}
            onInit={setFlow}
            fitView
            fitViewOptions={{ padding: 0.2 }}
            minZoom={0.15}
            maxZoom={2}
            proOptions={{ hideAttribution: true }}
          >
            <Background color="var(--border)" gap={24} />
            <Controls />
            {!panelOpen && <MiniMap nodeColor={(n) => (n.data?.color as string) || "#4f7df3"} maskColor="rgba(120,130,150,.15)" />}
          </ReactFlow>
        </div>

        {/* Painel: conexão selecionada */}
        {selectedEdge && (
          <aside className="mindmap__detail">
            <button type="button" className="mindmap__detail-close" onClick={() => setSelectedEdge(null)} aria-label="Fechar">×</button>
            <div className="mini-label">Conexão por conteúdo</div>
            <h3 className="mindmap__detail-title">
              {docById.get(selectedEdge.source)?.title ?? selectedEdge.source}
              <span className="mm-edge-sep"> ↔ </span>
              {docById.get(selectedEdge.target)?.title ?? selectedEdge.target}
            </h3>
            <div className="mindmap__detail-meta">
              <span>{plural(selectedEdge.match_count, "trecho", "trechos")} em comum</span>
              <span>força {strengthLabel(documentStrength(selectedEdge.strength)).label}</span>
            </div>
            <div className="mm-bridges">
              {selectedEdge.bridges.map((b) => (
                <div key={`${b.source.chunk_id}-${b.target.chunk_id}`} className="mm-bridge">
                  {(b.source.doc_id === selectedEdge.source ? [b.source, b.target] : [b.target, b.source]).map((p) => (
                    <Link key={p.chunk_id} className="mm-bridge__side" href={readerHref(p.doc_id, { chunk: p.chunk_id, page: p.page_number })}>
                      <span className="mm-bridge__doc">{p.title} · {pageLabel(p.page_number, p.page_span) || "trecho"}</span>
                      <span className="mm-bridge__text">{p.snippet}</span>
                    </Link>
                  ))}
                  <div className="mm-bridge__foot">
                    <span className="kr-terms">{b.shared_terms.slice(0, 4).map((t) => <span key={t} className="kr-term">{t}</span>)}</span>
                    <Link
                      className="kb-btn kb-btn--sm"
                      href={readerHref(b.source.doc_id, {
                        chunk: b.source.chunk_id,
                        page: b.source.page_number,
                        compare: { docId: b.target.doc_id, page: b.target.page_number, chunk: b.target.chunk_id },
                      })}
                    >
                      Lado a lado
                    </Link>
                  </div>
                </div>
              ))}
            </div>
          </aside>
        )}

        {/* Painel: documento selecionado */}
        {selectedDoc && !selectedEdge && (
          <aside className="mindmap__detail">
            <button type="button" className="mindmap__detail-close" onClick={() => setSelectedDocId(null)} aria-label="Fechar">×</button>
            <h3 className="mindmap__detail-title">{selectedDoc.title}</h3>
            <div className="mindmap__detail-meta">
              {selectedDoc.collection && <span>{collectionLabel(selectedDoc.collection)}</span>}
              <span>{plural(selectedDoc.chunk_count, "trecho", "trechos")}</span>
              {selectedDoc.page_count ? <span>{selectedDoc.page_count} págs</span> : null}
              {!selectedDoc.has_file && <span title="O original não está no disco nem no MinIO">sem PDF</span>}
            </div>

            <div className="mindmap__detail-actions">
              <button type="button" className="mindmap__pdf-btn" onClick={() => openReader(selectedDoc.doc_id)}>Ler com conexões</button>
              {focusDocId !== selectedDoc.doc_id && (
                <button type="button" className="mindmap__pdf-btn mindmap__pdf-btn--ghost" onClick={() => focusDoc(selectedDoc.doc_id)}>Mapa do documento</button>
              )}
            </div>

            {selectedHits.length > 0 && (
              <div className="mindmap__related">
                <div className="mindmap__related-label">Trechos encontrados</div>
                {selectedHits.slice(0, 6).map((h) => (
                  <Link key={h.chunk_id ?? h.chunk_index} className="mindmap__related-item" href={readerHref(h.doc_id, { chunk: h.chunk_id, page: h.page_number })}>
                    <strong>{[pageLabel(h.page_number, h.page_span), h.section_title].filter(Boolean).join(" · ") || "trecho"}</strong>
                    <span>{h.content.slice(0, 160)}…</span>
                  </Link>
                ))}
              </div>
            )}

            {selectedBridges.length > 0 && (
              <div className="mindmap__related">
                <div className="mindmap__related-label">Livros com o mesmo conteúdo</div>
                {selectedBridges.map((b) => {
                  const otherId = b.source === selectedDoc.doc_id ? b.target : b.source;
                  return (
                    <button type="button" key={otherId} className="mindmap__related-item" onClick={() => setSelectedEdge(b)}>
                      <strong>{docById.get(otherId)?.title ?? otherId}</strong>
                      <span>{plural(b.match_count, "trecho", "trechos")} em comum · força {strengthLabel(documentStrength(b.strength)).label} · ver pares de trechos</span>
                    </button>
                  );
                })}
              </div>
            )}

            {keywordRelated.length > 0 && (
              <div className="mindmap__related">
                <div className="mindmap__related-label">Palavras-chave em comum</div>
                {keywordRelated.map((e) => {
                  const otherId = e.source === selectedDoc.doc_id ? e.target : e.source;
                  return (
                    <button type="button" key={otherId} className="mindmap__related-item" onClick={() => setSelectedDocId(otherId)}>
                      <strong>{docById.get(otherId)?.title ?? otherId}</strong>
                      <span>{e.shared_topics.slice(0, 3).join(", ")}</span>
                    </button>
                  );
                })}
              </div>
            )}

            <div className="mindmap__detail-topics">
              {selectedDoc.topics.map((t) => (
                <Link key={t} className="mindmap__topic-tag" href={`/knowledge?q=${encodeURIComponent(t)}`} title="Buscar este assunto em todos os livros">{t}</Link>
              ))}
            </div>

            {(selectedDoc.sections ?? []).length > 0 && (
              <div className="mindmap__sections">
                <div className="mindmap__related-label">Seções</div>
                {(selectedDoc.sections ?? []).map((s, i) => (
                  <button type="button" key={`${s.title}-${i}`} className="mindmap__section-item" onClick={() => openReader(selectedDoc.doc_id, s.page_start)}>
                    <strong>{s.title}</strong>
                    <span>{[sectionPages(s.page_start, s.page_end), s.topics.slice(0, 3).join(", ")].filter(Boolean).join(" · ")}</span>
                  </button>
                ))}
              </div>
            )}
          </aside>
        )}
      </div>
    </div>
  );
}
