from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # ─── Backward-compatible legacy connection (historical) ───────────────
    mongo_uri: str = Field(
        default="mongodb://localhost:27017",
        validation_alias=AliasChoices("MONGO_URI", "DATABASE_URL"),
    )
    mongo_db_name: str = "bills"
    cors_origins: list[str] = [
        "https://lovelaundry-manager.vercel.app",
        "https://system-lovelaundry-lk.vercel.app",
        "https://lovelaundry-shop-app.vercel.app",
        "https://hotels-manager-amber.vercel.app",
        "https://hotels-manager.vercel.app",
        "https://shops-manager.vercel.app",
        "https://public.lovelaundry.lk",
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
