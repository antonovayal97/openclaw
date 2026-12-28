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
    miniapp_init_data_max_age_seconds: int = 86400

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
    # Per-user data lives under ``<workspace>/users/<uuid>/``.
    openclaw_workspace_dir: str = "/home/clawsaas/.openclaw/workspace"
    # Persistent storage for chat attachments (images, files, videos) shown in
    # the Mini App history. Empty means ``<openclaw_workspace_dir>/chat-media``,
    # which is already mounted into the backend/bot containers and included in
    # backups. Files are served through signed URLs, not stored in the DB.
    chat_media_dir: str = ""
    # OpenClaw state directory (contains openclaw.json, agents/, workspace/).
    # Mounted read-write into the backend container so it can provision one
    # isolated OpenClaw agent per user (see services/agent_provisioner.py).
    openclaw_state_dir: str = "/home/clawsaas/.openclaw"
    # Explicit config path; empty means ``<openclaw_state_dir>/openclaw.json``.
    openclaw_config_path: str = ""
    # One OpenClaw agent per user (own workspace, agentDir and sessions).
    # When the state dir is not accessible the service falls back to the
    # default agent while still scoping files to the user's workspace.
    openclaw_per_user_agents: bool = True
    # Optional per-agent sandbox (requires a configured OpenClaw sandbox
    # backend). Off by default; enable for a hard filesystem boundary.
    openclaw_agent_sandbox: bool = False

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

    # --- OCR (scanned PDFs) ---
    # Any OpenAI-compatible chat-completions endpoint with vision support
    # (OpenRouter by default, reusing the OpenRouter key). Empty OCR_API_KEY
    # disables OCR: scanned PDFs without a text layer are reported as
    # unsupported instead of failing silently.
    ocr_api_key: str = ""
    ocr_api_url: str = "https://openrouter.ai/api/v1/chat/completions"
    ocr_model: str = "openai/gpt-4o-mini"
    ocr_timeout_seconds: float = 120.0
    ocr_max_pages: int = 10

    # --- Image generation fallback (OpenRouter Images API) ---
    # Used when OpenClaw's built-in image_generate tool is unavailable in the
    # agent session (tool hidden by policy/config, or async inside chat).
    # Empty value falls back to VIDEO_API_KEY / OCR_API_KEY / STT_API_KEY —
    # install.sh fills all of them with the same OpenRouter key.
    image_api_key: str = ""
    image_api_url: str = "https://openrouter.ai/api/v1/images"
    image_model: str = "google/gemini-3.1-flash-image"
    image_aspect_ratio: str = ""
    image_resolution: str = ""
    image_timeout_seconds: float = 180.0

    # --- Video generation (OpenRouter Videos API) ---
    # Asynchronous submit-poll-download API (POST /api/v1/videos). Empty
    # VIDEO_API_KEY disables video generation: the bot reports it as
    # unavailable instead of failing silently. Defaults target
    # heygen/heygen-video-1 (5-30 s, 480p/768p/1080p/2K, 16:9 etc.).
    video_api_key: str = ""
    video_api_url: str = "https://openrouter.ai/api/v1/videos"
    video_model: str = "heygen/heygen-video-1"
    video_resolution: str = "768p"
    video_aspect_ratio: str = "16:9"
    video_duration: int = 5
    # Allowed clip length range (seconds). Requests outside it are rejected and
    # the default duration is clamped into it, so a misconfigured
    # VIDEO_DURATION cannot produce unexpectedly short or long (and expensive)
    # videos. heygen/heygen-video-1 supports durations 5-30 s, so the minimum
    # must stay at 5 or the API rejects the request with HTTP 400.
    video_min_duration: int = 5
    video_max_duration: int = 10
    # Per-request HTTP timeout (submit/poll/download).
    video_timeout_seconds: float = 120.0
    # Delay between status polls and overall polling budget.
    video_poll_interval_seconds: float = 15.0
    video_max_poll_seconds: float = 900.0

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

    # --- Scheduler: reminders, expiry notices, digests ---
    scheduler_enabled: bool = True
    scheduler_interval_seconds: int = 30
    # Days before subscription expiry to send a reminder (0 disables).
    subscription_reminder_days: int = 3
    # Notify about an expired subscription only if it expired within this
    # many days (avoids a flood of old notices after enabling the feature).
    expired_notice_window_days: int = 7
    # Global default for digests; the admin panel can override it via
    # SystemSetting (digest_enabled).
    digest_enabled: bool = True
    reminder_max_per_user: int = 50
    reminder_retention_days: int = 30
    task_max_per_user: int = 200
    task_retention_days: int = 30

    # --- Personal knowledge base ---
    knowledge_max_items_per_user: int = 500
    # Maximum context handed to the AI when answering from the knowledge base.
    knowledge_context_max_chars: int = 6000
    knowledge_context_max_chunks: int = 5

    # --- Deployment metadata ---
    domain: str = "example.com"
    admin_email: str = "admin@example.com"
    project_name: str = "clawsaas"

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def openclaw_config_file(self) -> str:
        if self.openclaw_config_path:
            return self.openclaw_config_path
        return f"{self.openclaw_state_dir.rstrip('/')}/openclaw.json"

    @property
    def chat_media_path(self) -> str:
        if self.chat_media_dir:
            return self.chat_media_dir
        return f"{self.openclaw_workspace_dir.rstrip('/')}/chat-media"


@lru_cache
def get_settings() -> Settings:
    return Settings()