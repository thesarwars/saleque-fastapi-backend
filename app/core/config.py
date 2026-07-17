from functools import lru_cache
from typing import Any, Literal
from urllib.parse import quote_plus

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["local", "dev", "staging", "prod"] = "local"
    log_level: str = "INFO"

    postgres_user: str = Field(default="saleque", alias="POSTGRES_USER")
    postgres_password: str = Field(default="saleque", alias="POSTGRES_PASSWORD")
    postgres_host: str = Field(default="localhost", alias="POSTGRES_HOST")
    postgres_port: int = Field(default=5432, alias="POSTGRES_PORT")
    postgres_db: str = Field(default="saleque", alias="POSTGRES_DB")
    database_driver: str = Field(default="postgresql+asyncpg", alias="DATABASE_DRIVER")
    database_url: str = Field(default="", alias="DATABASE_URL")

    @model_validator(mode="before")
    @classmethod
    def assemble_database_url(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data

        # Only DATABASE_URL env overrides assembly (not the field default).
        explicit = data.get("DATABASE_URL")
        if explicit and str(explicit).strip():
            data["database_url"] = explicit
            data["DATABASE_URL"] = explicit
            return data

        user = data.get("POSTGRES_USER") or data.get("postgres_user") or "saleque"
        password = data.get("POSTGRES_PASSWORD") or data.get("postgres_password") or "saleque"
        host = data.get("POSTGRES_HOST") or data.get("postgres_host") or "localhost"
        port = data.get("POSTGRES_PORT") or data.get("postgres_port") or 5432
        db = data.get("POSTGRES_DB") or data.get("postgres_db") or "saleque"
        driver = data.get("DATABASE_DRIVER") or data.get("database_driver") or "postgresql+asyncpg"

        url = f"{driver}://{quote_plus(str(user))}:{quote_plus(str(password))}@{host}:{port}/{db}"
        data["database_url"] = url
        data["DATABASE_URL"] = url
        return data

    redis_url: str = Field(default="redis://localhost:6379/0", alias="REDIS_URL")

    cors_origins: list[str] = Field(default=["http://localhost:3000"], alias="CORS_ORIGINS")

    git_sha: str = Field(default="dev", alias="GIT_SHA")
    build_time: str | None = Field(default=None, alias="BUILD_TIME")

    jwt_secret: str = Field(default="dev-jwt-secret-change-in-production", alias="JWT_SECRET")
    jwt_algorithm: str = Field(default="HS256", alias="JWT_ALGORITHM")
    access_token_ttl_minutes: int = Field(default=15, alias="ACCESS_TOKEN_TTL_MINUTES")
    refresh_token_ttl_days: int = Field(default=30, alias="REFRESH_TOKEN_TTL_DAYS")

    token_encryption_key: str = Field(
        default="dev-fernet-key-replace-with-44-char-base64",
        alias="TOKEN_ENCRYPTION_KEY",
    )

    google_oauth_client_id: str = Field(default="", alias="GOOGLE_OAUTH_CLIENT_ID")
    google_oauth_client_secret: str = Field(default="", alias="GOOGLE_OAUTH_CLIENT_SECRET")
    google_oauth_redirect_uri: str = Field(
        default="http://localhost:8000/api/internal/auth/oauth/google/callback",
        alias="GOOGLE_OAUTH_REDIRECT_URI",
    )

    # Google Calendar sync (EPIC-19, STORY-072) — reuses google_oauth_client_id/
    # secret above; only the redirect URI is distinct (separate callback route).
    google_calendar_redirect_uri: str = Field(
        default="http://localhost:8000/api/internal/calendar/google/callback",
        alias="GOOGLE_CALENDAR_REDIRECT_URI",
    )
    # T10 — inbound sync behavior: a Google-side event deletion marks the
    # mapped task complete by default (STORY-072 AC: "configurable"). Flip to
    # False to retire the mapping without touching the task.
    google_calendar_inbound_delete_completes_task: bool = Field(
        default=True, alias="GOOGLE_CALENDAR_INBOUND_DELETE_COMPLETES_TASK"
    )
    # T10 — push watch-channel webhooks (inbound transport alternative to
    # polling) are env-gated OFF; the webhook endpoint itself is deferred
    # (needs public HTTPS). Polling (poll_inbound) is the default/only active
    # inbound transport today regardless of this flag's value.
    google_calendar_push_enabled: bool = Field(default=False, alias="GOOGLE_CALENDAR_PUSH_ENABLED")

    # Slack integration (EPIC-24)
    slack_client_id: str = Field(default="", alias="SLACK_CLIENT_ID")
    slack_client_secret: str = Field(default="", alias="SLACK_CLIENT_SECRET")
    slack_signing_secret: str = Field(default="", alias="SLACK_SIGNING_SECRET")
    slack_oauth_redirect_uri: str = Field(default="", alias="SLACK_OAUTH_REDIRECT_URI")

    email_from_address: str = Field(default="noreply@saleque.local", alias="EMAIL_FROM")
    resend_api_key: str | None = Field(default=None, alias="RESEND_API_KEY")
    smtp_host: str = Field(default="localhost", alias="SMTP_HOST")

    @field_validator("resend_api_key", mode="before")
    @classmethod
    def empty_resend_key_is_none(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return value

    smtp_port: int = Field(default=1025, alias="SMTP_PORT")
    frontend_url: str = Field(default="http://localhost:3000", alias="FRONTEND_URL")

    cookie_secure: bool = Field(default=False, alias="COOKIE_SECURE")
    webhook_secret: str = Field(default="dev-webhook-secret", alias="WEBHOOK_SECRET")

    # Stripe billing (EPIC-15)
    stripe_secret_key: str = Field(default="sk_test_dev", alias="STRIPE_SECRET_KEY")
    stripe_publishable_key: str = Field(default="pk_test_dev", alias="STRIPE_PUBLISHABLE_KEY")
    stripe_webhook_secret: str = Field(default="whsec_dev", alias="STRIPE_WEBHOOK_SECRET")
    stripe_price_silver_monthly: str = Field(
        default="price_dev_silver_monthly", alias="STRIPE_PRICE_SILVER_MONTHLY"
    )
    stripe_price_silver_yearly: str = Field(
        default="price_dev_silver_yearly", alias="STRIPE_PRICE_SILVER_YEARLY"
    )
    stripe_price_gold_monthly: str = Field(
        default="price_dev_gold_monthly", alias="STRIPE_PRICE_GOLD_MONTHLY"
    )
    stripe_price_gold_yearly: str = Field(
        default="price_dev_gold_yearly", alias="STRIPE_PRICE_GOLD_YEARLY"
    )
    # Plan price catalog (STORY-058) — integer cents, keyed by (plan_id, cycle)
    # in SubscriptionService._build_plan_catalog. Free is hardcoded at 0 cents
    # (not a config field).
    # mirrors the configured Stripe price (unit_amount)
    plan_price_silver_monthly_cents: int = Field(
        default=1900, alias="PLAN_PRICE_SILVER_MONTHLY_CENTS"
    )
    # mirrors the configured Stripe price (unit_amount)
    plan_price_silver_yearly_cents: int = Field(
        default=19000, alias="PLAN_PRICE_SILVER_YEARLY_CENTS"
    )
    # mirrors the configured Stripe price (unit_amount)
    plan_price_gold_monthly_cents: int = Field(
        default=4900, alias="PLAN_PRICE_GOLD_MONTHLY_CENTS"
    )
    # mirrors the configured Stripe price (unit_amount)
    plan_price_gold_yearly_cents: int = Field(
        default=49000, alias="PLAN_PRICE_GOLD_YEARLY_CENTS"
    )

    # Credit packs (STORY-057) — one-off Stripe Checkout purchases, pack size
    # == credit count (100 / 500 / 1000).
    stripe_price_pack_100: str = Field(default="price_dev_pack_100", alias="STRIPE_PRICE_PACK_100")
    stripe_price_pack_500: str = Field(default="price_dev_pack_500", alias="STRIPE_PRICE_PACK_500")
    stripe_price_pack_1000: str = Field(
        default="price_dev_pack_1000", alias="STRIPE_PRICE_PACK_1000"
    )
    # mirrors the configured Stripe price (unit_amount)
    pack_price_100_cents: int = Field(default=1000, alias="PACK_PRICE_100_CENTS")
    # mirrors the configured Stripe price (unit_amount)
    pack_price_500_cents: int = Field(default=4500, alias="PACK_PRICE_500_CENTS")
    # mirrors the configured Stripe price (unit_amount)
    pack_price_1000_cents: int = Field(default=8000, alias="PACK_PRICE_1000_CENTS")

    # AI credits (STORY-057)
    credit_monthly_free_total: int = Field(default=600, alias="CREDIT_MONTHLY_FREE_TOTAL")
    credit_low_threshold_pct: int = Field(default=80, alias="CREDIT_LOW_THRESHOLD_PCT")

    # Attachment storage
    storage_backend: str = Field(default="local", alias="STORAGE_BACKEND")
    attachment_storage_dir: str = Field(
        default="/tmp/saleque_attachments", alias="ATTACHMENT_STORAGE_DIR"
    )
    attachment_max_bytes: int = Field(default=25 * 1024 * 1024, alias="ATTACHMENT_MAX_BYTES")
    # Per-workspace total storage quota — the FREE-tier default / fallback.
    # Billing plans (EPIC-15) override this per org via the
    # plan_storage_quota_*_bytes settings below (see
    # Settings.storage_quota_bytes_for_plan); this value is what free-tier and
    # unknown-plan orgs get.
    workspace_storage_quota_bytes: int = Field(
        default=100 * 1024 * 1024, alias="WORKSPACE_STORAGE_QUOTA_BYTES"
    )
    # Billing-tier attachment storage quotas (EPIC-15). Keyed by
    # organizations.plan_id; free/unknown falls back to
    # workspace_storage_quota_bytes above.
    plan_storage_quota_silver_bytes: int = Field(
        default=5 * 1024**3, alias="PLAN_STORAGE_QUOTA_SILVER_BYTES"
    )
    plan_storage_quota_gold_bytes: int = Field(
        default=50 * 1024**3, alias="PLAN_STORAGE_QUOTA_GOLD_BYTES"
    )
    attachment_orphan_ttl_hours: int = Field(default=24, alias="ATTACHMENT_ORPHAN_TTL_HOURS")
    attachment_allowed_mime: list[str] = Field(
        default=[
            "image/jpeg",
            "image/png",
            "image/gif",
            "image/webp",
            "image/svg+xml",
            "application/pdf",
            "application/msword",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.ms-excel",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.ms-powerpoint",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "text/plain",
            "text/csv",
            "text/markdown",
            "application/zip",
            "application/x-zip-compressed",
            "video/mp4",
            "video/quicktime",
            "audio/mpeg",
            "audio/wav",
        ],
        alias="ATTACHMENT_ALLOWED_MIME",
    )

    # Twilio SMS
    twilio_account_sid: str | None = Field(default=None, alias="TWILIO_ACCOUNT_SID")
    twilio_auth_token: str | None = Field(default=None, alias="TWILIO_AUTH_TOKEN")
    twilio_from_number: str | None = Field(default=None, alias="TWILIO_FROM_NUMBER")

    # Task timer watchdog — auto-stop timers running longer than this threshold.
    timer_watchdog_max_hours: int = Field(default=12, alias="TIMER_WATCHDOG_MAX_HOURS")

    # EPIC-28 / STORY-081 (T11) — inbound mail sync poll cadence. Documents the
    # intended per-account sweep interval; the actual Celery beat schedule
    # (app/workers/schedules.py's "mail-sync-inbound-every-3-minutes" entry)
    # uses a FIXED crontab read once at beat startup — changing this value
    # requires a Celery beat restart to take effect.
    mail_sync_interval_minutes: int = Field(default=3, alias="MAIL_SYNC_INTERVAL_MINUTES")

    # Inbound email rate-limiting and spam protection (T19).
    # Per-from-address burst window: max N messages per W seconds.
    inbound_rate_limit_max: int = Field(default=20, alias="INBOUND_RATE_LIMIT_MAX")
    inbound_rate_limit_window_seconds: int = Field(
        default=60, alias="INBOUND_RATE_LIMIT_WINDOW_SECONDS"
    )
    # Longer-window spam threshold: if a from-address sends more than this many
    # messages in the spam_window (tracked separately in Redis), auto-disable.
    inbound_spam_threshold: int = Field(default=100, alias="INBOUND_SPAM_THRESHOLD")
    inbound_spam_window_seconds: int = Field(default=3600, alias="INBOUND_SPAM_WINDOW_SECONDS")

    # Domain used to derive workspace forwarding addresses (T20).
    inbound_email_domain: str = Field(default="in.saleque.app", alias="INBOUND_EMAIL_DOMAIN")

    # S3 / object storage (used when storage_backend == "s3"; LocalStack-compatible).
    # Defaults are LocalStack-friendly: dummy creds + path-style addressing.
    s3_bucket: str = Field(default="saleque-attachments", alias="S3_BUCKET")
    s3_region: str = Field(default="us-east-1", alias="AWS_DEFAULT_REGION")
    # Set to e.g. http://localstack:4566 for LocalStack; leave None for real AWS.
    s3_endpoint_url: str | None = Field(default=None, alias="S3_ENDPOINT_URL")
    # Endpoint the BROWSER uses for presigned URLs. For LocalStack this is the
    # host-published address (http://localhost:4566) — NOT the in-container
    # `localstack:4566`. Leave None for real AWS (uses the default public host).
    s3_public_endpoint_url: str | None = Field(default=None, alias="S3_PUBLIC_ENDPOINT_URL")
    s3_presign_expiry_seconds: int = Field(default=3600, alias="S3_PRESIGN_EXPIRY_SECONDS")
    s3_use_path_style: bool = Field(default=True, alias="S3_USE_PATH_STYLE")
    aws_access_key_id: str = Field(default="test", alias="AWS_ACCESS_KEY_ID")
    aws_secret_access_key: str = Field(default="test", alias="AWS_SECRET_ACCESS_KEY")

    # EPIC-26 realtime
    realtime_ticket_ttl_seconds: int = Field(default=30, alias="REALTIME_TICKET_TTL_SECONDS")
    realtime_rate_limit_per_sec: int = Field(default=100, alias="REALTIME_RATE_LIMIT_PER_SEC")
    presence_ttl_seconds: int = Field(default=60, alias="PRESENCE_TTL_SECONDS")

    # EPIC-26 Web Push (VAPID) — keys are held in a secrets manager in prod.
    # vapid_private_key: base64url raw EC P-256 scalar (py_vapid `from_raw` form).
    # vapid_public_key:  base64url uncompressed EC point (browser applicationServerKey).
    vapid_private_key: str = Field(default="", alias="VAPID_PRIVATE_KEY")
    vapid_public_key: str = Field(default="", alias="VAPID_PUBLIC_KEY")
    vapid_subject: str = Field(default="mailto:notifications@saleque.app", alias="VAPID_SUBJECT")

    @property
    def push_enabled(self) -> bool:
        """Web Push is available only when both VAPID keys are configured."""
        return bool(self.vapid_private_key and self.vapid_public_key)

    @property
    def slack_enabled(self) -> bool:
        """Slack integration is available only when client_id and client_secret are configured."""
        return bool(self.slack_client_id and self.slack_client_secret)

    @property
    def google_calendar_enabled(self) -> bool:
        """Google Calendar sync is available only when the OAuth client id/secret
        (shared with login) and the calendar-specific redirect URI are all
        configured. Routes/services degrade to 422 when this is False."""
        return bool(
            self.google_oauth_client_id
            and self.google_oauth_client_secret
            and self.google_calendar_redirect_uri
        )

    def storage_quota_bytes_for_plan(self, plan_id: str | None) -> int:
        """Total attachment-storage bytes allowed for an org on the given plan.

        free/unknown -> the free-tier default (workspace_storage_quota_bytes).
        """
        if plan_id == "silver":
            return self.plan_storage_quota_silver_bytes
        if plan_id == "gold":
            return self.plan_storage_quota_gold_bytes
        return self.workspace_storage_quota_bytes


@lru_cache
def get_settings() -> Settings:
    return Settings()
