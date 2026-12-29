"""``AntiSpamClassifier``: one LLM call per message, fail open on any error.

Answer modes (``structured_output``):

* ``auto`` (default): ask for JSON via ``response_format=json_schema``. If the
  endpoint rejects that parameter (HTTP 400/422), switch this classifier to the
  plain ``0``/``1`` prompt for good and retry the same message once. A 400/422
  that names another request parameter (such as ``temperature``) is not such a
  rejection: it fails open and structured output stays on.
* ``json_schema``: structured output only, no fallback.
* ``off``: always the plain ``0``/``1`` prompt.

Whatever happens — timeout, API error, unparsable answer — :meth:`classify`
returns a *not spam* verdict with ``source=fail_open`` instead of raising, so a
broken LLM can never delete legitimate messages.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Literal

import openai
from openai import AsyncOpenAI, Omit, omit
from openai.types.chat import ChatCompletionMessageParam
from openai.types.chat.completion_create_params import ResponseFormat
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from akkiabot_antispam.models import (
    FailOpenError,
    SpamContext,
    SpamVerdict,
    Usage,
    VerdictSource,
)
from akkiabot_antispam.prompts import VERDICT_JSON_SCHEMA, Prompt, user_message
from akkiabot_antispam.tracing import NullTracer, Tracer

if TYPE_CHECKING:
    import httpx2

logger = logging.getLogger(__name__)

type StructuredOutput = Literal["auto", "json_schema", "off"]

GENERATION_NAME = "antispam.classify"
_DIGITS = re.compile(r"\d+")

# OpenAI sends ``x-request-id``; one-api / new-api style gateways their own header.
_REQUEST_ID_HEADERS = ("x-request-id", "x-oneapi-request-id")
# Upstream ``error.code`` and request ids are logged only in this shape; anything
# else (free text that might echo the request, oversized values) is replaced.
_ERROR_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_KEY_LIKE = re.compile(r"(?i)^(?:sk|pk|rk)[-_]")
REDACTED = "[redacted]"
"""Logged instead of an ``error_code`` / ``request_id`` that fails validation."""

# Summaries are chosen from fixed text, never copied from the upstream message:
# gateways echo parts of the request (user text) or of the key there.
_CODE_SUMMARIES: dict[str, str] = {
    "insufficient_quota": "quota or balance exhausted",
    "insufficient_user_quota": "quota or balance exhausted",
    "accountoverdueerror": "quota or balance exhausted",
    "invalid_api_key": "invalid api key",
    "account_deactivated": "account disabled",
    "model_not_found": "model not found or not available",
    "model_not_available": "model not found or not available",
    "rate_limit_exceeded": "rate limited",
    "context_length_exceeded": "input too long",
    "unsupported_parameter": "parameter not supported",
    "unsupported_value": "parameter not supported",
}
_STATUS_SUMMARIES: dict[int, str] = {
    400: "bad request",
    401: "authentication failed",
    403: "permission denied",
    404: "not found",
    408: "request timeout",
    409: "conflict",
    413: "request too large",
    422: "unprocessable request",
    429: "rate limited",
}


class ClassifierSettings(BaseModel):
    """Passed in by the caller (the package reads no global configuration)."""

    model_config = ConfigDict(frozen=True)

    model: str
    timeout: float = Field(default=45.0, gt=0)
    """Overall budget of one :meth:`AntiSpamClassifier.classify` call, fallback included."""
    structured_output: StructuredOutput = "auto"
    temperature: float | None = Field(default=0.0, ge=0.0, le=2.0)
    """Sent with every request; ``None`` leaves the parameter out, for models
    that only accept their default temperature."""
    max_input_chars: int = Field(default=4000, gt=0)
    """Longer texts are truncated before being sent."""


class _StructuredAnswer(BaseModel):
    is_spam: bool
    category: Literal["ad", "gambling", "fraud", "other", "none"] = "none"
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)


class AnswerParseError(ValueError):
    """The model answered something that is neither the JSON object nor 0/1."""


class _StructuredUnsupportedError(Exception):
    """The endpoint rejected ``response_format``."""


# Request parameters besides ``response_format`` that a 400/422 may be about.
_OTHER_PARAMS = ("temperature",)


def _rejects_response_format(exc: openai.APIStatusError) -> bool:
    """Whether a 400/422 is the endpoint refusing ``response_format``.

    The upstream ``error.param`` decides when present. Without it the error
    text is searched (in memory only, never logged): an error naming another
    parameter we send is not about structured output; anything else is still
    treated as a rejection, as gateways often answer with a bare 400.
    """
    if exc.param:
        return exc.param.split(".", 1)[0].lower() == "response_format"
    text = exc.message.lower()
    if "response_format" in text or "json_schema" in text:
        return True
    return not any(param in text for param in _OTHER_PARAMS)


def parse_text_answer(content: str) -> bool:
    """Plain-text answer: the last number in the text, ``1`` = spam, ``0`` = not spam."""
    numbers = _DIGITS.findall(content)
    if not numbers or numbers[-1] not in {"0", "1"}:
        raise AnswerParseError("expected 0 or 1")
    return numbers[-1] == "1"


_BARE_DIGIT = re.compile(r"[01]")


def parse_bare_digit(content: str) -> bool:
    """Strict fallback for structured mode: the whole answer must be ``0`` or ``1``.

    Anything else (notably invalid JSON that merely contains numbers such as a
    ``confidence`` of 1) is a parse error, so it fails open instead of being
    read as a verdict.
    """
    text = _strip_fence(content)
    if not _BARE_DIGIT.fullmatch(text):
        raise AnswerParseError("expected a JSON verdict or a bare 0/1")
    return text == "1"


def parse_structured_answer(content: str) -> _StructuredAnswer:
    try:
        return _StructuredAnswer.model_validate_json(_strip_fence(content))
    except ValidationError as exc:
        raise AnswerParseError("invalid JSON verdict") from exc


def _strip_fence(content: str) -> str:
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    return text


def _safe_identifier(value: str, pattern: re.Pattern[str], secrets: Iterable[str]) -> str:
    """``value`` if it is a short identifier that is not (part of) a credential."""
    if not pattern.fullmatch(value) or _KEY_LIKE.match(value):
        return REDACTED
    for secret in secrets:
        if secret and (secret in value or (len(value) >= 8 and value in secret)):
            return REDACTED
    return value


def _error_summary(exc: openai.APIError) -> str:
    """Fixed description from the error code, the status or the error class."""
    if exc.code and (summary := _CODE_SUMMARIES.get(exc.code.lower())):
        return summary
    if isinstance(exc, openai.APIStatusError):
        if exc.status_code >= 500:
            return "upstream server error"
        return _STATUS_SUMMARIES.get(exc.status_code, "http error")
    if isinstance(exc, openai.APITimeoutError):
        return "request timed out"
    if isinstance(exc, openai.APIConnectionError):
        return "connection error"
    if isinstance(exc, openai.APIResponseValidationError):
        return "invalid response"
    return "api error"


def api_error_fields(exc: openai.APIError, *, secrets: Iterable[str] = ()) -> dict[str, Any]:
    """Log fields that tell LLM API failures apart (quota, ban, model access, network…).

    Always ``error_type`` (exception class) and ``error_summary`` (fixed text
    from :func:`_error_summary`); ``status_code``, ``error_code`` (upstream
    ``error.code``) and ``request_id`` only when the error carries them —
    network errors and timeouts have no response. ``error_code`` and
    ``request_id`` must look like identifiers and must not contain a key in
    ``secrets``, otherwise they are logged as :data:`REDACTED`. Nothing from
    the upstream message, the response body or the request is included.
    """
    secrets = [secret for secret in secrets if secret]
    fields: dict[str, Any] = {"error_type": type(exc).__name__}
    if isinstance(exc, openai.APIStatusError):
        fields["status_code"] = exc.status_code
        request_id = next(
            (exc.response.headers[h] for h in _REQUEST_ID_HEADERS if exc.response.headers.get(h)),
            None,
        )
        if request_id:
            fields["request_id"] = _safe_identifier(request_id, _REQUEST_ID, secrets)
    if exc.code:
        fields["error_code"] = _safe_identifier(exc.code, _ERROR_CODE, secrets)
    fields["error_summary"] = _error_summary(exc)
    return fields


def _describe(fields: dict[str, Any]) -> str:
    """One-line form of :func:`api_error_fields` for the Langfuse status message."""
    extra = " ".join(
        f"{key}={fields[key]}"
        for key in ("status_code", "error_code", "request_id")
        if key in fields
    )
    head = f"{fields['error_type']} {extra}" if extra else fields["error_type"]
    return f"{head}: {fields['error_summary']}"


def _usage(completion: Any) -> Usage | None:
    usage = getattr(completion, "usage", None)
    if usage is None:
        return None
    return Usage(
        input_tokens=getattr(usage, "prompt_tokens", None),
        output_tokens=getattr(usage, "completion_tokens", None),
        total_tokens=getattr(usage, "total_tokens", None),
    )


class AntiSpamClassifier:
    def __init__(
        self,
        client: AsyncOpenAI,
        settings: ClassifierSettings,
        *,
        prompt: Prompt | None = None,
        tracer: Tracer | None = None,
    ) -> None:
        self._client = client
        self.settings = settings
        self.prompt = prompt or Prompt()
        self._tracer: Tracer = tracer or NullTracer()
        self._structured = settings.structured_output != "off"

    @property
    def structured(self) -> bool:
        """Whether the next call asks for JSON (``False`` after an ``auto`` fallback)."""
        return self._structured

    async def classify(self, text: str, *, context: SpamContext | None = None) -> SpamVerdict:
        """Classify ``text``; never raises (fail open)."""
        content = user_message(text[: self.settings.max_input_chars], context)
        try:
            async with asyncio.timeout(self.settings.timeout):
                return await self._classify(content)
        except TimeoutError:
            return self._fail_open("timeout")
        except openai.APIError as exc:
            logger.warning("antispam: llm api error", extra=self._error_fields(exc))
            return self._fail_open("api_error")
        except AnswerParseError:
            logger.warning("antispam: unparsable llm answer")
            return self._fail_open("parse_error")
        except Exception:
            logger.exception("antispam: unexpected classifier error")
            return self._fail_open("error")

    async def _classify(self, content: str) -> SpamVerdict:
        if self._structured:
            try:
                return await self._ask(content, structured=True)
            except _StructuredUnsupportedError as exc:
                self._structured = False
                cause = exc.__cause__
                fields = self._error_fields(cause) if isinstance(cause, openai.APIError) else {}
                logger.warning(
                    "antispam: structured output rejected by the endpoint, using 0/1 answers",
                    extra={"model": self.settings.model, **fields},
                )
        return await self._ask(content, structured=False)

    async def _ask(self, content: str, *, structured: bool) -> SpamVerdict:
        messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": self.prompt.system(structured=structured)},
            {"role": "user", "content": content},
        ]
        response_format: ResponseFormat | Omit = omit
        if structured:
            response_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": "spam_verdict",
                    "strict": True,
                    "schema": VERDICT_JSON_SCHEMA,
                },
            }
        generation = self._tracer.start(
            name=GENERATION_NAME,
            model=self.settings.model,
            input=messages,
            prompt_version=self.prompt.version,
            metadata={"mode": "structured" if structured else "text"},
        )
        answer: str | None = None
        try:
            completion = await self._client.chat.completions.create(
                model=self.settings.model,
                messages=messages,
                temperature=omit
                if self.settings.temperature is None
                else self.settings.temperature,
                response_format=response_format,
            )
            answer = completion.choices[0].message.content or ""
            verdict = self._verdict(answer, structured=structured)
        except (openai.BadRequestError, openai.UnprocessableEntityError) as exc:
            generation.end(error=_describe(self._error_fields(exc)))
            if (
                structured
                and self.settings.structured_output == "auto"
                and _rejects_response_format(exc)
            ):
                raise _StructuredUnsupportedError from exc
            raise
        except openai.APIError as exc:
            generation.end(output=answer, error=_describe(self._error_fields(exc)))
            raise
        except BaseException as exc:  # timeouts arrive as CancelledError
            generation.end(output=answer, error=type(exc).__name__)
            raise
        generation.end(
            output=answer,
            usage=_usage(completion),
            metadata={"verdict": verdict.model_dump(mode="json")},
        )
        return verdict

    def _error_fields(self, exc: openai.APIError) -> dict[str, Any]:
        api_key = getattr(self._client, "api_key", None)
        return api_error_fields(exc, secrets=[api_key] if isinstance(api_key, str) else [])

    def _verdict(self, answer: str, *, structured: bool) -> SpamVerdict:
        common = {"prompt_version": self.prompt.version, "model": self.settings.model}
        if structured:
            try:
                parsed = parse_structured_answer(answer)
            except AnswerParseError:
                # Some endpoints accept response_format but still answer a bare 0/1.
                is_spam = parse_bare_digit(answer)
                return SpamVerdict(
                    is_spam=is_spam,
                    category="other" if is_spam else "none",
                    confidence=1.0,
                    source=VerdictSource.TEXT,
                    **common,
                )
            category = parsed.category if parsed.is_spam else "none"
            if parsed.is_spam and category == "none":
                category = "other"
            return SpamVerdict(
                is_spam=parsed.is_spam,
                category=category,
                confidence=parsed.confidence,
                source=VerdictSource.STRUCTURED,
                **common,
            )
        is_spam = parse_text_answer(answer)
        return SpamVerdict(
            is_spam=is_spam,
            category="other" if is_spam else "none",
            confidence=1.0,
            source=VerdictSource.TEXT,
            **common,
        )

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
        await self._client.close()
        self._tracer.flush()


def build_client(
    *,
    api_key: str,
    base_url: str | None = None,
    timeout: float = 45.0,
    http_client: httpx2.AsyncClient | None = None,
) -> AsyncOpenAI:
    """An OpenAI-compatible client without SDK retries (the caller's budget rules).

    ``http_client`` replaces the transport (tests); note that the openai SDK
    uses ``httpx2``, not ``httpx``.
    """
    return AsyncOpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=timeout,
        max_retries=0,
        http_client=http_client,
    )


__all__ = [
    "GENERATION_NAME",
    "REDACTED",
    "AnswerParseError",
    "AntiSpamClassifier",
    "ClassifierSettings",
    "StructuredOutput",
    "api_error_fields",
    "build_client",
    "parse_structured_answer",
    "parse_text_answer",
]
