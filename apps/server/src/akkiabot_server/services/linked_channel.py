"""The channel linked to a group (its discussion group), looked up and cached.

Messages sent in a group "as a channel" carry ``sender_chat``. Three kinds are
told apart:

* the group itself: an anonymous administrator;
* the group's linked channel: its posts are forwarded automatically
  (``is_automatic_forward``) and its administrators may also write as the
  channel;
* any other channel: a channel identity used by an ordinary member, which spam
  checks and moderation commands handle like a member (banned with
  ``banChatSenderChat``).

The first two are never acted upon. The linked channel comes from ``getChat``
(``linked_chat_id``) and is cached for a while: groups rarely change it.
Callers treat lookup failures as "unknown" and leave the message alone.
"""

from __future__ import annotations

from typing import Protocol

from akkiabot_core.cache import Cache

_KEY = "linked_chat:"
_NONE = "none"


class LinkedChatApi(Protocol):
    async def get_linked_chat_id(self, chat_id: int) -> int | None:
        """``linked_chat_id`` of the group (``getChat``); raises like :class:`ModerationApi`."""
        ...


class LinkedChannels:
    def __init__(self, cache: Cache, *, ttl: int = 3600) -> None:
        self._cache = cache
        self._ttl = ttl

    async def get(self, api: LinkedChatApi, chat_id: int) -> int | None:
        """The group's linked channel id (``None`` without one); errors propagate."""
        cached = await self._cache.get(f"{_KEY}{chat_id}")
        if cached is not None:
            return int(cached) if cached != _NONE else None
        linked = await api.get_linked_chat_id(chat_id)
        await self._cache.set(
            f"{_KEY}{chat_id}", str(linked) if linked is not None else _NONE, self._ttl
        )
        return linked
