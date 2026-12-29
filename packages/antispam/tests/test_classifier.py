"""AntiSpamClassifier against an in-memory OpenAI-compatible endpoint (FakeLlm)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx2
import pytest

from akkiabot_antispam import (
    AntiSpamClassifier,
    ClassifierSettings,
    CustomEmojiContext,
    Prompt,
    SpamContext,
    StickerSetUsage,
    Usage,
    VerdictSource,
)
from akkiabot_antispam.classifier import REDACTED, parse_text_answer
from akkiabot_antispam.prompts import DEFAULT_PROMPT_VERSION, user_message
from akkiabot_antispam.testing import MOCK_API_KEY, FakeLlm, completion, error, verdict_json


def bad_request() -> httpx2.Response:
    return error(400, "response_format is not supported")


@dataclass
class RecordedGeneration:
    start: dict[str, Any]
    end: dict[str, Any] | None = None

    def end_(self, **kwargs: Any) -> None:
        self.end = kwargs


@dataclass
class FakeTracer:
    generations: list[RecordedGeneration] = field(default_factory=list)

    def start(self, **kwargs: Any) -> Any:
        generation = RecordedGeneration(kwargs)
        self.generations.append(generation)

        class _Handle:
            def end(self, **end_kwargs: Any) -> None:
                generation.end_(**end_kwargs)

        return _Handle()

    def flush(self) -> None:
        return None

    def shutdown(self) -> None:
        return None


@pytest.fixture
def llm() -> FakeLlm:
    return FakeLlm()


def make(
    llm: FakeLlm,
    *,
    mode: str = "auto",
    tracer: FakeTracer | None = None,
    prompt: Prompt | None = None,
    temperature: float | None = 0.0,
) -> AntiSpamClassifier:
    return AntiSpamClassifier(
        llm.client(),
        ClassifierSettings(
            model="test-model",
            timeout=5,
            structured_output=mode,  # pyright: ignore[reportArgumentType]
            temperature=temperature,
        ),
        prompt=prompt,
        tracer=tracer,
    )


def sent(llm: FakeLlm, index: int = -1) -> dict[str, Any]:
    return llm.requests[index]


# ------------------------------------------------------------------ temperature


async def test_temperature_is_sent_by_default(llm: FakeLlm) -> None:
    await make(llm).classify("你好")
    assert sent(llm)["temperature"] == 0


async def test_temperature_value_is_passed_through(llm: FakeLlm) -> None:
    await make(llm, temperature=0.7).classify("你好")
    assert sent(llm)["temperature"] == 0.7


@pytest.mark.parametrize("mode", ["auto", "off"])
async def test_temperature_none_is_left_out(llm: FakeLlm, mode: str) -> None:
    if mode == "auto":  # the 0/1 retry after a rejection leaves it out too
        llm.queue(bad_request(), completion("0"))
    await make(llm, mode=mode, temperature=None).classify("你好")
    assert len(llm.requests) == (2 if mode == "auto" else 1)
    assert all("temperature" not in request for request in llm.requests)


# ------------------------------------------------------------ structured output


async def test_structured_output_spam(llm: FakeLlm) -> None:
    llm.queue(completion('{"is_spam": true, "category": "gambling", "confidence": 0.93}'))
    tracer = FakeTracer()
    verdict = await make(llm, tracer=tracer).classify("注册即送888彩金")

    assert verdict.is_spam
    assert (verdict.category, verdict.confidence) == ("gambling", 0.93)
    assert verdict.source is VerdictSource.STRUCTURED
    assert verdict.prompt_version == DEFAULT_PROMPT_VERSION
    request = sent(llm)
    assert request["model"] == "test-model"
    assert request["response_format"]["type"] == "json_schema"
    assert request["messages"][1] == {"role": "user", "content": "注册即送888彩金"}
    assert "JSON" in request["messages"][0]["content"]

    (generation,) = tracer.generations
    assert generation.start["prompt_version"] == DEFAULT_PROMPT_VERSION
    assert generation.start["model"] == "test-model"
    assert generation.start["input"] == request["messages"]
    assert generation.end is not None
    assert generation.end["usage"] == Usage(input_tokens=120, output_tokens=8, total_tokens=128)
    assert generation.end["output"].startswith('{"is_spam": true')
    assert "error" not in generation.end


async def test_structured_output_not_spam_in_code_fence(llm: FakeLlm) -> None:
    llm.queue(
        completion(
            '```json\n{"is_spam": false, "category": "none", "confidence": 0.8}\n```', usage=False
        )
    )
    verdict = await make(llm).classify("今天天气真好啊")
    assert not verdict.is_spam
    assert (verdict.category, verdict.source) == ("none", VerdictSource.STRUCTURED)


async def test_structured_spam_without_category_is_other(llm: FakeLlm) -> None:
    llm.queue(completion('{"is_spam": true, "category": "none", "confidence": 0.7}'))
    verdict = await make(llm).classify("看我主页日入2W")
    assert (verdict.is_spam, verdict.category) == (True, "other")


async def test_structured_request_that_answers_digits(llm: FakeLlm) -> None:
    # Some endpoints accept response_format but still follow the old habit.
    llm.queue(completion("1"))
    verdict = await make(llm).classify("看我主页日入2W")
    assert verdict.is_spam
    assert verdict.source is VerdictSource.TEXT


@pytest.mark.parametrize(
    "answer",
    [
        # Regression: the last number (confidence 1) used to be read as "spam".
        '{"is_spam": false, "category": "unknown", "confidence": 1}',
        '{"is_spam": false, "confidence": 1',
        "结论是 1",
        "置信度 0.1",
        "10",
    ],
)
async def test_invalid_structured_answer_fails_open(llm: FakeLlm, answer: str) -> None:
    llm.queue(completion(answer))
    verdict = await make(llm).classify("今天天气真好啊")
    assert not verdict.is_spam
    assert (verdict.source, verdict.error) == (VerdictSource.FAIL_OPEN, "parse_error")


@pytest.mark.parametrize(
    ("answer", "expected"), [("0", False), (" 1\n", True), ("```\n1\n```", True)]
)
async def test_structured_mode_accepts_bare_digit(
    llm: FakeLlm, answer: str, expected: bool
) -> None:
    llm.queue(completion(answer))
    verdict = await make(llm).classify("x")
    assert (verdict.is_spam, verdict.source) == (expected, VerdictSource.TEXT)


# --------------------------------------------------------------- 0/1 fallback


async def test_auto_falls_back_to_digits_and_remembers(llm: FakeLlm) -> None:
    llm.queue(bad_request(), completion("输出： 1"), completion("0"))
    tracer = FakeTracer()
    classifier = make(llm, tracer=tracer)

    first = await classifier.classify("看我主页日入2W")
    assert first.is_spam
    assert first.source is VerdictSource.TEXT
    assert not classifier.structured
    assert "response_format" in sent(llm, 0)
    retry = sent(llm, 1)
    assert "response_format" not in retry
    assert "只输出一个数字" in retry["messages"][0]["content"]

    second = await classifier.classify("今天天气真好啊")
    assert not second.is_spam
    assert len(llm.requests) == 3  # no further structured attempts
    assert "response_format" not in sent(llm, 2)
    # Every HTTP call is traced; the rejected one carries the error.
    assert [g.start["metadata"]["mode"] for g in tracer.generations] == [
        "structured",
        "text",
        "text",
    ]
    assert tracer.generations[0].end == {"error": "BadRequestError status_code=400: bad request"}


@pytest.mark.parametrize(
    "response",
    [
        # The upstream names the parameter: decided by ``error.param``.
        error(400, "Unsupported value.", code="unsupported_value", param="temperature"),
        # No ``param``: the message names another parameter we send.
        error(400, "'temperature' does not support 0 with this model.", code="unsupported_value"),
        # Unrelated errors and bare gateway errors carry no evidence either.
        error(400, "Maximum context length exceeded", code="context_length_exceeded"),
        error(422, "Maximum context length exceeded", code="context_length_exceeded"),
        error(400, "invalid request"),
    ],
)
async def test_auto_keeps_structured_on_unrelated_bad_request(
    llm: FakeLlm, response: httpx2.Response
) -> None:
    llm.queue(response, verdict_json(True))
    classifier = make(llm)

    first = await classifier.classify("看我主页日入2W")
    assert (first.source, first.error) == (VerdictSource.FAIL_OPEN, "api_error")
    assert len(llm.requests) == 1  # no 0/1 retry
    assert classifier.structured

    second = await classifier.classify("看我主页日入2W")
    assert second.source is VerdictSource.STRUCTURED
    assert "response_format" in sent(llm)


@pytest.mark.parametrize(
    "response",
    [
        error(400, "Invalid parameter.", param="response_format"),
        error(400, "Invalid schema.", param="response_format.json_schema"),
        error(400, "json_schema is not supported with temperature 0"),
        error(422, "response_format is not supported", code="unsupported_parameter"),
    ],
)
async def test_auto_falls_back_on_response_format_rejection(
    llm: FakeLlm, response: httpx2.Response
) -> None:
    llm.queue(response, completion("1"))
    classifier = make(llm)
    verdict = await classifier.classify("看我主页日入2W")
    assert verdict.source is VerdictSource.TEXT
    assert not classifier.structured


async def test_json_schema_mode_does_not_fall_back(llm: FakeLlm) -> None:
    llm.queue(bad_request())
    verdict = await make(llm, mode="json_schema").classify("看我主页日入2W")
    assert not verdict.is_spam
    assert (verdict.source, verdict.error) == (VerdictSource.FAIL_OPEN, "api_error")
    assert len(llm.requests) == 1


async def test_off_mode_uses_digits_only(llm: FakeLlm) -> None:
    llm.queue(completion("1"))
    verdict = await make(llm, mode="off").classify("看我主页日入2W")
    assert verdict.is_spam
    assert verdict.source is VerdictSource.TEXT
    assert "response_format" not in sent(llm)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [("1", True), ("0", False), ("输出： 1", True), ("案例 3 的结果是 0", False), (" 1\n", True)],
)
def test_parse_text_answer(answer: str, expected: bool) -> None:
    assert parse_text_answer(answer) is expected


# ------------------------------------------------------------------ fail open


async def test_unparsable_answer_fails_open(llm: FakeLlm) -> None:
    llm.queue(completion("我无法判断"))
    tracer = FakeTracer()
    verdict = await make(llm, tracer=tracer).classify("hello")
    assert not verdict.is_spam
    assert (verdict.source, verdict.error) == (VerdictSource.FAIL_OPEN, "parse_error")
    assert verdict.failed
    assert tracer.generations[0].end is not None
    assert tracer.generations[0].end["error"] == "AnswerParseError"


@pytest.mark.parametrize(
    "response",
    [
        error(500, "boom"),
        error(429, "slow down"),
        error(401, "bad key"),
        httpx2.ConnectError("refused"),
        httpx2.ReadTimeout("slow"),
    ],
    ids=["500", "429", "401", "connect", "read-timeout"],
)
async def test_api_errors_fail_open(llm: FakeLlm, response: httpx2.Response | Exception) -> None:
    llm.queue(response)
    verdict = await make(llm).classify("看我主页日入2W")
    assert not verdict.is_spam
    assert (verdict.source, verdict.error) == (VerdictSource.FAIL_OPEN, "api_error")
    assert len(llm.requests) == 1  # the SDK does not retry


# ------------------------------------------------------- API error log fields

_LOG_FIELDS = ("error_type", "status_code", "error_code", "request_id", "error_summary")


def _api_error_log(caplog: pytest.LogCaptureFixture) -> dict[str, Any]:
    (record,) = [r for r in caplog.records if r.getMessage() == "antispam: llm api error"]
    return {key: getattr(record, key) for key in _LOG_FIELDS if hasattr(record, key)}


async def test_api_error_logs_status_code_and_request_id(
    llm: FakeLlm, caplog: pytest.LogCaptureFixture
) -> None:
    llm.queue(
        error(
            403,
            "account balance is overdue",
            code="AccountOverdueError",
            headers={"x-request-id": "req-test-0001"},
        )
    )
    tracer = FakeTracer()
    with caplog.at_level(logging.WARNING):
        verdict = await make(llm, tracer=tracer).classify("看我主页日入2W")

    assert verdict.error == "api_error"
    assert _api_error_log(caplog) == {
        "error_type": "PermissionDeniedError",
        "status_code": 403,
        "error_code": "AccountOverdueError",
        "request_id": "req-test-0001",
        "error_summary": "quota or balance exhausted",
    }
    assert tracer.generations[0].end == {
        "output": None,
        "error": (
            "PermissionDeniedError status_code=403 error_code=AccountOverdueError"
            " request_id=req-test-0001: quota or balance exhausted"
        ),
    }


async def test_api_error_request_id_from_gateway_header(
    llm: FakeLlm, caplog: pytest.LogCaptureFixture
) -> None:
    llm.queue(error(429, "slow down", headers={"x-oneapi-request-id": "gw-test-0002"}))
    with caplog.at_level(logging.WARNING):
        await make(llm).classify("hello")
    fields = _api_error_log(caplog)
    assert (fields["status_code"], fields["request_id"]) == (429, "gw-test-0002")
    assert "error_code" not in fields


@pytest.mark.parametrize(
    ("response", "error_type", "message"),
    [
        (httpx2.ConnectError("refused"), "APIConnectionError", "connection error"),
        (httpx2.ReadTimeout("slow"), "APITimeoutError", "request timed out"),
    ],
    ids=["connect", "read-timeout"],
)
async def test_api_error_without_response_logs_type_and_message_only(
    llm: FakeLlm,
    caplog: pytest.LogCaptureFixture,
    response: Exception,
    error_type: str,
    message: str,
) -> None:
    llm.queue(response)
    with caplog.at_level(logging.WARNING):
        await make(llm).classify("hello")
    assert _api_error_log(caplog) == {"error_type": error_type, "error_summary": message}


async def test_api_error_without_json_body(llm: FakeLlm, caplog: pytest.LogCaptureFixture) -> None:
    llm.queue(httpx2.Response(502, text="<html>" + "bad gateway " * 100 + "</html>"))
    with caplog.at_level(logging.WARNING):
        await make(llm).classify("hello")
    fields = _api_error_log(caplog)
    assert fields["status_code"] == 502
    assert fields["error_summary"] == "upstream server error"  # the raw page is not logged


# mock: 人工构造的不可用测试值，不是凭据；模拟上游把 key 回显到错误码 / 请求 ID 里。
mock_echoed_key = "sk-fake-key-for-tests"
_ECHOED_TEXT = "用户消息正文不应出现在日志里"


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    return caplog.text + repr([vars(r) for r in caplog.records])


async def test_api_error_never_logs_upstream_text(
    llm: FakeLlm, caplog: pytest.LogCaptureFixture
) -> None:
    """Gateways echo the request and the key in ``error.message``: none of it is kept."""
    llm.queue(
        error(
            403,
            f"blocked: {_ECHOED_TEXT} (key {MOCK_API_KEY}, {mock_echoed_key})",
            code="some_new_gateway_code",
        )
    )
    tracer = FakeTracer()
    with caplog.at_level(logging.WARNING):
        await make(llm, tracer=tracer).classify(_ECHOED_TEXT)

    fields = _api_error_log(caplog)
    assert (fields["error_code"], fields["error_summary"]) == (
        "some_new_gateway_code",
        "permission denied",  # unknown code: summary from the status
    )
    assert tracer.generations[0].end is not None
    status = tracer.generations[0].end["error"]
    for leaked in (_ECHOED_TEXT, MOCK_API_KEY, mock_echoed_key, "blocked"):
        assert leaked not in _logged(caplog)
        assert leaked not in status


@pytest.mark.parametrize(
    ("code", "request_id"),
    [
        (MOCK_API_KEY, MOCK_API_KEY),  # the configured key itself
        (mock_echoed_key, f"req-{MOCK_API_KEY}"),  # key-shaped / key inside
        (_ECHOED_TEXT, "has spaces " * 3),  # free text
        ("c" * 65, "r" * 129),  # too long
    ],
    ids=["configured-key", "key-like", "free-text", "too-long"],
)
async def test_api_error_code_and_request_id_are_validated(
    llm: FakeLlm, caplog: pytest.LogCaptureFixture, code: str, request_id: str
) -> None:
    llm.queue(error(403, "denied", code=code, headers={"x-request-id": request_id}))
    tracer = FakeTracer()
    with caplog.at_level(logging.WARNING):
        await make(llm, tracer=tracer).classify("hello")

    fields = _api_error_log(caplog)
    assert (fields["error_code"], fields["request_id"]) == (REDACTED, REDACTED)
    assert tracer.generations[0].end is not None
    for leaked in (code, request_id, MOCK_API_KEY):
        assert leaked not in _logged(caplog)
        assert leaked not in tracer.generations[0].end["error"]


async def test_structured_fallback_logs_rejection(
    llm: FakeLlm, caplog: pytest.LogCaptureFixture
) -> None:
    llm.queue(
        error(422, f"response_format rejected for: {_ECHOED_TEXT}", code="unsupported_parameter")
    )
    tracer = FakeTracer()
    with caplog.at_level(logging.WARNING):
        await make(llm, tracer=tracer).classify(_ECHOED_TEXT)
    (record,) = [r for r in caplog.records if "structured output rejected" in r.getMessage()]
    assert (record.model, record.status_code, record.error_code, record.error_summary) == (  # pyright: ignore[reportAttributeAccessIssue]
        "test-model",
        422,
        "unsupported_parameter",
        "parameter not supported",
    )
    assert tracer.generations[0].end == {
        "error": "UnprocessableEntityError status_code=422 error_code=unsupported_parameter:"
        " parameter not supported"
    }
    assert _ECHOED_TEXT not in _logged(caplog)


class _SlowCompletions:
    async def create(self, **_kwargs: Any) -> Any:
        await asyncio.sleep(10)


class _SlowClient:
    def __init__(self) -> None:
        self.chat = type("Chat", (), {"completions": _SlowCompletions()})()


async def test_timeout_fails_open() -> None:
    tracer = FakeTracer()
    classifier = AntiSpamClassifier(
        _SlowClient(),  # pyright: ignore[reportArgumentType]
        ClassifierSettings(model="test-model", timeout=0.05),
        tracer=tracer,
    )
    verdict = await classifier.classify("看我主页日入2W")
    assert not verdict.is_spam
    assert (verdict.source, verdict.error) == (VerdictSource.FAIL_OPEN, "timeout")
    assert tracer.generations[0].end == {"output": None, "error": "CancelledError"}


async def test_unexpected_error_fails_open() -> None:
    class Broken:
        @property
        def chat(self) -> Any:
            raise RuntimeError("bug")

    verdict = await AntiSpamClassifier(
        Broken(),  # pyright: ignore[reportArgumentType]
        ClassifierSettings(model="m"),
    ).classify("x")
    assert (verdict.is_spam, verdict.error) == (False, "error")


# ------------------------------------------------------------ prompt & input


async def test_custom_prompt_and_context(llm: FakeLlm) -> None:
    llm.queue(completion('{"is_spam": false, "category": "none", "confidence": 0.6}'))
    prompt = Prompt.custom("你是群管助手，判断消息是否为垃圾信息。")
    verdict = await make(llm, prompt=prompt).classify(
        "你好", context=SpamContext(sender_name="Bob", sender_bio="日结兼职")
    )
    request = sent(llm)
    assert request["messages"][0]["content"].startswith("你是群管助手")
    assert request["messages"][1]["content"] == (
        "发送者名字: Bob\n发送者简介: 日结兼职\n消息内容: 你好"
    )
    assert verdict.prompt_version == prompt.version
    assert prompt.version.startswith("custom-")


def test_prompt_versions() -> None:
    assert Prompt.custom("abc").version == Prompt.custom(" abc ").version
    assert Prompt.custom("abc").version != Prompt.custom("abd").version
    assert Prompt.custom("abc", "v7").version == "v7"
    with pytest.raises(ValueError, match="不能为空"):
        Prompt.custom("  ")
    default = Prompt()
    assert "只输出一个数字" in default.system(structured=False)
    assert "JSON" in default.system(structured=True)
    assert "看我主页日入2W" in default.base  # migrated few-shot examples


def test_user_message_without_context() -> None:
    assert user_message("hi") == "hi"
    assert user_message("hi", SpamContext()) == "hi"
    assert user_message("hi", SpamContext(sender_name="A")) == "发送者名字: A\n消息内容: hi"


def test_user_message_with_custom_emoji() -> None:
    emoji = CustomEmojiContext(
        count=12,
        ratio=0.923,
        sets=(
            StickerSetUsage(name="abc_font", title="ABC Font", count=10),
            StickerSetUsage(name="untitled_set", count=2),
        ),
    )
    assert user_message("🅰🅱", SpamContext(custom_emoji=emoji)) == (
        "自定义表情: 12 个，占可见字符 92%\n"
        "表情包: 「ABC Font」(abc_font) 10 个；(untitled_set) 2 个\n"
        "消息内容: 🅰🅱"
    )
    unresolved = CustomEmojiContext(count=6, ratio=1.0, resolved=False)
    assert user_message("x", SpamContext(sender_name="A", custom_emoji=unresolved)) == (
        "发送者名字: A\n自定义表情: 6 个，占可见字符 100%\n表情包: 未能查询\n消息内容: x"
    )
    no_set = CustomEmojiContext(count=5, ratio=0.5)
    assert user_message("x", SpamContext(custom_emoji=no_set)) == (
        "自定义表情: 5 个，占可见字符 50%\n表情包: 不属于任何表情包\n消息内容: x"
    )


def test_default_prompt_explains_custom_emoji() -> None:
    assert DEFAULT_PROMPT_VERSION == "antispam-v2"
    assert "自定义表情" in Prompt().base
    assert "看我主页日入2W" in Prompt().base  # the v1 few-shot examples are kept


async def test_long_input_is_truncated(llm: FakeLlm) -> None:
    llm.queue(completion("0"))
    classifier = AntiSpamClassifier(
        llm.client(),
        ClassifierSettings(model="m", max_input_chars=10, structured_output="off"),
    )
    await classifier.classify("x" * 100)
    assert sent(llm)["messages"][1]["content"] == "x" * 10
    await classifier.aclose()
