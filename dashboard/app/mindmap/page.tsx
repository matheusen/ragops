import Link from "next/link";
import { PageHeader } from "@/components/page-header";
import { KnowledgeMindmapClient } from "@/components/knowledge-mindmap-client";

export default function MindmapPage() {
  return (
    <main className="page page--canvas">
      <PageHeader
        eyebrow="Base de conhecimento"
        title="Mapa de conexões"
        description="Cada linha liga dois livros que tratam do mesmo assunto; clique nela para ver os trechos em comum e abri-los lado a lado. Busque um assunto para ver em quais livros ele aparece."
      />
      <section
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(260px, 1fr))",
          gap: "1rem",
          marginBottom: "1rem",
        }}
      >
        <Link
          href="/mindmap/rag-ainda-e-necessario"
          style={{
            display: "grid",
            gap: ".45rem",
            padding: "1rem 1.1rem",
            borderRadius: "var(--radius-lg)",
            border: "1px solid var(--border)",
            background: "var(--surface)",
            boxShadow: "var(--shadow-sm)",
            textDecoration: "none",
            color: "inherit",
          }}
        >
          <span className="mini-label">mapa guiado</span>
          <strong style={{ fontSize: "1rem", color: "var(--text)" }}>RAG ainda é necessário?</strong>
          <span style={{ color: "var(--text-secondary)", lineHeight: 1.6, fontSize: ".9rem" }}>
            Mapa mental da apresentação: tese central, ramos, comparações de arquitetura e os sete artigos-chave.
          </span>
        </Link>
      </section>
      <KnowledgeMindmapClient />
    </main>
  );
}
