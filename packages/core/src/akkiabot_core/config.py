"""Typed application settings loaded from environment variables and ``.env``.

Each group maps to an environment-variable prefix: ``TELEGRAM_BOT_TOKEN`` sets
``settings.telegram.bot_token``, ``DB_URL`` sets ``settings.db.url`` and so on
(the first ``_`` separates the group from the field). Missing required values
raise :class:`pydantic.ValidationError` at load time, so the process fails at
startup instead of on first use.

Secrets are :class:`pydantic.SecretStr` (or URLs whose password is hidden) so
they never show up in ``repr``. The logging layer does not redact anything, so
callers must log :meth:`Settings.redacted` / ``safe_url`` instead of raw values.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url

_SETTINGS_CONFIG = SettingsConfigDict(
    env_file=".env",
    env_file_encoding="utf-8",
    env_nested_delimiter="_",
    env_nested_max_split=1,
    extra="ignore",
    case_sensitive=False,
    # Validation errors must never echo secrets (DB URL passwords, tokens).
    hide_input_in_errors=True,
)


_WEBHOOK_SECRET = re.compile(r"[A-Za-z0-9_-]{1,256}")

# Supported (backend, async driver) pairs; validated together.
_SUPPORTED_DB_DRIVERS = frozenset({("postgresql", "asyncpg"), ("sqlite", "aiosqlite")})


class _Group(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    @model_validator(mode="before")
    @classmethod
    def _blank_is_unset(cls, data: Any) -> Any:
        # `FOO=` in .env means "not configured", not "empty string".
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if v != ""}  # pyright: ignore[reportUnknownVariableType]
        return data


class TelegramSettings(_Group):
    bot_token: SecretStr
    """Bot API token from @BotFather. Required."""
    mode: Literal["polling", "webhook"] = "polling"
    """How updates are received. ``webhook`` needs ``webhook_url`` and ``webhook_secret``."""
    webhook_url: AnyHttpUrl | None = None
    """Public base URL of the API, e.g. ``https://bot-api.akkia.moe``; the bot
    registers ``<webhook_url>/telegram/webhook`` with Telegram."""
    webhook_secret: SecretStr | None = None
    """Sent back by Telegram in ``X-Telegram-Bot-Api-Secret-Token``
    (1-256 chars of ``A-Z a-z 0-9 _ -``)."""

    message_log_retention_days: int = Field(default=30, ge=1)
    """``message_log`` rows older than this are removed by a periodic job."""
    message_log_cleanup_interval: int = Field(default=3600, ge=60)
    """Seconds between two retention cleanup runs."""
    start_payload_ttl: int = Field(default=600, gt=0)
    """Default lifetime (seconds) of a one-time ``/start`` deep-link payload."""
    test_environment: bool = False
    """Use Telegram's separate test environment (``/bot<token>/test/`` Bot API
    endpoints). Test tokens come from the test-environment BotFather and do
    not work in production, and vice versa: there is no fallback."""

    @field_validator("webhook_secret")
    @classmethod
    def _check_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not _WEBHOOK_SECRET.fullmatch(value.get_secret_value()):
            raise ValueError("webhook_secret 只能包含 A-Z a-z 0-9 _ -，长度 1-256")
        return value

    @model_validator(mode="after")
    def _webhook_complete(self) -> TelegramSettings:
        if self.mode == "webhook" and (self.webhook_url is None or self.webhook_secret is None):
            raise ValueError(
                "webhook 模式需要同时配置 TELEGRAM_WEBHOOK_URL 与 TELEGRAM_WEBHOOK_SECRET"
            )
        return self


class ServerSettings(_Group):
    # ``SERVER_*`` is a common prefix outside this app (``SERVER_SOFTWARE``,
    # ``SERVER_NAME``…), so unknown keys are ignored instead of failing startup.
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    host: str = "0.0.0.0"  # noqa: S104 - the API is meant to be reachable (behind the tunnel)
    port: int = Field(default=8000, ge=1, le=65535)


class DatabaseSettings(_Group):
    url: str = Field(repr=False)
    """SQLAlchemy async URL, e.g. ``postgresql+asyncpg://...`` or
    ``sqlite+aiosqlite:///./data/akkiabot.db``. Required."""
    echo: bool = False

    @field_validator("url")
    @classmethod
    def _check_async_driver(cls, value: str) -> str:
        url = make_url(value)
        if (url.get_backend_name(), url.get_driver_name()) not in _SUPPORTED_DB_DRIVERS:
            raise ValueError("仅支持 postgresql+asyncpg:// 或 sqlite+aiosqlite://")
        return value

    @property
    def safe_url(self) -> str:
        """The URL with its password replaced by ``***``."""
        return make_url(self.url).render_as_string(hide_password=True)


