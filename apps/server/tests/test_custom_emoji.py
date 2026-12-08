"""Custom emoji stats and sticker set lookups (no Telegram)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import pytest

from akkiabot_antispam import StickerSetUsage
from akkiabot_core.cache import MemoryCache
from akkiabot_server.services.custom_emoji import (
    MAX_SETS,
    SNAPSHOT_VERSION,
    CustomEmojiEntity,
    CustomEmojiPolicy,
    CustomEmojiResolver,
    CustomEmojiStats,
    CustomEmojiSticker,
    custom_emoji_stats,
)
from akkiabot_server.services.moderation import ModerationApiError
from akkiabot_server.testing import metric_value


def test_stats_count_visible_characters() -> None:
    assert custom_emoji_stats("hello", []) is None
    stats = custom_emoji_stats("🅰 🅱  hi", [("🅰", "1"), ("🅱", "2")])
    assert stats == CustomEmojiStats(2, 0.5, ("1", "2"))
    only = custom_emoji_stats(" 🅰🅰 ", [("🅰", "1"), ("🅰", "1")])
    assert only is not None
    assert only.ratio == 1.0
    assert only.ids == ("1", "1")


def test_policy_needs_both_count_and_ratio() -> None:
    policy = CustomEmojiPolicy(min_count=5, min_ratio=0.5)
    assert policy.applies(CustomEmojiStats(5, 0.5, ()))
    assert not policy.applies(CustomEmojiStats(4, 1.0, ()))
    assert not policy.applies(CustomEmojiStats(9, 0.49, ()))


class FakeStickers:
    def __init__(self, sets: Mapping[str, str | None], titles: Mapping[str, str]) -> None:
        self.sets = sets
        self.titles = titles
        self.sticker_calls: list[list[str]] = []
        self.title_calls: list[str] = []
        self.fail_titles = False

    async def get_custom_emoji_stickers(
        self, custom_emoji_ids: Sequence[str]
    ) -> Sequence[CustomEmojiSticker]:
        self.sticker_calls.append(list(custom_emoji_ids))
        return [CustomEmojiSticker(i, self.sets[i]) for i in custom_emoji_ids if i in self.sets]

    async def get_sticker_set_title(self, name: str) -> str:
        self.title_calls.append(name)
        if self.fail_titles:
            raise ModerationApiError("Bad Request: STICKERSET_INVALID")
        return self.titles[name]


def _stats(*ids: str) -> CustomEmojiStats:
    return CustomEmojiStats(len(ids), 1.0, ids)


async def test_describe_groups_by_set_and_caches() -> None:
    api = FakeStickers(
        {"a": "font", "b": "font", "c": "cats", "d": None}, {"font": "Font", "cats": "Cats"}
    )
    resolver = CustomEmojiResolver(MemoryCache())

    context = await resolver.describe(api, _stats("a", "b", "a", "c", "d", "unknown"))

    assert context.resolved
    assert context.count == 6
    assert context.sets == (
        StickerSetUsage(name="font", title="Font", count=3),
        StickerSetUsage(name="cats", title="Cats", count=1),
    )
    assert api.sticker_calls == [["a", "b", "c", "d", "unknown"]]  # unique ids, one call
    await resolver.describe(api, _stats("a", "c", "d"))
    assert len(api.sticker_calls) == 1  # all cached, including "no set"
    assert api.title_calls == ["font", "cats"]
    await resolver.describe(api, _stats("unknown"))
    assert api.sticker_calls[-1] == ["unknown"]  # ids Telegram did not know are retried


async def test_only_the_most_used_sets_are_described() -> None:
    sets = {str(i): f"set{i}" for i in range(MAX_SETS + 2)}
    api = FakeStickers(sets, {name: name.upper() for name in sets.values()})
    ids = [str(i) for i in range(MAX_SETS + 2)] + ["0", "0", "1"]
    context = await CustomEmojiResolver(MemoryCache()).describe(api, _stats(*ids))
    assert [s.name for s in context.sets] == ["set0", "set1", "set2"]
    assert len(api.title_calls) == MAX_SETS


async def test_title_failure_keeps_the_set_name() -> None:
    api = FakeStickers({"a": "font"}, {})
    api.fail_titles = True
    errors = metric_value("akkiabot_telegram_api_errors_total", method="getStickerSet")
    context = await CustomEmojiResolver(MemoryCache()).describe(api, _stats("a"))
    assert context.resolved
    assert context.sets == (StickerSetUsage(name="font", title=None, count=1),)
    assert metric_value("akkiabot_telegram_api_errors_total", method="getStickerSet") == errors + 1


class BrokenCache(MemoryCache):
    async def get(self, key: str) -> str | None:
        raise ConnectionError("cache down")


async def test_cache_failure_fails_open(caplog: pytest.LogCaptureFixture) -> None:
    api = FakeStickers({"a": "font"}, {"font": "Font"})
    context = await CustomEmojiResolver(BrokenCache()).describe(api, _stats("a", "a"))
    assert not context.resolved
    assert (context.count, context.sets) == (2, ())
    assert "custom emoji lookup failed" in caplog.text


async def test_no_returned_sticker_is_not_resolved() -> None:
    """An empty (or useless) answer is a failed lookup, not "no sets"."""
    api = FakeStickers({}, {})
    context = await CustomEmojiResolver(MemoryCache()).describe(api, _stats("a", "b"))
    assert not context.resolved
    assert context.sets == ()


async def test_stickers_outside_any_set_are_resolved() -> None:
    api = FakeStickers({"a": None}, {})
    context = await CustomEmojiResolver(MemoryCache()).describe(api, _stats("a", "a"))
    assert context.resolved
    assert context.sets == ()
    assert api.title_calls == []


def _with_entities(*ids: str) -> CustomEmojiStats:
    entities = tuple(
        CustomEmojiEntity(offset=2 * n, length=2, custom_emoji_id=i) for n, i in enumerate(ids)
    )
    return CustomEmojiStats(len(ids), 0.75, ids, entities)


def test_stats_keep_the_entities() -> None:
    entities = [CustomEmojiEntity(0, 2, "1"), CustomEmojiEntity(3, 2, "2")]
    stats = custom_emoji_stats("🅰 🅱", [("🅰", "1"), ("🅱", "2")], entities)
    assert stats is not None
    assert stats.entities == tuple(entities)


async def test_snapshot_reuses_the_lookup_cache_without_api_calls() -> None:
    api = FakeStickers({"a": "font", "b": "font", "c": None}, {"font": "Font"})
    resolver = CustomEmojiResolver(MemoryCache())
    await resolver.describe(api, _stats("a", "b", "c"))
    calls = (list(api.sticker_calls), list(api.title_calls))

    record = await resolver.snapshot(_with_entities("a", "b", "a", "c", "z"))

    assert (api.sticker_calls, api.title_calls) == calls  # cache only
    assert record == {
        "version": SNAPSHOT_VERSION,
        "count": 5,
        "ratio": 0.75,
        "entities": [
            {
                "type": "custom_emoji",
                "offset": 0,
                "length": 2,
                "custom_emoji_id": "a",
                "set_name": "font",
            },
            {
                "type": "custom_emoji",
                "offset": 2,
                "length": 2,
                "custom_emoji_id": "b",
                "set_name": "font",
            },
            {
                "type": "custom_emoji",
                "offset": 4,
                "length": 2,
                "custom_emoji_id": "a",
                "set_name": "font",
            },
            {
                "type": "custom_emoji",
                "offset": 6,
                "length": 2,
                "custom_emoji_id": "c",
                "set_name": "",
            },
            {
                "type": "custom_emoji",
                "offset": 8,
                "length": 2,
                "custom_emoji_id": "z",
                "set_name": None,
            },
        ],
        "sets": [{"name": "font", "title": "Font", "count": 3}],
    }


async def test_snapshot_without_cached_lookups_keeps_the_entities() -> None:
    record = await CustomEmojiResolver(MemoryCache()).snapshot(_with_entities("a", "b"))
    assert [e["set_name"] for e in record["entities"]] == [None, None]
    assert [e["custom_emoji_id"] for e in record["entities"]] == ["a", "b"]
    assert record["sets"] == []


async def test_snapshot_cache_failure_keeps_the_entities(caplog: pytest.LogCaptureFixture) -> None:
    record = await CustomEmojiResolver(BrokenCache()).snapshot(_with_entities("a"))
    assert record["entities"][0]["custom_emoji_id"] == "a"
    assert record["entities"][0]["set_name"] is None
    assert record["sets"] == []
    assert "cache unavailable for the record" in caplog.text
