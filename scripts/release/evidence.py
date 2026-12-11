"""Staging evidence shared by sealing and formal release verification."""

from __future__ import annotations

from scripts.release.git import Git, RepoState
from scripts.release.github import ACCEPTANCE_CONTEXT, ALTERNATIVE_CONTEXT, SMOKE_CONTEXT, GitHub
from scripts.release.versions import ReleaseError, Version

SMOKE_REQUIRED_FROM = Version(1, 6, 0)
ALLOW_MISSING_TELEGRAM_SESSION = True
TELEGRAM_NOT_REQUIRED = "telegram-not-required"
TELEGRAM_NOT_VERIFIED = "真实 Telegram 未验证"

# Shared runtime and dependencies can affect any of the three paths. Test and
# documentation paths live outside these production directories. The Mini App's
# dev directory is loaded only under import.meta.env.DEV.
TELEGRAM_PATHS = (
    "apps/server/src/",
    "apps/server/pyproject.toml",
    "packages/core/src/",
    "packages/core/pyproject.toml",
    "packages/antispam/src/",
    "packages/antispam/pyproject.toml",
    "apps/webapp/src/",
    "apps/webapp/package.json",
    "apps/webapp/vite.config.ts",
    "tools/api-types/",
    "deploy/compose.yaml",
    "deploy/staging/app.env.tpl",
    "deploy/production/app.env.tpl",
    "deploy/Dockerfile",
    "pyproject.toml",
    "uv.lock",
    "pnpm-lock.yaml",
    ":(exclude)apps/webapp/src/dev/",
)


def telegram_required(git: Git, state: RepoState, version: Version, sha: str) -> bool:
    """Compare with the latest earlier formal release on this commit's lineage."""
    if version < SMOKE_REQUIRED_FROM:
        return True
    for previous, base in sorted(state.tags.items(), reverse=True):
        if previous < version and git.is_ancestor(base, sha):
            return bool(git.changed_files(base, sha, *TELEGRAM_PATHS))
    return True


def missing_session_exception(gh: GitHub, sha: str, version: Version) -> bool:
    """The operator opts in via --alternative when the test session is unavailable."""
    allowed = version < SMOKE_REQUIRED_FROM or ALLOW_MISSING_TELEGRAM_SESSION
    return allowed and gh.acceptance(sha, ALTERNATIVE_CONTEXT) == "success"


def describe(evidence: str) -> str:
    if evidence == ACCEPTANCE_CONTEXT:
        return "staging 真实 Telegram 验收通过"
    if evidence == ALTERNATIVE_CONTEXT:
        return f"替代证据通过，{TELEGRAM_NOT_VERIFIED}"
    return f"版本差异无需 Telegram 验收，{TELEGRAM_NOT_VERIFIED}"


def require_staging_evidence(
    git: Git, gh: GitHub, state: RepoState, version: Version, sha: str
) -> str:
    if version >= SMOKE_REQUIRED_FROM and gh.acceptance(sha, SMOKE_CONTEXT) != "success":
        raise ReleaseError(f"{sha[:12]} 缺少 {SMOKE_CONTEXT}=success")
    acceptance = gh.acceptance(sha)
    if acceptance == "success":
        return ACCEPTANCE_CONTEXT
    if not telegram_required(git, state, version, sha):
        return TELEGRAM_NOT_REQUIRED
    if missing_session_exception(gh, sha, version):
        return ALTERNATIVE_CONTEXT
    raise ReleaseError(
        f"{sha[:12]} 的 {ACCEPTANCE_CONTEXT} 是 {acceptance or '未写入'}，且无适用替代证据"
    )