class RedisSettings(_Group):
    url: SecretStr | None = None
    """Redis URL. When empty an in-process cache is used instead."""


_OMIT_WORDS = frozenset({"none", "omit"})


class LlmSettings(_Group):
    base_url: AnyHttpUrl | None = None
    api_key: SecretStr | None = None
    model: str | None = None
    temperature: float | None = Field(default=0.0, ge=0.0, le=2.0)
    """Sampling temperature sent with every request. ``none`` / ``omit`` leave
    the parameter out (models that only accept their default value); an empty
    value keeps the default ``0``."""

    @field_validator("temperature", mode="before")
    @classmethod
    def _omit_temperature(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip().lower() in _OMIT_WORDS:
            return None
        return value


class DecisionsApiSettings(_Group):
    """Decisions API endpoint used when ``ANTISPAM_BACKEND=decisions``."""

    url: AnyHttpUrl | None = None
    """Full URL of the ``decisions`` endpoint: Google Cloud
    (``…/v1beta1/projects/<project>/locations/global/decisions``) or a gateway
    that proxies the same request shape."""
    api_key: SecretStr | None = None
    """Sent as ``Authorization: Bearer``: the gateway token, or a Google Cloud
    OAuth access token (short-lived, so direct use suits evaluations)."""
    model: str = "gemini-decision-2"
    spam_threshold: float = Field(default=0.5, gt=0, le=1)
    """Minimum ``P(spam) = 1 - P(none)`` for a spam verdict."""
    max_retries: int = Field(default=1, ge=0, le=3)
    """Extra attempts after a 429 / 5xx, within ``ANTISPAM_TIMEOUT``."""
    user_project: str | None = None
    """Optional ``X-Goog-User-Project`` header (quota / billing project)."""


class AntispamSettings(_Group):
    """Group message spam detection and ``/spam`` reports (LLM from ``LLM_*``)."""

    backend: Literal["openai", "decisions"] = "openai"
    """``openai``: OpenAI-compatible ``chat/completions`` (``LLM_*``);
    ``decisions``: a Decisions API endpoint (``DECISIONS_*``)."""
    timeout: float = Field(default=45.0, gt=0)
    """Overall budget (seconds) of one classification; on timeout the message passes."""
    structured_output: Literal["auto", "json_schema", "off"] = "auto"
    """``auto``: JSON structured output, falling back to 0/1 answers when the
    endpoint rejects it; ``json_schema``: never fall back; ``off``: 0/1 only."""
    prompt_file: Path | None = None
    """UTF-8 file replacing the built-in base prompt (output format is appended)."""
    prompt_version: str | None = None
    """Version label of ``prompt_file`` (default: ``custom-<hash>``)."""
    exempt_message_count: int = Field(default=3, ge=0)
    """Members with more than this many recorded messages are not checked."""
    purge_delay: float = Field(default=5.0, ge=0)
    """Seconds to wait before deleting a spammer's logged history."""
    notice_ttl: int = Field(default=60, ge=1)
    """Seconds before the "spam removed" notice deletes itself."""
    report_rate_limit: int = Field(default=3, gt=0)
    """``/spam`` reports by ordinary members allowed per user within ``report_rate_window``."""
    report_rate_window: int = Field(default=300, gt=0)
    custom_emoji_min_count: int = Field(default=5, ge=1)
    """Messages with at least this many custom emoji (and ``custom_emoji_min_ratio``)
    get their sticker sets looked up and passed to the classifier."""
    custom_emoji_min_ratio: float = Field(default=0.5, ge=0, le=1)
    """Minimum share of the visible characters covered by custom emoji."""
    custom_emoji_cache_ttl: int = Field(default=7 * 24 * 3600, gt=0)
    """Seconds custom emoji → sticker set and set titles stay cached."""


class LangfuseSettings(_Group):
    """LLM tracing. Disabled unless both keys are set."""

    public_key: SecretStr | None = None
    secret_key: SecretStr | None = None
    host: AnyHttpUrl | None = None
    """Langfuse base URL; empty = Langfuse Cloud (EU)."""

    @property
    def enabled(self) -> bool:
        return self.public_key is not None and self.secret_key is not None


class WhoisSettings(_Group):
    """``/ip`` lookups (ipinfo → ip-api)."""

    ipinfo_token: SecretStr | None = None
    """ipinfo.io token. Without it only ip-api is used."""
    timeout: float = Field(default=5.0, gt=0)
    """Per-request timeout (seconds) for whois providers."""
    cache_ttl: int = Field(default=3600, gt=0)
    """Seconds a successful lookup is cached in process."""
    cache_size: int = Field(default=1024, gt=0)
    rate_limit: int = Field(default=5, gt=0)
    """``/ip`` lookups allowed per user within ``rate_window`` seconds."""
    rate_window: int = Field(default=60, gt=0)


class TurnstileSettings(_Group):
    """Cloudflare Turnstile server-side validation (captcha)."""

    secret_key: SecretStr | None = None
    """Turnstile secret key. Without it ``/api/v1/captcha/verify`` answers 503."""
    verify_url: AnyHttpUrl = AnyHttpUrl("https://challenges.cloudflare.com/turnstile/v0/siteverify")
    timeout: float = Field(default=10.0, gt=0)
    """Per-request timeout (seconds) of the siteverify call."""


class WebAppSettings(_Group):
    url: AnyHttpUrl | None = None
    """Public URL of the Mini App, e.g. ``https://bot.akkia.moe``."""
    init_data_max_age: int = Field(default=3600, gt=0)
    """Seconds an initData payload stays valid after ``auth_date``."""
    captcha_timeout: int = Field(default=300, ge=30)
    """Seconds a new member has to pass the join captcha; afterwards the
    challenge times out and the member stays muted."""


class CorsSettings(_Group):
    allow_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)
    """Comma-separated list of allowed origins."""

    @field_validator("allow_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value


class ObservabilitySettings(_Group):
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "console"] = "json"
    sentry_dsn: SecretStr | None = None
    """Leave empty to disable Sentry entirely (no SDK init, no network)."""
    sentry_environment: str = "development"
    sentry_traces_sample_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    metrics_enabled: bool = True
    metrics_host: str = "127.0.0.1"
    """Bind address of the separate ``/metrics`` listener. Keep it on a private
    interface; it must never be routed through the public tunnel."""
    metrics_port: int = Field(default=9464, ge=0, le=65535)

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_level(cls, value: Any) -> Any:
        return value.upper() if isinstance(value, str) else value


