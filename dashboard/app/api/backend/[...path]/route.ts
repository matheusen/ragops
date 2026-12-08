import type { NextRequest } from "next/server";

/*
 * Proxy do dashboard para a API FastAPI.
 *
 * - BACKEND_URL (servidor) define o backend. Sem ele, tenta localhost:8000 e depois :8004.
 *   NEXT_PUBLIC_API_BASE_URL ainda é aceito por compatibilidade.
 * - BACKEND_API_TOKEN (servidor) vai como X-API-Key; nunca chega ao navegador.
 * - Respostas são transmitidas em streaming (PDFs grandes, Range/206), exceto nas poucas
 *   rotas em que o corpo precisa ser inspecionado para decidir o fallback.
 */

const configuredBackendBase = (process.env.BACKEND_URL ?? process.env.NEXT_PUBLIC_API_BASE_URL)
  ?.trim()
  .replace(/\/$/, "");
const backendCandidates = configuredBackendBase
  ? [configuredBackendBase]
  : ["http://localhost:8000", "http://localhost:8004"];

const backendToken = process.env.BACKEND_API_TOKEN?.trim();

// Métodos que podem ser repetidos sem efeito colateral.
const IDEMPOTENT_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

// Erros em que a requisição comprovadamente não chegou ao backend (seguro tentar o próximo).
function neverReachedBackend(error: unknown): boolean {
  const code =
    (error as { cause?: { code?: string } })?.cause?.code ?? (error as { code?: string })?.code ?? "";
  return ["ECONNREFUSED", "ENOTFOUND", "EAI_AGAIN", "UND_ERR_CONNECT_TIMEOUT"].includes(code);
}

function shouldInspectText(pathname: string): boolean {
  return pathname === "/api/v1/prompts" || pathname === "/api/v1/prompts/execute" || pathname.startsWith("/api/v1/run-flow");
}

function shouldFallback(pathname: string, method: string, status: number, text: string | undefined): boolean {
  // POST/PUT/PATCH/DELETE só vão para o próximo backend se a rota não existe neste (404).
  // Reenviar depois de um 5xx podia repetir efeitos — ex.: ingerir o mesmo livro duas vezes.
  if (!IDEMPOTENT_METHODS.has(method) && status !== 404) {
    return false;
  }
  if (pathname === "/api/v1/prompts") {
    return (text ?? "").trim() === "[]";
  }
  if (pathname === "/api/v1/prompts/execute") {
    return status >= 500 || (text ?? "").includes("Prompt 'article_analysis' not found");
  }
  if (pathname.startsWith("/api/v1/run-flow")) {
    if (status >= 400) return true;
    try {
      const payload = JSON.parse(text ?? "") as Record<string, unknown>;
      return !("flow_mode" in payload);
    } catch {
      return true;
    }
  }
  // Outro serviço escutando na mesma porta (ex.: outro projeto na :8000) responde 404 para nossas rotas.
  if (pathname.startsWith("/api/v1/")) {
    return status === 404 || status >= 500;
  }
  return false;
}

async function proxy(request: NextRequest, { params }: { params: Promise<{ path: string[] }> }) {
  const { path } = await params;
  const headers = new Headers(request.headers);
  headers.delete("host");
  headers.delete("content-length");
  headers.delete("connection");
  if (backendToken) {
    headers.set("x-api-key", backendToken);
  }

  const hasBody = !["GET", "HEAD"].includes(request.method);
  const requestBody = hasBody ? Buffer.from(await request.arrayBuffer()) : undefined;
  const pathname = `/${path.map(encodeURIComponent).join("/")}`;
  const inspectText = shouldInspectText(pathname);

  const toClient = (upstream: Response, text: string | undefined) => {
    const responseHeaders = new Headers(upstream.headers);
    // O fetch do Node já descomprime: o tamanho original não vale mais.
    if (text !== undefined || responseHeaders.has("content-encoding")) responseHeaders.delete("content-length");
    responseHeaders.delete("content-encoding");
    responseHeaders.delete("transfer-encoding");
    return new Response(text ?? upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: responseHeaders,
    });
  };

  let lastError: unknown = null;
  // Resposta que pediu fallback (ex.: 404). Se nenhum outro backend responder, é ela que volta.
  let pending: { upstream: Response; text: string | undefined } | null = null;
  for (const [index, base] of backendCandidates.entries()) {
    const target = new URL(`${base}${pathname}`);
    target.search = request.nextUrl.search;
    let upstream: Response;
    try {
      upstream = await fetch(target, {
        method: request.method,
        headers,
        body: requestBody,
        redirect: "manual",
        signal: request.signal,
      });
    } catch (error) {
      lastError = error;
      // Timeout/erro depois de enviar um POST: o backend pode ter processado. Não repete.
      if (!IDEMPOTENT_METHODS.has(request.method) && !neverReachedBackend(error)) break;
      continue;
    }

    const isLast = index === backendCandidates.length - 1;
    const text = inspectText ? await upstream.text() : undefined;
    if (!isLast && shouldFallback(pathname, request.method, upstream.status, text)) {
      if (pending?.text === undefined) await pending?.upstream.body?.cancel();
      pending = { upstream, text };
      continue;
    }
    if (pending?.text === undefined) await pending?.upstream.body?.cancel();
    return toClient(upstream, text);
  }

  if (pending) return toClient(pending.upstream, pending.text);

  const message = lastError instanceof Error ? lastError.message : "Unable to reach backend";
  return Response.json(
    {
      detail: `Não foi possível falar com a API (${backendCandidates.join(", ")}). Ela está rodando? Configure BACKEND_URL em dashboard/.env.local.`,
      error: message,
      backends: backendCandidates,
    },
    { status: 502 },
  );
}

export const GET = proxy;
export const HEAD = proxy;
export const POST = proxy;
export const PUT = proxy;
export const PATCH = proxy;
export const DELETE = proxy;
export const OPTIONS = proxy;
