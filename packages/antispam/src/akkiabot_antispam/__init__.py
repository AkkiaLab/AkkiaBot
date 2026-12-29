"""LLM-based spam classifier (pure library, no core / framework dependency)."""

from importlib.metadata import version

from akkiabot_antispam.classifier import AntiSpamClassifier, ClassifierSettings, build_client
from akkiabot_antispam.decisions import (
    DEFAULT_DECISIONS_MODEL,
    DecisionsClassifier,
    DecisionsSettings,
    build_decisions_client,
)
from akkiabot_antispam.models import (
    FAIL_OPEN_ERRORS,
    CustomEmojiContext,
    FailOpenError,
    SpamContext,
    SpamVerdict,
    StickerSetUsage,
    Usage,
    VerdictSource,
)
from akkiabot_antispam.prompts import DEFAULT_PROMPT_VERSION, Prompt
from akkiabot_antispam.tracing import LangfuseTracer, NullTracer, Tracer

__version__ = version("akkiabot-antispam")

__all__ = [
    "DEFAULT_DECISIONS_MODEL",
    "DEFAULT_PROMPT_VERSION",
    "FAIL_OPEN_ERRORS",
    "AntiSpamClassifier",
    "ClassifierSettings",
    "CustomEmojiContext",
    "DecisionsClassifier",
    "DecisionsSettings",
    "FailOpenError",
    "LangfuseTracer",
    "NullTracer",
    "Prompt",
    "SpamContext",
    "SpamVerdict",
    "StickerSetUsage",
    "Tracer",
    "Usage",
    "VerdictSource",
    "__version__",
    "build_client",
    "build_decisions_client",
]
