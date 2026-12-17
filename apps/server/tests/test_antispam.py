"""Group spam checks and ``/spam`` through the real PTB application,
a fake Bot API and a fake OpenAI-compatible endpoint."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import sentry_sdk
import sentry_sdk.integrations as sentry_integrations
from openai.resources.chat.completions import AsyncCompletions

from akkiabot_antispam.testing import FakeLlm, RecordingTracer, completion, error, verdict_json
from akkiabot_core.cache import MemoryCache
from akkiabot_core.config import ObservabilitySettings
from akkiabot_core.db import (
    ChatMemberRepository,
    MessageLog,
    MessageLogRepository,
    Restriction,
    session_scope,
)
from akkiabot_core.db.migrate import upgrade_engine
from akkiabot_core.observability import init_sentry
from akkiabot_core.observability import sentry as core_sentry
from akkiabot_server.runtime import Runtime
from akkiabot_server.services.chat_settings import Toggle
from akkiabot_server.services.llm import build_llm
from akkiabot_server.testing import (
    BOT_ID,
    BOT_USER,
    CHANNEL_BOT_USER,
    FakeBotApi,
    UpdateFactory,
    chat_full_info,
    chat_responder,
    member_responder,
    metric_value,
)

from .conftest import MakeSettings
from .test_instrumentation import MOCK_SENTRY_DSN, CapturingTransport

CHAT = -1001234567890
OWNER_ID, MEMBER_ID, SPAMMER_ID, ADMIN_ID = 1, 4, 42, 2


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture
def llm() -> FakeLlm:
    return FakeLlm()


@pytest.fixture
def tracer() -> RecordingTracer:
    return RecordingTracer()


@pytest.fixture
async def runtime(
    make_settings: MakeSettings, api: FakeBotApi, llm: FakeLlm, tracer: RecordingTracer
) -> AsyncIterator[Runtime]:
    """Runtime with an LLM configured (FakeLlm) and no real delays."""
    settings = make_settings(llm={"model": "test-model"})
    rt = Runtime.build(
        settings,
        cache=MemoryCache(),
        request=api,
        get_updates_request=api,
        llm=build_llm(settings, client=llm.client(), tracer=tracer),
    )
    rt.deps.antispam.sleep = _no_sleep
    await upgrade_engine(rt.engine)
    await rt.application.initialize()
    try:
        yield rt
    finally:
        await rt.deps.background.drain()
        await rt.deps.background.aclose()
        await rt.application.shutdown()
        await rt.llm.aclose()
        await rt.http.aclose()
        await rt.engine.dispose()


@pytest.fixture
def members(api: FakeBotApi) -> dict[int, dict[str, Any]]:
    table = {
        OWNER_ID: UpdateFactory.chat_member(UpdateFactory.user(OWNER_ID, "Owner"), "creator"),
        ADMIN_ID: UpdateFactory.chat_member(
            UpdateFactory.user(ADMIN_ID, "Ad_min"), "administrator"
        ),
        MEMBER_ID: UpdateFactory.chat_member(UpdateFactory.user(MEMBER_ID, "Member")),
        SPAMMER_ID: UpdateFactory.chat_member(UpdateFactory.user(SPAMMER_ID, "Spam*Bot")),
    }
    api.respond("getChatMember", member_responder(table))
    return table


class Group:
    def __init__(self, runtime: Runtime, updates: UpdateFactory) -> None:
        self.runtime = runtime
        self.updates = updates
        self.chat = updates.group(CHAT, "Group")

    def user(self, user_id: int) -> dict[str, Any]:
        names = {OWNER_ID: "Owner", MEMBER_ID: "Member", SPAMMER_ID: "Spam*Bot", ADMIN_ID: "Ad_min"}
        return self.updates.user(user_id, names.get(user_id, "User"))

    async def say(self, user_id: int, text: str | None = "hello", **fields: Any) -> dict[str, Any]:
        update = self.updates.message(text, chat=self.chat, from_user=self.user(user_id), **fields)
        await self.process(update)
        assert update.message is not None
        return update.message.to_dict()

    async def say_emoji(
        self, user_id: int, *parts: str | tuple[str, str], caption: bool = False, **fields: Any
    ) -> dict[str, Any]:
        """A message with custom emoji (see :func:`with_custom_emoji`)."""
        content = with_custom_emoji(*parts, caption=caption)
        return await self.say(user_id, content.pop("text", None), **content, **fields)

    async def process(self, update: Any) -> None:
        await self.runtime.application.process_update(update)
        await self.runtime.deps.background.drain()

    async def enable(self) -> None:
        # Any message makes the chat known (the first one is not checked: switch off).
        await self.say(OWNER_ID, "hi")
        await self.runtime.deps.chat_settings.set_toggle(CHAT, Toggle.ANTISPAM, True)


@pytest.fixture
def group(runtime: Runtime, updates: UpdateFactory) -> Group:
    return Group(runtime, updates)


def deleted_ids(api: FakeBotApi) -> list[int]:
    ids: list[int] = []
    for params in api.calls_to("deleteMessages"):
        raw = params["message_ids"]
        ids += json.loads(raw) if isinstance(raw, str) else raw
    return sorted(ids)


def verdicts(action: str, verdict: str) -> float:
    return metric_value("akkiabot_antispam_verdict_total", verdict=verdict, action=action)


# ------------------------------------------------------------- group messages


async def test_new_member_spam_is_removed(
    runtime: Runtime,
    api: FakeBotApi,
    llm: FakeLlm,
    tracer: RecordingTracer,
    group: Group,
    members: dict[int, dict[str, Any]],
) -> None:
    await group.enable()
    earlier = await group.say(SPAMMER_ID, "大家好")  # checked, not spam (default answer 0)
    api.clear()
    removed = verdicts("removed", "spam")
    llm.queue(verdict_json(True, "gambling", 0.97))

    spam = await group.say(SPAMMER_ID, "注册即送888彩金，提款秒到")

    assert llm.last()["messages"][1]["content"] == "注册即送888彩金，提款秒到"
    # The message, then (delayed) the logged history, then (delayed) the notice.
    assert deleted_ids(api) == sorted(
        [spam["message_id"], earlier["message_id"], spam["message_id"], 10_000]
    )
    (restrict,) = api.calls_to("restrictChatMember")
    assert int(restrict["user_id"]) == SPAMMER_ID
    permissions = restrict["permissions"]
    permissions = json.loads(permissions) if isinstance(permissions, str) else permissions
    assert not any(permissions.values())
    notice = api.calls_to("sendMessage")[0]
    assert notice["parse_mode"] == "MarkdownV2"
    assert notice["text"] == (
        "\\[Anti SPAM\\]\n内容命中反垃圾策略\n用户："
        f"[Sp…ot](tg://user?id={SPAMMER_ID})\n动作：删除消息、禁言"
    )
    async with session_scope(runtime.session_factory) as session:
        row = await MessageLogRepository(session).get(CHAT, spam["message_id"])
        assert row is not None
        assert row.text == "注册即送888彩金，提款秒到"  # kept for auditing
        assert row.spam_verdict is not None
        assert row.spam_verdict["is_spam"] is True
        assert row.spam_verdict["category"] == "gambling"
        assert row.spam_verdict["prompt_version"] == "antispam-v2"
        member = await ChatMemberRepository(session).get(CHAT, SPAMMER_ID)
        assert member is not None
        assert member.restriction is Restriction.SPAM_MUTE
        # The ham message's row was purged with the history.
        assert await MessageLogRepository(session).get(CHAT, earlier["message_id"]) is None
    assert verdicts("removed", "spam") == removed + 1
    # Every classification is traced (Langfuse): the ham message and the spam one.
    assert len(tracer.generations) == 2
    assert tracer.generations[-1]["start"]["prompt_version"] == "antispam-v2"
    assert tracer.generations[-1]["end"]["usage"].total_tokens == 128


@pytest.mark.usefixtures("members")
async def test_spam_notice_shows_only_a_name_fragment(
    api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    """The ad in the spammer's name / @username is not repeated by the notice."""
    await group.enable()
    api.clear()
    llm.queue(verdict_json(True, "gambling", 0.97))
    advert = group.updates.user(
        SPAMMER_ID, "vcc 虚拟卡番茄", last_name="0开卡费 政策置顶", username="spam_channel"
    )
    await group.process(group.updates.message("彩金", chat=group.chat, from_user=advert))

    (restrict,) = api.calls_to("restrictChatMember")
    assert int(restrict["user_id"]) == SPAMMER_ID
    notice = api.calls_to("sendMessage")[0]["text"]
    assert f"用户：[vc…置顶](tg://user?id={SPAMMER_ID})" in notice
    assert "虚拟卡" not in notice
    assert "spam_channel" not in notice


