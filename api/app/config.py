import secrets
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    app_env: Literal["development", "production"] = "development"
    app_secret: str = ""
    # Empty means "start the embedded Postgres" (development only).
    database_url: str = ""
    # Alternative to DATABASE_URL, for platforms that hand over the password on its own (RDS).
    db_host: str = ""
    db_name: str = "app"
    db_user: str = "app"
    db_password: str = ""
    run_worker: bool = True
    # Demo accounts have a published password. Unset: only for the embedded development database.
    seed_demo: bool | None = None

    # auto: use a model when a credential exists, otherwise rules only. live | rules force it.
    llm_mode: str = "auto"
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-opus-5-6"
    anthropic_effort: str = "medium"
    # Gemini's free tier covers both models, each with its own limits, so one can stand in for the other.
    # Google may use free tier content to improve its products: made-up invoices only.
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_fallback_model: str = "gemini-3.8-flash"
    gemini_paid: bool = False
    # OpenAI is used last, and only when both of these are set.
    openai_api_key: str = ""
    openai_model: str = ""
    llm_timeout_s: float = 90
    agent_max_steps: int = 6
    agent_max_seconds: float = 240
    agent_max_tokens_per_invoice: int = 120_000

    s3_bucket: str = ""
    model_cache: str = str(ROOT / ".models")

    price_tolerance_pct: Decimal = Decimal("2")
    auto_clear_limit: Decimal = Decimal("500000")
    buyer_gstin: str = ""
    max_upload_bytes: int = 10 * 1024 * 1024
    max_pages: int = 20
    max_import_rows: int = 5000

    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""

    @property
    def production(self) -> bool:
        return self.app_env == "production"


@lru_cache
def settings() -> Settings:
    s = Settings()
    if s.db_host and not s.database_url:
        s.database_url = (f"postgresql://{quote(s.db_user)}:{quote(s.db_password, safe='')}@{s.db_host}:5432/"
                          f"{s.db_name}?sslmode=require")
    if s.seed_demo is None:
        s.seed_demo = not s.production and not s.database_url
    if s.production:
        if s.gemini_api_key and not s.gemini_paid:
            raise RuntimeError("Use a paid Gemini key in production and set GEMINI_PAID=true: "
                               "Google may use free tier content to improve its products")
        if len(s.app_secret) < 32:
            raise RuntimeError("APP_SECRET must be at least 32 characters in production")
        if not s.database_url:
            raise RuntimeError("DATABASE_URL is required in production")
        if s.seed_demo:
            raise RuntimeError("SEED_DEMO must be false in production: it creates known passwords")
    elif not s.app_secret:
        s.app_secret = secrets.token_hex(32)
    return s