class Settings(BaseSettings):
    """Full application settings."""

    model_config = _SETTINGS_CONFIG

    telegram: TelegramSettings
    db: DatabaseSettings
    server: ServerSettings = Field(default_factory=ServerSettings)
    redis: RedisSettings = Field(default_factory=RedisSettings)
    llm: LlmSettings = Field(default_factory=LlmSettings)
    antispam: AntispamSettings = Field(default_factory=AntispamSettings)
    decisions: DecisionsApiSettings = Field(default_factory=DecisionsApiSettings)
    langfuse: LangfuseSettings = Field(default_factory=LangfuseSettings)
    whois: WhoisSettings = Field(default_factory=WhoisSettings)
    turnstile: TurnstileSettings = Field(default_factory=TurnstileSettings)
    webapp: WebAppSettings = Field(default_factory=WebAppSettings)
    cors: CorsSettings = Field(default_factory=CorsSettings)
    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)

    def redacted(self) -> dict[str, Any]:
        """A JSON-safe dump with secrets masked, suitable for logging."""
        data = self.model_dump(mode="json")
        data["db"]["url"] = self.db.safe_url
        return data

    def secret_values(self) -> tuple[str, ...]:
        """Every configured secret (:class:`SecretStr` values and the database
        password), for scrubbing error reports."""
        found = _secret_values(self)
        if password := make_url(self.db.url).password:
            found.append(str(password))
        return tuple(found)


def _secret_values(model: BaseModel) -> list[str]:
    found: list[str] = []
    for name in type(model).model_fields:
        value = getattr(model, name)
        if isinstance(value, SecretStr):
            if secret := value.get_secret_value():
                found.append(secret)
        elif isinstance(value, BaseModel):
            found.extend(_secret_values(value))
    return found


class _DatabaseOnly(BaseSettings):
    model_config = _SETTINGS_CONFIG
    db: DatabaseSettings


class _ObservabilityOnly(BaseSettings):
    model_config = _SETTINGS_CONFIG
    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)


def load_settings(**overrides: Any) -> Settings:
    """Load and validate the full settings; raises on missing required values."""
    return Settings(**overrides)


def load_database_settings() -> DatabaseSettings:
    """Load only ``DB_*`` (used by ``akkiabot migrate``, which needs no bot token)."""
    return _DatabaseOnly().db  # pyright: ignore[reportCallIssue]


def load_observability_settings() -> ObservabilitySettings:
    return _ObservabilityOnly().observability


__all__ = [
    "AntispamSettings",
    "CorsSettings",
    "DatabaseSettings",
    "DecisionsApiSettings",
    "LangfuseSettings",
    "LlmSettings",
    "ObservabilitySettings",
    "RedisSettings",
    "ServerSettings",
    "Settings",
    "TelegramSettings",
    "TurnstileSettings",
    "WebAppSettings",
    "WhoisSettings",
    "load_database_settings",
    "load_observability_settings",
    "load_settings",
]
