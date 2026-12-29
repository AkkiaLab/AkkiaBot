"""Offline evaluation of the classifier against a labelled data set.

Run it by hand (it calls the real LLM) to get a baseline before and after
changing the prompt, the model or the backend::

    just antispam-eval                       # LLM_* / ANTISPAM_* from the environment or .env
    uv run akkiabot-antispam-eval --dataset my.jsonl --concurrency 4
    uv run akkiabot-antispam-eval --backend decisions   # DECISIONS_* (Decisions API endpoint)

The backend defaults to ``ANTISPAM_BACKEND`` (``openai`` when unset), like the
server.

Each line of the data set is a JSON object ``{"id", "label" (1 spam / 0 not),
"text"}``, optionally with a ``"context"`` (:class:`SpamContext`, e.g. the custom
emoji facts the server adds). Fail-open verdicts (timeouts, API errors) are counted as wrong for both
classes (never as a correct "not spam"), kept out of TP/TN/FP/FN and reported
separately, so a broken endpoint cannot look like a good prompt. The report
also gives the fail-open rate and the p50 / p90 latency of single calls.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    import httpx2

from akkiabot_antispam.classifier import (
    AntiSpamClassifier,
    ClassifierSettings,
    StructuredOutput,
    build_client,
)
from akkiabot_antispam.decisions import (
    DEFAULT_DECISIONS_MODEL,
    DecisionsClassifier,
    DecisionsSettings,
    build_decisions_client,
)
from akkiabot_antispam.models import SpamContext, SpamVerdict
from akkiabot_antispam.prompts import Prompt

DEFAULT_DATASET = Path("packages/antispam/tests/fixtures/eval_set.jsonl")

type Backend = Literal["openai", "decisions"]
BACKENDS: tuple[Backend, ...] = ("openai", "decisions")


class Sample(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: str
    label: int
    text: str
    context: SpamContext | None = None

    @property
    def is_spam(self) -> bool:
        return self.label == 1


class Classifier(Protocol):
    async def classify(self, text: str, *, context: SpamContext | None = None) -> SpamVerdict: ...


def load_dataset(path: Path) -> list[Sample]:
    samples = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        sample = Sample.model_validate_json(line)
        if sample.label not in (0, 1):
            raise ValueError(f"{path}:{number}: label 必须是 0 或 1")
        samples.append(sample)
    if not samples:
        raise ValueError(f"{path}: 评测集为空")
    return samples


@dataclass(slots=True)
class EvalReport:
    total: int = 0
    true_positive: int = 0
    true_negative: int = 0
    false_positive: int = 0
    false_negative: int = 0
    fail_open: int = 0
    fail_open_spam: int = 0
    """Fail-open verdicts on spam samples (missed spam, counted in recall)."""
    seconds: float = 0.0
    latencies: list[float] = field(default_factory=list)
    """Seconds of each :meth:`Classifier.classify` call."""
    mistakes: list[tuple[Sample, SpamVerdict]] = field(default_factory=list)

    @property
    def correct(self) -> int:
        return self.true_positive + self.true_negative

    @property
    def accuracy(self) -> float:
        return self.correct / self.total if self.total else 0.0

    @property
    def precision(self) -> float:
        predicted = self.true_positive + self.false_positive
        return self.true_positive / predicted if predicted else 0.0

    @property
    def recall(self) -> float:
        actual = self.true_positive + self.false_negative + self.fail_open_spam
        return self.true_positive / actual if actual else 0.0

    @property
    def fail_open_rate(self) -> float:
        return self.fail_open / self.total if self.total else 0.0

    def latency(self, quantile: float) -> float:
        """Nearest-rank quantile of the call latencies (``0`` without calls)."""
        if not self.latencies:
            return 0.0
        ordered = sorted(self.latencies)
        rank = max(math.ceil(quantile * len(ordered)), 1)
        return ordered[rank - 1]

    def add(self, sample: Sample, verdict: SpamVerdict) -> None:
        """Fail-open verdicts are never correct and stay out of the confusion matrix."""
        self.total += 1
        if verdict.failed:
            self.fail_open += 1
            self.fail_open_spam += sample.is_spam
            self.mistakes.append((sample, verdict))
            return
        match (sample.is_spam, verdict.is_spam):
            case (True, True):
                self.true_positive += 1
            case (False, False):
                self.true_negative += 1
            case (False, True):
                self.false_positive += 1
            case (True, False):
                self.false_negative += 1
        if verdict.is_spam != sample.is_spam:
            self.mistakes.append((sample, verdict))

    def render(self) -> str:
        lines = [
            f"样本数: {self.total}  正确: {self.correct}  准确率: {self.accuracy:.1%}",
            f"精确率: {self.precision:.1%}  召回率: {self.recall:.1%}",
            f"TP={self.true_positive} TN={self.true_negative} "
            f"FP={self.false_positive} FN={self.false_negative} fail_open={self.fail_open}",
            f"fail-open 率: {self.fail_open_rate:.1%}",
            f"耗时: {self.seconds:.1f}s  单次 p50: {self.latency(0.5):.2f}s  "
            f"p90: {self.latency(0.9):.2f}s",
        ]
        if self.mistakes:
            lines.append("判错的样本:")
            for sample, verdict in self.mistakes:
                got = f"fail_open({verdict.error})" if verdict.failed else int(verdict.is_spam)
                lines.append(f"  - {sample.id}: 期望 {sample.label}，得到 {got}")
        return "\n".join(lines)


async def evaluate(
    classifier: Classifier, samples: Iterable[Sample], *, concurrency: int = 4
) -> EvalReport:
    semaphore = asyncio.Semaphore(concurrency)
    samples = list(samples)

    async def run(sample: Sample) -> tuple[SpamVerdict, float]:
        async with semaphore:
            begin = time.perf_counter()
            verdict = await classifier.classify(sample.text, context=sample.context)
            return verdict, time.perf_counter() - begin

    start = time.perf_counter()
    results = await asyncio.gather(*(run(s) for s in samples))
    report = EvalReport()
    for sample, (verdict, latency) in zip(samples, results, strict=True):
        report.add(sample, verdict)
        report.latencies.append(latency)
    report.seconds = time.perf_counter() - start
    return report


def _load_env_file(path: Path) -> dict[str, str]:
    """Minimal ``.env`` reader (``KEY=VALUE`` lines) so the command matches ``akkiabot serve``."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip().upper()] = value.strip().strip("'\"")
    return values


