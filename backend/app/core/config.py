from pydantic import model_validator
from pydantic_settings import BaseSettings
from functools import lru_cache
import redis.asyncio as redis
import json

class Settings(BaseSettings):
    REDIS_HOST: str = "127.0.0.1"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0
    REDIS_PASSWORD: str | None = None
    REDIS_CACHE_TTL: int = 3600 * 6  # 6 hours for compiled graphs
    ENVIRONMENT: str = "development"
    # STORY-TENANT-PROTECT-001: Enables Select-All bulk tenant deletion ONLY when ENVIRONMENT is development/dev
    ALLOW_BULK_TENANT_DELETE: bool = True
    # EPIC-MCP-001 / STORY-MCP-003: Explicit opt-in for loopback/private IPs in local dev/tests.
    # Never tied to ENVIRONMENT. Cloud metadata (169.254.0.0/16) and /api/mcp self-loop stay blocked.
    MCP_ALLOW_PRIVATE_NETWORKS: bool = False
    MCP_PUBLIC_BASE_URL: str | None = None
    # Changed default DATABASE_URL from SQLite to MySQL async connection string
    DATABASE_URL: str = "mysql+aiomysql://root:password@localhost:3306/enterprise_gateway"
    # ==========================================================================
    # BLOCK COMMENT: DATABASE STARTUP CONNECTION RETRY SETTINGS
    # Reference: EPIC-DB-MIGRATION-001 / STORY-DB-RETRY-001
    # Description:
    #   Configures startup database readiness polling when the database server
    #   is not yet reachable.
    #   - DB_RETRY_INTERVAL: Seconds to sleep between connection attempts (default: 10).
    #   - DB_MAX_RETRIES: Maximum retry attempts before exiting (0 = retry indefinitely).
    # ==========================================================================
    DB_RETRY_INTERVAL: int = 10
    DB_MAX_RETRIES: int = 0
    SECRET_KEY: str = "super-secret-change-this-in-production"
    ISSUER: str = "http://localhost.com"
    AUDIENCE: str = "enterprise"    
    ALGORITHM:str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15          # Short-lived (policy default <= 15m)
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    @model_validator(mode="after")
    def validate_production_secret_key(self) -> "Settings":
        # Fail fast outside dev/test if SECRET_KEY is still the placeholder or shorter than 32 bytes.
        if self.ENVIRONMENT.lower() not in {"development", "dev", "test"}:
            if (
                self.SECRET_KEY == "super-secret-change-this-in-production"
                or len(self.SECRET_KEY.encode("utf-8")) < 32
            ):
                raise ValueError(
                    "SECRET_KEY must be set to a non-default value of at least 32 bytes "
                    f"when ENVIRONMENT='{self.ENVIRONMENT}'."
                )
        return self
    KNOWLEDGE_STORAGE_PATH: str = "./data/knowledge"
    # ==========================================================================
    # BLOCK COMMENT: LOCAL NLP MODEL DISK CACHE & SYSTEM PLUGIN DIRECTORY
    # Reference: EPIC-NLP-001 / STORY-NLP-PROVIDER-002
    # Description:
    #   - NLP_MODEL_CACHE_DIR: Local filesystem path where pre-staged NER models
    #     are stored (e.g. `./data/models/nlp/en_core_web_sm`). Configurable via
    #     `.env` to `/tmp/models/nlp` or EFS mount paths for AWS Lambda.
    #   - NLP_CUSTOM_PLUGIN_DIR: System-level approved directory from which
    #     custom `engine="custom"` NER provider classes may be loaded.
    # ==========================================================================
    NLP_MODEL_CACHE_DIR: str = "./data/models/nlp"
    NLP_CUSTOM_PLUGIN_DIR: str = "./plugins/nlp"
    KNOWLEDGE_MAX_FILE_SIZE_MB: int = 25
    KNOWLEDGE_CHUNK_SIZE: int = 1000
    KNOWLEDGE_CHUNK_OVERLAP: int = 200
    QDRANT_URL: str = "http://localhost:6333"
    QDRANT_API_KEY: str | None = None
    QDRANT_COLLECTION: str = "enterprise_knowledge"
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    LLM_PROVIDER: str = "ollama"
    DEFAULT_MODEL: str = "qwen:0.5b"
    EMBEDDING_PROVIDER: str = "ollama" # change to "openai" if you want to use openai embeddings
    EMBEDDING_MODEL: str = "nomic-embed-text"
    EMBEDDING_DIMENSION: int = 768
    # EMBEDDING_PROVIDER: str = "openai"
    # EMBEDDING_MODEL: str = "text-embedding-3-small"
    # EMBEDDING_DIMENSION: int = 1536
    OPENAI_API_KEY: str | None = None
    RERANK_ENABLED: bool = True
    RERANK_PROVIDER: str = "ollama"
    RERANK_MODEL: str = "qwen3.5:0.8b"
    RERANK_CANDIDATE_LIMIT: int = 5
    SYSTEM_PROMPT: str = (
        "You are an enterprise knowledge assistant strictly bound to the provided context.\n"
        "STRICT GROUNDING DIRECTIVES:\n"
        "1. Answer using facts, extracted metadata, and relationships provided in the Context.\n"
        "2. You may synthesize, summarize, and identify relevant records matching the user query from the provided Context.\n"
        "3. Do NOT use external training data, assumptions, or invented facts not present in Context.\n"
        "4. If no relevant information exists in the provided Context, reply: 'Information is not available in the provided document.'"
    )

    @property
    def is_bulk_tenant_delete_enabled(self) -> bool:
        """Return True only in development environments when bulk tenant deletion is explicitly enabled."""
        return self.ENVIRONMENT.strip().lower() in ("development", "dev") and bool(
            self.ALLOW_BULK_TENANT_DELETE
        )

    class Config:
        env_file = ".env"
        extra = "ignore"

@lru_cache()
def get_settings() -> Settings:
    return Settings()

_loop_redis_clients = {}

def get_redis_client():
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    settings = get_settings()
    
    if loop:
        loop_id = id(loop)
        if loop_id not in _loop_redis_clients:
            _loop_redis_clients[loop_id] = redis.Redis(
                host=settings.REDIS_HOST,
                port=settings.REDIS_PORT,
                db=settings.REDIS_DB,
                password=settings.REDIS_PASSWORD,
                decode_responses=True,
                socket_connect_timeout=5,
                socket_timeout=5,
            )
        return _loop_redis_clients[loop_id]
    else:
        return redis.Redis(
            host=settings.REDIS_HOST,
            port=settings.REDIS_PORT,
            db=settings.REDIS_DB,
            password=settings.REDIS_PASSWORD,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
        )