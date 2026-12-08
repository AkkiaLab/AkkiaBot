"""Custom emoji facts for the spam classifier.

In the text of a message every custom emoji is only a placeholder emoji; what
the reader sees is a picture from a sticker set. Spammers spell contact details
or ads with letter "font" sets, so the text the classifier gets is a row of
meaningless emoji. For messages made mostly of custom emoji (see
:class:`CustomEmojiPolicy`), the sticker sets behind them are looked up
(``getCustomEmojiStickers`` / ``getStickerSet``) and handed to the classifier
as :class:`~akkiabot_antispam.CustomEmojiContext`.

Custom emoji ids and set titles practically never change, so lookups are cached
for a long time in the shared :class:`~akkiabot_core.cache.Cache`: once warm, a
message costs no Bot API call. Lookups are best effort: when the stickers cannot be
looked up the classifier gets the counts only (``resolved=False``); when only a
set title cannot be fetched, the set is described by its short name.

For backtesting, :meth:`CustomEmojiResolver.snapshot` describes the entities of
a message with whatever the cache already knows (never calling the Bot API);
the guard stores it in ``message_log.custom_emoji`` alongside the audit text.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from akkiabot_antispam import CustomEmojiContext, StickerSetUsage
from akkiabot_core.cache import Cache
from akkiabot_core.observability import count_telegram_api_error

logger = logging.getLogger(__name__)

MAX_LOOKUP_IDS = 200
"""``getCustomEmojiStickers`` accepts at most 200 ids per call."""
MAX_SETS = 3
"""Only the most used sets are described (and their titles looked up)."""

_EMOJI_KEY = "antispam:custom_emoji:"
_SET_KEY = "antispam:sticker_set:"


SNAPSHOT_VERSION = 1
"""Version of the ``message_log.custom_emoji`` document (see :meth:`CustomEmojiResolver.snapshot`)."""


@dataclass(frozen=True, slots=True)
class CustomEmojiEntity:
    """A ``custom_emoji`` entity as Telegram sent it (offset/length in UTF-16 code units)."""

    offset: int
    length: int
    custom_emoji_id: str


@dataclass(frozen=True, slots=True)
class CustomEmojiStats:
    """Custom emoji of one message, counted locally (no API call)."""

    count: int
    ratio: float
    """Share of the visible (non-whitespace) characters covered by custom emoji."""
    ids: tuple[str, ...]
    """``custom_emoji_id`` of every occurrence, in order (repeats included)."""
    entities: tuple[CustomEmojiEntity, ...] = ()
    """The entities behind :attr:`ids`, kept for the audit record."""


def custom_emoji_stats(
    text: str,
    spans: Sequence[tuple[str, str]],
    entities: Sequence[CustomEmojiEntity] = (),
) -> CustomEmojiStats | None:
    """Stats from ``(placeholder text, custom_emoji_id)`` pairs; ``None`` without custom emoji.

    Lengths are counted in code points of the visible characters, so spaces
    between the emoji do not dilute the ratio.
    """
    if not spans:
        return None
    visible = sum(not c.isspace() for c in text)
    covered = sum(not c.isspace() for placeholder, _ in spans for c in placeholder)
    ratio = min(covered / visible, 1.0) if visible else 0.0
    ids = tuple(emoji_id for _, emoji_id in spans)
    return CustomEmojiStats(len(spans), ratio, ids, tuple(entities))


@dataclass(frozen=True, slots=True)
class CustomEmojiPolicy:
    min_count: int = 5
    min_ratio: float = 0.5

    def applies(self, stats: CustomEmojiStats) -> bool:
        return stats.count >= self.min_count and stats.ratio >= self.min_ratio


@dataclass(frozen=True, slots=True)
class CustomEmojiSticker:
    custom_emoji_id: str
    set_name: str | None


class StickerApi(Protocol):
    """Bot API calls used here; failures raise (any exception)."""

    async def get_custom_emoji_stickers(
        self, custom_emoji_ids: Sequence[str]
    ) -> Sequence[CustomEmojiSticker]: ...

    async def get_sticker_set_title(self, name: str) -> str: ...


class CustomEmojiResolver:
    """Looks up the sticker sets behind custom emoji, with a long-lived cache."""

    def __init__(self, cache: Cache, *, ttl: int = 7 * 24 * 3600) -> None:
        self._cache = cache
        self._ttl = ttl

    async def describe(self, api: StickerApi, stats: CustomEmojiStats) -> CustomEmojiContext:
        """The classifier context.

        ``resolved=False`` when the sets could not be looked up: the call (or the
        cache) failed, or Telegram returned none of the stickers. A sticker that
        Telegram confirms to belong to no set is resolved (and simply not
        listed). When only a set title cannot be fetched, the set is still
        listed by its short name (``title=None``).

        At most one ``getCustomEmojiStickers`` call and :data:`MAX_SETS`
        ``getStickerSet`` calls per message, none once cached.
        """
        try:
            set_names = await self._set_names(api, stats.ids)
        except Exception:  # best effort: the counts alone still help
            logger.warning("antispam: custom emoji lookup failed", exc_info=True)
            return CustomEmojiContext(count=stats.count, ratio=stats.ratio, resolved=False)
        if not any(i in set_names for i in stats.ids):
            logger.warning("antispam: custom emoji lookup returned none of the stickers")
            return CustomEmojiContext(count=stats.count, ratio=stats.ratio, resolved=False)
        usage = Counter(set_names[i] for i in stats.ids if set_names.get(i))
        sets = [
            StickerSetUsage(name=name, title=await self._title(api, name), count=count)
            for name, count in usage.most_common(MAX_SETS)
        ]
        return CustomEmojiContext(count=stats.count, ratio=stats.ratio, sets=tuple(sets))

    async def _set_names(self, api: StickerApi, ids: Sequence[str]) -> dict[str, str]:
        """``custom_emoji_id`` → set name (``""``: the sticker belongs to no set)."""
        names: dict[str, str] = {}
        missing: list[str] = []
        for emoji_id in dict.fromkeys(ids):
            cached = await self._cache.get(_EMOJI_KEY + emoji_id)
            if cached is None:
                missing.append(emoji_id)
            else:
                names[emoji_id] = json.loads(cached)
        if missing:
            try:
                stickers = await api.get_custom_emoji_stickers(missing[:MAX_LOOKUP_IDS])
            except Exception:
                count_telegram_api_error("getCustomEmojiStickers")
                raise
            for sticker in stickers:
                name = sticker.set_name or ""
                names[sticker.custom_emoji_id] = name
                await self._cache.set(
                    _EMOJI_KEY + sticker.custom_emoji_id, json.dumps(name), self._ttl
                )
        return names

    async def _title(self, api: StickerApi, name: str) -> str | None:
        """The set title; ``None`` when it cannot be looked up (the name is still shown)."""
        try:
            cached = await self._cache.get(_SET_KEY + name)
            if cached is not None:
                return cached
            try:
                title = await api.get_sticker_set_title(name)
            except Exception:
                count_telegram_api_error("getStickerSet")
                raise
            await self._cache.set(_SET_KEY + name, title, self._ttl)
        except Exception:  # best effort
            logger.warning("antispam: sticker set lookup failed", exc_info=True)
            return None
        return title

    async def snapshot(self, stats: CustomEmojiStats) -> dict[str, Any]:
        """The ``message_log.custom_emoji`` document, from the cache only.

        Never calls the Bot API: sets and titles are filled in when an earlier
        lookup (:meth:`describe`) cached them. Per entity, ``set_name`` is the
        set's short name, ``""`` when Telegram confirmed the emoji belongs to no
        set, and ``None`` when it is unknown (never looked up, or the cache is
        unavailable). ``sets`` lists every known set with its title (``None``
        when not cached) and number of occurrences.
        """
        names: dict[str, str] = {}
        titles: dict[str, str | None] = {}
        try:
            for emoji_id in dict.fromkeys(stats.ids):
                cached = await self._cache.get(_EMOJI_KEY + emoji_id)
                if cached is not None:
                    names[emoji_id] = json.loads(cached)
            for name in dict.fromkeys(n for n in names.values() if n):
                titles[name] = await self._cache.get(_SET_KEY + name)
        except Exception:  # best effort: the entities alone are still worth keeping
            logger.warning("antispam: custom emoji cache unavailable for the record", exc_info=True)
            names, titles = {}, {}
        usage = Counter(names[i] for i in stats.ids if names.get(i))
        return {
            "version": SNAPSHOT_VERSION,
            "count": stats.count,
            "ratio": round(stats.ratio, 4),
            "entities": [
                {
                    "type": "custom_emoji",
                    "offset": e.offset,
                    "length": e.length,
                    "custom_emoji_id": e.custom_emoji_id,
                    "set_name": names.get(e.custom_emoji_id),
                }
                for e in stats.entities
            ],
            "sets": [
                {"name": name, "title": titles.get(name), "count": count}
                for name, count in usage.most_common()
            ],
        }
