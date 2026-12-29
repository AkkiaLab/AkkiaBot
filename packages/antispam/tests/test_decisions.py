"""DecisionsClassifier against an in-memory Decisions API endpoint (FakeDecisions)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import httpx2
import pytest

from akkiabot_antispam import (
    DecisionsClassifier,
    DecisionsSettings,
    Prompt,
    SpamContext,
    Usage,
    VerdictSource,
    build_decisions_client,
)
from akkiabot_antispam.classifier import GENERATION_NAME, REDACTED
from akkiabot_antispam.decisions import (
    _retry_after,  # pyright: ignore[reportPrivateUsage]
    choice_probabilities,
    verdict_from_probabilities,
)
from akkiabot_antispam.prompts import DECISION_CRITERIA, DECISION_QUESTION_ID, DEFAULT_BASE_PROMPT
from akkiabot_antispam.testing import (
    DECISIONS_URL,
    MOCK_API_KEY,
    FakeDecisions,
    RecordingTracer,
    decision,
    error,
    google_error,
)

SPAM = {"ad": 0.85, "gambling": 0.03, "fraud": 0.04, "other": 0.03, "none": 0.05}


class Sleeps:
    """Records retry delays instead of sleeping."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def make(
    fake: FakeDecisions,
    *,
    tracer: RecordingTracer | None = None,
    sleeps: Sleeps | None = None,
    api_key: str | None = MOCK_API_KEY,
    **settings: Any,
) -> DecisionsClassifier:
    return DecisionsClassifier(
        build_decisions_client(transport=fake.transport()),
        DecisionsSettings(url=DECISIONS_URL, **settings),
        api_key=api_key,
        tracer=tracer,
        sleep=sleeps or Sleeps(),
    )


@pytest.fixture
def fake() -> FakeDecisions:
    return FakeDecisions()


async def test_request_shape(fake: FakeDecisions) -> None:
    classifier = make(fake, user_project="quota-project")
    context = SpamContext(sender_name="小明", sender_bio="主页有惊喜")
    await classifier.classify("你好", context=context)
    body = fake.last()
    assert body["model"] == "gemini-decision-2"
    assert body["input"] == "发送者名字: 小明\n发送者简介: 主页有惊喜\n消息内容: 你好"
    (question_id,) = body["questions"]
    question = body["questions"][question_id]
    assert question_id == DECISION_QUESTION_ID
    assert question["type"] == "choice"
    assert question["criteria"] == DECISION_CRITERIA
    assert set(question["criteria"]) == {"ad", "gambling", "fraud", "other", "none"}
    # no system instructions: the antispam-v2 rules travel as the question instructions
    assert question["instructions"].startswith(DEFAULT_BASE_PROMPT)
    headers = fake.headers[-1]
    assert headers["authorization"] == f"Bearer {MOCK_API_KEY}"
    assert headers["x-goog-user-project"] == "quota-project"
    await classifier.aclose()


async def test_without_key_sends_no_authorization(fake: FakeDecisions) -> None:
    await make(fake, api_key=None).classify("hi")
    assert "authorization" not in fake.headers[-1]
    assert "x-goog-user-project" not in fake.headers[-1]


async def test_custom_prompt_becomes_question_instructions(fake: FakeDecisions) -> None:
    classifier = DecisionsClassifier(
        build_decisions_client(transport=fake.transport()),
        DecisionsSettings(url=DECISIONS_URL),
        prompt=Prompt.custom("你是群管助手。", "v9"),
    )
    verdict = await classifier.classify("hi")
    instructions = fake.last()["questions"][DECISION_QUESTION_ID]["instructions"]
    assert instructions.startswith("你是群管助手。")
    assert verdict.prompt_version == "v9"


