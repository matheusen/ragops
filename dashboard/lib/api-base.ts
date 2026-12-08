const PROXY_BASE = "/api/backend";

/**
 * Base das chamadas à API a partir do navegador.
 *
 * Sempre passa pelo proxy do Next (`app/api/backend/[...path]`): mesma origem (sem CORS),
 * o token da API fica só no servidor e os PDFs abrem no leitor sem expor o backend.
 * O endereço do backend é configurado no servidor com BACKEND_URL (ver dashboard/.env.example).
 */
export function getApiBase(): string {
  return `${PROXY_BASE}/api/v1`;
}
