from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    app_env: str = "development"
    database_url: str = "sqlite:///./sdlc.db"
    artifact_root: Path = Path(".artifacts")
    generated_project_root: Path = Path(".generated-projects")
    llm_provider: str = "mock"
    openai_api_key: str = ""
    openai_model: str = "gpt-6-luna"
    openai_endpoint: str = ""
    emergency_stop: bool = False
    task_lease_seconds: int = 300
    task_max_attempts: int = 3
    task_concurrency: int = 2

    # Production authentication, rate-limiting, CORS, and SMTP settings
    operator_auth_secret: str = ""
    operator_api_key: str = ""
    operator_token_ttl_seconds: int = 28800
    cors_origins: str = ""
    rate_limit_auth_per_minute: int = 20
    rate_limit_api_per_minute: int = 120
    auto_approve_review_after_seconds: int = 300  # 5 min; 0 disables timeout auto-approval
    max_auto_rework_rounds: int = 3  # Bounded self-healing loop rounds per stage; 0 disables
    # Optional web search provider for research/reference lookups (disabled by default).
    web_search_provider: str = "disabled"  # disabled | mock | tavily | brave | serper
    web_search_api_key: str = ""
    web_search_timeout_seconds: int = 10
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = "noreply@localhost"
    smtp_use_tls: bool = True
    app_public_url: str = "http://127.0.0.1:8000"
    log_level: str = "INFO"

    def parsed_cors_origins(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


def validate_production_settings(settings: Settings, *, require_http_auth: bool = True) -> None:
    """Fail closed when APP_ENV=production is missing mandatory security configuration."""
    if settings.app_env.lower() != "production":
        return
    if not settings.database_url or settings.database_url.startswith("sqlite:"):
        raise ValueError("Production mode requires a non-SQLite DATABASE_URL.")
    if require_http_auth:
        if len(settings.operator_auth_secret.strip()) < 32:
            raise ValueError(
                "Production mode requires OPERATOR_AUTH_SECRET of at least 32 characters."
            )
        if len(settings.operator_api_key.strip()) < 16:
            raise ValueError("Production mode requires OPERATOR_API_KEY of at least 16 characters.")


@lru_cache
def get_settings() -> Settings:
    return Settings()
