from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

try:
    from pymongo import MongoClient
    from pymongo.errors import PyMongoError
except ImportError:  # pragma: no cover - optional dependency
    MongoClient = None

    class PyMongoError(Exception):
        pass


PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"
DEFAULT_MONGODB_URI = "mongodb://localhost:27017"
MONGODB_DB_NAME = "ragflow"
MONGODB_SETTINGS_COLLECTION = "settings"


class Settings(BaseSettings):
    app_name: str = Field(default="RAG Ops", alias="APP_NAME")
    app_env: str = Field(default="dev", alias="APP_ENV")
    api_prefix: str = Field(default="/api/v1", alias="API_PREFIX")
    cors_allowed_origins_raw: str = Field(
        default="http://localhost:3000,http://127.0.0.1:3000",
        alias="CORS_ALLOWED_ORIGINS",
    )
    confidentiality_mode: bool = Field(default=True, alias="CONFIDENTIALITY_MODE")
    allow_third_party_llm: bool = Field(default=False, alias="ALLOW_THIRD_PARTY_LLM")
    allow_third_party_embeddings: bool = Field(default=False, alias="ALLOW_THIRD_PARTY_EMBEDDINGS")
    allow_external_vector_store: bool = Field(default=False, alias="ALLOW_EXTERNAL_VECTOR_STORE")

    default_provider: str = Field(default="mock", alias="DEFAULT_PROVIDER")
    secondary_provider: str = Field(default="gemini", alias="SECONDARY_PROVIDER")
    enable_second_opinion: bool = Field(default=True, alias="ENABLE_SECOND_OPINION")
    enable_langgraph: bool = Field(default=True, alias="ENABLE_LANGGRAPH")
    enable_reranker: bool = Field(default=True, alias="ENABLE_RERANKER")
    issue_reranker: str = Field(default="cross-encoder", alias="ISSUE_RERANKER")
    multilingual_reranker_model: str = Field(default="BAAI/bge-reranker-v2-m3", alias="MULTILINGUAL_RERANKER_MODEL")
    issue_dense_only: bool = Field(default=False, alias="ISSUE_DENSE_ONLY")
    enable_external_retrieval: bool = Field(default=True, alias="ENABLE_EXTERNAL_RETRIEVAL")
    enable_modular_judge: bool = Field(default=False, alias="ENABLE_MODULAR_JUDGE")
    enable_planner: bool = Field(default=False, alias="ENABLE_PLANNER")
    enable_query_rewriter: bool = Field(default=False, alias="ENABLE_QUERY_REWRITER")
    enable_reflection_memory: bool = Field(default=False, alias="ENABLE_REFLECTION_MEMORY")
    enable_policy_loop: bool = Field(default=False, alias="ENABLE_POLICY_LOOP")
    enable_human_interrupts: bool = Field(default=False, alias="ENABLE_HUMAN_INTERRUPTS")
    enable_query_fusion: bool = Field(default=True, alias="ENABLE_QUERY_FUSION")
    enable_trace_grading: bool = Field(default=True, alias="ENABLE_TRACE_GRADING")
    second_opinion_confidence_threshold: float = Field(default=0.65, alias="SECOND_OPINION_CONFIDENCE_THRESHOLD")
    max_planning_iterations: int = Field(default=4, alias="MAX_PLANNING_ITERATIONS")
    retrieval_query_variants_limit: int = Field(default=3, alias="RETRIEVAL_QUERY_VARIANTS_LIMIT")

    primary_model: str = Field(default="mock-judge-v1", alias="PRIMARY_MODEL")
    openai_model: str = Field(default="gpt-5-mini", alias="OPENAI_MODEL")
    gemini_model: str = Field(default="gemini-2.5-flash", alias="GEMINI_MODEL")
    gemini_timeout_seconds: int = Field(default=900, alias="GEMINI_TIMEOUT_SECONDS")
    claude_code_command: str = Field(default="claude", alias="CLAUDE_CODE_COMMAND")
    claude_code_model: str = Field(default="sonnet", alias="CLAUDE_CODE_MODEL")
    codex_cli_command: str = Field(default="codex", alias="CODEX_CLI_COMMAND")
    codex_cli_model: str = Field(default="", alias="CODEX_CLI_MODEL")
    # Esforço de raciocínio dos CLIs; vazio = padrão do CLI (para o Codex, o do modelo escolhido).
    claude_code_effort: str = Field(default="", alias="CLAUDE_CODE_EFFORT")
    codex_cli_effort: str = Field(default="", alias="CODEX_CLI_EFFORT")
    cli_timeout_seconds: int = Field(default=300, ge=1, alias="CLI_TIMEOUT_SECONDS")
    openai_embedding_model: str = Field(default="text-embedding-3-large", alias="OPENAI_EMBEDDING_MODEL")
    gemini_embedding_model: str = Field(default="gemini-embedding-001", alias="GEMINI_EMBEDDING_MODEL")
    embedding_dimension: int = Field(default=1536, alias="EMBEDDING_DIMENSION")
    # auto | ollama | openai | gemini | local
    #   auto  -> openai/gemini (se permitidos e com credencial) -> ollama (se o modelo existir) -> local
    #   local -> hashing lexical (NAO e semantico; so para testes/offline)
    embedding_provider: str = Field(default="auto", alias="EMBEDDING_PROVIDER")
    # Modelo de embedding local via Ollama. bge-m3 e multilingue (PT/EN) e roda em CPU/GPU.
    ollama_embedding_model: str = Field(default="bge-m3", alias="OLLAMA_EMBEDDING_MODEL")
    embedding_batch_size: int = Field(default=32, alias="EMBEDDING_BATCH_SIZE")
    gcp_project_id: str | None = Field(default=None, alias="GCP_PROJECT_ID")
    gcp_location: str = Field(default="us-central1", alias="GCP_LOCATION")
    google_application_credentials: str | None = Field(default=None, alias="GOOGLE_APPLICATION_CREDENTIALS")
    google_cloud_access_token: str | None = Field(default=None, alias="GOOGLE_CLOUD_ACCESS_TOKEN")

    openai_api_key: str | None = Field(default=None, alias="OPENAI_API_KEY")
    gemini_api_key: str | None = Field(default=None, alias="GEMINI_API_KEY")

    jira_base_url: str | None = Field(default=None, alias="JIRA_BASE_URL")
    jira_user_email: str | None = Field(default=None, alias="JIRA_USER_EMAIL")
    jira_api_token: str | None = Field(default=None, alias="JIRA_API_TOKEN")
    jira_project_key: str | None = Field(default=None, alias="JIRA_PROJECT_KEY")
    jira_verify_ssl: bool = Field(default=True, alias="JIRA_VERIFY_SSL")
    staging_dir: Path = Field(default=PROJECT_ROOT / "data/staging", alias="STAGING_DIR")

    qdrant_url: str | None = Field(default=None, alias="QDRANT_URL")
    qdrant_collection: str = Field(default="issue_evidence", alias="QDRANT_COLLECTION")
    qdrant_api_key: str | None = Field(default=None, alias="QDRANT_API_KEY")
    require_qdrant_api_key_for_remote: bool = Field(default=True, alias="REQUIRE_QDRANT_API_KEY_FOR_REMOTE")
    allow_insecure_remote_qdrant: bool = Field(default=False, alias="ALLOW_INSECURE_REMOTE_QDRANT")
    # Qdrant quantization + cascade retrieval (item 13)
    qdrant_quantization_type: str = Field(default="none", alias="QDRANT_QUANTIZATION_TYPE")  # none | scalar | binary
    qdrant_quantization_rescore: bool = Field(default=True, alias="QDRANT_QUANTIZATION_RESCORE")
    qdrant_cascade_overretrieve_factor: int = Field(default=4, alias="QDRANT_CASCADE_OVERRETRIEVE_FACTOR")
    enable_cascade_retrieval: bool = Field(default=False, alias="ENABLE_CASCADE_RETRIEVAL")
    strict_article_tenant_isolation: bool = Field(default=False, alias="STRICT_ARTICLE_TENANT_ISOLATION")
    multi_tenant_article_collections_raw: str = Field(default="", alias="MULTI_TENANT_ARTICLE_COLLECTIONS")

    # Neo4j GraphRAG (item 12)
    neo4j_url: str | None = Field(default=None, alias="NEO4J_URL")
    neo4j_user: str = Field(default="neo4j", alias="NEO4J_USER")
    neo4j_password: str | None = Field(default=None, alias="NEO4J_PASSWORD")
    neo4j_database: str = Field(default="neo4j", alias="NEO4J_DATABASE")
    enable_graphrag: bool = Field(default=False, alias="ENABLE_GRAPHRAG")
    enable_temporal_graphrag: bool = Field(default=False, alias="ENABLE_TEMPORAL_GRAPHRAG")
    planner_mode: str = Field(default="step-plan", alias="PLANNER_MODE")
    query_rewriter_mode: str = Field(default="metadata-aware", alias="QUERY_REWRITER_MODE")
    reflection_mode: str = Field(default="summary-log", alias="REFLECTION_MODE")
    policy_mode: str = Field(default="rule-gated", alias="POLICY_MODE")
    temporal_graphrag_mode: str = Field(default="versioned-graph", alias="TEMPORAL_GRAPHRAG_MODE")

    # Ollama local provider (from article: oLLM / Programação Agentic totalmente local)
    ollama_base_url: str = Field(default="http://localhost:11434", alias="OLLAMA_BASE_URL")
    ollama_model: str = Field(default="llama3.1:8b", alias="OLLAMA_MODEL")
    ollama_timeout_seconds: int = Field(default=600, alias="OLLAMA_TIMEOUT_SECONDS")
    ollm_model: str = Field(default="llama3-1B-chat", alias="OLLM_MODEL")
    ollm_device: str = Field(default="cuda:0", alias="OLLM_DEVICE")
    ollm_models_dir: Path = Field(default=PROJECT_ROOT / "data/ollm_models", alias="OLLM_MODELS_DIR")
    ollm_cache_dir: Path = Field(default=PROJECT_ROOT / "data/ollm_cache", alias="OLLM_CACHE_DIR")
    ollm_force_download: bool = Field(default=False, alias="OLLM_FORCE_DOWNLOAD")
    ollm_offload_layers: int = Field(default=0, alias="OLLM_OFFLOAD_LAYERS")
    ollm_max_new_tokens: int = Field(default=1200, alias="OLLM_MAX_NEW_TOKENS")

    # Auto-improvement threshold (from article: Criando arquitetura de treinamento)
    auto_improvement_threshold: float = Field(default=0.75, alias="AUTO_IMPROVEMENT_THRESHOLD")

    # "refrag" is the legacy setting name for text compression with an LLM.
    distiller_mode: str = Field(default="simple", alias="DISTILLER_MODE")
    # Provider used for the compression LLM in refrag mode — defaults to the primary provider.
    # Set to a cheaper/faster model (e.g. "openai" with gpt-5-mini) to keep latency low.
    distiller_provider: str = Field(default="", alias="DISTILLER_PROVIDER")
    # MinIO — armazenamento de PDFs originais
    minio_endpoint: str = Field(default="http://localhost:9000", alias="MINIO_ENDPOINT")
    minio_access_key: str = Field(default="minioadmin", alias="MINIO_ACCESS_KEY")
    minio_secret_key: str = Field(default="minioadmin", alias="MINIO_SECRET_KEY")
    minio_bucket: str = Field(default="ragflow-pdfs", alias="MINIO_BUCKET")
    minio_public_endpoint: str = Field(default="http://localhost:9000", alias="MINIO_PUBLIC_ENDPOINT")

    enable_monkeyocr_pdf_parser: bool = Field(default=False, alias="ENABLE_MONKEYOCR_PDF_PARSER")
    monkeyocr_api_url: str = Field(default="http://localhost:8001", alias="MONKEYOCR_API_URL")
    enable_docling_pdf_parser: bool = Field(default=False, alias="ENABLE_DOCLING_PDF_PARSER")
    enable_tesseract_pdf_ocr: bool = Field(default=True, alias="ENABLE_TESSERACT_PDF_OCR")
    # Extração e indexação de imagens de PDFs no Qdrant (chunk_kind="figure")
    # Com MonkeyOCR: usa output_dir do sidecar. Sem MonkeyOCR: usa pypdf.
    # Se ENABLE_IMAGE_DESCRIPTION=true, chama Gemini para descrever cada imagem (custo extra).
    enable_pdf_image_extraction: bool = Field(default=False, alias="ENABLE_PDF_IMAGE_EXTRACTION")
    enable_image_description: bool = Field(default=False, alias="ENABLE_IMAGE_DESCRIPTION")
    # Quem descreve as imagens: "ollama" (local, padrão — nada sai da máquina) ou "gemini" (nuvem).
    image_description_provider: str = Field(default="ollama", alias="IMAGE_DESCRIPTION_PROVIDER")
    ollama_vision_model: str = Field(default="gemma4:latest", alias="OLLAMA_VISION_MODEL")
    # A primeira chamada carrega o modelo na GPU (minutos); as seguintes levam segundos.
    image_description_timeout_seconds: int = Field(default=300, ge=10, alias="IMAGE_DESCRIPTION_TIMEOUT_SECONDS")
    # Filtros para nao indexar icones/logos e nao gastar uma chamada de visao por enfeite.
    pdf_image_min_bytes: int = Field(default=8000, alias="PDF_IMAGE_MIN_BYTES")
    pdf_image_min_side: int = Field(default=120, alias="PDF_IMAGE_MIN_SIDE")
    max_pdf_images_per_doc: int = Field(default=80, alias="MAX_PDF_IMAGES_PER_DOC")
    max_image_descriptions_per_doc: int = Field(default=30, alias="MAX_IMAGE_DESCRIPTIONS_PER_DOC")

    # Base de conhecimento (livros / artigos)
    knowledge_dir: Path = Field(default=PROJECT_ROOT / "data/knowledge", alias="KNOWLEDGE_DIR")
    knowledge_collections_raw: str = Field(default="articles,books", alias="KNOWLEDGE_COLLECTIONS")
    knowledge_upload_collection: str = Field(default="books", alias="KNOWLEDGE_UPLOAD_COLLECTION")
    # heuristic | cross-encoder | off
    knowledge_reranker: str = Field(default="heuristic", alias="KNOWLEDGE_RERANKER")
    knowledge_max_upload_mb: int = Field(default=300, alias="KNOWLEDGE_MAX_UPLOAD_MB")
    article_chunk_max_chars: int = Field(default=1200, alias="ARTICLE_CHUNK_MAX_CHARS")
    article_chunk_overlap_chars: int = Field(default=180, alias="ARTICLE_CHUNK_OVERLAP_CHARS")
    # Pastas permitidas para POST /articles/ingest (separadas por virgula). Vazio = qualquer pasta,
    # mas apenas arquivos .pdf/.txt/.md.
    article_ingest_allowed_roots_raw: str = Field(default="", alias="ARTICLE_INGEST_ALLOWED_ROOTS")

    # Token opcional da API. Se definido, toda rota em API_PREFIX exige X-API-Key ou Bearer.
    api_auth_token: str | None = Field(default=None, alias="API_AUTH_TOKEN")

    # Translation providers
    deepl_api_key: str | None = Field(default=None, alias="DEEPL_API_KEY")
    deepl_api_free: bool = Field(default=True, alias="DEEPL_API_FREE")  # True = api-free.deepl.com, False = api.deepl.com
    google_translate_api_key: str | None = Field(default=None, alias="GOOGLE_TRANSLATE_API_KEY")
    libretranslate_url: str = Field(default="http://localhost:5000", alias="LIBRETRANSLATE_URL")
    libretranslate_api_key: str = Field(default="", alias="LIBRETRANSLATE_API_KEY")

    # DSPy optimization lab (item 11)
    dspy_lab_dir: Path = Field(default=PROJECT_ROOT / "data/dspy_lab", alias="DSPY_LAB_DIR")

    audit_dir: Path = Field(default=PROJECT_ROOT / "data/audit", alias="AUDIT_DIR")
    checkpoint_dir: Path = Field(default=PROJECT_ROOT / "data/checkpoints", alias="CHECKPOINT_DIR")
    eval_reports_dir: Path = Field(default=PROJECT_ROOT / "data/eval_reports", alias="EVAL_REPORTS_DIR")
    golden_dataset_path: Path = Field(default=PROJECT_ROOT / "examples/golden_dataset.json", alias="GOLDEN_DATASET_PATH")
    prompts_dir: Path = Field(default=PROJECT_ROOT / "prompts", alias="PROMPTS_DIR")

    model_config = SettingsConfigDict(
        env_file=str(DEFAULT_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    def cors_allowed_origins(self) -> list[str]:
        return [
            origin.strip()
            for origin in self.cors_allowed_origins_raw.split(",")
            if origin.strip()
        ]

    def allows_provider(self, provider_name: str | None) -> bool:
        lowered = (provider_name or "mock").lower()
        # mock, ollama and ollm are always allowed — no external API calls
        if lowered in {"mock", "ollama", "ollm"}:
            return True
        if lowered in {"openai", "gemini"}:
            return not self.confidentiality_mode or self.allow_third_party_llm
        return not self.confidentiality_mode or self.allow_third_party_llm

    def allows_external_embeddings(self) -> bool:
        return not self.confidentiality_mode or self.allow_third_party_embeddings

    def external_vector_store_enabled(self) -> bool:
        if not self.enable_external_retrieval:
            return False
        return not self.confidentiality_mode or self.allow_external_vector_store

    def multi_tenant_article_collections(self) -> set[str]:
        return {
            item.strip()
            for item in self.multi_tenant_article_collections_raw.split(",")
            if item.strip()
        }

    def knowledge_collections(self) -> list[str]:
        collections = [
            item.strip()
            for item in self.knowledge_collections_raw.split(",")
            if item.strip()
        ]
        return list(dict.fromkeys(collections)) or ["articles", "books"]

    def article_ingest_allowed_roots(self) -> list[Path]:
        roots: list[Path] = []
        for item in self.article_ingest_allowed_roots_raw.split(","):
            item = item.strip()
            if not item:
                continue
            root = Path(item)
            if not root.is_absolute():
                root = PROJECT_ROOT / root
            roots.append(root.resolve())
        return roots

    def article_collection_requires_tenant(self, collection: str | None) -> bool:
        if not self.strict_article_tenant_isolation:
            return False
        normalized = (collection or "").strip()
        configured = self.multi_tenant_article_collections()
        if configured:
            return normalized in configured
        return bool(normalized)

    def qdrant_is_remote(self) -> bool:
        if not self.qdrant_url:
            return False
        parsed = urlparse(self.qdrant_url)
        host = (parsed.hostname or "").strip().lower()
        return host not in {"", "localhost", "127.0.0.1", "::1"}

    def validate_vector_store_security(self) -> None:
        if not self.external_vector_store_enabled() or not self.qdrant_url:
            return
        parsed = urlparse(self.qdrant_url)
        if self.qdrant_is_remote():
            if self.require_qdrant_api_key_for_remote and not self.qdrant_api_key:
                raise RuntimeError(
                    "Remote Qdrant requires QDRANT_API_KEY when REQUIRE_QDRANT_API_KEY_FOR_REMOTE=true."
                )
            if parsed.scheme == "http" and not self.allow_insecure_remote_qdrant:
                raise RuntimeError(
                    "Remote Qdrant over plain HTTP is blocked. Use HTTPS or set ALLOW_INSECURE_REMOTE_QDRANT=true."
                )

    def enforce_runtime_policy(self) -> None:
        self.validate_vector_store_security()
        if self.confidentiality_mode:
            self.enable_external_retrieval = self.external_vector_store_enabled()
            if not self.allows_provider(self.default_provider):
                self.default_provider = "mock"
            if not self.allows_provider(self.secondary_provider):
                self.secondary_provider = "mock"


def get_settings() -> Settings:
    settings = _load_settings()
    settings.enforce_runtime_policy()
    settings.audit_dir.mkdir(parents=True, exist_ok=True)
    settings.checkpoint_dir.mkdir(parents=True, exist_ok=True)
    settings.staging_dir.mkdir(parents=True, exist_ok=True)
    settings.eval_reports_dir.mkdir(parents=True, exist_ok=True)
    settings.prompts_dir.mkdir(parents=True, exist_ok=True)
    settings.dspy_lab_dir.mkdir(parents=True, exist_ok=True)
    settings.ollm_models_dir.mkdir(parents=True, exist_ok=True)
    settings.ollm_cache_dir.mkdir(parents=True, exist_ok=True)
    return settings


def _load_settings() -> Settings:
    base = Settings()
    overrides = _read_mongo_settings_overrides()
    if not overrides:
        return base
    merged = {**base.model_dump(by_alias=True), **overrides}
    return Settings.model_validate(merged)


# get_settings() roda em toda request (Depends). Antes, cada chamada abria um MongoClient novo
# para ler os overrides — e, com o Mongo fora do ar, esperava 500 ms. Agora o cliente é
# reaproveitado e o resultado fica em cache por alguns segundos (falha: um pouco mais).
_OVERRIDES_TTL_SECONDS = 5.0
_OVERRIDES_FAILURE_TTL_SECONDS = 30.0
_overrides_lock = threading.Lock()
_overrides_cache: dict[str, tuple[float, dict[str, str]]] = {}
_mongo_clients: dict[str, object] = {}


def _read_mongo_settings_overrides() -> dict[str, str]:
    uri = _resolve_mongodb_uri()
    if not uri or MongoClient is None:
        return {}

    now = time.monotonic()
    with _overrides_lock:
        cached = _overrides_cache.get(uri)
        if cached and cached[0] > now:
            return dict(cached[1])

    overrides: dict[str, str] = {}
    ttl = _OVERRIDES_TTL_SECONDS
    try:
        client = _mongo_clients.get(uri)
        if client is None:
            client = MongoClient(uri, serverSelectionTimeoutMS=500)
            _mongo_clients[uri] = client
        docs = client[MONGODB_DB_NAME][MONGODB_SETTINGS_COLLECTION].find({})
        overrides = {
            str(doc["_id"]): str(doc.get("value", ""))
            for doc in docs
            if "_id" in doc
        }
    except PyMongoError:
        ttl = _OVERRIDES_FAILURE_TTL_SECONDS
    with _overrides_lock:
        _overrides_cache[uri] = (now + ttl, overrides)
    return dict(overrides)


def _resolve_mongodb_uri() -> str:
    uri = os.getenv("MONGODB_URI", "").strip()
    if uri:
        return uri
    app_env = os.getenv("APP_ENV", "dev").strip().lower()
    return DEFAULT_MONGODB_URI if app_env != "prod" else ""