def _setting(env: dict[str, str], key: str) -> str | None:
    value = os.environ.get(key) or env.get(key)
    return value or None


def _temperature(value: str | None) -> float | None:
    """``LLM_TEMPERATURE`` as the server reads it: unset = 0, ``none`` / ``omit`` = left out."""
    if value is None:
        return 0.0
    if value.strip().lower() in ("none", "omit"):
        return None
    try:
        temperature = float(value)
    except ValueError:
        raise SystemExit("LLM_TEMPERATURE 只能是 0–2 之间的数字，或 none / omit") from None
    if not 0.0 <= temperature <= 2.0:
        raise SystemExit("LLM_TEMPERATURE 只能是 0–2 之间的数字，或 none / omit")
    return temperature


def _prompt(env: dict[str, str]) -> Prompt | None:
    if prompt_file := _setting(env, "ANTISPAM_PROMPT_FILE"):
        return Prompt.custom(
            Path(prompt_file).read_text(encoding="utf-8"), _setting(env, "ANTISPAM_PROMPT_VERSION")
        )
    return None


def _number[T: (int, float)](
    env: dict[str, str], key: str, kind: type[T], default: T, low: T, high: T
) -> T:
    value = _setting(env, key)
    if value is None:
        return default
    try:
        number = kind(value)
    except ValueError:
        raise SystemExit(f"{key} 只能是 {low}–{high} 之间的数字") from None
    if not low <= number <= high:
        raise SystemExit(f"{key} 只能是 {low}–{high} 之间的数字")
    return number


def backend_from_env(env_file: Path = Path(".env")) -> Backend:
    """``ANTISPAM_BACKEND`` (``openai`` when unset)."""
    value = _setting(_load_env_file(env_file), "ANTISPAM_BACKEND") or "openai"
    if value not in BACKENDS:
        raise SystemExit("ANTISPAM_BACKEND 只能是 openai / decisions")
    return value  # pyright: ignore[reportReturnType]


