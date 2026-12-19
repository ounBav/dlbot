import os
from functools import lru_cache
from urllib.parse import urlsplit

from pydantic_settings import BaseSettings, SettingsConfigDict


# Load .env only in development (not present in Docker image)
_env_file = ".env" if os.path.exists(".env") else None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_env_file,
        extra="ignore",
        case_sensitive=False,
    )

    bot_token: str
    # Telegram long polling: seconds Telegram holds each getUpdates call open (0 = short polling).
    poll_timeout: int = 25
    # Optional self-ping of RENDER_EXTERNAL_URL/health (Render sets that var). Off by default: it
    # only keeps an instance awake that is already awake; an external pinger is still needed.
    keepalive_self_ping: bool = False
    keepalive_interval_sec: int = 600
    render_external_url: str = ""
    admin_ids: str = ""
    terms_url: str = ""

    max_upload_mb: int = 50
    rate_per_minute: int = 5
    # Downloads per user per UTC day. 0 = unlimited (default). Counted either way (/status, stats).
    daily_download_limit: int = 0
    worker_concurrency: int = 2
    max_job_attempts: int = 3
    # Per-job download folders live here and are deleted right after the file is sent.
    # Relative paths resolve against the working directory (/app in Docker -> /app/tmp).
    temp_dir: str = "tmp"

    # Telegram Mini App (apps/miniapp). Empty MINIAPP_URL = Mini App disabled (no menu button).
    miniapp_url: str = ""
    miniapp_auth_max_age: int = 86400       # reject initData older than this (seconds)
    cors_origins: str = ""                   # extra comma-separated origins, e.g. local Vite dev
    # "Save to device": finished files are kept under an unguessable link for this long, then deleted.
    file_ttl_min: int = 15
    # Preview (/api/info) limit per user, sliding window of 60 s. Downloads use RATE_PER_MINUTE/DAY.
    info_rate_per_minute: int = 20
    # Longest video accepted, in seconds. 0 = no limit (open question Q4 in CLAUDE.md).
    max_duration_sec: int = 0

    # Mini App "TikTok profile" tab (app/profiles.py). "All" lists at most PROFILE_MAX_VIDEOS.
    profile_max_videos: int = 500
    # Most videos one bulk job may hold (also capped by PROFILE_MAX_VIDEOS). "Select all" picks the
    # whole listing. They are not queued at once: see BATCH_SIZE / BATCH_CONCURRENCY.
    profile_max_send: int = 500
    # Bulk job queue (app/batches.py): the selection is split into batches of BATCH_SIZE videos.
    # Batch N+1 starts only when every video of batch N is final. Inside a batch at most
    # BATCH_CONCURRENCY videos are in the worker queue at once (real parallelism is also capped by
    # WORKER_CONCURRENCY, which bounds RAM and temp disk).
    batch_size: int = 10
    batch_concurrency: int = 2
    # Edit the bulk progress message at most this often (seconds); batch boundaries always edit.
    bulk_progress_edit_sec: int = 5
    # Durable bulk-job state (app/jobstore.py), e.g. a Neon Postgres URL. Empty = memory only:
    # a restart then forgets running bulk jobs.
    database_url: str = ""
    # Telegram send throttle: minimum seconds between messages/files to the same chat, and the
    # longest 429 retry_after the client waits out itself (longer ones fail the call).
    tg_send_interval_sec: float = 1.0
    tg_max_retry_after: int = 60
    profile_scan_ttl_min: int = 15
    profile_scan_rate_per_minute: int = 3
    profile_scan_attempts: int = 2

    # dlbot-web-service (separate Nuxt app, browser-facing, Telegram Login Widget auth instead of
    # initData). Empty secret = that login route refuses requests (501); the Mini App is unaffected.
    web_service_jwt_secret: str = ""
    web_session_ttl_days: int = 7

    # Douyin (app/douyin.py): path to a Netscape-format cookie file holding a fresh, NOT logged-in
    # Douyin session (s_v_web_id). yt-dlp's Douyin extractor is refused (E-BLOCKED) without one.
    # Empty = no cookies. Read-only: each yt-dlp call works on its own private temporary copy.
    # Owner decision, 2026-12-19. Never commit the file; on Render use a Secret File.
    douyin_cookies_file: str = ""

    @property
    def admin_id_set(self) -> set[int]:
        return {int(x) for x in self.admin_ids.split(",") if x.strip().isdigit()}

    @property
    def cors_origin_list(self) -> list[str]:
        origins = [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]
        if self.miniapp_url:
            parts = urlsplit(self.miniapp_url)
            origins.append(f"{parts.scheme}://{parts.netloc}")
        return sorted(set(origins))


@lru_cache
def get_settings() -> Settings:
    return Settings()
