import { Suspense } from "react";

import { KnowledgeLibrary } from "@/components/knowledge/library";
import { PageHeader } from "@/components/page-header";

export const dynamic = "force-dynamic";

export default function KnowledgePage() {
  return (
    <main className="page">
      <PageHeader
        eyebrow="Base de conhecimento"
        title="Biblioteca"
        description="Busque ou pergunte em todos os livros de uma vez. Cada trecho abre o PDF na página certa, com as passagens do mesmo assunto neste e nos outros livros ao lado."
      />
      <Suspense fallback={null}>
        <KnowledgeLibrary />
      </Suspense>
    </main>
  );
}