async def test_spam_verdict(fake: FakeDecisions) -> None:
    fake.queue(decision(SPAM))
    verdict = await make(fake).classify("看我主页日入2W")
    assert verdict.is_spam
    assert verdict.category == "ad"
    assert verdict.confidence == pytest.approx(0.95)
    assert verdict.source is VerdictSource.DECISION
    assert verdict.model == "gemini-decision-2"
    assert not verdict.failed


async def test_ham_verdict(fake: FakeDecisions) -> None:
    verdict = await make(fake).classify("今天天气真好啊")
    assert not verdict.is_spam
    assert verdict.category == "none"
    assert verdict.confidence == pytest.approx(0.9)
    assert verdict.source is VerdictSource.DECISION


@pytest.mark.parametrize(
    ("threshold", "is_spam"),
    [(0.3, True), (0.4, True), (0.41, False), (0.9, False)],
)
async def test_threshold(fake: FakeDecisions, threshold: float, is_spam: bool) -> None:
    # P(spam) = 1 - P(none) = 0.4, spread over the spam options
    fake.queue(decision({"ad": 0.1, "gambling": 0.05, "fraud": 0.2, "other": 0.05, "none": 0.6}))
    verdict = await make(fake, spam_threshold=threshold).classify("x")
    assert verdict.is_spam is is_spam
    if is_spam:
        assert verdict.category == "fraud"
        assert verdict.confidence == pytest.approx(0.4)
    else:
        assert verdict.category == "none"
        assert verdict.confidence == pytest.approx(0.6)


def test_unknown_options_are_ignored() -> None:
    body = {
        "answers": {
            DECISION_QUESTION_ID: {"probabilities": {**SPAM, "spam_bot": 0.3}},
        }
    }
    probabilities = choice_probabilities(body)
    assert probabilities == SPAM
    is_spam, category, confidence, p_spam = verdict_from_probabilities(probabilities, threshold=0.5)
    assert (is_spam, category) == (True, "ad")
    assert confidence == pytest.approx(0.95)
    assert p_spam == pytest.approx(0.95)


@pytest.mark.parametrize(
    "probabilities",
    [
        {"ad": 0.01},  # partial table: normalizing it would invent a confident "ad"
        {"ad": 0.6, "gambling": 0.1, "fraud": 0.1, "other": 0.1},  # no "none"
        {"ad": 0.01, "gambling": 0.01, "fraud": 0.01, "other": 0.01, "none": 0.4},  # sum 0.44
        {"ad": 0.5, "gambling": 0.5, "fraud": 0.5, "other": 0.0, "none": 0.0},  # sum 1.5
    ],
)
async def test_incomplete_probabilities_fail_open(
    fake: FakeDecisions, probabilities: dict[str, float]
) -> None:
    fake.queue(decision(probabilities))
    verdict = await make(fake).classify("x")
    assert verdict.failed
    assert not verdict.is_spam
    assert verdict.error == "parse_error"


@pytest.mark.parametrize(("choice", "confidence"), [("none", 0.4), ("ad", 0.99), ("none", 0.99)])
async def test_choice_without_probabilities_fails_open(
    fake: FakeDecisions, choice: str, confidence: float
) -> None:
    # without the probability table P(spam) and the category cannot be known
    fake.queue(decision(choice=choice, confidence=confidence))
    verdict = await make(fake).classify("x")
    assert verdict.failed
    assert verdict.error == "parse_error"


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(200, json={"answers": {}}),
        httpx2.Response(200, json={"answers": {DECISION_QUESTION_ID: {"choice": "spam"}}}),
        httpx2.Response(
            200,
            json={"answers": {DECISION_QUESTION_ID: {"probabilities": {"ad": "high"}}}},
        ),
        httpx2.Response(
            200, json={"answers": {DECISION_QUESTION_ID: {"probabilities": {"ad": 1.5}}}}
        ),
        httpx2.Response(
            200, json={"answers": {DECISION_QUESTION_ID: {"probabilities": {"x": 1.0}}}}
        ),
        httpx2.Response(200, json=["not", "an", "object"]),
        httpx2.Response(200, text="<html>gateway</html>"),
    ],
)
async def test_unusable_answer_fails_open(fake: FakeDecisions, response: httpx2.Response) -> None:
    fake.queue(response)
    verdict = await make(fake).classify("x")
    assert verdict.failed
    assert not verdict.is_spam
    assert verdict.error == "parse_error"


