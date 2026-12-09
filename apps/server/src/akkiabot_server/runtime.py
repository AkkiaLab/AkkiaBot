"""Process-wide runtime: database, cache, bot and metrics listener.

:class:`Runtime` owns every long-lived resource. The FastAPI lifespan calls
:meth:`Runtime.start` / :meth:`Runtime.stop`, so PTB and uvicorn share one
event loop and shut down together.

In polling mode PTB gives up on ``getUpdates`` for good when Telegram rejects
the token (``InvalidToken``), yet the process and the HTTP API keep running.
The runtime watches the polling task: once it dies, ``/readyz`` reports
``polling: false`` and ``akkiabot serve`` shuts down gracefully with exit
status 1 so the supervisor restarts it — a container healthcheck
alone never restarts anything under ``restart: unless-stopped``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from wsgiref.simple_server import WSGIServer

import httpx
from prometheus_client import start_http_server
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from telegram.ext import Updater
from telegram.request import BaseRequest

from akkiabot_core.cache import Cache, create_cache
from akkiabot_core.config import Settings
from akkiabot_core.db import create_engine, create_session_factory, ping
from akkiabot_core.observability import REGISTRY
from akkiabot_server import __version__, release_name
from akkiabot_server.bot.application import (
    ALLOWED_UPDATES,
    build_application,
    sync_commands,
)
from akkiabot_server.bot.commands import COMMANDS
from akkiabot_server.bot.deps import BotDeps
from akkiabot_server.bot.polling import log_polling_error
from akkiabot_server.bot.registry import CommandRegistry
from akkiabot_server.bot.types import App
from akkiabot_server.services.antispam_guard import AntiSpamGuard
from akkiabot_server.services.background import BackgroundTasks
from akkiabot_server.services.captcha import CaptchaService
from akkiabot_server.services.chat_settings import ChatSettingsService
from akkiabot_server.services.chats import ChatDirectory
from akkiabot_server.services.custom_emoji import CustomEmojiPolicy, CustomEmojiResolver
from akkiabot_server.services.ip_lookup import build_ip_lookup
from akkiabot_server.services.linked_channel import LinkedChannels
from akkiabot_server.services.llm import LlmComponents, build_llm
from akkiabot_server.services.message_log import MessageRecorder
from akkiabot_server.services.moderation import ModerationService
from akkiabot_server.services.rate_limit import RateLimiter
from akkiabot_server.services.start_payload import StartPayloadStore
from akkiabot_server.services.turnstile import HttpTurnstileVerifier, TurnstileVerifier

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/telegram/webhook"

# Bot API URLs embed the bot token (``/bot<token>/getMe``), and some loggers
# print them verbatim: httpx logs every request line at INFO, and PTB's Bot
# logs "Set Bot API URL: …" at DEBUG when constructed. Cap those loggers
# whatever the root level is (callers keep known secrets out of the logs; the
# logging module does no redaction).
_TOKEN_LEAKING_LOGGERS = {
    "httpx": logging.WARNING,
    "httpcore": logging.WARNING,
    # The openai SDK uses the httpx2 fork.
    "httpx2": logging.WARNING,
    "httpcore2": logging.WARNING,
    "telegram.Bot": logging.INFO,
    "telegram.ext.ExtBot": logging.INFO,
}


def silence_token_leaking_logs() -> None:
    for name, level in _TOKEN_LEAKING_LOGGERS.items():
        logging.getLogger(name).setLevel(level)


def _no_exit() -> None:
    """Default :attr:`Runtime.request_exit`: ``/readyz`` still turns red."""


def polling_task(updater: Updater) -> asyncio.Task[None] | None:
    """The task PTB runs ``getUpdates`` in (``None`` when not polling).

    PTB keeps it private; ``test_polling_mode_requests_explicit_updates`` fails if an
    upgrade moves it.
    """
    task = getattr(updater, "_Updater__polling_task", None)
    return task if isinstance(task, asyncio.Task) else None


def _died(task: asyncio.Task[None]) -> bool:
    """``task`` ended with an error (not stopped, not cancelled)."""
    return task.done() and not task.cancelled() and task.exception() is not None


def _turnstile(settings: Settings, http: httpx.AsyncClient) -> TurnstileVerifier | None:
    turnstile = settings.turnstile
    if turnstile.secret_key is None:
        return None
    return HttpTurnstileVerifier(
        http,
        secret_key=turnstile.secret_key.get_secret_value(),
        verify_url=str(turnstile.verify_url),
        timeout=turnstile.timeout,
    )


@dataclass(slots=True)
class Runtime:
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    cache: Cache
    http: httpx.AsyncClient
    """Shared client for outbound HTTP APIs (whois providers…)."""
    deps: BotDeps
    application: App
    llm: LlmComponents
    _metrics: tuple[WSGIServer, threading.Thread] | None = field(default=None, init=False)
    _polling: asyncio.Task[None] | None = field(default=None, init=False)
    _polling_watch: asyncio.Task[None] | None = field(default=None, init=False)
    polling_failed: bool = field(default=False, init=False)
    """PTB stopped polling on its own; ``akkiabot serve`` then exits with 1."""
    request_exit: Callable[[], None] = field(default=_no_exit, init=False)
    """Called once polling has failed; ``akkiabot serve`` stops uvicorn here."""

    @classmethod
    def build(
        cls,
        settings: Settings,
        *,
        cache: Cache | None = None,
        request: BaseRequest | None = None,
        get_updates_request: BaseRequest | None = None,
        llm: LlmComponents | None = None,
    ) -> Runtime:
        silence_token_leaking_logs()  # before the bot is constructed or sends anything
        engine = create_engine(settings.db.url, echo=settings.db.echo)
        session_factory = create_session_factory(engine)
        if cache is None:
            redis_url = settings.redis.url
            cache = create_cache(redis_url.get_secret_value() if redis_url else None)
        chats = ChatDirectory(session_factory)
        chat_settings = ChatSettingsService(session_factory, cache)
        http = httpx.AsyncClient(
            timeout=settings.whois.timeout,
            headers={"User-Agent": f"AkkiaBot/{__version__}"},
        )
        start_payloads = StartPayloadStore(cache, default_ttl=settings.telegram.start_payload_ttl)
        if llm is None:
            llm = build_llm(settings, release=release_name())
        moderation = ModerationService(session_factory, chat_settings)
        linked_channels = LinkedChannels(cache)
        background = BackgroundTasks()
        antispam = settings.antispam
        deps = BotDeps(
            settings=settings,
            commands=CommandRegistry(COMMANDS),
            start_payloads=start_payloads,
            chats=chats,
            messages=MessageRecorder(session_factory, chats),
            ip_lookup=build_ip_lookup(settings.whois, http),
            chat_settings=chat_settings,
            moderation=moderation,
            captcha=CaptchaService(
                session_factory,
                chat_settings,
                start_payloads,
                bot_token=settings.telegram.bot_token.get_secret_value(),
                timeout=settings.webapp.captcha_timeout,
                init_data_max_age=settings.webapp.init_data_max_age,
                turnstile=_turnstile(settings, http),
            ),
            background=background,
            antispam=AntiSpamGuard(
                session_factory,
                chat_settings,
                moderation,
                background,
                llm.classifier,
                CustomEmojiResolver(cache, ttl=antispam.custom_emoji_cache_ttl),
                linked_channels,
                custom_emoji_policy=CustomEmojiPolicy(
                    antispam.custom_emoji_min_count, antispam.custom_emoji_min_ratio
                ),
                exempt_message_count=antispam.exempt_message_count,
                purge_delay=antispam.purge_delay,
                notice_ttl=antispam.notice_ttl,
            ),
            spam_reports=RateLimiter(antispam.report_rate_limit, antispam.report_rate_window),
            linked_channels=linked_channels,
        )
        application = build_application(
            deps,
            webhook=settings.telegram.mode == "webhook",
            request=request,
            get_updates_request=get_updates_request,
        )
        return cls(settings, engine, session_factory, cache, http, deps, application, llm)

    @property
    def webhook_url(self) -> str | None:
        base = self.settings.telegram.webhook_url
        return f"{str(base).rstrip('/')}{WEBHOOK_PATH}" if base else None

    @property
    def metrics_port(self) -> int | None:
        return self._metrics[0].server_port if self._metrics else None

    async def start(self) -> None:
        try:
            await self._start()
        except Exception as exc:
            await self.stop()
            # PTB puts the bot token into some errors (InvalidToken); rewrite it
            # before anything logs the exception (uvicorn logs startup errors).
            token = self.settings.telegram.bot_token.get_secret_value()
            message = f"{type(exc).__name__}: {exc}".replace(token, "***")
            logger.error("bot startup failed: %s", message)  # no traceback: it may hold the token
            raise RuntimeError(f"bot startup failed: {message}") from None
        except BaseException:
            await self.stop()
            raise

    async def _start(self) -> None:
        self._start_metrics()
        telegram = self.settings.telegram
        await self.application.initialize()
        await sync_commands(self.application, self.deps.commands)
        await self.application.start()
        if telegram.mode == "webhook":
            assert telegram.webhook_secret is not None  # noqa: S101 - enforced by settings
            await self.application.bot.set_webhook(
                url=self.webhook_url or "",
                secret_token=telegram.webhook_secret.get_secret_value(),
                allowed_updates=ALLOWED_UPDATES,
            )
        else:
            updater = self.application.updater
            assert updater is not None  # noqa: S101 - polling mode keeps the updater
            await updater.start_polling(
                allowed_updates=ALLOWED_UPDATES, error_callback=log_polling_error
            )
            self._polling = polling_task(updater)
            if self._polling is not None:
                self._polling_watch = asyncio.create_task(
                    self._watch_polling(self._polling), name="akkiabot:polling-watch"
                )
        logger.info(
            "bot started",
            extra={"mode": telegram.mode, "bot_username": self.application.bot.username},
        )

    async def _watch_polling(self, task: asyncio.Task[None]) -> None:
        await asyncio.wait((task,))  # never raises the task's error; Runtime.stop cancels us
        if not _died(task):
            return
        self.polling_failed = True
        # PTB has already logged the error with its traceback (one Sentry event);
        # keep this a warning so the incident is not reported twice.
        logger.warning(
            "telegram polling stopped; shutting down so the process is restarted",
            extra={"error": type(task.exception()).__name__},
        )
        self.request_exit()

    async def stop(self) -> None:
        if self._polling_watch is not None:
            self._polling_watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._polling_watch
            self._polling_watch = None
        updater = self.application.updater
        if updater is not None and updater.running:
            polling = self._polling
            try:
                await updater.stop()
            except Exception:
                # Stopping re-raises the error polling died of. It was logged
                # when it happened; logging it again would be a second report.
                if polling is None or not _died(polling):
                    raise
                logger.info("telegram updater stopped after polling failure")
        self._polling = None
        if self.application.running:
            await self.application.stop()
        await self.application.shutdown()
        await self.deps.background.aclose()  # after PTB: no handler can spawn any more
        await self.llm.aclose()
        await self.cache.aclose()
        await self.http.aclose()
        await self.engine.dispose()
        self._stop_metrics()
        logger.info("bot stopped")

    async def readiness(self) -> dict[str, bool]:
        """Per-dependency readiness for ``/readyz`` (plus polling, when polling)."""
        checks: dict[str, bool] = {}
        for name, probe in (("db", lambda: ping(self.engine)), ("cache", self.cache.ping)):
            try:
                checks[name] = bool(await probe())
            except Exception:
                logger.warning("readiness check failed", extra={"check": name}, exc_info=True)
                checks[name] = False
        if self._polling is not None:
            checks["polling"] = not self._polling.done()
        return checks

    def _start_metrics(self) -> None:
        obs = self.settings.observability
        if not obs.metrics_enabled or self._metrics is not None:
            return
        self._metrics = start_http_server(
            obs.metrics_port, addr=obs.metrics_host, registry=REGISTRY
        )
        logger.info(
            "metrics listener started",
            extra={"metrics_host": obs.metrics_host, "metrics_port": self.metrics_port},
        )

    def _stop_metrics(self) -> None:
        if self._metrics is None:
            return
        server, thread = self._metrics
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        self._metrics = None
