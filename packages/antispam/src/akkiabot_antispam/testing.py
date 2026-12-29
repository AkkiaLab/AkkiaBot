"""Test helpers: in-memory OpenAI-compatible and Decisions API endpoints (test suites only).

The openai SDK talks through ``httpx2``, so ``respx`` (which patches ``httpx``)
cannot intercept it; :class:`FakeLlm` plugs an ``httpx2.MockTransport`` into
the client instead.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable
from typing import Any

import httpx2
from openai import AsyncOpenAI

from akkiabot_antispam.classifier import build_client
from akkiabot_antispam.prompts import DECISION_QUESTION_ID

BASE_URL = "https://llm.example.test/v1"
# mock: 人工构造的不可用测试值，不是凭据。
MOCK_API_KEY = "fake-api-key-for-tests"

type Reply = httpx2.Response | Exception | Callable[[dict[str, Any]], httpx2.Response]


def completion(content: str, *, usage: bool = True) -> httpx2.Response:
    """A ``chat.completion`` response whose answer is ``content``."""
    body: dict[str, Any] = {
        "id": "cmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
    }
    if usage:
        body["usage"] = {"prompt_tokens": 120, "completion_tokens": 8, "total_tokens": 128}
    return httpx2.Response(200, json=body)


def verdict_json(is_spam: bool, category: str = "ad", confidence: float = 0.9) -> httpx2.Response:
    return completion(
        json.dumps(
            {
                "is_spam": is_spam,
                "category": category if is_spam else "none",
                "confidence": confidence,
            }
        )
    )


def error(
    status: int,
    message: str = "test error",
    *,
    code: str | None = None,
    param: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx2.Response:
    """An OpenAI-style error response (``{"error": {"message", "type", "code", "param"}}``)."""
    body: dict[str, Any] = {"message": message, "type": "invalid_request_error"}
    if code is not None:
        body["code"] = code
    if param is not None:
        body["param"] = param
    return httpx2.Response(status, json={"error": body}, headers=headers)


class FakeLlm:
    """Answers queued replies in order, then ``default`` (``0`` = not spam).

    ``requests`` holds the decoded JSON bodies that were sent.
    """

    def __init__(self, default: Reply | None = None) -> None:
        self.replies: deque[Reply] = deque()
        self.default: Reply = default if default is not None else completion("0")
        self.requests: list[dict[str, Any]] = []

    def queue(self, *replies: Reply) -> None:
        self.replies.extend(replies)

    def client(self) -> AsyncOpenAI:
        transport = httpx2.MockTransport(self._handle)
        return build_client(
            api_key=MOCK_API_KEY,
            base_url=BASE_URL,
            http_client=httpx2.AsyncClient(transport=transport),
        )

    def last(self) -> dict[str, Any]:
        return self.requests[-1]

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        reply = self.replies.popleft() if self.replies else self.default
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx2.Response):
            return reply
        return reply(body)


class RecordingTracer:
    """A :class:`~akkiabot_antispam.tracing.Tracer` that keeps every generation in memory."""

    def __init__(self) -> None:
        self.generations: list[dict[str, Any]] = []
        self.flushed = 0
        self.closed = False

    def start(self, **kwargs: Any) -> _RecordedGeneration:
        record: dict[str, Any] = {"start": kwargs, "end": None}
        self.generations.append(record)
        return _RecordedGeneration(record)

    def flush(self) -> None:
        self.flushed += 1

    def shutdown(self) -> None:
        self.closed = True


class _RecordedGeneration:
    def __init__(self, record: dict[str, Any]) -> None:
        self._record = record

    def end(self, **kwargs: Any) -> None:
        self._record["end"] = kwargs


DECISIONS_URL = "https://decisions.example.test/v1beta1/projects/test/locations/global/decisions"


def decision(
    probabilities: dict[str, float] | None = None,
    *,
    choice: str | None = None,
    confidence: float | None = None,
    usage: bool = True,
) -> httpx2.Response:
    """A Decisions API answer to the spam ``choice`` question.

    Without arguments the answer is "not spam" with ``P(none) = 0.9``.
    """
    if probabilities is None and choice is None:
        probabilities = {"ad": 0.04, "gambling": 0.02, "fraud": 0.02, "other": 0.02, "none": 0.9}
    answer: dict[str, Any] = {"type": "choice"}
    if probabilities is not None:
        answer["probabilities"] = probabilities
        answer["choice"] = max(probabilities, key=lambda key: probabilities[key])
        answer["confidence"] = max(probabilities.values())
    if choice is not None:
        answer["choice"] = choice
    if confidence is not None:
        answer["confidence"] = confidence
    body: dict[str, Any] = {"answers": {DECISION_QUESTION_ID: answer}}
    if usage:
        body["usage"] = {
            "input_tokens_by_modality": [{"modality": "TEXT", "tokens": 520}],
            "total_input_tokens": 520,
            "total_output_tokens": 0,
            "total_tokens": 520,
        }
    return httpx2.Response(200, json=body)


def google_error(
    status: int, code: str, message: str = "test error", *, headers: dict[str, str] | None = None
) -> httpx2.Response:
    """A Google API style error (``{"error": {"code", "message", "status"}}``)."""
    return httpx2.Response(
        status,
        json={"error": {"code": status, "message": message, "status": code}},
        headers=headers,
    )


class FakeDecisions:
    """In-memory Decisions endpoint: queued replies in order, then ``default``.

    ``requests`` holds the decoded JSON bodies, ``headers`` the request headers.
    """

    def __init__(self, default: Reply | None = None) -> None:
        self.replies: deque[Reply] = deque()
        self.default: Reply = default if default is not None else decision()
        self.requests: list[dict[str, Any]] = []
        self.headers: list[httpx2.Headers] = []

    def queue(self, *replies: Reply) -> None:
        self.replies.extend(replies)

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self._handle)

    def last(self) -> dict[str, Any]:
        return self.requests[-1]

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        self.headers.append(request.headers)
        reply = self.replies.popleft() if self.replies else self.default
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx2.Response):
            return reply
        return reply(body)
