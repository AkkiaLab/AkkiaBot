"""Group messages → :class:`~akkiabot_server.services.antispam_guard.AntiSpamGuard`.

The check runs as a background task (the LLM call can take seconds and PTB
handles updates one by one), so other handlers are never blocked.
"""

from __future__ import annotations

import contextlib

from telegram import Message, MessageEntity, Update

from akkiabot_core.observability import track_handler
from akkiabot_server.bot.deps import BotDeps, get_deps
from akkiabot_server.bot.moderation_api import PtbAntiSpamApi
from akkiabot_server.bot.types import Context
from akkiabot_server.services.antispam_guard import AntiSpamApi, GroupMessage
from akkiabot_server.services.custom_emoji import (
    CustomEmojiEntity,
    CustomEmojiStats,
    custom_emoji_stats,
)


def message_custom_emoji(message: Message) -> CustomEmojiStats | None:
    """Custom emoji of the text, or of the caption for media messages."""
    if message.text is not None:
        text, entities = message.text, message.parse_entities([MessageEntity.CUSTOM_EMOJI])
    elif message.caption is not None:
        text = message.caption
        entities = message.parse_caption_entities([MessageEntity.CUSTOM_EMOJI])
    else:
        return None
    spans: list[tuple[str, str]] = []
    raw: list[CustomEmojiEntity] = []
    for entity, part in entities.items():
        if entity.custom_emoji_id:
            spans.append((part, entity.custom_emoji_id))
            raw.append(CustomEmojiEntity(entity.offset, entity.length, entity.custom_emoji_id))
    return custom_emoji_stats(text, spans, raw)


@track_handler("antispam_guard")
async def _guard(deps: BotDeps, api: AntiSpamApi, message: GroupMessage) -> None:
    await deps.antispam.check(api, message)


async def _run(deps: BotDeps, api: AntiSpamApi, message: GroupMessage) -> None:
    # Failures are counted and logged by track_handler.
    with contextlib.suppress(Exception):
        await _guard(deps, api, message)


async def check_group_message(update: Update, context: Context) -> None:
    """Text and media captions of human members, also when sent as a channel.

    Bots, anonymous administrators and the group's linked channel posts
    (``is_automatic_forward``) are skipped here; the linked channel's own
    messages are recognised by the guard (it needs ``getChat``).
    """
    message = update.message
    if message is None:
        return
    sender_chat, sender = message.sender_chat, message.from_user
    if sender_chat is not None:
        if sender_chat.id == message.chat.id or message.is_automatic_forward:
            return
        sender_id, sender_name = sender_chat.id, sender_chat.effective_name or ""
    elif sender is None or sender.is_bot:
        return
    else:
        sender_id, sender_name = sender.id, sender.full_name
    text = message.text or message.caption or ""
    if not text.strip():
        return
    deps = get_deps(context)
    # Cheap (cached) pre-check so disabled groups do not spawn a task per message.
    if not (await deps.chat_settings.get(message.chat.id)).antispam:
        return
    candidate = GroupMessage(
        chat_id=message.chat.id,
        message_id=message.message_id,
        sender_id=sender_id,
        sender_name=sender_name,
        text=text,
        custom_emoji=message_custom_emoji(message),
        sender_is_channel=sender_chat is not None,
    )
    deps.background.spawn(
        _run(deps, PtbAntiSpamApi(context.bot), candidate),
        name=f"antispam:check:{message.chat.id}:{message.message_id}",
    )