def build_decisions_from_env(
    env_file: Path = Path(".env"), *, transport: httpx2.AsyncBaseTransport | None = None
) -> DecisionsClassifier:
    """The Decisions classifier as the server would build it (``DECISIONS_*`` keys)."""
    env = _load_env_file(env_file)
    url = _setting(env, "DECISIONS_URL")
    if not url:
        raise SystemExit("需要配置 DECISIONS_URL（环境变量或 .env）")
    timeout = float(_setting(env, "ANTISPAM_TIMEOUT") or 45.0)
    settings = DecisionsSettings(
        url=url,
        model=_setting(env, "DECISIONS_MODEL") or DEFAULT_DECISIONS_MODEL,
        timeout=timeout,
        spam_threshold=_number(env, "DECISIONS_SPAM_THRESHOLD", float, 0.5, 0.0, 1.0),
        max_retries=_number(env, "DECISIONS_MAX_RETRIES", int, 1, 0, 3),
        user_project=_setting(env, "DECISIONS_USER_PROJECT"),
    )
    return DecisionsClassifier(
        build_decisions_client(timeout=timeout, transport=transport),
        settings,
        api_key=_setting(env, "DECISIONS_API_KEY"),
        prompt=_prompt(env),
    )


def build_from_env(env_file: Path = Path(".env")) -> AntiSpamClassifier:
    """The classifier as the server would build it (same ``LLM_*`` / ``ANTISPAM_*`` keys)."""
    env = _load_env_file(env_file)
    api_key, model = _setting(env, "LLM_API_KEY"), _setting(env, "LLM_MODEL")
    if not api_key or not model:
        raise SystemExit("需要配置 LLM_API_KEY 与 LLM_MODEL（环境变量或 .env）")
    timeout = float(_setting(env, "ANTISPAM_TIMEOUT") or 45.0)
    mode = _setting(env, "ANTISPAM_STRUCTURED_OUTPUT") or "auto"
    if mode not in ("auto", "json_schema", "off"):
        raise SystemExit("ANTISPAM_STRUCTURED_OUTPUT 只能是 auto / json_schema / off")
    structured: StructuredOutput = mode  # pyright: ignore[reportAssignmentType]
    temperature = _temperature(_setting(env, "LLM_TEMPERATURE"))
    prompt = _prompt(env)
    return AntiSpamClassifier(
        build_client(api_key=api_key, base_url=_setting(env, "LLM_BASE_URL"), timeout=timeout),
        ClassifierSettings(
            model=model, timeout=timeout, structured_output=structured, temperature=temperature
        ),
        prompt=prompt,
    )


async def _main(args: argparse.Namespace) -> int:
    samples = load_dataset(args.dataset)
    if args.limit:
        samples = samples[: args.limit]
    backend: Backend = args.backend or backend_from_env(args.env_file)
    classifier: AntiSpamClassifier | DecisionsClassifier = (
        build_decisions_from_env(args.env_file)
        if backend == "decisions"
        else build_from_env(args.env_file)
    )
    try:
        report = await evaluate(classifier, samples, concurrency=args.concurrency)
    finally:
        await classifier.aclose()
    print(_header(classifier))  # noqa: T201 - CLI output
    print(report.render())  # noqa: T201
    return 0


def _header(classifier: AntiSpamClassifier | DecisionsClassifier) -> str:
    head = f"模型: {classifier.settings.model}  提示词版本: {classifier.prompt.version}  "
    if isinstance(classifier, DecisionsClassifier):
        return head + f"后端: decisions  垃圾阈值: {classifier.settings.spam_threshold}"
    return head + f"结构化输出: {'是' if classifier.structured else '否（0/1）'}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="反垃圾分类器离线评测（会调用真实 LLM）")
    parser.add_argument(
        "--backend",
        choices=BACKENDS,
        default=None,
        help="分类后端（默认取 ANTISPAM_BACKEND，未设置时为 openai）",
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0, help="只评测前 N 条（0 = 全部）")
    return asyncio.run(_main(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
