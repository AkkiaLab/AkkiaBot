"""Contract tests: recorded / documented Telegram payloads through the real code.

The fixtures under ``fixtures/telegram`` are raw Bot API JSON (updates and
error responses), not built with :class:`~akkiabot_server.testing.UpdateFactory`.
They pin down two things the synthetic tests cannot:

* python-telegram-bot parses the update shapes Telegram actually sends, and our
  handlers classify them as intended (join, mute lifted, unban, ...);
* the Bot API error texts that the code treats as *expected* failures still
  produce the exception type and reason we rely on.

Where each fixture comes from, how it is sanitised and when to update it:
``fixtures/telegram/README.md``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from telegram import Bot, ChatMemberUpdated, ChatPermissions, TelegramObject, Update
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import filters

from akkiabot_server.bot.captcha import ban_lifted, joined, mute_lifted, restricted_by_admin
from akkiabot_server.bot.commands.config import message_not_modified
from akkiabot_server.bot.handlers.antispam import message_custom_emoji
from akkiabot_server.bot.handlers.group import expected_delete_failure
from akkiabot_server.bot.moderation_api import translate_errors
from akkiabot_server.runtime import Runtime
from akkiabot_server.services.chat_settings import Toggle
from akkiabot_server.services.moderation import ModerationApiError, RateLimitedError
from akkiabot_server.testing import BOT_ID, ApiError, FakeBotApi, metric_value

FIXTURES = Path(__file__).parent / "fixtures" / "telegram"
SOURCES = {"observed", "documented"}

# Placeholder identifiers every fixture must stick to (see the README).
FIXTURE_CHAT = -1001000000001
FIXTURE_USERS = {10001, 10002, BOT_ID}
#: ``chat_join_request.user_chat_id``: kept apart from the applicant's user id.
FIXTURE_PRIVATE_CHAT = 20001
_ID_KEYS = {"id", "user_chat_id", "chat_id"}


def _load(kind: str, name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / kind / f"{name}.json").read_text(encoding="utf-8"))


def _names(kind: str) -> set[str]:
    return {p.stem for p in (FIXTURES / kind).glob("*.json")}


def _ids(value: Any) -> Iterator[int]:
    if isinstance(value, dict):
        for key, item in value.items():  # pyright: ignore[reportUnknownVariableType]
            if key in _ID_KEYS and isinstance(item, int):
                yield item
            else:
                yield from _ids(item)
    elif isinstance(value, list):
        for item in value:  # pyright: ignore[reportUnknownVariableType]
            yield from _ids(item)


def _unparsed(obj: TelegramObject, path: str) -> Iterator[str]:
    """Paths of fields PTB did not map to an attribute (kept in ``api_kwargs``)."""
    for key in obj.api_kwargs:
        yield f"{path}.{key}"
    for name, value in obj._get_attrs(recursive=False).items():  # pyright: ignore[reportPrivateUsage]
        children = value if isinstance(value, tuple | list) else (value,)
        for child in children:  # pyright: ignore[reportUnknownVariableType]
            if isinstance(child, TelegramObject):
                yield from _unparsed(child, f"{path}.{name}")


def _update(name: str, bot: Bot) -> Update:
    payload = _load("updates", name)["payload"]
    update = Update.de_json(json.loads(json.dumps(payload)), bot)  # PTB pops keys
    assert update is not None
    return update


# ------------------------------------------------------------------ inventory

#: Update fixture -> the Update attribute it must populate.
UPDATE_KINDS: dict[str, str] = {
    "chat_member_joined_via_invite_link": "chat_member",
    "chat_member_joined_via_join_request": "chat_member",
    "chat_member_added_by_admin": "chat_member",
    "chat_member_rejoined_while_restricted": "chat_member",
    "chat_member_mute_lifted_by_admin": "chat_member",
    "chat_member_restricted_by_admin": "chat_member",
    "chat_member_unbanned_by_admin": "chat_member",
    "message_new_chat_members": "message",
    "message_left_chat_member": "message",
    "message_custom_emoji_text": "message",
    "chat_join_request": "chat_join_request",
    "my_chat_member_promoted_to_admin": "my_chat_member",
}


@dataclass(frozen=True, slots=True)
class ErrorExpectation:
    exception: type[TelegramError]
    delete_reason: str | None = None
    """What :func:`expected_delete_failure` returns (``None``: a real failure)."""
    translated: type[Exception] = ModerationApiError
    """What :func:`translate_errors` turns it into."""
    not_modified: bool = False


ERRORS: dict[str, ErrorExpectation] = {
    "delete_message_cant_be_deleted": ErrorExpectation(BadRequest, "not_deletable"),
    "delete_message_not_found": ErrorExpectation(BadRequest, "already_deleted"),
    "delete_message_not_enough_rights": ErrorExpectation(BadRequest, "no_permission"),
    "bot_kicked_from_supergroup": ErrorExpectation(Forbidden, "bot_not_in_chat"),
    "bot_not_member_of_supergroup": ErrorExpectation(Forbidden, "bot_not_in_chat"),
    "bot_blocked_by_user": ErrorExpectation(Forbidden),
    # Expected when deleting a notice, but a real failure when muting: the
    # classification is per call site, the text alone matches "not enough rights".
    "restrict_not_enough_rights": ErrorExpectation(BadRequest, "no_permission"),
    "too_many_requests": ErrorExpectation(RetryAfter, translated=RateLimitedError),
    "edit_message_not_modified": ErrorExpectation(BadRequest, not_modified=True),
}


def test_every_fixture_has_an_expectation() -> None:
    assert _names("updates") == set(UPDATE_KINDS)
    assert _names("errors") == set(ERRORS)


@pytest.mark.parametrize(
    ("kind", "name"),
    [("updates", n) for n in sorted(UPDATE_KINDS)] + [("errors", n) for n in sorted(ERRORS)],
)
def test_fixture_metadata_and_sanitising(kind: str, name: str) -> None:
    fixture = _load(kind, name)
    assert fixture["source"] in SOURCES
    assert fixture["reference"].startswith("https://core.telegram.org/")
    assert fixture["note"]
    body = fixture["payload"] if kind == "updates" else fixture["body"]
    # Only the documented placeholder ids: no real users, chats or bots.
    assert set(_ids(body)) <= FIXTURE_USERS | {FIXTURE_CHAT, FIXTURE_PRIVATE_CHAT}


# ------------------------------------------------------------------ updates


@pytest.mark.parametrize("name", sorted(UPDATE_KINDS))
async def test_update_parses_with_known_fields(runtime: Runtime, name: str) -> None:
    update = _update(name, runtime.application.bot)
    kind = UPDATE_KINDS[name]
    assert getattr(update, kind) is not None
    # Fields PTB does not know end up in api_kwargs; only the legacy ones the
    # fixture declares are allowed; anything else means PTB now maps these
    # fixture fields differently (fixed fixtures cannot see new live fields).
    assert sorted(_unparsed(update, "update")) == sorted(
        f"update.{p}" for p in _load("updates", name)["unparsed_fields"]
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("chat_member_joined_via_invite_link", "joined"),
        ("chat_member_joined_via_join_request", "joined"),
        ("chat_member_added_by_admin", "joined"),
        ("chat_member_rejoined_while_restricted", "joined"),
        ("chat_member_mute_lifted_by_admin", "mute_lifted"),
        ("chat_member_restricted_by_admin", "restricted_by_admin"),
        ("chat_member_unbanned_by_admin", "ban_lifted"),
    ],
)
async def test_chat_member_classification(runtime: Runtime, name: str, expected: str) -> None:
    change = _update(name, runtime.application.bot).chat_member
    assert isinstance(change, ChatMemberUpdated)
    old, new = change.old_chat_member, change.new_chat_member
    matches = {
        "joined": joined(old, new),
        "mute_lifted": mute_lifted(old, new),
        "ban_lifted": ban_lifted(old, new),
        "restricted_by_admin": restricted_by_admin(change, BOT_ID),
    }
    assert [k for k, v in matches.items() if v] == [expected]


@pytest.mark.parametrize(
    "name",
    [
        "chat_member_joined_via_invite_link",
        "chat_member_joined_via_join_request",
        "chat_member_added_by_admin",
    ],
)
async def test_join_update_starts_the_captcha(runtime: Runtime, api: FakeBotApi, name: str) -> None:
    await runtime.deps.chats.refresh(FIXTURE_CHAT, type="supergroup", title="Fixture Group")
    await runtime.deps.chat_settings.set_toggle(FIXTURE_CHAT, Toggle.CAPTCHA, True)
    await runtime.application.process_update(_update(name, runtime.application.bot))

    (mute,) = api.calls_to("restrictChatMember")
    assert (int(mute["chat_id"]), int(mute["user_id"])) == (FIXTURE_CHAT, 10001)
    assert int(api.calls_to("sendMessage")[-1]["chat_id"]) == FIXTURE_CHAT


@pytest.mark.parametrize("name", ["message_new_chat_members", "message_left_chat_member"])
async def test_service_message_is_recognised_and_deleted(
    runtime: Runtime, api: FakeBotApi, name: str
) -> None:
    update = _update(name, runtime.application.bot)
    assert filters.StatusUpdate.ALL.check_update(update)
    await runtime.application.process_update(update)
    (deleted,) = api.calls_to("deleteMessage")
    assert int(deleted["chat_id"]) == FIXTURE_CHAT


async def test_custom_emoji_entities_are_counted(runtime: Runtime) -> None:
    """UTF-16 entity offsets map onto the placeholders the antispam guard counts."""
    update = _update("message_custom_emoji_text", runtime.application.bot)
    assert filters.TEXT.check_update(update)
    assert update.message is not None
    stats = message_custom_emoji(update.message)
    assert stats is not None
    assert stats.count == 3
    assert stats.ids == ("5000000000000000001", "5000000000000000002", "5000000000000000001")
    assert stats.ratio == pytest.approx(3 / 5)  # 3 placeholders out of 5 visible characters
    # The raw UTF-16 offsets/lengths are kept as sent, for the audit record.
    assert [(e.offset, e.length, e.custom_emoji_id) for e in stats.entities] == [
        (0, 2, "5000000000000000001"),
        (2, 2, "5000000000000000002"),
        (5, 2, "5000000000000000001"),
    ]


async def test_join_request_notice_goes_to_the_applicant(runtime: Runtime, api: FakeBotApi) -> None:
    await runtime.application.process_update(_update("chat_join_request", runtime.application.bot))
    (sent,) = api.calls_to("sendMessage")
    request = _load("updates", "chat_join_request")["payload"]["chat_join_request"]
    assert request["user_chat_id"] != request["from"]["id"]
    assert sent["chat_id"] == FIXTURE_PRIVATE_CHAT


async def test_bot_promotion_records_the_chat(runtime: Runtime) -> None:
    update = _update("my_chat_member_promoted_to_admin", runtime.application.bot)
    await runtime.application.process_update(update)
    assert await runtime.deps.chat_settings.describe(FIXTURE_CHAT) is not None


# ------------------------------------------------------------------ errors


#: How each fixture's method is called (the arguments do not matter, only the reply).
_CALLS: dict[str, Callable[[Bot], Awaitable[Any]]] = {
    "deleteMessage": lambda bot: bot.delete_message(FIXTURE_CHAT, 1),
    "sendMessage": lambda bot: bot.send_message(10001, "text"),
    "restrictChatMember": lambda bot: bot.restrict_chat_member(
        FIXTURE_CHAT, 10001, ChatPermissions.no_permissions()
    ),
    "editMessageText": lambda bot: bot.edit_message_text(
        "text", chat_id=FIXTURE_CHAT, message_id=1
    ),
}


def _reply_with_fixture(api: FakeBotApi, name: str) -> str:
    """Make the fixture's method answer with its raw response; returns the method."""
    fixture = _load("errors", name)
    raw = json.dumps(fixture["body"]).encode()

    def respond(_params: dict[str, Any]) -> Any:
        raise ApiError("", status=fixture["status"], raw_body=raw)

    api.respond(fixture["method"], respond)
    return fixture["method"]


