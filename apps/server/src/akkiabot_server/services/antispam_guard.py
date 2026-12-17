"""Spam protection use cases: group message checks and ``/spam`` reports.

Group messages (text or media caption) go through::

    antispam switch on? → not seen before? → sender is a new member? → LLM
      → spam: delete the message, mute the sender, purge their logged history
        after ``purge_delay`` and post a notice that deletes itself after
        ``notice_ttl``.

Messages made mostly of custom emoji (``custom_emoji_policy``) get the sticker
sets behind the emoji looked up and passed to the LLM, which otherwise only sees
placeholder emoji (see :mod:`akkiabot_server.services.custom_emoji`).

Members with more than ``exempt_message_count`` recorded messages are exempt
(3 by default); administrators are never acted upon.

Messages sent as a channel (``sender_chat``) by ordinary members are checked
the same way under the channel id, which their messages are also logged under.
Anonymous administrators and the group's linked channel are left alone (see
:mod:`akkiabot_server.services.linked_channel`; when the linked channel cannot be
looked up the message is not checked). A channel cannot be muted: on a hit it is
banned with ``banChatSenderChat``, so it can no longer write in the group.

Every verdict is stored in ``message_log.spam_verdict`` (the text only for
hits, for auditing) and counted in ``antispam_verdict_total{verdict,action}``.
Spam hits and member reports that contain custom emoji also keep their entities
and sticker sets in ``message_log.custom_emoji`` (from the lookup cache, no
extra Bot API call) for backtesting the custom emoji thresholds.

``/spam`` reports by ordinary members are judged by the LLM with the
reported user's name and bio: spam → ban, otherwise all administrators are
mentioned for a manual review.

The classifier fails open (any LLM problem means "not spam"), and Telegram is
reached through :class:`AntiSpamApi`, so the rules are unit-tested without
Telegram or an LLM.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from akkiabot_antispam import FAIL_OPEN_ERRORS, CustomEmojiContext, SpamContext, SpamVerdict
from akkiabot_core.db import ChatMemberRepository, MessageLogRepository, Restriction, session_scope
from akkiabot_core.observability import (
    count_antispam_custom_emoji,
    count_antispam_verdict,
    count_moderation_action,
    count_telegram_api_error,
    init_antispam_custom_emoji,
    init_antispam_llm_errors,
    observe_antispam_llm,
)
from akkiabot_core.telegram import escape_markdown_v2, public_name
from akkiabot_server.services.background import BackgroundTasks
from akkiabot_server.services.chat_settings import ChatSettingsService
from akkiabot_server.services.custom_emoji import (
    CustomEmojiPolicy,
    CustomEmojiResolver,
    CustomEmojiStats,
    StickerApi,
)
from akkiabot_server.services.linked_channel import LinkedChannels, LinkedChatApi
from akkiabot_server.services.moderation import (
    ModerationApi,
    ModerationApiError,
    ModerationService,
    RateLimitedError,
)

logger = logging.getLogger(__name__)
_e = escape_markdown_v2

# Export the LLM error counter (at 0) for every error class the classifier can
# report, so the alert's increase() also catches the first failures after a restart.
init_antispam_llm_errors(FAIL_OPEN_ERRORS)


class SpamClassifier(Protocol):
    async def classify(self, text: str, *, context: SpamContext | None = None) -> SpamVerdict: ...


@dataclass(frozen=True, slots=True)
class AdminInfo:
    user_id: int
    name: str
    is_bot: bool = False


class AntiSpamApi(ModerationApi, StickerApi, LinkedChatApi, Protocol):
    """Telegram operations used here (implemented by the bot layer).

    Like :class:`ModerationApi`, failures raise :class:`ModerationApiError` or
    :class:`RateLimitedError`. Texts are MarkdownV2.
    """

    async def mute(self, chat_id: int, user_id: int) -> None:
        """Restrict the member to no rights, permanently."""
        ...

    async def send_message(self, chat_id: int, text: str, *, reply_to: int | None = None) -> int:
        """Send a message and return its id."""
        ...

    async def edit_message(self, chat_id: int, message_id: int, text: str) -> None: ...

    async def get_bio(self, user_id: int) -> str | None:
        """A user's bio, or a channel's description."""
        ...

    async def list_admins(self, chat_id: int) -> Sequence[AdminInfo]: ...


def mention(name: str, user_id: int) -> str:
    """MarkdownV2 mention link showing the full name (administrators only)."""
    return f"[{_e(name or str(user_id))}](tg://user?id={user_id})"


def target_mention(name: str, user_id: int, *, channel: bool = False) -> str:
    """MarkdownV2 mention of the handled user: only a fragment of the name is shown.

    Channels get no link (``tg://user`` only works for users)."""
    if channel:
        return _e(public_name(name))
    return f"[{_e(public_name(name))}](tg://user?id={user_id})"


@dataclass(frozen=True, slots=True)
class GroupMessage:
    """The facts about a group message the guard needs."""

    chat_id: int
    message_id: int
    sender_id: int
    """The user, or the channel for messages sent as a channel."""
    sender_name: str
    text: str
    custom_emoji: CustomEmojiStats | None = None
    sender_is_channel: bool = False
    """Sent as a channel other than the group itself (anonymous admins are not checked)."""


class GuardAction(StrEnum):
    """What the guard did; also the ``action`` label of ``antispam_verdict_total``."""

    DISABLED = "disabled"
    NO_TEXT = "no_text"
    DUPLICATE = "duplicate"
    UNAVAILABLE = "unavailable"
    EXEMPT = "exempt"
    NONE = "none"
    ADMIN = "admin"
    LINKED_CHANNEL = "linked_channel"
    REMOVED = "removed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class GuardOutcome:
    action: GuardAction
    verdict: SpamVerdict | None = None
    deleted: bool = False
    muted: bool = False
    banned: bool = False
    """The channel the message was sent as got banned (channels cannot be muted)."""


@dataclass(frozen=True, slots=True)
class SpamReport:
    chat_id: int
    reporter_id: int
    target_id: int
    """The user, or the channel for messages sent as a channel."""
    target_name: str
    message_id: int
    text: str
    status_message_id: int
    """The bot's "report received" message, edited with the result."""
    bot_id: int
    custom_emoji: CustomEmojiStats | None = None
    sent_at: datetime | None = None
    """When the reported message was sent (its ``message_log`` row may be missing)."""
    target_is_channel: bool = False


class ReportAction(StrEnum):
    BANNED = "report_ban"
    ESCALATED = "report_escalate"
    BAN_FAILED = "report_ban_failed"


@dataclass(frozen=True, slots=True)
class ReportOutcome:
    action: ReportAction
    verdict: SpamVerdict | None


def _verdict_label(verdict: SpamVerdict | None) -> str:
    if verdict is None:
        return "skipped"
    if verdict.failed:
        return "error"
    return "spam" if verdict.is_spam else "ham"


type Sleep = Callable[[float], Awaitable[None]]


class CustomEmojiResult(StrEnum):
    """``result`` label of ``antispam_custom_emoji_checks_total``."""

    BELOW_THRESHOLD = "below_threshold"
    RESOLVED = "resolved"
    LOOKUP_FAILED = "lookup_failed"


DEFAULT_CUSTOM_EMOJI_POLICY = CustomEmojiPolicy()


class CheckSource(StrEnum):
    MESSAGE = "message"
    REPORT = "report"


init_antispam_custom_emoji(
    [source.value for source in CheckSource], [result.value for result in CustomEmojiResult]
)


class AntiSpamGuard:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        chat_settings: ChatSettingsService,
        moderation: ModerationService,
        background: BackgroundTasks,
        classifier: SpamClassifier | None,
        custom_emoji: CustomEmojiResolver,
        linked_channels: LinkedChannels,
        *,
        custom_emoji_policy: CustomEmojiPolicy = DEFAULT_CUSTOM_EMOJI_POLICY,
        exempt_message_count: int = 3,
        purge_delay: float = 5.0,
        notice_ttl: float = 60.0,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._session_factory = session_factory
        self._chat_settings = chat_settings
        self._moderation = moderation
        self._background = background
        self.classifier = classifier
        self._custom_emoji = custom_emoji
        self._linked_channels = linked_channels
        self.custom_emoji_policy = custom_emoji_policy
        self.exempt_message_count = exempt_message_count
        self._purge_delay = purge_delay
        self._notice_ttl = notice_ttl
        self.sleep = sleep

    @property
    def available(self) -> bool:
        """Whether an LLM is configured."""
        return self.classifier is not None

    async def classify(self, text: str, context: SpamContext | None = None) -> SpamVerdict | None:
        """Classify with metrics; ``None`` when no LLM is configured."""
        if self.classifier is None:
            return None
        start = time.perf_counter()
        verdict = await self.classifier.classify(text, context=context)
        observe_antispam_llm(time.perf_counter() - start, error=verdict.error)
        return verdict

    async def custom_emoji_context(
        self, api: AntiSpamApi, stats: CustomEmojiStats | None, source: CheckSource
    ) -> CustomEmojiContext | None:
        """Sticker set facts for messages made mostly of custom emoji (else ``None``)."""
        if stats is None or self.classifier is None:
            return None
        if not self.custom_emoji_policy.applies(stats):
            count_antispam_custom_emoji(source.value, CustomEmojiResult.BELOW_THRESHOLD.value)
            return None
        context = await self._custom_emoji.describe(api, stats)
        result = CustomEmojiResult.RESOLVED if context.resolved else CustomEmojiResult.LOOKUP_FAILED
        count_antispam_custom_emoji(source.value, result.value)
        return context

    # ---------------------------------------------------------- group messages
    async def check(self, api: AntiSpamApi, message: GroupMessage) -> GuardOutcome:
        outcome = await self._check(api, message)
        if outcome.action not in (
            GuardAction.DISABLED,
            GuardAction.NO_TEXT,
            GuardAction.DUPLICATE,
        ):
            count_antispam_verdict(_verdict_label(outcome.verdict), outcome.action.value)
        log = logger.info if outcome.verdict and outcome.verdict.is_spam else logger.debug
        log(
            "antispam check",
            extra={
                "message_id": message.message_id,
                "action": outcome.action.value,
                "verdict": _verdict_label(outcome.verdict),
                "category": outcome.verdict.category if outcome.verdict else None,
                "prompt_version": outcome.verdict.prompt_version if outcome.verdict else None,
                "custom_emoji_count": message.custom_emoji.count if message.custom_emoji else 0,
            },
        )
        return outcome

    async def _check(self, api: AntiSpamApi, message: GroupMessage) -> GuardOutcome:
        if not message.text.strip():
            return GuardOutcome(GuardAction.NO_TEXT)
        if not (await self._chat_settings.get(message.chat_id)).antispam:
            return GuardOutcome(GuardAction.DISABLED)
        async with session_scope(self._session_factory) as session:
            logged = await MessageLogRepository(session).get(message.chat_id, message.message_id)
            member = await ChatMemberRepository(session).get(message.chat_id, message.sender_id)
        if logged is not None and logged.spam_verdict is not None:
            return GuardOutcome(GuardAction.DUPLICATE)  # redelivered update
        # The bookkeeping handler already counted this message.
        if member is not None and member.message_count > self.exempt_message_count:
            return GuardOutcome(GuardAction.EXEMPT)
        if self.classifier is None:
            return GuardOutcome(GuardAction.UNAVAILABLE)
        if message.sender_is_channel:
            try:
                linked = await self._linked_channels.get(api, message.chat_id)
            except (ModerationApiError, RateLimitedError):
                count_telegram_api_error("getChat")
                logger.warning(
                    "antispam: linked channel lookup failed, not checking", exc_info=True
                )
                return GuardOutcome(GuardAction.FAILED)
            if linked == message.sender_id:
                return GuardOutcome(GuardAction.LINKED_CHANNEL)

        emoji = await self.custom_emoji_context(api, message.custom_emoji, CheckSource.MESSAGE)
        verdict = await self.classify(
            message.text, SpamContext(custom_emoji=emoji) if emoji is not None else None
        )
        assert verdict is not None  # noqa: S101 - classifier is configured
        if not verdict.is_spam:
            await self._record(message.chat_id, message.message_id, verdict, text=None)
            return GuardOutcome(GuardAction.NONE, verdict)
        # Keep the evidence before anything is deleted.
        await self._record(
            message.chat_id,
            message.message_id,
            verdict,
            text=message.text,
            custom_emoji=await self._emoji_record(message.custom_emoji),
        )
        if message.sender_is_channel:  # a channel is never an administrator
            return await self._remove(api, message, verdict)
        try:
            sender = await api.get_member(message.chat_id, message.sender_id)
        except (ModerationApiError, RateLimitedError):
            count_telegram_api_error("getChatMember")
            logger.warning("antispam: member lookup failed, not acting", exc_info=True)
            return GuardOutcome(GuardAction.FAILED, verdict)
        if sender.is_admin:
            return GuardOutcome(GuardAction.ADMIN, verdict)
        return await self._remove(api, message, verdict)

    async def _remove(
        self, api: AntiSpamApi, message: GroupMessage, verdict: SpamVerdict
    ) -> GuardOutcome:
        deleted = await self._try(
            "deleteMessages", api.delete_messages(message.chat_id, [message.message_id])
        )
        if deleted:
            count_moderation_action("delete")
        if message.sender_is_channel:
            restrained = await self._try(
                "banChatSenderChat", api.ban_sender_chat(message.chat_id, message.sender_id)
            )
            # chat_member has no dedicated value; ADMIN_BAN avoids a schema change.
            restriction, action_label = Restriction.ADMIN_BAN, "ban"
        else:
            restrained = await self._try(
                "restrictChatMember", api.mute(message.chat_id, message.sender_id)
            )
            restriction, action_label = Restriction.SPAM_MUTE, "mute"
        if restrained:
            async with session_scope(self._session_factory) as session:
                await ChatMemberRepository(session).set_restriction(
                    message.chat_id, message.sender_id, restriction
                )
            count_moderation_action(action_label)
        self._background.spawn(
            self._purge_later(api, message.chat_id, message.sender_id),
            name=f"antispam:purge:{message.chat_id}:{message.sender_id}",
        )
        await self._notify(api, message, deleted=deleted, restrained=restrained)
        action = GuardAction.REMOVED if deleted or restrained else GuardAction.FAILED
        channel = message.sender_is_channel
        return GuardOutcome(
            action,
            verdict,
            deleted=deleted,
            muted=restrained and not channel,
            banned=restrained and channel,
        )

    async def _notify(
        self, api: AntiSpamApi, message: GroupMessage, *, deleted: bool, restrained: bool
    ) -> None:
        channel = message.sender_is_channel
        restrain = "封禁频道" if channel else "禁言"
        actions = [
            "删除消息" if deleted else "删除消息失败",
            restrain if restrained else f"{restrain}失败",
        ]
        text = (
            _e(f"[Anti SPAM]\n内容命中反垃圾策略\n{'频道' if channel else '用户'}：")
            + target_mention(message.sender_name, message.sender_id, channel=channel)
            + _e(f"\n动作：{'、'.join(actions)}")
        )
        if not (deleted and restrained):
            text += _e("\n请确认机器人具有删除消息和封禁成员权限。")
        try:
            notice_id = await api.send_message(message.chat_id, text)
        except (ModerationApiError, RateLimitedError):
            count_telegram_api_error("sendMessage")
            logger.warning("antispam: failed to send the notice", exc_info=True)
            return
        self._background.spawn(
            self._delete_later(api, message.chat_id, notice_id),
            name=f"antispam:notice:{message.chat_id}:{notice_id}",
        )

    async def _purge_later(self, api: AntiSpamApi, chat_id: int, user_id: int) -> None:
        # Give Telegram a moment: messages sent right before the hit are logged too.
        await self.sleep(self._purge_delay)
        await self._moderation.purge_history(api, chat_id, user_id)

    async def _delete_later(self, api: AntiSpamApi, chat_id: int, message_id: int) -> None:
        await self.sleep(self._notice_ttl)
        await self._try("deleteMessages", api.delete_messages(chat_id, [message_id]))

    async def _record(
        self,
        chat_id: int,
        message_id: int,
        verdict: SpamVerdict | None,
        *,
        text: str | None,
        custom_emoji: dict[str, Any] | None = None,
        report: SpamReport | None = None,
    ) -> None:
        """Store the verdict; the text only for hits, the custom emoji when given.

        For a ``report`` with custom emoji the row is created first when missing
        (a message sent before the bot joined, or never seen), dated with the
        reported message so the usual retention applies. Reports without custom
        emoji are stored exactly as before (nothing when the row is missing).
        """
        data = verdict.model_dump(mode="json") if verdict is not None else None
        if data is None and text is None and custom_emoji is None:
            return
        async with session_scope(self._session_factory) as session:
            repo = MessageLogRepository(session)
            if report is not None and custom_emoji is not None:
                await repo.add(
                    chat_id,
                    message_id,
                    user_id=report.target_id,
                    created_at=report.sent_at,
                )
            if data is not None and text is not None:
                await repo.mark_spam(
                    chat_id, message_id, verdict=data, text=text, custom_emoji=custom_emoji
                )
                return
            if data is not None:
                await repo.record_verdict(chat_id, message_id, verdict=data)
            if custom_emoji is not None:
                await repo.record_custom_emoji(chat_id, message_id, custom_emoji)

    async def _emoji_record(self, stats: CustomEmojiStats | None) -> dict[str, Any] | None:
        """The ``message_log.custom_emoji`` document (cache only, no Bot API call)."""
        if stats is None:
            return None
        return await self._custom_emoji.snapshot(stats)

    @staticmethod
    async def _try(method: str, call: Awaitable[None]) -> bool:
        try:
            await call
        except (ModerationApiError, RateLimitedError):
            count_telegram_api_error(method)
            logger.warning(
                "antispam: telegram call failed", extra={"method": method}, exc_info=True
            )
            return False
        return True

    # ------------------------------------------------------------ /spam reports
    async def review_report(self, api: AntiSpamApi, report: SpamReport) -> ReportOutcome:
        """Judge a member's report; ban on spam, otherwise call the administrators."""
        bio: str | None = None
        try:
            bio = await api.get_bio(report.target_id)
        except Exception:  # best effort: judge without the bio
            count_telegram_api_error("getChat")
            logger.warning("antispam: could not read the reported user's bio", exc_info=True)
        emoji = await self.custom_emoji_context(api, report.custom_emoji, CheckSource.REPORT)
        verdict = await self.classify(
            report.text,
            SpamContext(sender_name=report.target_name, sender_bio=bio, custom_emoji=emoji),
        )
        if verdict is not None and verdict.is_spam:
            outcome = await self._ban_reported(api, report, verdict)
        else:
            outcome = await self._escalate(api, report, verdict)
        count_antispam_verdict(_verdict_label(verdict), outcome.action.value)
        logger.info(
            "spam report reviewed",
            extra={
                "target_user_id": report.target_id,
                "action": outcome.action.value,
                "verdict": _verdict_label(verdict),
            },
        )
        return outcome

    async def _ban_reported(
        self, api: AntiSpamApi, report: SpamReport, verdict: SpamVerdict
    ) -> ReportOutcome:
        await self._record(
            report.chat_id,
            report.message_id,
            verdict,
            text=report.text,
            custom_emoji=await self._emoji_record(report.custom_emoji),
            report=report,
        )
        target = target_mention(
            report.target_name, report.target_id, channel=report.target_is_channel
        )
        try:
            result = await self._moderation.ban(
                api,
                report.chat_id,
                report.target_id,
                by=report.bot_id,
                restriction=Restriction.ADMIN_BAN,
                extra_message_ids=[report.message_id],
                sender_chat=report.target_is_channel,
            )
        except (ModerationApiError, RateLimitedError):
            logger.warning(
                "antispam: ban after report failed",
                extra={
                    "method": "banChatSenderChat" if report.target_is_channel else "banChatMember"
                },
                exc_info=True,
            )
            await self._edit(
                api,
                report,
                _e("举报成立：判定为垃圾信息，但封禁 ")
                + target
                + _e(" 失败，请确认机器人具有封禁成员权限。"),
            )
            return ReportOutcome(ReportAction.BAN_FAILED, verdict)
        await self._edit(
            api,
            report,
            _e("举报成立：判定为垃圾信息，已封禁 ")
            + target
            + _e(f"，删除了 {result.purge.deleted} 条消息。"),
        )
        return ReportOutcome(ReportAction.BANNED, verdict)

    async def _escalate(
        self, api: AntiSpamApi, report: SpamReport, verdict: SpamVerdict | None
    ) -> ReportOutcome:
        # Reports the LLM did not confirm are what backtests need most: keep
        # their custom emoji (never the text), whatever the verdict.
        await self._record(
            report.chat_id,
            report.message_id,
            verdict if verdict is not None and not verdict.failed else None,
            text=None,
            custom_emoji=await self._emoji_record(report.custom_emoji),
            report=report,
        )
        try:
            admins = [a for a in await api.list_admins(report.chat_id) if not a.is_bot]
        except (ModerationApiError, RateLimitedError):
            count_telegram_api_error("getChatAdministrators")
            logger.warning("antispam: could not list administrators", exc_info=True)
            admins = []
        automatic = verdict is not None and not verdict.failed
        reason = "未判定为垃圾信息" if automatic else "暂时无法自动审核"
        text = _e(f"{reason}，请管理员人工审核被举报的消息。")
        if admins:
            text += "\n" + " ".join(mention(a.name, a.user_id) for a in admins)
        await self._edit(api, report, text)
        return ReportOutcome(ReportAction.ESCALATED, verdict)

    async def _edit(self, api: AntiSpamApi, report: SpamReport, text: str) -> None:
        await self._try(
            "editMessageText", api.edit_message(report.chat_id, report.status_message_id, text)
        )
