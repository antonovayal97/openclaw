"""Application configuration loaded from the environment / .env file.

All secrets live here and nowhere else. Values are injected by install.sh
into the server-side .env file (mode 0600) and passed to containers via
docker-compose. Never hardcode secrets in source code.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "ClawSaaS"
    environment: str = "production"
    debug: bool = False

    # --- Database / cache ---
    database_url: str = (
        "postgresql+asyncpg://clawsaas:CHANGE_ME@postgres:5432/clawsaas"
    )
    redis_url: str = "redis://redis:6379/0"

    # --- Telegram ---
    telegram_bot_token: str = ""

    # --- OpenClaw Gateway ---
    # Loopback-only. The gateway token is an operator-level secret.
    openclaw_gateway_url: str = "http://127.0.0.1:18789"
    openclaw_gateway_token: str = ""
    openclaw_model: str = "openclaw/default"
    # Generous headroom: the agent waits for image_generate (provider timeout
    # up to 180 s) inside the same chat-completions call, so the HTTP timeout
    # must stay clearly above the generation timeout.
    openclaw_timeout_seconds: float = 300.0
    openclaw_max_retries_503: int = 2
    # Workspace where the OpenClaw agent saves generated media. Mounted
    # read-only into the bot container at the SAME path, so ``file://`` links
    # the agent puts in its replies can be resolved and delivered to users.
    openclaw_workspace_dir: str = "/home/clawsaas/.openclaw/workspace"

    # --- Speech-to-text (voice messages) ---
    # Any OpenAI-compatible /audio/transcriptions endpoint (OpenRouter,
    # OpenAI, Groq, self-hosted whisper). Empty STT_API_KEY disables voice
    # support: the bot reports voice messages as unsupported.
    stt_api_key: str = ""
    stt_api_url: str = "https://openrouter.ai/api/v1/audio/transcriptions"
    stt_model: str = "openai/whisper-large-v3"
    # ISO-639-1 hint ("ru", "en"); empty = auto-detect.
    stt_language: str = ""
    stt_timeout_seconds: float = 60.0

    # --- Application security ---
    secret_key: str = ""
    admin_username: str = "admin"
    admin_password: str = ""
    admin_session_ttl_hours: int = 12

    # --- Payments ---
    payment_provider: str = "stub"
    payment_stub_secret: str = ""

    # --- Limits ---
    max_upload_mb: int = 20
    bot_rate_limit_per_minute: int = 10
    api_rate_limit_per_minute: int = 60

    # --- Deployment metadata ---
    domain: str = "example.com"
    admin_email: str = "admin@example.com"
    project_name: str = "clawsaas"

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()