def test_every_error_method_can_be_called() -> None:
    assert {_load("errors", n)["method"] for n in ERRORS} <= set(_CALLS)


# PTB 22.2+ warns while building ``RetryAfter`` from an int (see moderation_api).
_PTB_RETRY_AFTER_WARNING = pytest.mark.filterwarnings(
    "ignore::telegram.warnings.PTBDeprecationWarning"
)


@_PTB_RETRY_AFTER_WARNING
@pytest.mark.parametrize("name", sorted(ERRORS))
async def test_error_response_classification(runtime: Runtime, api: FakeBotApi, name: str) -> None:
    expectation = ERRORS[name]
    method = _reply_with_fixture(api, name)
    with pytest.raises(TelegramError) as caught:
        await _CALLS[method](runtime.application.bot)
    error = caught.value

    assert type(error) is expectation.exception
    assert expected_delete_failure(error) == expectation.delete_reason
    with pytest.raises(expectation.translated), translate_errors():
        raise error
    if isinstance(error, BadRequest):
        assert message_not_modified(error) is expectation.not_modified


@_PTB_RETRY_AFTER_WARNING
@pytest.mark.parametrize(
    "name", sorted(n for n in ERRORS if _load("errors", n)["method"] == "deleteMessage")
)
async def test_service_message_delete_failure_logging(
    runtime: Runtime, api: FakeBotApi, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    _reply_with_fixture(api, name)
    api_errors = metric_value("akkiabot_telegram_api_errors_total", method="deleteMessage")
    with caplog.at_level(logging.INFO):
        await runtime.application.process_update(
            _update("message_new_chat_members", runtime.application.bot)
        )

    reason = ERRORS[name].delete_reason
    if reason is None:
        (record,) = [r for r in caplog.records if r.message == "failed to delete service message"]
        assert record.levelno == logging.WARNING
        assert metric_value("akkiabot_telegram_api_errors_total", method="deleteMessage") == (
            api_errors + 1
        )
    else:
        (record,) = [r for r in caplog.records if r.message == "service message not deleted"]
        assert (record.levelno, record.__dict__["reason"]) == (logging.INFO, reason)
        assert metric_value("akkiabot_telegram_api_errors_total", method="deleteMessage") == (
            api_errors
        )
