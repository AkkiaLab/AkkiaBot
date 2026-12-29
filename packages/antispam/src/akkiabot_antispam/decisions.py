"""``DecisionsClassifier``: spam classification through a Decisions API endpoint.

The Gemini Decisions API (model ``gemini-decision-2``) answers closed questions
about a shared input in one prefill pass: no generated text, no output tokens,
no ``chat/completions`` and no system instructions. This backend sends one
``choice`` question (:meth:`Prompt.decision_questions`) whose options are the
spam categories and maps the returned option probabilities to a
:class:`SpamVerdict`:

* ``P(spam) = 1 - P(none)``; the message is spam when ``P(spam)`` reaches
  :attr:`DecisionsSettings.spam_threshold`;
* the category is the most likely spam option (``none`` for ham);
* the confidence is ``P(spam)`` for spam and ``P(none)`` for ham.

The endpoint is a full URL, so the same code talks to Google Cloud directly
(``…/v1beta1/projects/<project>/locations/global/decisions`` with an OAuth
access token) or to a gateway that proxies the same request shape with its own
token. The key is sent as ``Authorization: Bearer <key>``.

Like :class:`~akkiabot_antispam.classifier.AntiSpamClassifier` it never raises:
timeouts, HTTP errors and unusable answers give a fail-open (*not spam*)
verdict. ``429`` and ``5xx`` are retried at most ``max_retries`` times with a
capped backoff, all inside the overall ``timeout`` budget, so a saturated
endpoint can neither stall the caller nor be hammered with repeated (possibly
billed) requests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Final, cast

import httpx2
from pydantic import BaseModel, ConfigDict, Field

from akkiabot_antispam.classifier import (
    _CODE_SUMMARIES,
    _ERROR_CODE,
    _REQUEST_ID,
    _REQUEST_ID_HEADERS,
    _STATUS_SUMMARIES,
    GENERATION_NAME,
    REDACTED,
    AnswerParseError,
    _describe,
    _safe_identifier,
)
from akkiabot_antispam.models import (
    FailOpenError,
    SpamCategory,
    SpamContext,
    SpamVerdict,
    Usage,
    VerdictSource,
)
from akkiabot_antispam.prompts import DECISION_CRITERIA, DECISION_QUESTION_ID, Prompt, user_message
from akkiabot_antispam.tracing import NullTracer, Tracer

logger = logging.getLogger(__name__)

DEFAULT_DECISIONS_MODEL: Final = "gemini-decision-2"
_SPAM_CATEGORIES: Final[tuple[SpamCategory, ...]] = ("ad", "gambling", "fraud", "other")
_RETRY_STATUSES: Final = frozenset({429, 500, 502, 503, 504})

# Google APIs report ``error.status`` (canonical code names); summaries stay fixed text.
_GOOGLE_STATUS_SUMMARIES: dict[str, str] = {
    "resource_exhausted": "rate limited",
    "unauthenticated": "authentication failed",
    "permission_denied": "permission denied",
    "invalid_argument": "bad request",
    "failed_precondition": "failed precondition",
    "not_found": "not found",
    "unavailable": "upstream server error",
    "internal": "upstream server error",
    "deadline_exceeded": "request timeout",
}

type Sleep = Callable[[float], Awaitable[None]]


class DecisionsSettings(BaseModel):
    """Passed in by the caller (the package reads no global configuration)."""

    model_config = ConfigDict(frozen=True)

    url: str
    """Full URL of the ``decisions`` endpoint (Google Cloud or a compatible gateway)."""
    model: str = DEFAULT_DECISIONS_MODEL
    timeout: float = Field(default=45.0, gt=0)
    """Overall budget of one :meth:`DecisionsClassifier.classify` call, retries included."""
    spam_threshold: float = Field(default=0.5, gt=0.0, le=1.0)
    """Minimum ``P(spam) = 1 - P(none)`` for a spam verdict."""
    max_retries: int = Field(default=1, ge=0, le=3)
    """Extra attempts after a ``429`` / ``5xx`` (``0`` = no retry)."""
    retry_backoff: float = Field(default=1.0, ge=0.0)
    """Delay before the first retry (doubled each time; ``Retry-After`` wins when shorter
    than :attr:`max_retry_delay`)."""
    max_retry_delay: float = Field(default=5.0, ge=0.0)
    """A retry that would wait longer than this is not made (the call fails open)."""
    user_project: str | None = None
    """Sent as ``X-Goog-User-Project`` (quota / billing project on Google Cloud)."""
    max_input_chars: int = Field(default=4000, gt=0)
    """Longer texts are truncated before being sent."""


class DecisionsApiError(Exception):
    """Non-2xx answer of the endpoint. Only safe, validated fields are kept."""

    def __init__(
        self,
        status_code: int,
        *,
        error_code: str | None = None,
        request_id: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"decisions api http {status_code}")
        self.status_code = status_code
        self.error_code = error_code
        self.request_id = request_id
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.status_code in _RETRY_STATUSES


class _BlockedInputError(AnswerParseError):
    """The endpoint refused to answer (``prompt_feedback.block_reason``)."""

    def __init__(self, reason: str) -> None:
        super().__init__("input blocked")
        self.reason = reason


def _error_code(body: Any) -> str | None:
    """``error.status`` (Google) or a string ``error.code`` (OpenAI-style gateways)."""
    if not isinstance(body, dict):
        return None
    error = cast("dict[str, Any]", body).get("error")
    if not isinstance(error, dict):
        return None
    error = cast("dict[str, Any]", error)
    for key in ("status", "code"):
        value = error.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _retry_after(response: httpx2.Response, *, now: datetime | None = None) -> float | None:
    """Seconds asked by ``Retry-After`` (delta-seconds or HTTP-date).

    An unparsable value gives ``inf``: the endpoint did ask to wait, for an
    unknown time, so the call is not retried rather than retried too early.
    """
    value = response.headers.get("retry-after")
    if value is None:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return math.inf
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - (now or datetime.now(UTC))).total_seconds()
        return max(seconds, 0.0)
    if not math.isfinite(seconds) or seconds < 0:
        return math.inf
    return seconds


def _api_error(response: httpx2.Response) -> DecisionsApiError:
    try:
        body = response.json()
    except ValueError:
        body = None
    request_id = next(
        (response.headers[h] for h in _REQUEST_ID_HEADERS if response.headers.get(h)), None
    )
    return DecisionsApiError(
        response.status_code,
        error_code=_error_code(body),
        request_id=request_id,
        retry_after=_retry_after(response),
    )


def _error_summary(exc: Exception) -> str:
    if isinstance(exc, DecisionsApiError):
        if exc.error_code:
            code = exc.error_code.lower()
            if summary := _CODE_SUMMARIES.get(code) or _GOOGLE_STATUS_SUMMARIES.get(code):
                return summary
        if exc.status_code >= 500:
            return "upstream server error"
        return _STATUS_SUMMARIES.get(exc.status_code, "http error")
    if isinstance(exc, httpx2.TimeoutException):
        return "request timed out"
    if isinstance(exc, httpx2.TransportError):
        return "connection error"
    return "api error"


def decisions_error_fields(exc: Exception, *, secrets: Iterable[str] = ()) -> dict[str, Any]:
    """Log fields of a failed Decisions API call (same keys as ``api_error_fields``).

    ``error_code`` and ``request_id`` must look like identifiers and must not
    contain a key in ``secrets``, otherwise they are logged as :data:`REDACTED`.
    Nothing from the upstream message, the response body or the request is
    included.
    """
    secrets = [secret for secret in secrets if secret]
    fields: dict[str, Any] = {"error_type": type(exc).__name__}
    if isinstance(exc, DecisionsApiError):
        fields["status_code"] = exc.status_code
        if exc.request_id:
            fields["request_id"] = _safe_identifier(exc.request_id, _REQUEST_ID, secrets)
        if exc.error_code:
            fields["error_code"] = _safe_identifier(exc.error_code, _ERROR_CODE, secrets)
    fields["error_summary"] = _error_summary(exc)
    return fields


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def decisions_usage(body: dict[str, Any]) -> Usage | None:
    """Token usage of a Decisions answer (``total_input_tokens`` …; output is always 0)."""
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return None
    usage = cast("dict[str, Any]", usage)
    return Usage(
        input_tokens=_int(usage.get("total_input_tokens")),
        output_tokens=_int(usage.get("total_output_tokens")),
        total_tokens=_int(usage.get("total_tokens")),
    )


def _probability(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise AnswerParseError("probability is not a number")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise AnswerParseError("probability out of range")
    return number


_PROBABILITY_SUM_TOLERANCE: Final = 0.02


def choice_probabilities(body: dict[str, Any]) -> dict[str, float]:
    """Validated probabilities of the spam ``choice`` question, keyed by category.

    The answer must carry ``probabilities`` for every option, each in
    ``[0, 1]`` and summing to 1 (within :data:`_PROBABILITY_SUM_TOLERANCE`).
    Anything less (a partial table, only the top ``choice``) cannot give a
    reliable ``P(spam)`` or category, so it raises :class:`AnswerParseError`
    and the message passes, instead of guessing probabilities that could
    lead to a deletion and a mute. Options outside the question are ignored.
    A blocked input raises :class:`_BlockedInputError`.
    """
    feedback = body.get("prompt_feedback")
    if isinstance(feedback, dict):
        reason = cast("dict[str, Any]", feedback).get("block_reason")
        if isinstance(reason, str) and reason:
            raise _BlockedInputError(reason)
    answers = body.get("answers")
    answer = (
        cast("dict[str, Any]", answers).get(DECISION_QUESTION_ID)
        if isinstance(answers, dict)
        else None
    )
    if not isinstance(answer, dict):
        raise AnswerParseError("missing answer")
    raw = cast("dict[str, Any]", answer).get("probabilities")
    if not isinstance(raw, dict):
        raise AnswerParseError("missing probabilities")
    raw = cast("dict[str, Any]", raw)
    if any(key not in raw for key in DECISION_CRITERIA):
        raise AnswerParseError("probabilities do not cover every option")
    probabilities = {key: _probability(raw[key]) for key in DECISION_CRITERIA}
    if abs(sum(probabilities.values()) - 1.0) > _PROBABILITY_SUM_TOLERANCE:
        raise AnswerParseError("probabilities do not sum to 1")
    return probabilities


def verdict_from_probabilities(
    probabilities: dict[str, float], *, threshold: float
) -> tuple[bool, SpamCategory, float, float]:
    """``(is_spam, category, confidence, p_spam)`` from validated option probabilities."""
    total = sum(probabilities.values())
    normalized = {key: value / total for key, value in probabilities.items()}
    p_none = normalized.get("none", 0.0)
    p_spam = min(max(1.0 - p_none, 0.0), 1.0)
    if p_spam >= threshold:
        category = max(_SPAM_CATEGORIES, key=lambda key: normalized.get(key, 0.0))
        return True, category, p_spam, p_spam
    return False, "none", min(max(p_none, 0.0), 1.0), p_spam


class DecisionsClassifier:
    """Spam classifier on a Decisions API endpoint; :meth:`classify` never raises."""

    def __init__(
        self,
        client: httpx2.AsyncClient,
        settings: DecisionsSettings,
        *,
        api_key: str | None = None,
        prompt: Prompt | None = None,
        tracer: Tracer | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._client = client
        self.settings = settings
        self._api_key = api_key
        self.prompt = prompt or Prompt()
        self._tracer: Tracer = tracer or NullTracer()
        self._sleep = sleep

    async def classify(self, text: str, *, context: SpamContext | None = None) -> SpamVerdict:
        """Classify ``text``; never raises (fail open)."""
        content = user_message(text[: self.settings.max_input_chars], context)
        try:
            async with asyncio.timeout(self.settings.timeout):
                return await self._classify(content)
        except TimeoutError:
            return self._fail_open("timeout")
        except (DecisionsApiError, httpx2.HTTPError) as exc:
            logger.warning("antispam: decisions api error", extra=self._error_fields(exc))
            return self._fail_open("api_error")
        except _BlockedInputError as exc:
            reason = _safe_identifier(exc.reason, _ERROR_CODE, self._secrets())
            logger.warning("antispam: decisions input blocked", extra={"block_reason": reason})
            return self._fail_open("parse_error")
        except AnswerParseError:
            logger.warning("antispam: unusable decisions answer")
            return self._fail_open("parse_error")
        except Exception:
            logger.exception("antispam: unexpected classifier error")
            return self._fail_open("error")

    async def _classify(self, content: str) -> SpamVerdict:
        attempt = 0
        while True:
            try:
                return await self._ask(content, attempt=attempt)
            except DecisionsApiError as exc:
                delay = self._retry_delay(exc, attempt)
                if delay is None:
                    raise
                logger.info(
                    "antispam: decisions api busy, retrying",
                    extra={**self._error_fields(exc), "attempt": attempt + 1, "delay": delay},
                )
                await self._sleep(delay)
                attempt += 1

    def _retry_delay(self, exc: DecisionsApiError, attempt: int) -> float | None:
        if not exc.retryable or attempt >= self.settings.max_retries:
            return None
        delay = self.settings.retry_backoff * (2**attempt)
        if exc.retry_after is not None:
            delay = max(delay, exc.retry_after)
        if delay > self.settings.max_retry_delay:
            return None
        return delay

    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        if self._api_key:
            headers["authorization"] = f"Bearer {self._api_key}"
        if self.settings.user_project:
            headers["x-goog-user-project"] = self.settings.user_project
        return headers

    async def _ask(self, content: str, *, attempt: int) -> SpamVerdict:
        questions = self.prompt.decision_questions()
        payload = {"model": self.settings.model, "input": content, "questions": questions}
        generation = self._tracer.start(
            name=GENERATION_NAME,
            model=self.settings.model,
            input={"input": content, "questions": questions},
            prompt_version=self.prompt.version,
            metadata={"mode": "decision", "attempt": attempt},
        )
        try:
            response = await self._client.post(
                self.settings.url, content=json.dumps(payload), headers=self._headers()
            )
            if response.status_code >= 400:
                raise _api_error(response)
            try:
                body = response.json()
            except ValueError as exc:
                raise AnswerParseError("response is not JSON") from exc
            if not isinstance(body, dict):
                raise AnswerParseError("response is not an object")
            body = cast("dict[str, Any]", body)
            probabilities = choice_probabilities(body)
            is_spam, category, confidence, p_spam = verdict_from_probabilities(
                probabilities, threshold=self.settings.spam_threshold
            )
        except (DecisionsApiError, httpx2.HTTPError) as exc:
            generation.end(error=_describe(self._error_fields(exc)))
            raise
        except _BlockedInputError as exc:
            reason = _safe_identifier(exc.reason, _ERROR_CODE, self._secrets())
            generation.end(error=f"blocked: {reason}")
            raise
        except BaseException as exc:  # timeouts arrive as CancelledError
            # never the raw answer: unvalidated fields may echo the request or a key
            generation.end(error=type(exc).__name__)
            raise
        verdict = SpamVerdict(
            is_spam=is_spam,
            category=category,
            confidence=confidence,
            source=VerdictSource.DECISION,
            prompt_version=self.prompt.version,
            model=self.settings.model,
        )
        generation.end(
            output={"probabilities": probabilities},  # validated known options only
            usage=decisions_usage(body),
            metadata={
                "verdict": verdict.model_dump(mode="json"),
                "p_spam": p_spam,
                "spam_threshold": self.settings.spam_threshold,
            },
        )
        return verdict

    def _secrets(self) -> list[str]:
        return [self._api_key] if self._api_key else []

    def _error_fields(self, exc: Exception) -> dict[str, Any]:
        return decisions_error_fields(exc, secrets=self._secrets())

    def _fail_open(self, error: FailOpenError) -> SpamVerdict:
        return SpamVerdict(
            is_spam=False,
            category="none",
            confidence=0.0,
            source=VerdictSource.FAIL_OPEN,
            prompt_version=self.prompt.version,
            model=self.settings.model,
            error=error,
        )

    async def aclose(self) -> None:
        await self._client.aclose()
        self._tracer.flush()


def build_decisions_client(
    *, timeout: float = 45.0, transport: httpx2.AsyncBaseTransport | None = None
) -> httpx2.AsyncClient:
    """HTTP client of :class:`DecisionsClassifier` (``transport`` replaces the network in tests)."""
    return httpx2.AsyncClient(timeout=timeout, transport=transport, follow_redirects=False)


__all__ = [
    "DEFAULT_DECISIONS_MODEL",
    "REDACTED",
    "DecisionsApiError",
    "DecisionsClassifier",
    "DecisionsSettings",
    "build_decisions_client",
    "choice_probabilities",
    "decisions_error_fields",
    "decisions_usage",
    "verdict_from_probabilities",
]
