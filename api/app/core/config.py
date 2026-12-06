
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Resolves to api/uploads/ in all environments.
# In Docker (./api:/app) this maps to /app/uploads — same effective path.
_DEFAULT_UPLOADS_DIR = str(Path(__file__).parent.parent.parent / "uploads")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://user:password@localhost:5432/dbname"
    REDIS_URL: str = "redis://localhost:6379/0"
    SYNC_CACHE_VERSION: int = Field(default=1, ge=0)
    # Server switch for client fingerprint filtering; false restores full play-data uploads.
    SYNC_FINGERPRINT_ENABLED: bool = True
    RESPONSE_CACHE_MAX_BYTES: int = Field(default=32 * 1024 * 1024, ge=0)

    # Security
    SECRET_KEY: str = "change-this-to-a-random-secret-key"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 120
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    # Adds the Secure flag to the sqladmin session cookie (HTTPS-only). Enable in production.
    SESSION_HTTPS_ONLY: bool = False

    # Expose /docs, /redoc, /openapi.json. Disable in production.
    ENABLE_API_DOCS: bool = True

    # Discord OAuth
    DISCORD_CLIENT_ID: str = ""
    DISCORD_CLIENT_SECRET: str = ""
    DISCORD_REDIRECT_URI: str = "http://localhost:8000/auth/discord/callback"

    # LLM provider: openai | anthropic | gemini | ollama
    LLM_PROVIDER: str = "ollama"
    LLM_MODEL: str = ""  # Leave empty to use the provider default

    OPENAI_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""
    GOOGLE_API_KEY: str = ""

    # Ollama (local LLM, for development/testing)
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    OLLAMA_MODEL: str = "llama3.2"

    # S3 Storage
    S3_BUCKET: str = ""
    S3_ENDPOINT: str = ""
    S3_ACCESS_KEY: str = ""
    S3_SECRET_KEY: str = ""

    # Uploads
    UPLOADS_DIR: str = _DEFAULT_UPLOADS_DIR

    # Frontend
    FRONTEND_URL: str = "http://localhost:3000"

    # Internal CI ingest token for client update draft creation
    CLIENT_UPDATE_INGEST_TOKEN: str = ""

    # Deprecated: retained for old environments that still define it.
    REVALIDATE_SECRET: str = ""

    # CORS
    CORS_ORIGINS: list[str] = ["http://localhost:3000"]

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str):
            import json
            return json.loads(v)
        return v


settings = Settings()
