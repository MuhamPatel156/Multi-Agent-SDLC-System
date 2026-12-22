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
    # Groq multi-key pool and per-minute rate limiter (used by LLM_PROVIDER=hybrid or groq).
    groq_api_keys: str = ""
    groq_api_key: str = ""
    groq_api_key_1: str = ""
    groq_api_key_2: str = ""
    groq_api_key_3: str = ""
    groq_api_key_4: str = ""
    groq_api_key_5: str = ""
    groq_api_key_6: str = ""
    groq_endpoint: str = "https://api.groq.com/openai/v1"
    groq_model_default: str = "qwen/qwen3.8-27b"
    groq_model_coding: str = "openai/gpt-oss-120b"
    groq_coding_fallback_models: str = "qwen/qwen3.8-27b"
    groq_rpm_per_key: int = 10
    groq_tpm_per_key: int = 8000
    groq_window_seconds: float = 60.0
    groq_max_wait_seconds: float = 90.0
    # Optional Hugging Face Inference Router (OpenAI-compatible) free/paid tokens.
    hf_api_keys: str = ""
    hf_api_key: str = ""
    hf_token: str = ""
    hf_endpoint: str = "https://router.huggingface.co/v1"
    hf_model_default: str = "Qwen/Qwen3-Coder-Next"
    hf_model_coding: str = "Qwen/Qwen3-Coder-Next"
    hf_rpm_per_key: int = 10
    hf_tpm_per_key: int = 0
    # Optional Google AI Studio (Gemini OpenAI-compatible) free-tier API key(s).
    gemini_api_key: str = ""
    gemini_api_keys: str = ""
    gemini_endpoint: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    gemini_model_default: str = "gemini-3.5-flash-lite"
    gemini_model_fallback_models: str = "gemini-3.1-flash-lite"
    gemini_rpm_per_key: int = 10
    gemini_tpm_per_key: int = 0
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

    def parsed_groq_api_keys(self) -> list[str]:
        raw_items: list[str] = []
        if self.groq_api_keys:
            raw_items.extend(self.groq_api_keys.split(","))
        for slot in (
            self.groq_api_key_1,
            self.groq_api_key_2,
            self.groq_api_key_3,
            self.groq_api_key_4,
            self.groq_api_key_5,
            self.groq_api_key_6,
            self.groq_api_key,
        ):
            if slot:
                raw_items.append(slot)
        return list(dict.fromkeys(k.strip() for k in raw_items if k and k.strip()))

    def parsed_groq_coding_fallbacks(self) -> list[str]:
        return [m.strip() for m in self.groq_coding_fallback_models.split(",") if m.strip()]

    def parsed_hf_api_keys(self) -> list[str]:
        raw_items: list[str] = []
        if self.hf_api_keys:
            raw_items.extend(self.hf_api_keys.split(","))
        for slot in (self.hf_api_key, self.hf_token):
            if slot:
                raw_items.append(slot)
        return list(dict.fromkeys(k.strip() for k in raw_items if k and k.strip()))

    def parsed_gemini_api_keys(self) -> list[str]:
        raw_items: list[str] = []
        if self.gemini_api_keys:
            raw_items.extend(self.gemini_api_keys.split(","))
        if self.gemini_api_key:
            raw_items.append(self.gemini_api_key)
        return list(dict.fromkeys(k.strip() for k in raw_items if k and k.strip()))

    def parsed_gemini_fallback_models(self) -> list[str]:
        return [m.strip() for m in self.gemini_model_fallback_models.split(",") if m.strip()]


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
