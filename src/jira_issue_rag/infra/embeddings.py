"""embeddings.py
Geração de embeddings densos.

Provedores (EMBEDDING_PROVIDER):
  - ollama : modelo local via Ollama (padrão: bge-m3, multilíngue). Respeita CONFIDENTIALITY_MODE.
  - openai : text-embedding-3-* (exige ALLOW_THIRD_PARTY_EMBEDDINGS ou confidencialidade desligada)
  - gemini : Vertex AI gemini-embedding-001 (mesma regra)
  - local  : hashing lexical. NÃO é semântico — só para testes/offline.
  - auto   : openai -> gemini -> ollama -> local, conforme permissão e disponibilidade.

Regras importantes:
  * Nunca há troca silenciosa de provedor no meio de uma chamada: se o provedor
    escolhido falhar, levanta EmbeddingError. Vetores de modelos diferentes não
    são comparáveis, e misturá-los na mesma coleção estraga a busca.
  * O id do modelo (ex.: "ollama:bge-m3") é retornado junto com os vetores para
    ser gravado no payload de cada ponto e usado como filtro na busca densa.
"""
from __future__ import annotations

import hashlib
import logging
import math
import threading
import time

import httpx

from jira_issue_rag.core.config import Settings
from jira_issue_rag.providers.google_vertex_auth import GoogleVertexAuth

logger = logging.getLogger(__name__)

LOCAL_HASH_MODEL_ID = "local-hash"

# Prefixos exigidos por alguns modelos de embedding (query vs. documento).
_MODEL_PREFIXES: list[tuple[str, str, str]] = [
    ("nomic-embed", "search_query: ", "search_document: "),
    ("e5", "query: ", "passage: "),
    ("mxbai-embed", "Represent this sentence for searching relevant passages: ", ""),
    ("snowflake-arctic-embed", "Represent this sentence for searching relevant passages: ", ""),
]

_OLLAMA_MODELS_CACHE: dict[str, tuple[float, set[str]]] = {}
_OLLAMA_LOCK = threading.Lock()
_WARNED_LOCAL = False


class EmbeddingError(RuntimeError):
    """Falha ao gerar embeddings com o provedor configurado."""


