import { KnowledgeReader } from "@/components/knowledge/reader";
import { parseCompare } from "@/lib/knowledge";

export const dynamic = "force-dynamic";

export default async function KnowledgeReaderPage({
  params,
  searchParams,
}: {
  params: Promise<{ docId: string }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { docId } = await params;
  const query = await searchParams;
  const first = (value: string | string[] | undefined) => (Array.isArray(value) ? value[0] : value) ?? null;
  const page = Number(first(query.page)) || null;
  const compare = parseCompare(first(query.with));
  const decoded = decodeURIComponent(docId);

  return (
    <main className="page page--reader">
      <KnowledgeReader
        key={decoded}
        docId={decoded}
        initialChunk={first(query.chunk)}
        initialPage={page}
        compare={compare}
      />
    </main>
  );
}
