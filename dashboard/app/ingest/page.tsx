export const dynamic = "force-dynamic";

import { PageHeader } from "@/components/page-header";
import { IngestPanel } from "@/components/ingest-panel";
import { IndexedDocuments } from "@/components/knowledge/indexed-documents";

export default function IngestPage() {
  return (
    <main className="page">
      <PageHeader
        eyebrow="Base de conhecimento"
        title="Adicionar livros"
        description="Envie PDFs, TXT ou Markdown. Cada arquivo é indexado em segundo plano e, ao terminar, abre no leitor já conectado aos outros livros da base."
      />
      <IngestPanel />
      <IndexedDocuments />
    </main>
  );
}
