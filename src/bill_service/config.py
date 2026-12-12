import os

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Canonical production frontend origins. Single source of truth for the
# default CORS allowlist — localhost origins are only added in development.
PRODUCTION_CORS_ORIGINS = [
    "https://lovelaundry-manager.vercel.app",
    "https://system-lovelaundry-lk.vercel.app",
    "https://lovelaundry-shop-app.vercel.app",
    "https://shop.lovelaundry.lk",
    "https://hotel.lovelaundry.lk",
    "https://linen.lovelaundry.lk",
    "https://hotels-manager-amber.vercel.app",
    "https://hotels-manager.vercel.app",
    "https://shops-manager.vercel.app",
    "https://public.lovelaundry.lk",
]

LOCAL_DEV_CORS_ORIGINS = [
    "http://localhost",
    "http://localhost:3000",
    "http://localhost:5173",
    "http://localhost:5174",
    "http://localhost:5175",
    "http://localhost:5176",
    "http://127.0.0.1:5173",
    "http://localhost:8101",
    "http://127.0.0.1:8101",
    "http://localhost:8820",
    "http://127.0.0.1:8820",
]

_DEV_ENVIRONMENTS = {"development", "dev", "local", "test"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # ─── Backward-compatible legacy connection (historical) ───────────────
    mongo_uri: str = Field(
        default="mongodb://localhost:27017",
        validation_alias=AliasChoices("MONGO_URI", "DATABASE_URL"),
    )
    mongo_db_name: str = "bills"
    cors_origins: list[str] = list(PRODUCTION_CORS_ORIGINS)
    environment: str = Field(default="production", validation_alias=AliasChoices("ENVIRONMENT", "APP_ENV"))

    # ─── Three-database architecture (new) ─────────────────────────────────
    # MAIN        — production source of truth (all normal reads/writes).
    # SECONDARY   — verification/replica DB, written only by the sync worker.
    # LOCAL       — admin-triggered replica; never a read source for the API.
    mongodb_main_uri: str | None = Field(
        default=None, validation_alias=AliasChoices("MONGODB_MAIN_URI")
    )
    mongodb_main_db: str | None = Field(
        default=None, validation_alias=AliasChoices("MONGODB_MAIN_DB")
    )
    mongodb_secondary_uri: str | None = Field(
        default=None, validation_alias=AliasChoices("MONGODB_SECONDARY_URI")
    )
    mongodb_secondary_db: str | None = Field(
        default=None, validation_alias=AliasChoices("MONGODB_SECONDARY_DB")
    )
    mongodb_local_uri: str | None = Field(
        default=None, validation_alias=AliasChoices("MONGODB_LOCAL_URI")
    )
    mongodb_local_db: str | None = Field(
        default=None, validation_alias=AliasChoices("MONGODB_LOCAL_DB")
    )

    # Provider-neutral selection. DB_TYPE may be mongodb/postgresql/mysql/
    # sqlite/prisma; DB_*_URL are engine-neutral role aliases and the legacy
    # MONGODB_*_URI names remain supported for Mongo deployments.
    db_type: str | None = Field(default=None, validation_alias=AliasChoices("DB_TYPE"))
    prisma_provider: str | None = Field(default=None, validation_alias=AliasChoices("PRISMA_PROVIDER"))
    db_main_url: str | None = Field(default=None, validation_alias=AliasChoices("DB_MAIN_URL"))
    db_secondary_url: str | None = Field(default=None, validation_alias=AliasChoices("DB_SECONDARY_URL"))
    db_local_url: str | None = Field(default=None, validation_alias=AliasChoices("DB_LOCAL_URL"))

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_csv_origins(cls, value):
        # CORS_ORIGINS may arrive as a comma-separated string rather than JSON.
        if isinstance(value, str):
            return [o.strip() for o in value.split(",") if o.strip()]
        return value

    def is_development(self) -> bool:
        return self.environment.strip().lower() in _DEV_ENVIRONMENTS

    def resolved_cors_origins(self) -> list[str]:
        """Single source of truth for the CORS allowlist.

        Precedence: ``ALLOWED_ORIGINS`` env (platform-injected, CSV) >
        ``cors_origins`` setting (``CORS_ORIGINS`` env / .env / default).
        Localhost dev origins are appended only outside production.
        """
        env = os.getenv("ALLOWED_ORIGINS", "").strip()
        if env:
            origins = [
                o.strip()
                for o in env.split(",")
                if o.strip() and o.strip() != "*"
            ]
            if origins:
                return list(dict.fromkeys(origins))
        origins = [o for o in self.cors_origins if o.strip() and o.strip() != "*"]
        if self.is_development():
            origins += [o for o in LOCAL_DEV_CORS_ORIGINS if o not in origins]
        return list(dict.fromkeys(origins))

    # ─── Sync worker tuning ────────────────────────────────────────────────
    sync_retry_max_attempts: int = Field(default=5, validation_alias=AliasChoices("SYNC_RETRY_MAX_ATTEMPTS"))
    sync_retry_base_delay_seconds: int = Field(default=3, validation_alias=AliasChoices("SYNC_RETRY_BASE_DELAY_SECONDS"))
    sync_worker_poll_seconds: float = Field(default=1.0, validation_alias=AliasChoices("SYNC_WORKER_POLL_SECONDS"))
    sync_enabled: bool = Field(default=True, validation_alias=AliasChoices("SYNC_ENABLED"))

    # ─── Resolved role databases ───────────────────────────────────────────
    def database_type(self) -> str:
        explicit = (self.db_type or "").strip().lower()
        if explicit in {"mongo", "mongodb", "mongodb+srv"}:
            return "mongodb"
        if explicit in {"postgres", "postgresql", "mysql", "sqlite", "prisma"}:
            return "sql"
        uri = self.resolve_main_uri().lower()
        if uri.startswith(("mongodb://", "mongodb+srv://")):
            return "mongodb"
        if uri.startswith(("postgres://", "postgresql://", "postgresql+", "postgres+", "mysql://", "mysql+", "sqlite://", "sqlite+", "file:")):
            return "sql"
        return "mongodb"

    def is_mongodb(self) -> bool:
        return self.database_type() == "mongodb"

    def resolve_main_uri(self) -> str:
        return self.db_main_url or self.mongodb_main_uri or self.mongo_uri

    def resolve_main_db(self) -> str:
        return self.mongodb_main_db or self.mongo_db_name

    def resolve_secondary_uri(self) -> str:
        return self.db_secondary_url or self.mongodb_secondary_uri or "mongodb://unconfigured"

    def resolve_secondary_db(self) -> str:
        return self.mongodb_secondary_db or f"{self.resolve_main_db()}_secondary"

    def resolve_local_uri(self) -> str:
        return self.db_local_url or self.mongodb_local_uri or "mongodb://unconfigured"

    def resolve_local_db(self) -> str:
        return self.mongodb_local_db or f"{self.resolve_main_db()}_local"


settings = Settings()