async def test_check_does_not_block_update_processing(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    llm.queue(verdict_json(True))
    update = group.updates.message("buy now", chat=group.chat, from_user=group.user(SPAMMER_ID))
    await runtime.application.process_update(update)
    # The handler only scheduled the check; nothing was classified yet.
    assert len(runtime.deps.background) == 1
    assert llm.requests == []
    await runtime.deps.background.drain()
    assert len(llm.requests) == 1


async def test_disabled_group_is_not_checked(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.say(SPAMMER_ID, "buy now")
    await runtime.deps.chat_settings.set_toggle(CHAT, Toggle.ANTISPAM, True)
    await group.say(SPAMMER_ID, "buy now")
    await runtime.deps.chat_settings.set_toggle(CHAT, Toggle.ANTISPAM, False)
    await group.say(SPAMMER_ID, "buy now")
    assert len(llm.requests) == 1  # only while the switch was on
    assert len(runtime.deps.background) == 0


async def test_members_with_more_than_n_messages_are_exempt(
    runtime: Runtime, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    exempt = verdicts("exempt", "skipped")
    for i in range(5):
        await group.say(MEMBER_ID, f"message {i}")
    # Messages 1-3 are checked; from the 4th on the member has more than 3.
    assert len(llm.requests) == 3
    assert verdicts("exempt", "skipped") == exempt + 2


async def test_ham_verdict_is_stored_without_text(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    llm.queue(verdict_json(False))
    ham = verdicts("none", "ham")
    message = await group.say(MEMBER_ID, "今天天气真好啊")
    assert api.calls_to("deleteMessages") == []
    assert api.calls_to("restrictChatMember") == []
    async with session_scope(runtime.session_factory) as session:
        row = await MessageLogRepository(session).get(CHAT, message["message_id"])
    assert row is not None
    assert row.spam_verdict is not None
    assert row.spam_verdict["is_spam"] is False
    assert row.text is None
    assert verdicts("none", "ham") == ham + 1


async def test_llm_failure_fails_open(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    llm.queue(error(500, "upstream down"))
    errors = metric_value("akkiabot_antispam_llm_errors_total", error="api_error")
    failed = verdicts("none", "error")
    await group.say(SPAMMER_ID, "注册即送888彩金")
    assert api.calls_to("deleteMessages") == []
    assert api.calls_to("restrictChatMember") == []
    assert metric_value("akkiabot_antispam_llm_errors_total", error="api_error") == errors + 1
    assert verdicts("none", "error") == failed + 1


@pytest.fixture(params=[True, False], ids=["openai-integration-off", "control-sdk-default"])
def sentry_events(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[bool, list[dict[str, Any]]]]:
    """Sentry via the app's ``init_sentry``; the control run restores the SDK default
    (OpenAI integration auto-enabled) to prove the assertions catch the misreport."""
    disabled = bool(request.param)
    # The SDK decides each integration once per process (``setup_once`` patches the
    # openai classes for good). Toggle only the ``openai`` entry of its bookkeeping so
    # both runs work in any order and later tests never see the integration enabled.
    processed: set[str] = sentry_integrations._processed_integrations  # pyright: ignore[reportPrivateUsage]
    installed: set[str] = sentry_integrations._installed_integrations  # pyright: ignore[reportPrivateUsage]
    patched = AsyncCompletions.create.__code__.co_name.startswith("_sentry_patched")
    installed.discard("openai")
    if not disabled:
        monkeypatch.setattr(core_sentry, "disabled_integrations", list)
        if patched:
            installed.add("openai")
        else:
            processed.discard("openai")
    transport = CapturingTransport()
    real_init = sentry_sdk.init

    def init_with_transport(**kwargs: Any) -> Any:
        return real_init(transport=transport, **kwargs)

    monkeypatch.setattr(sentry_sdk, "init", init_with_transport)
    settings = ObservabilitySettings(sentry_dsn=MOCK_SENTRY_DSN)  # pyright: ignore[reportArgumentType]
    assert init_sentry(settings, release="akkiabot@test")
    try:
        yield disabled, transport.events
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(None)
        installed.discard("openai")
        processed.add("openai")


async def test_handled_llm_error_is_not_reported_to_sentry(
    sentry_events: tuple[bool, list[dict[str, Any]]],
    llm: FakeLlm,
    group: Group,
    api: FakeBotApi,
    caplog: pytest.LogCaptureFixture,
) -> None:
    disabled, events = sentry_events
    assert ("openai" not in sentry_sdk.get_client().integrations) is disabled
    with sentry_sdk.isolation_scope(), sentry_sdk.new_scope():
        await group.enable()
        llm.queue(error(500, "upstream down"))
        errors = metric_value("akkiabot_antispam_llm_errors_total", error="api_error")
        failed = verdicts("none", "error")
        with caplog.at_level(logging.WARNING):
            await group.say(SPAMMER_ID, "注册即送888彩金")
        # Business fail-open, metric and warning log are unaffected.
        assert api.calls_to("deleteMessages") == []
        assert api.calls_to("restrictChatMember") == []
        assert metric_value("akkiabot_antispam_llm_errors_total", error="api_error") == errors + 1
        assert verdicts("none", "error") == failed + 1
        assert any(r.message == "antispam: llm api error" for r in caplog.records)

        # An unrelated error afterwards is still reported, without a leaked ``chat`` name.
        try:
            raise RuntimeError("unrelated")
        except RuntimeError:
            sentry_sdk.capture_exception()
        sentry_sdk.flush()

    unhandled = [
        e
        for e in events
        for v in e.get("exception", {}).get("values", [])
        if v.get("mechanism", {}).get("type") == "openai"
    ]
    unrelated = [
        e
        for e in events
        if any(v.get("type") == "RuntimeError" for v in e.get("exception", {}).get("values", []))
    ]
    assert len(unrelated) == 1
    leaked = str(unrelated[0].get("transaction") or "").startswith("chat ")
    if disabled:
        assert unhandled == []
        assert not leaked
    else:  # control: the SDK default reproduces both symptoms
        assert unhandled
        assert leaked


async def test_structured_output_fallback_through_the_bot(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group, members: dict[int, Any]
) -> None:
    await group.enable()
    llm.queue(error(400, "response_format not supported"), completion("1"))
    await group.say(SPAMMER_ID, "看我主页日入2W")
    assert "response_format" not in llm.last()
    assert len(api.calls_to("restrictChatMember")) == 1


async def test_admin_spam_is_not_acted_upon(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group, members: dict[int, Any]
) -> None:
    await group.enable()
    llm.queue(verdict_json(True))
    admin = verdicts("admin", "spam")
    await group.say(ADMIN_ID, "招聘兼职，日结300+")
    assert api.calls_to("deleteMessages") == []
    assert api.calls_to("restrictChatMember") == []
    assert verdicts("admin", "spam") == admin + 1


async def test_media_caption_is_checked(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group, members: dict[int, Any]
) -> None:
    await group.enable()
    llm.queue(verdict_json(True))
    photo = [{"file_id": "p", "file_unique_id": "p", "width": 1, "height": 1}]
    await group.say(SPAMMER_ID, None, photo=photo, caption="加我拉你进福利群")
    assert llm.last()["messages"][1]["content"] == "加我拉你进福利群"
    assert len(api.calls_to("restrictChatMember")) == 1


async def test_anonymous_admins_linked_posts_bots_and_empty_messages_are_skipped(
    runtime: Runtime, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    anonymous_admin = {"sender_chat": group.chat}
    linked_post = {"sender_chat": LINKED_CHANNEL, "is_automatic_forward": True}
    for fields in (anonymous_admin, linked_post):
        await group.process(
            group.updates.message("buy now", chat=group.chat, from_user=CHANNEL_BOT_USER, **fields)
        )
    await group.process(group.updates.message("buy now", chat=group.chat, from_user=BOT_USER))
    sticker = {
        "file_id": "s",
        "file_unique_id": "s",
        "width": 1,
        "height": 1,
        "is_animated": False,
        "is_video": False,
        "type": "regular",
    }
    await group.say(SPAMMER_ID, None, sticker=sticker)
    await group.say(SPAMMER_ID, "/help")  # commands are not classified
    assert llm.requests == []


async def test_redelivered_message_is_checked_once(
    runtime: Runtime, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    update = group.updates.message("hello", chat=group.chat, from_user=group.user(MEMBER_ID))
    await group.process(update)
    await group.process(update)
    assert len(llm.requests) == 1


async def test_missing_rights_are_reported(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group, members: dict[int, Any]
) -> None:
    await group.enable()
    api.fail("restrictChatMember", "Bad Request: not enough rights")
    api.fail("deleteMessages", "Bad Request: message can't be deleted")
    llm.queue(verdict_json(True))
    failed = verdicts("failed", "spam")
    await group.say(SPAMMER_ID, "buy now")
    notice = api.sent_texts()[0]
    assert "动作：删除消息失败、禁言失败" in notice
    assert "请确认机器人具有删除消息和封禁成员权限" in notice
    assert verdicts("failed", "spam") == failed + 1
    async with session_scope(runtime.session_factory) as session:
        member = await ChatMemberRepository(session).get(CHAT, SPAMMER_ID)
    assert member is not None
    assert member.restriction is Restriction.NONE


async def test_without_llm_nothing_is_classified(
    make_settings: MakeSettings, api: FakeBotApi
) -> None:
    rt = Runtime.build(make_settings(), cache=MemoryCache(), request=api, get_updates_request=api)
    assert rt.deps.antispam.classifier is None
    await rt.llm.aclose()
    await rt.http.aclose()
    await rt.engine.dispose()


# ----------------------------------------------------------------------- /spam


@pytest.fixture
def profiles(api: FakeBotApi) -> None:
    def get_chat(params: dict[str, Any]) -> dict[str, Any]:
        user_id = int(params["chat_id"])
        return {
            "id": user_id,
            "type": "private",
            "first_name": "Spam*Bot",
            "bio": "日结兼职，私聊",
            "accent_color_id": 0,
            "max_reaction_count": 0,
            "accepted_gift_types": {
                "unlimited_gifts": False,
                "limited_gifts": False,
                "unique_gifts": False,
                "premium_subscription": False,
                "gifts_from_channels": False,
            },
        }

    api.respond("getChat", get_chat)
    api.respond(
        "getChatAdministrators",
        lambda _params: [
            UpdateFactory.chat_member(UpdateFactory.user(OWNER_ID, "Owner"), "creator"),
            UpdateFactory.chat_member(UpdateFactory.user(ADMIN_ID, "Ad_min"), "administrator"),
            UpdateFactory.chat_member(BOT_USER, "administrator"),
        ],
    )


async def _report(group: Group, by: int, target: dict[str, Any]) -> None:
    await group.process(
        group.updates.message("/spam", chat=group.chat, from_user=group.user(by), reply_to=target)
    )


@pytest.mark.usefixtures("members", "profiles")
async def test_admin_report_bans_directly(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    target = await group.say(SPAMMER_ID, "buy now")
    api.clear()
    await _report(group, OWNER_ID, target)
    assert [int(c["user_id"]) for c in api.calls_to("banChatMember")] == [SPAMMER_ID]
    assert api.sent_texts()[-1] == (
        f"[Sp…ot](tg://user?id={SPAMMER_ID}) 已被封禁（垃圾信息），删除了 1 条消息。"
    )
    assert llm.requests == []
    assert metric_value("akkiabot_command_total", command="spam", result="admin_ban") >= 1


@pytest.mark.usefixtures("members", "profiles")
async def test_admin_report_receipt_after_the_command_vanished(
    runtime: Runtime, api: FakeBotApi, group: Group
) -> None:
    """The /spam message disappears while the ban runs; the ban happens
    once, is counted as done and the receipt still reaches the chat."""
    target = await group.say(SPAMMER_ID, "buy now")
    api.clear()
    report = group.updates.message(
        "/spam", chat=group.chat, from_user=group.user(OWNER_ID), reply_to=target
    )
    assert report.message is not None
    report_id = report.message.message_id

    def ban(_params: dict[str, Any]) -> bool:
        api.vanish(report_id)
        return True

    api.respond("banChatMember", ban)
    done = metric_value("akkiabot_command_total", command="spam", result="admin_ban")
    errors = metric_value("akkiabot_command_total", command="spam", result="error")

    await group.process(report)

    assert [int(c["user_id"]) for c in api.calls_to("banChatMember")] == [SPAMMER_ID]
    assert api.sent_texts() == [
        f"[Sp…ot](tg://user?id={SPAMMER_ID}) 已被封禁（垃圾信息），删除了 1 条消息。"
    ]
    assert metric_value("akkiabot_command_total", command="spam", result="admin_ban") == done + 1
    assert metric_value("akkiabot_command_total", command="spam", result="error") == errors


@pytest.mark.usefixtures("members", "profiles")
async def test_member_report_judged_spam_bans(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, tracer: RecordingTracer, group: Group
) -> None:
    target = await group.say(SPAMMER_ID, "看我主页日入2W")
    api.clear()
    llm.queue(verdict_json(True, "ad"))
    banned = verdicts("report_ban", "spam")

    await _report(group, MEMBER_ID, target)

    assert api.sent_texts() == ["举报已收到，正在进行机器审核……"]
    assert llm.last()["messages"][1]["content"] == (
        "发送者名字: Spam*Bot\n发送者简介: 日结兼职，私聊\n消息内容: 看我主页日入2W"
    )
    assert [int(c["user_id"]) for c in api.calls_to("banChatMember")] == [SPAMMER_ID]
    (edit,) = api.calls_to("editMessageText")
    assert edit["parse_mode"] == "MarkdownV2"
    assert edit["text"] == (
        f"举报成立：判定为垃圾信息，已封禁 [Sp…ot](tg://user?id={SPAMMER_ID})，删除了 1 条消息。"
    )
    async with session_scope(runtime.session_factory) as session:
        member = await ChatMemberRepository(session).get(CHAT, SPAMMER_ID)
        assert member is not None
        assert (member.restriction, member.restricted_by) == (Restriction.ADMIN_BAN, BOT_ID)
        row = await MessageLogRepository(session).get(CHAT, target["message_id"])
        assert row is not None
        assert row.text == "看我主页日入2W"  # audit row survives the purge
    assert verdicts("report_ban", "spam") == banned + 1
    assert tracer.generations[-1]["start"]["input"][1]["content"].startswith("发送者名字")


@pytest.mark.usefixtures("members", "profiles")
async def test_member_report_judged_ham_calls_admins(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    target = await group.say(SPAMMER_ID, "今天天气真好啊")
    api.clear()
    llm.queue(verdict_json(False))
    await _report(group, MEMBER_ID, target)
    assert api.calls_to("banChatMember") == []
    (edit,) = api.calls_to("editMessageText")
    assert edit["text"] == (
        "未判定为垃圾信息，请管理员人工审核被举报的消息。\n"
        f"[Owner](tg://user?id={OWNER_ID}) [Ad\\_min](tg://user?id={ADMIN_ID})"
    )


@pytest.mark.usefixtures("members", "profiles")
async def test_report_without_llm_calls_admins(
    make_settings: MakeSettings, api: FakeBotApi, updates: UpdateFactory
) -> None:
    rt = Runtime.build(make_settings(), cache=MemoryCache(), request=api, get_updates_request=api)
    await upgrade_engine(rt.engine)
    await rt.application.initialize()
    try:
        group = Group(rt, UpdateFactory(rt.application.bot))
        target = await group.say(SPAMMER_ID, "buy now")
        await _report(group, MEMBER_ID, target)
        (edit,) = api.calls_to("editMessageText")
        assert edit["text"].startswith("暂时无法自动审核，请管理员人工审核被举报的消息。")
        assert api.calls_to("banChatMember") == []
    finally:
        await rt.deps.background.aclose()
        await rt.application.shutdown()
        await rt.http.aclose()
        await rt.engine.dispose()


@pytest.mark.usefixtures("members", "profiles")
async def test_report_rules(runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group) -> None:
    admin_message = await group.say(ADMIN_ID, "hello")
    own = await group.say(MEMBER_ID, "hello")
    target = await group.say(SPAMMER_ID, "hello")
    api.clear()
    await _report(group, MEMBER_ID, admin_message)
    await _report(group, MEMBER_ID, own)
    for _ in range(4):  # default limit: 3 reports per 5 minutes
        await _report(group, MEMBER_ID, target)
    texts = api.sent_texts()
    assert texts[0] == "无法举报管理员或群主。"
    assert texts[1] == "不能举报自己。"
    assert texts[2:5] == ["举报已收到，正在进行机器审核……"] * 3
    assert texts[5].startswith("举报过于频繁，请 ")
    assert len(llm.requests) == 3


@pytest.mark.usefixtures("members", "profiles")
async def test_report_requires_reply(runtime: Runtime, api: FakeBotApi, group: Group) -> None:
    await group.process(
        group.updates.message("/spam", chat=group.chat, from_user=group.user(MEMBER_ID))
    )
    assert api.sent_texts() == [
        "此命令需要以回复的方式使用，将举报被回复的成员。\n用法：/spam（回复要举报的消息）\n"
        "如果你已回复某条消息，它可能已被删除（例如已被自动反垃圾处理）。"
    ]


@pytest.mark.usefixtures("members", "profiles")
async def test_report_without_bio_is_still_judged(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    api.fail("getChat", "Bad Request: chat not found")
    target = await group.say(SPAMMER_ID, "buy now")
    llm.queue(verdict_json(False))
    await _report(group, MEMBER_ID, target)
    assert llm.last()["messages"][1]["content"] == "发送者名字: Spam*Bot\n消息内容: buy now"
    assert len(api.calls_to("editMessageText")) == 1


# --------------------------------------------------------------- custom emoji

LETTERS = "🅰🅱🅲🅳🅴🅵🅶🅷"  # placeholders; the pictures come from the sticker sets
#: custom_emoji_id -> sticker set (synthetic ids and sets)
EMOJI_SETS = {f"5000{i}": "fixture_letters_font" for i in range(6)} | {
    "60001": "fixture_cats",
    "60002": None,  # a custom emoji outside any set
}
SET_TITLES = {"fixture_letters_font": "Fixture Letters Font", "fixture_cats": "Fixture Cats"}


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def with_custom_emoji(*parts: str | tuple[str, str], caption: bool = False) -> dict[str, Any]:
    """Message fields for ``parts``: plain text, or ``(placeholder, custom_emoji_id)``."""
    text, entities = "", []
    for part in parts:
        if isinstance(part, tuple):
            placeholder, emoji_id = part
            entities.append(
                {
                    "type": "custom_emoji",
                    "offset": _utf16_len(text),
                    "length": _utf16_len(placeholder),
                    "custom_emoji_id": emoji_id,
                }
            )
            text += placeholder
        else:
            text += part
    if caption:
        return {"caption": text, "caption_entities": entities}
    return {"text": text, "entities": entities}


def letters(count: int) -> list[tuple[str, str]]:
    return [(LETTERS[i % len(LETTERS)], f"5000{i % 6}") for i in range(count)]


def _sticker(emoji_id: str) -> dict[str, Any]:
    sticker: dict[str, Any] = {
        "file_id": f"file-{emoji_id}",
        "file_unique_id": f"unique-{emoji_id}",
        "type": "custom_emoji",
        "width": 100,
        "height": 100,
        "is_animated": False,
        "is_video": False,
        "emoji": "🔤",
        "custom_emoji_id": emoji_id,
    }
    if EMOJI_SETS[emoji_id]:
        sticker["set_name"] = EMOJI_SETS[emoji_id]
    return sticker


@pytest.fixture
def sticker_api(api: FakeBotApi) -> FakeBotApi:
    def stickers(params: dict[str, Any]) -> list[dict[str, Any]]:
        raw = params["custom_emoji_ids"]
        ids = json.loads(raw) if isinstance(raw, str) else raw
        return [_sticker(i) for i in ids if i in EMOJI_SETS]

    def sticker_set(params: dict[str, Any]) -> dict[str, Any]:
        name = params["name"]
        return {
            "name": name,
            "title": SET_TITLES[name],
            "sticker_type": "custom_emoji",
            "stickers": [],
        }

    api.respond("getCustomEmojiStickers", stickers)
    api.respond("getStickerSet", sticker_set)
    return api


def emoji_checks(result: str, source: str = "message") -> float:
    return metric_value("akkiabot_antispam_custom_emoji_checks_total", source=source, result=result)


@pytest.mark.usefixtures("members")
async def test_custom_emoji_spam_gets_the_sticker_sets(
    sticker_api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    """The LLM sees which sets the emoji come from, not only the placeholders."""
    await group.enable()
    sticker_api.clear()
    resolved = emoji_checks("resolved")
    llm.queue(verdict_json(True, "ad"))

    spam = await group.say_emoji(SPAMMER_ID, *letters(6), ("😺", "60001"), " ", ("✨", "60002"))

    assert llm.last()["messages"][1]["content"] == (
        "自定义表情: 8 个，占可见字符 100%\n"
        "表情包: 「Fixture Letters Font」(fixture_letters_font) 6 个；"
        "「Fixture Cats」(fixture_cats) 1 个\n"
        f"消息内容: {spam['text']}"
    )
    assert len(sticker_api.calls_to("getCustomEmojiStickers")) == 1
    assert sorted(p["name"] for p in sticker_api.calls_to("getStickerSet")) == [
        "fixture_cats",
        "fixture_letters_font",
    ]
    assert spam["message_id"] in deleted_ids(sticker_api)
    assert len(sticker_api.calls_to("restrictChatMember")) == 1
    assert emoji_checks("resolved") == resolved + 1


@pytest.mark.usefixtures("members")
async def test_custom_emoji_lookups_are_cached(
    sticker_api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    await group.say_emoji(SPAMMER_ID, *letters(6))  # ham by default
    sticker_api.clear()

    await group.say_emoji(SPAMMER_ID, *letters(7))

    assert "Fixture Letters Font" in llm.last()["messages"][1]["content"]
    assert sticker_api.calls_to("getCustomEmojiStickers") == []
    assert sticker_api.calls_to("getStickerSet") == []


@pytest.mark.usefixtures("members")
async def test_few_custom_emoji_keep_the_plain_input(
    sticker_api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    below = emoji_checks("below_threshold")
    # Enough emoji but mostly text, then mostly emoji but too few.
    mixed = await group.say_emoji(SPAMMER_ID, "今天的发布会真不错，大家辛苦了", *letters(5))
    assert llm.last()["messages"][1]["content"] == mixed["text"]
    few = await group.say_emoji(SPAMMER_ID, *letters(4))
    assert llm.last()["messages"][1]["content"] == few["text"]
    assert sticker_api.calls_to("getCustomEmojiStickers") == []
    assert emoji_checks("below_threshold") == below + 2


@pytest.mark.usefixtures("members")
@pytest.mark.parametrize(
    ("status", "description"),
    [(400, "Bad Request: STICKER_ID_INVALID"), (429, "Too Many Requests: retry after 5")],
)
async def test_custom_emoji_lookup_failure_fails_open(
    api: FakeBotApi, llm: FakeLlm, group: Group, status: int, description: str
) -> None:
    await group.enable()
    failed = emoji_checks("lookup_failed")
    errors = metric_value("akkiabot_telegram_api_errors_total", method="getCustomEmojiStickers")
    api.fail("getCustomEmojiStickers", description, status=status)
    llm.queue(verdict_json(True))

    spam = await group.say_emoji(SPAMMER_ID, *letters(6))

    assert llm.last()["messages"][1]["content"] == (
        f"自定义表情: 6 个，占可见字符 100%\n表情包: 未能查询\n消息内容: {spam['text']}"
    )
    assert len(api.calls_to("restrictChatMember")) == 1  # the verdict still applies
    assert emoji_checks("lookup_failed") == failed + 1
    assert (
        metric_value("akkiabot_telegram_api_errors_total", method="getCustomEmojiStickers")
        == errors + 1
    )


@pytest.mark.usefixtures("members")
async def test_custom_emoji_lookup_without_result_is_unresolved(
    api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    """Telegram answering with no sticker is reported as a failed lookup."""
    await group.enable()
    failed, resolved = emoji_checks("lookup_failed"), emoji_checks("resolved")
    api.respond("getCustomEmojiStickers", lambda _params: [])

    spam = await group.say_emoji(SPAMMER_ID, *letters(6))

    assert llm.last()["messages"][1]["content"] == (
        f"自定义表情: 6 个，占可见字符 100%\n表情包: 未能查询\n消息内容: {spam['text']}"
    )
    assert api.calls_to("getStickerSet") == []
    assert emoji_checks("lookup_failed") == failed + 1
    assert emoji_checks("resolved") == resolved


@pytest.mark.usefixtures("members")
async def test_custom_emoji_set_title_failure_keeps_the_short_name(
    sticker_api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    sticker_api.fail("getStickerSet", "Bad Request: STICKERSET_INVALID")
    resolved = emoji_checks("resolved")

    spam = await group.say_emoji(SPAMMER_ID, *letters(6))

    assert llm.last()["messages"][1]["content"] == (
        "自定义表情: 6 个，占可见字符 100%\n"
        f"表情包: (fixture_letters_font) 6 个\n消息内容: {spam['text']}"
    )
    assert emoji_checks("resolved") == resolved + 1


@pytest.mark.usefixtures("members")
async def test_custom_emoji_in_a_caption(
    sticker_api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    photo = [{"file_id": "p", "file_unique_id": "p", "width": 1, "height": 1}]
    await group.say_emoji(SPAMMER_ID, *letters(6), caption=True, photo=photo)
    assert llm.last()["messages"][1]["content"].startswith("自定义表情: 6 个")


@pytest.mark.usefixtures("members")
async def test_exempt_members_cost_no_lookup(
    sticker_api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    for _ in range(3):
        await group.say(MEMBER_ID, "hello")
    requests = len(llm.requests)
    sticker_api.clear()
    await group.say_emoji(MEMBER_ID, *letters(8))
    assert len(llm.requests) == requests
    assert sticker_api.calls_to("getCustomEmojiStickers") == []


@pytest.mark.usefixtures("members", "profiles")
async def test_member_report_includes_the_sticker_sets(
    sticker_api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    target = await group.say_emoji(SPAMMER_ID, *letters(6))
    reported = emoji_checks("resolved", "report")
    llm.queue(verdict_json(True, "ad"))

    await _report(group, MEMBER_ID, target)

    assert llm.last()["messages"][1]["content"] == (
        "发送者名字: Spam*Bot\n发送者简介: 日结兼职，私聊\n"
        "自定义表情: 6 个，占可见字符 100%\n"
        "表情包: 「Fixture Letters Font」(fixture_letters_font) 6 个\n"
        f"消息内容: {target['text']}"
    )
    assert [int(c["user_id"]) for c in sticker_api.calls_to("banChatMember")] == [SPAMMER_ID]
    assert emoji_checks("resolved", "report") == reported + 1


# ------------------------------------------------- custom emoji audit record


async def _logged(runtime: Runtime, message: dict[str, Any]) -> MessageLog:
    async with session_scope(runtime.session_factory) as session:
        row = await MessageLogRepository(session).get(CHAT, message["message_id"])
    assert row is not None
    return row


def _entity(offset: int, emoji_id: str, set_name: str | None) -> dict[str, Any]:
    return {
        "type": "custom_emoji",
        "offset": offset,
        "length": 2,
        "custom_emoji_id": emoji_id,
        "set_name": set_name,
    }


@pytest.mark.usefixtures("members")
async def test_custom_emoji_hit_keeps_entities_and_sets(
    runtime: Runtime, sticker_api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    sticker_api.clear()
    llm.queue(verdict_json(True, "ad"))

    spam = await group.say_emoji(SPAMMER_ID, *letters(2), ("😺", "60001"), " ", ("✨", "60002"))
    # Not enough custom emoji for a lookup: nothing is known about the sets yet.
    assert sticker_api.calls_to("getCustomEmojiStickers") == []
    row = await _logged(runtime, spam)
    assert row.text == spam["text"]
    assert row.custom_emoji == {
        "version": 1,
        "count": 4,
        "ratio": 1.0,
        "entities": [
            _entity(0, "50000", None),
            _entity(2, "50001", None),
            _entity(4, "60001", None),
            # The space before it is one UTF-16 code unit.
            {**_entity(7, "60002", None), "length": 1},
        ],
        "sets": [],
    }

    llm.queue(verdict_json(True, "ad"))
    spam = await group.say_emoji(SPAMMER_ID, *letters(6), ("😺", "60001"), " ", ("✨", "60002"))

    # The record reuses the lookup made for the LLM: no extra Bot API call.
    assert len(sticker_api.calls_to("getCustomEmojiStickers")) == 1
    assert len(sticker_api.calls_to("getStickerSet")) == 2
    row = await _logged(runtime, spam)
    assert row.text == spam["text"]
    assert row.custom_emoji is not None
    assert row.custom_emoji["count"] == 8
    assert [(e["custom_emoji_id"], e["set_name"]) for e in row.custom_emoji["entities"]] == [
        *[(f"5000{i}", "fixture_letters_font") for i in range(6)],
        ("60001", "fixture_cats"),
        ("60002", ""),  # confirmed to belong to no set
    ]
    assert row.custom_emoji["sets"] == [
        {"name": "fixture_letters_font", "title": "Fixture Letters Font", "count": 6},
        {"name": "fixture_cats", "title": "Fixture Cats", "count": 1},
    ]


@pytest.mark.usefixtures("members")
async def test_messages_without_a_hit_or_custom_emoji_store_no_record(
    runtime: Runtime, sticker_api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    ham = await group.say_emoji(SPAMMER_ID, *letters(6))  # ham by default
    row = await _logged(runtime, ham)
    assert (row.text, row.custom_emoji) == (None, None)

    llm.queue(verdict_json(True, "ad"))
    plain = await group.say(SPAMMER_ID, "看我主页日入2W")
    row = await _logged(runtime, plain)
    assert (row.text, row.custom_emoji) == ("看我主页日入2W", None)


@pytest.mark.usefixtures("members", "profiles")
async def test_reported_custom_emoji_are_kept_whatever_the_verdict(
    runtime: Runtime, sticker_api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    # Banned after the report: text and custom emoji, sets from the lookup.
    target = await group.say_emoji(SPAMMER_ID, *letters(6))
    sticker_api.clear()
    llm.queue(verdict_json(True, "ad"))
    await _report(group, MEMBER_ID, target)
    assert len(sticker_api.calls_to("getCustomEmojiStickers")) == 1
    assert len(sticker_api.calls_to("getStickerSet")) == 1
    row = await _logged(runtime, target)  # survives the purge after the ban
    assert row.text == target["text"]
    assert row.custom_emoji is not None
    assert row.custom_emoji["sets"] == [
        {"name": "fixture_letters_font", "title": "Fixture Letters Font", "count": 6}
    ]

    # Not confirmed by the LLM: the custom emoji are kept, the text is not.
    target = await group.say_emoji(MEMBER_ID, "看这个", *letters(2), ("😺", "60001"))
    sticker_api.clear()
    llm.queue(verdict_json(False))
    await _report(group, SPAMMER_ID, target)
    assert sticker_api.calls_to("getCustomEmojiStickers") == []  # below the threshold
    assert sticker_api.calls_to("getStickerSet") == []
    row = await _logged(runtime, target)
    assert row.text is None
    assert row.spam_verdict is not None
    assert row.custom_emoji is not None
    assert row.custom_emoji["entities"] == [
        _entity(3, "50000", "fixture_letters_font"),  # cached by the earlier lookup
        _entity(5, "50001", "fixture_letters_font"),
        _entity(7, "60001", None),
    ]
    assert row.custom_emoji["sets"] == [
        {"name": "fixture_letters_font", "title": "Fixture Letters Font", "count": 2}
    ]


@pytest.mark.usefixtures("members", "profiles")
async def test_reported_custom_emoji_are_kept_when_the_llm_fails(
    runtime: Runtime, sticker_api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    target = await group.say_emoji(SPAMMER_ID, *letters(2))
    llm.queue(error(500, "upstream down"))
    await _report(group, MEMBER_ID, target)
    row = await _logged(runtime, target)
    assert (row.text, row.spam_verdict) == (None, None)
    assert row.custom_emoji is not None
    assert [e["custom_emoji_id"] for e in row.custom_emoji["entities"]] == ["50000", "50001"]


@pytest.mark.usefixtures("members", "profiles")
@pytest.mark.parametrize("is_spam", [False, True])
async def test_reported_message_without_a_log_row_is_still_recorded(
    runtime: Runtime, sticker_api: FakeBotApi, llm: FakeLlm, group: Group, is_spam: bool
) -> None:
    """A reported message the bot never logged (e.g. sent before it joined)."""
    update = group.updates.message(
        chat=group.chat, from_user=group.user(SPAMMER_ID), **with_custom_emoji(*letters(3))
    )
    assert update.message is not None
    target = update.message.to_dict()  # never processed: no message_log row
    async with session_scope(runtime.session_factory) as session:
        assert await MessageLogRepository(session).get(CHAT, target["message_id"]) is None
    llm.queue(verdict_json(is_spam))

    await _report(group, MEMBER_ID, target)

    row = await _logged(runtime, target)  # still there after the ban's purge
    assert row.user_id == SPAMMER_ID
    assert row.created_at == update.message.date  # the usual retention applies
    assert row.spam_verdict is not None
    assert row.text == (target["text"] if is_spam else None)
    assert row.custom_emoji is not None
    assert [e["custom_emoji_id"] for e in row.custom_emoji["entities"]] == [
        "50000",
        "50001",
        "50002",
    ]


@pytest.mark.usefixtures("members", "profiles")
@pytest.mark.parametrize("is_spam", [False, True])
async def test_reported_plain_text_without_a_log_row_stays_unrecorded(
    runtime: Runtime, llm: FakeLlm, group: Group, is_spam: bool
) -> None:
    """Without custom emoji a missing row is not created (behaviour unchanged)."""
    update = group.updates.message(
        "看我主页日入2W", chat=group.chat, from_user=group.user(SPAMMER_ID)
    )
    assert update.message is not None
    target = update.message.to_dict()  # never processed: no message_log row
    llm.queue(verdict_json(is_spam))

    await _report(group, MEMBER_ID, target)

    async with session_scope(runtime.session_factory) as session:
        assert await MessageLogRepository(session).get(CHAT, target["message_id"]) is None


# ------------------------------------------------------- channel identities

LINKED_CHANNEL = {"id": -100555, "type": "channel", "title": "Our Channel"}
SPAM_CHANNEL = {"id": -100777, "type": "channel", "title": "Spam*Channel"}


@pytest.fixture
def chats(api: FakeBotApi) -> None:
    """``getChat``: the group (with its linked channel) and the spam channel."""
    api.respond(
        "getChat",
        chat_responder(
            {
                CHAT: chat_full_info(CHAT, title="Group", linked_chat_id=LINKED_CHANNEL["id"]),
                SPAM_CHANNEL["id"]: chat_full_info(
                    SPAM_CHANNEL["id"], "channel", title="Spam*Channel", description="福利群看简介"
                ),
            }
        ),
    )


async def _as_channel(
    group: Group, sender_chat: dict[str, Any], text: str | None = "buy now", **fields: Any
) -> dict[str, Any]:
    update = group.updates.message(
        text, chat=group.chat, from_user=CHANNEL_BOT_USER, sender_chat=sender_chat, **fields
    )
    await group.process(update)
    assert update.message is not None
    return update.message.to_dict()


@pytest.mark.usefixtures("members", "chats")
async def test_channel_identity_custom_emoji_spam_bans_the_channel(
    runtime: Runtime, sticker_api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    earlier = await _as_channel(group, SPAM_CHANNEL, "大家好")  # checked, not spam
    sticker_api.clear()
    removed = verdicts("removed", "spam")
    llm.queue(verdict_json(True, "ad"))

    spam = await _as_channel(group, SPAM_CHANNEL, **with_custom_emoji(*letters(8)))

    assert llm.last()["messages"][1]["content"].startswith("自定义表情: 8 个")
    bans = sticker_api.calls_to("banChatSenderChat")
    assert [int(p["sender_chat_id"]) for p in bans] == [SPAM_CHANNEL["id"]]
    assert sticker_api.calls_to("restrictChatMember") == []
    assert sticker_api.calls_to("getChatMember") == []  # a channel is never an admin
    # The message, then (delayed) the logged history, then (delayed) the notice.
    assert deleted_ids(sticker_api) == sorted(
        [spam["message_id"], earlier["message_id"], spam["message_id"], 10_000]
    )
    notice = sticker_api.calls_to("sendMessage")[0]["text"]
    assert notice == "\\[Anti SPAM\\]\n内容命中反垃圾策略\n频道：Sp…el\n动作：删除消息、封禁频道"
    async with session_scope(runtime.session_factory) as session:
        row = await MessageLogRepository(session).get(CHAT, spam["message_id"])
        assert row is not None
        assert row.user_id == SPAM_CHANNEL["id"]
        assert row.spam_verdict is not None
        assert row.custom_emoji is not None
        member = await ChatMemberRepository(session).get(CHAT, SPAM_CHANNEL["id"])
        assert member is not None
        assert member.restriction is Restriction.ADMIN_BAN
    assert verdicts("removed", "spam") == removed + 1


@pytest.mark.usefixtures("members", "chats")
async def test_channel_identities_are_exempt_after_n_messages(
    runtime: Runtime, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    for i in range(5):
        await _as_channel(group, SPAM_CHANNEL, f"message {i}")
    assert len(llm.requests) == 3


@pytest.mark.usefixtures("members", "chats")
async def test_linked_channel_is_not_checked(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    linked = verdicts("linked_channel", "skipped")
    llm.queue(verdict_json(True))
    await _as_channel(group, LINKED_CHANNEL)
    await _as_channel(group, LINKED_CHANNEL)
    assert llm.requests == []
    assert len(api.calls_to("getChat")) == 1  # cached
    assert api.calls_to("banChatSenderChat") == []
    assert verdicts("linked_channel", "skipped") == linked + 2


@pytest.mark.usefixtures("members")
async def test_channel_identity_is_not_checked_when_the_linked_channel_is_unknown(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    await group.enable()
    api.fail("getChat", "Bad Request: chat not found")
    llm.queue(verdict_json(True))
    await _as_channel(group, SPAM_CHANNEL)
    assert llm.requests == []
    assert api.calls_to("deleteMessages") == []
    assert api.calls_to("banChatSenderChat") == []


@pytest.mark.usefixtures("members", "chats")
async def test_member_report_of_a_channel_identity(
    runtime: Runtime, api: FakeBotApi, llm: FakeLlm, group: Group
) -> None:
    api.respond("getChatAdministrators", lambda _params: [])
    target = await _as_channel(group, SPAM_CHANNEL, "看我主页日入2W")
    api.clear()
    llm.queue(verdict_json(True, "ad"))

    await _report(group, MEMBER_ID, target)

    assert llm.last()["messages"][1]["content"] == (
        "发送者名字: Spam*Channel\n发送者简介: 福利群看简介\n消息内容: 看我主页日入2W"
    )
    bans = api.calls_to("banChatSenderChat")
    assert [int(p["sender_chat_id"]) for p in bans] == [SPAM_CHANNEL["id"]]
    assert api.calls_to("banChatMember") == []
    (edit,) = api.calls_to("editMessageText")
    assert edit["text"] == "举报成立：判定为垃圾信息，已封禁 Sp…el，删除了 1 条消息。"


@pytest.mark.usefixtures("members", "chats")
async def test_channel_report_logs_failed_ban_method(
    api: FakeBotApi, llm: FakeLlm, group: Group, caplog: pytest.LogCaptureFixture
) -> None:
    target = await _as_channel(group, SPAM_CHANNEL)
    api.fail("banChatSenderChat", "Bad Request: failed")
    llm.queue(verdict_json(True, "ad"))
    await _report(group, MEMBER_ID, target)
    assert [
        vars(r)["method"]
        for r in caplog.records
        if r.getMessage() == "antispam: ban after report failed"
    ] == ["banChatSenderChat"]