async def test_blocked_input_fails_open_and_logs_reason(
    fake: FakeDecisions, caplog: pytest.LogCaptureFixture
) -> None:
    fake.queue(
        httpx2.Response(
            200,
            json={"prompt_feedback": {"block_reason": "safety", "block_reason_message": "secret"}},
        )
    )
    tracer = RecordingTracer()
    with caplog.at_level(logging.WARNING):
        verdict = await make(fake, tracer=tracer).classify("x")
    assert verdict.error == "parse_error"
    (record,) = [r for r in caplog.records if "blocked" in r.getMessage()]
    assert record.__dict__["block_reason"] == "safety"
    assert "secret" not in caplog.text
    assert tracer.generations[0]["end"]["error"] == "blocked: safety"


def _api_error_log(caplog: pytest.LogCaptureFixture) -> dict[str, Any]:
    (record,) = [r for r in caplog.records if r.getMessage() == "antispam: decisions api error"]
    keys = ("error_type", "status_code", "error_code", "request_id", "error_summary")
    return {k: record.__dict__[k] for k in keys if k in record.__dict__}


@pytest.mark.parametrize(
    ("response", "summary", "code"),
    [
        (google_error(401, "UNAUTHENTICATED"), "authentication failed", "UNAUTHENTICATED"),
        (google_error(403, "PERMISSION_DENIED"), "permission denied", "PERMISSION_DENIED"),
        (google_error(400, "INVALID_ARGUMENT"), "bad request", "INVALID_ARGUMENT"),
        (error(401, code="invalid_api_key"), "invalid api key", "invalid_api_key"),
        (error(402, code="insufficient_user_quota"), "quota or balance exhausted", None),
        (httpx2.Response(404, text="no route"), "not found", None),
    ],
)
async def test_auth_and_client_errors_fail_open_without_retry(
    fake: FakeDecisions,
    caplog: pytest.LogCaptureFixture,
    response: httpx2.Response,
    summary: str,
    code: str | None,
) -> None:
    fake.queue(response)
    sleeps = Sleeps()
    with caplog.at_level(logging.WARNING):
        verdict = await make(fake, sleeps=sleeps, max_retries=3).classify("x")
    assert verdict.error == "api_error"
    assert len(fake.requests) == 1
    assert sleeps.delays == []
    fields = _api_error_log(caplog)
    assert fields["error_type"] == "DecisionsApiError"
    assert fields["status_code"] == response.status_code
    assert fields["error_summary"] == summary
    if code is not None:
        assert fields["error_code"] == code