class EmbeddingService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.vertex_auth = GoogleVertexAuth(settings)

    # ── API pública ─────────────────────────────────────────────────────────

    def resolve_provider(self) -> str:
        """Provedor efetivo: ollama | openai | gemini | local."""
        requested = (self.settings.embedding_provider or "auto").strip().lower()
        if requested in {"ollama", "openai", "gemini", "local"}:
            if requested in {"openai", "gemini"} and not self.settings.allows_external_embeddings():
                raise EmbeddingError(
                    f"EMBEDDING_PROVIDER={requested} está bloqueado por CONFIDENTIALITY_MODE. "
                    "Use EMBEDDING_PROVIDER=ollama ou ALLOW_THIRD_PARTY_EMBEDDINGS=true."
                )
            return requested
        if self.settings.allows_external_embeddings() and self.settings.openai_api_key:
            return "openai"
        if self.settings.allows_external_embeddings() and self.vertex_auth.is_available():
            return "gemini"
        if self._ollama_model_available():
            return "ollama"
        global _WARNED_LOCAL
        if not _WARNED_LOCAL:
            logger.warning(
                "Embeddings em modo 'local' (hashing lexical, sem semântica). "
                "Rode `ollama pull %s` ou defina EMBEDDING_PROVIDER.",
                self.settings.ollama_embedding_model,
            )
            _WARNED_LOCAL = True
        return "local"

    def model_id(self, provider: str | None = None) -> str:
        provider = provider or self.resolve_provider()
        if provider == "ollama":
            return f"ollama:{self.settings.ollama_embedding_model}"
        if provider == "openai":
            return f"openai:{self.settings.openai_embedding_model}"
        if provider == "gemini":
            return f"gemini:{self.settings.gemini_embedding_model}"
        return LOCAL_HASH_MODEL_ID

    def embed_texts(self, texts: list[str], purpose: str = "document") -> tuple[list[list[float]], str]:
        """Retorna (vetores, model_id). purpose: "document" | "query"."""
        cleaned = [text.strip() or "." for text in texts]
        provider = self.resolve_provider()
        model_id = self.model_id(provider)
        if not cleaned:
            return [], model_id
        try:
            if provider == "ollama":
                vectors = self._embed_ollama(cleaned, purpose)
            elif provider == "openai":
                vectors = self._embed_openai(cleaned)
            elif provider == "gemini":
                vectors = self._embed_gemini(cleaned, purpose)
            else:
                vectors = [self._embed_local(text) for text in cleaned]
        except EmbeddingError:
            raise
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            raise EmbeddingError(f"{model_id}: {type(exc).__name__}: {exc}") from exc
        if len(vectors) != len(cleaned):
            raise EmbeddingError(f"{model_id}: retornou {len(vectors)} vetores para {len(cleaned)} textos.")
        return vectors, model_id

    def embed_text(self, text: str, purpose: str = "query") -> tuple[list[float], str]:
        vectors, model_id = self.embed_texts([text], purpose=purpose)
        return vectors[0], model_id

    # ── Provedores ──────────────────────────────────────────────────────────

    def _batches(self, texts: list[str], size: int | None = None) -> list[list[str]]:
        size = max(1, size or self.settings.embedding_batch_size)
        return [texts[start : start + size] for start in range(0, len(texts), size)]

    def _with_prefix(self, texts: list[str], purpose: str) -> list[str]:
        model = self.settings.ollama_embedding_model.lower()
        for marker, query_prefix, document_prefix in _MODEL_PREFIXES:
            if marker in model:
                prefix = query_prefix if purpose == "query" else document_prefix
                return [f"{prefix}{text}" for text in texts]
        return texts

    def _ollama_model_available(self) -> bool:
        model = (self.settings.ollama_embedding_model or "").strip()
        if not model:
            return False
        base = self.settings.ollama_base_url.rstrip("/")
        now = time.monotonic()
        with _OLLAMA_LOCK:
            cached = _OLLAMA_MODELS_CACHE.get(base)
        if cached is None or now - cached[0] > 60:
            names: set[str] = set()
            try:
                response = httpx.get(f"{base}/api/tags", timeout=2.0)
                response.raise_for_status()
                names = {str(item.get("name", "")) for item in response.json().get("models", [])}
            except (httpx.HTTPError, ValueError):
                names = set()
            with _OLLAMA_LOCK:
                _OLLAMA_MODELS_CACHE[base] = (now, names)
            cached = (now, names)
        names = cached[1]
        return model in names or any(name.split(":")[0] == model for name in names)

    def _embed_ollama(self, texts: list[str], purpose: str) -> list[list[float]]:
        base = self.settings.ollama_base_url.rstrip("/")
        model = self.settings.ollama_embedding_model
        prepared = self._with_prefix(texts, purpose)
        vectors: list[list[float]] = []
        timeout = httpx.Timeout(float(self.settings.ollama_timeout_seconds), connect=5.0)
        with httpx.Client(timeout=timeout) as client:
            for batch in self._batches(prepared):
                response = client.post(f"{base}/api/embed", json={"model": model, "input": batch})
                if response.status_code == 404 and "model" in response.text.lower():
                    raise EmbeddingError(
                        f"Modelo de embedding '{model}' não existe no Ollama. Rode: ollama pull {model}"
                    )
                if response.status_code == 404:
                    # Ollama antigo (< 0.3): só tem /api/embeddings, um texto por vez
                    for text in batch:
                        legacy = client.post(f"{base}/api/embeddings", json={"model": model, "prompt": text})
                        legacy.raise_for_status()
                        vectors.append(self._fit_dimension(legacy.json()["embedding"], strict=True))
                    continue
                response.raise_for_status()
                for vector in response.json()["embeddings"]:
                    vectors.append(self._fit_dimension(vector, strict=True))
        return vectors

    def _embed_openai(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        with httpx.Client(timeout=60.0) as client:
            for batch in self._batches(texts, size=min(256, max(1, self.settings.embedding_batch_size * 4))):
                response = self._post_with_retry(
                    client,
                    "https://api.openai.com/v1/embeddings",
                    headers={
                        "Authorization": f"Bearer {self.settings.openai_api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": self.settings.openai_embedding_model,
                        "input": batch,
                        **({"dimensions": self.settings.embedding_dimension}
                           if self.settings.openai_embedding_model.startswith("text-embedding-3-") else {}),
                    },
                )
                data = sorted(response.json().get("data", []), key=lambda item: item.get("index", 0))
                vectors.extend(self._fit_dimension(item["embedding"]) for item in data)
        return vectors

    def _embed_gemini(self, texts: list[str], purpose: str) -> list[list[float]]:
        vectors: list[list[float]] = []
        url = self.vertex_auth.build_predict_url(self.settings.gemini_embedding_model)
        headers = self.vertex_auth.build_headers()
        task_type = "RETRIEVAL_QUERY" if purpose == "query" else "RETRIEVAL_DOCUMENT"
        with httpx.Client(timeout=60.0) as client:
            for text in texts:
                response = self._post_with_retry(
                    client,
                    url,
                    headers=headers,
                    json={
                        "instances": [{"content": text, "task_type": task_type}],
                        "parameters": {"outputDimensionality": self.settings.embedding_dimension},
                    },
                )
                predictions = response.json().get("predictions", [])
                embedding = predictions[0].get("embeddings", {}) if predictions else {}
                values = embedding.get("values", [])
                if not values:
                    raise EmbeddingError("Vertex AI retornou embedding vazio.")
                vectors.append(self._fit_dimension(values))
        return vectors

    @staticmethod
    def _post_with_retry(client: httpx.Client, url: str, *, attempts: int = 3, **kwargs: object) -> httpx.Response:
        last: httpx.Response | None = None
        for attempt in range(attempts):
            last = client.post(url, **kwargs)  # type: ignore[arg-type]
            if last.status_code in {429, 500, 502, 503, 504} and attempt < attempts - 1:
                time.sleep(1.5 * (attempt + 1))
                continue
            last.raise_for_status()
            return last
        assert last is not None
        last.raise_for_status()
        return last

    def _embed_local(self, text: str) -> list[float]:
        dimension = self.settings.embedding_dimension
        vector = [0.0] * dimension
        for token in self._tokenize(text):
            digest = hashlib.sha1(token.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "big") % dimension
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            weight = 1.0 + (digest[5] / 255.0)
            vector[index] += sign * weight
        norm = math.sqrt(sum(value * value for value in vector)) or 1.0
        return [round(value / norm, 8) for value in vector]

    def _fit_dimension(self, vector: list[float], *, strict: bool = False) -> list[float]:
        """Ajusta o vetor ao tamanho da coleção.

        Menor -> completa com zeros (o cosseno não muda).
        Maior -> só é aceito para modelos Matryoshka (OpenAI/Gemini) e é renormalizado;
                 com strict=True (Ollama) vira erro, porque cortar um vetor comum destrói a semântica.
        """
        dimension = self.settings.embedding_dimension
        values = [float(value) for value in vector]
        if len(values) == dimension:
            return values
        if len(values) < dimension:
            return values + [0.0] * (dimension - len(values))
        if strict:
            raise EmbeddingError(
                f"O modelo gera vetores de {len(values)} dimensões, maior que EMBEDDING_DIMENSION={dimension}. "
                f"Defina EMBEDDING_DIMENSION={len(values)} e reindexe (a coleção precisa ser recriada)."
            )
        truncated = values[:dimension]
        norm = math.sqrt(sum(value * value for value in truncated)) or 1.0
        return [value / norm for value in truncated]

    # Compatibilidade com código antigo
    def _coerce_dimension(self, vector: list[float]) -> list[float]:
        return self._fit_dimension(vector)

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        tokens: list[str] = []
        current: list[str] = []
        for char in text.lower():
            if char.isalnum() or char in {"-", "_", "/", ".", ":"}:
                current.append(char)
                continue
            if current:
                tokens.append("".join(current))
                current = []
        if current:
            tokens.append("".join(current))
        return tokens