async def test_rate_limit_is_retried_with_backoff(fake: FakeDecisions) -> None:
    fake.queue(google_error(429, "RESOURCE_EXHAUSTED"), decision(SPAM))
    sleeps = Sleeps()
    tracer = RecordingTracer()
    verdict = await make(fake, sleeps=sleeps, tracer=tracer).classify("x")
    assert verdict.is_spam
    assert len(fake.requests) == 2
    assert sleeps.delays == [1.0]
    assert [g["start"]["metadata"]["attempt"] for g in tracer.generations] == [0, 1]
    assert "rate limited" in tracer.generations[0]["end"]["error"]


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_retries_are_bounded_then_fail_open(
    fake: FakeDecisions, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    fake.default = google_error(status, "RESOURCE_EXHAUSTED" if status == 429 else "UNAVAILABLE")
    sleeps = Sleeps()
    with caplog.at_level(logging.WARNING):
        verdict = await make(fake, sleeps=sleeps, max_retries=2).classify("x")
    assert verdict.failed
    assert verdict.error == "api_error"
    assert len(fake.requests) == 3
    assert sleeps.delays == [1.0, 2.0]
    expected = "rate limited" if status == 429 else "upstream server error"
    assert _api_error_log(caplog)["error_summary"] == expected


async def test_no_retry_when_disabled(fake: FakeDecisions) -> None:
    fake.default = google_error(429, "RESOURCE_EXHAUSTED")
    verdict = await make(fake, max_retries=0).classify("x")
    assert verdict.error == "api_error"
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "retry_after",
    [
        "60",
        format_datetime(datetime.now(UTC) + timedelta(hours=1), usegmt=True),
        "soon",
        "-1",
    ],
)
async def test_long_or_unknown_retry_after_is_not_waited(
    fake: FakeDecisions, retry_after: str
) -> None:
    fake.default = google_error(429, "RESOURCE_EXHAUSTED", headers={"retry-after": retry_after})
    sleeps = Sleeps()
    verdict = await make(fake, sleeps=sleeps, max_retries=3).classify("x")
    assert verdict.error == "api_error"
    assert len(fake.requests) == 1
    assert sleeps.delays == []


async def test_short_retry_after_is_honoured(fake: FakeDecisions) -> None:
    fake.queue(google_error(429, "RESOURCE_EXHAUSTED", headers={"retry-after": "3"}), decision())
    sleeps = Sleeps()
    await make(fake, sleeps=sleeps).classify("x")
    assert sleeps.delays == [3.0]


def test_retry_after_http_date() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    in_three = format_datetime(now + timedelta(seconds=3), usegmt=True)
    past = format_datetime(now - timedelta(minutes=1), usegmt=True)
    response = httpx2.Response(429, headers={"retry-after": in_three})
    assert _retry_after(response, now=now) == pytest.approx(3.0)
    assert _retry_after(httpx2.Response(429, headers={"retry-after": past}), now=now) == 0.0
    assert _retry_after(httpx2.Response(429), now=now) is None


async def test_timeout_budget_covers_retries(fake: FakeDecisions) -> None:
    fake.default = google_error(503, "UNAVAILABLE")
    classifier = DecisionsClassifier(
        build_decisions_client(transport=fake.transport()),
        DecisionsSettings(url=DECISIONS_URL, timeout=0.05, max_retries=3, retry_backoff=1.0),
    )  # real asyncio.sleep: the 1 s backoff exceeds the 0.05 s budget
    verdict = await classifier.classify("x")
    assert verdict.error == "timeout"
    assert len(fake.requests) == 1


async def test_slow_endpoint_times_out(fake: FakeDecisions) -> None:
    async def slow(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(1)
        return decision()

    classifier = DecisionsClassifier(
        httpx2.AsyncClient(transport=httpx2.MockTransport(slow)),
        DecisionsSettings(url=DECISIONS_URL, timeout=0.05),
    )
    verdict = await classifier.classify("x")
    assert verdict.failed
    assert verdict.error == "timeout"


@pytest.mark.parametrize(
    ("exc", "summary"),
    [
        (httpx2.ConnectError("boom"), "connection error"),
        (httpx2.ReadTimeout("slow"), "request timed out"),
    ],
)
async def test_transport_errors_fail_open(
    fake: FakeDecisions, caplog: pytest.LogCaptureFixture, exc: Exception, summary: str
) -> None:
    fake.queue(exc)
    with caplog.at_level(logging.WARNING):
        verdict = await make(fake).classify("x")
    assert verdict.error == "api_error"
    assert _api_error_log(caplog) == {"error_type": type(exc).__name__, "error_summary": summary}


async def test_errors_never_log_upstream_text_or_key(
    fake: FakeDecisions, caplog: pytest.LogCaptureFixture
) -> None:
    leaked = ["用户发的原文", MOCK_API_KEY]
    fake.queue(
        httpx2.Response(
            400,
            json={"error": {"code": 400, "message": " ".join(leaked), "status": MOCK_API_KEY}},
            headers={"x-request-id": f"req-{MOCK_API_KEY}"},
        )
    )
    tracer = RecordingTracer()
    with caplog.at_level(logging.INFO):
        await make(fake, tracer=tracer).classify("用户发的原文")
    fields = _api_error_log(caplog)
    assert fields["error_code"] == REDACTED
    assert fields["request_id"] == REDACTED
    logged = caplog.text + repr([vars(r) for r in caplog.records])
    for value in leaked:
        assert value not in logged
    assert MOCK_API_KEY not in repr(tracer.generations[0]["end"])


async def test_langfuse_never_gets_unvalidated_answer_fields(fake: FakeDecisions) -> None:
    echoed = {"echo": MOCK_API_KEY, "request": "用户发的原文"}
    invalid = {"answers": {DECISION_QUESTION_ID: {"choice": "ad", **echoed}}, **echoed}
    valid = {"answers": {DECISION_QUESTION_ID: {"probabilities": SPAM, **echoed}}, **echoed}
    fake.queue(httpx2.Response(200, json=invalid), httpx2.Response(200, json=valid))
    tracer = RecordingTracer()
    classifier = make(fake, tracer=tracer)
    assert (await classifier.classify("x")).error == "parse_error"
    assert (await classifier.classify("x")).is_spam
    failed, succeeded = (g["end"] for g in tracer.generations)
    assert failed == {"error": "AnswerParseError"}
    assert succeeded["output"] == {"probabilities": SPAM}
    for end in (failed, succeeded):
        for value in echoed.values():
            assert value not in repr(end)


async def test_unexpected_error_fails_open(fake: FakeDecisions) -> None:
    fake.queue(RuntimeError("bug"))
    verdict = await make(fake).classify("x")
    assert verdict.error == "error"


async def test_langfuse_generation_without_output_tokens(fake: FakeDecisions) -> None:
    fake.queue(decision(SPAM))
    tracer = RecordingTracer()
    classifier = make(fake, tracer=tracer, spam_threshold=0.6)
    await classifier.classify("看我主页")
    (generation,) = tracer.generations
    start, end = generation["start"], generation["end"]
    assert start["name"] == GENERATION_NAME
    assert start["model"] == "gemini-decision-2"
    assert start["prompt_version"] == "antispam-v2"
    assert start["metadata"] == {"mode": "decision", "attempt": 0}
    assert start["input"]["input"] == "看我主页"
    assert DECISION_QUESTION_ID in start["input"]["questions"]
    assert end["output"] == {"probabilities": SPAM}
    assert end["usage"] == Usage(input_tokens=520, output_tokens=0, total_tokens=520)
    assert end["usage"].as_dict() == {"input": 520, "output": 0, "total": 520}
    assert end["metadata"]["p_spam"] == pytest.approx(0.95)
    assert end["metadata"]["spam_threshold"] == 0.6
    assert end["metadata"]["verdict"]["source"] == "decision"
    await classifier.aclose()
    assert tracer.flushed == 1


async def test_langfuse_without_usage(fake: FakeDecisions) -> None:
    fake.queue(decision(usage=False))
    tracer = RecordingTracer()
    await make(fake, tracer=tracer).classify("x")
    assert tracer.generations[0]["end"]["usage"] is None


def test_input_is_truncated() -> None:
    fake = FakeDecisions()
    classifier = make(fake, max_input_chars=5)
    asyncio.run(classifier.classify("0123456789"))
    assert fake.last()["input"] == "01234"


def test_settings_validation() -> None:
    with pytest.raises(ValueError, match="spam_threshold"):
        DecisionsSettings(url=DECISIONS_URL, spam_threshold=0)
    with pytest.raises(ValueError, match="max_retries"):
        DecisionsSettings(url=DECISIONS_URL, max_retries=10)
