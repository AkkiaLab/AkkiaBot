"""Staging lease and the staging release sequence (Mini App → backend → acceptance)."""

import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from scripts.release import deploy, lease
from scripts.release.branches import create_release
from scripts.release.git import Git
from scripts.release.github import SMOKE_CONTEXT, GhError, RunNotTerminatedError
from scripts.release.rc import create_rc
from scripts.release.seal import seal, verify_formal
from scripts.release.versions import ReleaseError, Version
from tests.release.conftest import FakeGitHub, Repo, example_target

V = Version.parse
NOW = datetime(2026, 11, 19, 10, 30, tzinfo=UTC)


def _two_rcs(repo: Repo, gh: FakeGitHub) -> tuple[str, str]:
    create_release(repo.git, V("v1.0.0"))
    repo.commit("releases/v1.0.0", "deploy/upgrade.sh", "#!/bin/sh\n")
    a, _ = create_rc(repo.git, gh, V("v1.0.0"))
    repo.commit("master", "m.txt", "m\n")
    create_release(repo.git, V("v1.1.0"))
    repo.commit("releases/v1.1.0", "deploy/upgrade.sh", "#!/bin/sh\necho b\n")
    b, _ = create_rc(repo.git, gh, V("v1.1.0"))
    return a.sha, b.sha


def test_lease_is_exclusive_and_checked_per_sha(repo: Repo, gh: FakeGitHub) -> None:
    a, b = _two_rcs(repo, gh)
    other = Git(repo.dev)  # a second machine / an Actions runner
    held = lease.acquire(repo.git, a, "v1.0.0-rc.1", now=NOW)
    assert lease.check(other, a, now=NOW).label == "v1.0.0-rc.1"
    with pytest.raises(ReleaseError, match="拒绝覆盖"):
        lease.check(other, b, now=NOW)  # manual / second RC frontend upload refused
    with pytest.raises(ReleaseError, match="占用"):
        lease.acquire(other, b, "v1.1.0-rc.1", now=NOW)  # interleaving RC refused
    assert lease.release(repo.git, held)
    with pytest.raises(ReleaseError, match="没有租约"):
        lease.check(other, a, now=NOW)
    assert lease.acquire(other, b, "v1.1.0-rc.1", now=NOW).sha == b


def test_expired_lease_is_taken_over_atomically(repo: Repo, gh: FakeGitHub) -> None:
    a, b = _two_rcs(repo, gh)
    stale = lease.acquire(repo.git, a, "v1.0.0-rc.1", now=NOW, ttl=timedelta(hours=1))
    later = NOW + timedelta(hours=2)
    with pytest.raises(ReleaseError, match="过期"):
        lease.check(repo.git, a, now=later)
    taken = lease.acquire(Git(repo.dev), b, "v1.1.0-rc.1", now=later)
    assert not lease.release(repo.git, stale)  # the old holder can no longer release it
    assert lease.check(repo.git, b, now=later).commit == taken.commit


def test_release_staging_holds_the_lease_until_acceptance_ends(
    repo: Repo, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _two_rcs(repo, gh)
    monkeypatch.setattr(deploy, "template_environment", lambda: {})
    monkeypatch.setattr(deploy, "http_ok", lambda url: True)
    monkeypatch.setattr(deploy, "fetch_json", lambda url: {"sha": a})
    observed: list[str] = []

    def frontend(inputs: dict[str, str]) -> None:
        # What webapp-deploy.yml checks right before its upload.
        observed.append(lease.check(Git(repo.dev), inputs["sha"]).label)
        with pytest.raises(ReleaseError, match="拒绝覆盖"):
            lease.check(Git(repo.dev), b)  # a second RC run at the same time

    gh.on_run = frontend

    def accept(argv: list[str]) -> int:
        observed.append("accept")
        with pytest.raises(ReleaseError, match="占用"):
            lease.acquire(Git(repo.dev), b, "v1.1.0-rc.1")  # still held during acceptance
        return 0

    def host(
        args: list[str], stdin: str | None, env: dict[str, str] | None
    ) -> subprocess.CompletedProcess[str]:
        observed.append("backend" if stdin else "read")
        return subprocess.CompletedProcess(args, 0, "0" * 40 if stdin is None else "", "")

    result = deploy.release_staging(
        repo.git,
        gh,
        example_target("staging"),
        "v1.0.0-rc.1",
        scenarios=None,
        accept=True,
        run=host,
        accept_run=accept,
        log=lambda _: None,
    )
    assert result.code == 0, result.lines
    assert observed == ["v1.0.0-rc.1", "read", "backend", "accept"]  # strict order
    assert gh.runs[0][1]["sha"] == a
    assert lease.read_lease(repo.git) is None  # released afterwards


@pytest.mark.parametrize(
    ("frontend", "health", "version", "code"),
    [
        ("failure", True, "a", 1),  # Mini App upload failed: backend untouched
        ("success", False, "a", deploy.PUBLIC_HEALTH_FAILED),
        ("success", True, None, deploy.WEBAPP_VERSION_MISMATCH),  # unreadable
        ("success", True, "other", deploy.WEBAPP_VERSION_MISMATCH),
    ],
)
def test_release_staging_stops_on_any_failed_check(
    repo: Repo,
    gh: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    frontend: str,
    health: bool,
    version: str | None,
    code: int,
) -> None:
    a, _ = _two_rcs(repo, gh)
    seen = {"a": a, "other": "1" * 40, None: None}[version]
    monkeypatch.setattr(deploy, "template_environment", lambda: {})
    monkeypatch.setattr(deploy, "http_ok", lambda url: health)
    monkeypatch.setattr(deploy, "fetch_json", lambda url: {"sha": seen} if seen else None)
    gh.run_conclusion = frontend
    calls: list[str | None] = []
    accepted: list[list[str]] = []

    def host(
        args: list[str], stdin: str | None, env: dict[str, str] | None
    ) -> subprocess.CompletedProcess[str]:
        calls.append(stdin)
        return subprocess.CompletedProcess(args, 0, "0" * 40 if stdin is None else "", "")

    result = deploy.release_staging(
        repo.git,
        gh,
        example_target("staging"),
        "v1.0.0-rc.1",
        scenarios=None,
        accept=True,
        run=host,
        accept_run=lambda argv: accepted.append(argv) or 0,
        log=lambda _: None,
    )
    assert result.code == code
    assert accepted == []  # never reaches the acceptance
    if frontend == "failure":
        assert calls == []  # the backend was not touched
    assert lease.read_lease(repo.git) is None


@pytest.mark.parametrize(
    ("healthy", "expected_code"),
    [(False, deploy.PUBLIC_HEALTH_FAILED), (True, deploy.WEBAPP_VERSION_MISMATCH)],
)
def test_failed_staging_rerun_supersedes_previous_smoke_success(
    repo: Repo,
    gh: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    healthy: bool,
    expected_code: int,
) -> None:
    version = V("v1.6.0")
    create_release(repo.git, version)
    repo.commit(version.branch, "deploy/upgrade.sh", "#!/bin/sh\n")
    candidate, _ = create_rc(repo.git, gh, version)
    sha = candidate.sha
    gh.statuses[sha] = "success"
    gh.record_staging_smoke(sha, "success")
    monkeypatch.setattr(deploy, "template_environment", lambda: {})
    monkeypatch.setattr(deploy, "http_ok", lambda _: healthy)
    monkeypatch.setattr(deploy, "fetch_json", lambda _: {"sha": "0" * 40})

    def frontend(_: dict[str, str]) -> None:
        assert lease.check(repo.git, sha).sha == sha
        assert gh.acceptance(sha, SMOKE_CONTEXT) == "pending"

    gh.on_run = frontend

    def host(
        args: list[str], stdin: str | None, env: dict[str, str] | None
    ) -> subprocess.CompletedProcess[str]:
        assert args[0] != "op"  # Pre-checks fail before running the smoke probe.
        return subprocess.CompletedProcess(args, 0, sha if stdin is None else "", "")

    result = deploy.release_staging(
        repo.git,
        gh,
        example_target("staging"),
        candidate.tag,
        scenarios=None,
        accept=False,
        run=host,
    )
    assert result.code == expected_code
    assert gh.acceptance(sha, SMOKE_CONTEXT) == "failure"
    assert lease.read_lease(repo.git) is None
    with pytest.raises(ReleaseError, match="staging-smoke"):
        seal(repo.git, gh, version)
    assert not gh.seal_calls
    repo.push(sha, f"refs/tags/{version}")
    gh.sealed.add(version.branch)
    with pytest.raises(ReleaseError, match="staging-smoke"):
        verify_formal(repo.git, gh, str(version))


def test_production_public_health_failure_stops_before_frontend(
    repo: Repo, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_release(repo.git, V("v1.0.0"))
    repo.commit("releases/v1.0.0", "deploy/upgrade.sh", "#!/bin/sh\n")
    candidate, _ = create_rc(repo.git, gh, V("v1.0.0"))
    gh.statuses[candidate.sha] = "success"
    seal(repo.git, gh, V("v1.0.0"), log=lambda _: None)
    gh.jobs.add(
        (
            deploy.PRODUCTION_WORKFLOW,
            deploy.production_title("v1.0.0"),
            deploy.APPROVE_JOB,
            "production",
        )
    )
    monkeypatch.setattr(deploy, "http_ok", lambda url: False)

    def host(
        args: list[str], stdin: str | None, env: dict[str, str] | None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, "0" * 40 if stdin is None else "", "")

    result = deploy.deploy(
        repo.git, gh, example_target("production"), "v1.0.0", run=host, log=lambda _: None
    )
    assert result.code == deploy.PUBLIC_HEALTH_FAILED
    assert "公网 /readyz" in result.lines[-1]


def test_cli_production_does_not_promote_frontend_after_failed_check(
    repo: Repo, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.release import cli

    failed = deploy.DeployResult("a" * 40, "b" * 40, deploy.PUBLIC_HEALTH_FAILED, ["x"])
    monkeypatch.setattr(deploy, "deploy", lambda *a, **k: failed)
    monkeypatch.setattr(
        deploy, "environment_lock", lambda name: __import__("contextlib").nullcontext()
    )
    monkeypatch.setenv("AKKIABOT_PRODUCTION_DIR", "~/stack-production")
    monkeypatch.setenv("AKKIABOT_PRODUCTION_SSH", "prod-host.example.invalid")
    args = cli.build_parser().parse_args(["deploy", "production", "v1.0.0"])
    assert cli.cmd_deploy(repo.git, gh, args) == deploy.PUBLIC_HEALTH_FAILED
    assert gh.dispatched == []  # webapp-promote.yml not triggered


@pytest.mark.parametrize(
    "failure",
    [RunNotTerminatedError("取消后仍未确认结束"), GhError("HTTP 502 while dispatching")],
)
def test_unconfirmed_frontend_run_keeps_the_lease(
    repo: Repo, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """Upload timed out / API failed mid-upload: the lease stays, the next RC cannot interleave."""
    a, b = _two_rcs(repo, gh)
    calls: list[str | None] = []

    def stuck(*args: object, **kwargs: object) -> str:
        raise failure

    monkeypatch.setattr(gh, "run_and_wait", stuck)

    def host(
        args: list[str], stdin: str | None, env: dict[str, str] | None
    ) -> subprocess.CompletedProcess[str]:
        calls.append(stdin)
        return subprocess.CompletedProcess(args, 0, "", "")

    result = deploy.release_staging(
        repo.git,
        gh,
        example_target("staging"),
        "v1.0.0-rc.1",
        scenarios=None,
        accept=True,
        run=host,
        accept_run=lambda argv: 0,
        log=lambda _: None,
    )
    assert result.code == deploy.LEASE_KEPT
    assert any("lease release" in line for line in result.lines)  # recovery entry
    assert calls == []  # backend untouched
    kept = lease.read_lease(repo.git)
    assert kept is not None
    assert kept.sha == a
    # The next RC can neither take staging nor upload its frontend meanwhile.
    with pytest.raises(ReleaseError, match="占用"):
        lease.acquire(Git(repo.dev), b, "v1.1.0-rc.1")
    with pytest.raises(ReleaseError, match="拒绝覆盖"):
        lease.check(Git(repo.dev), b)


@pytest.mark.parametrize(
    ("tag", "blocked_at"),
    [
        ("v1.4.0", None),
        ("v1.5.0", None),
        ("v1.5.1", None),
        ("v1.6.0", None),
        ("v1.6.0", "bot-smoke"),
        ("v1.5.1", "ci"),
        ("v1.5.1", "smoke"),
        ("v1.5.1", "telegram"),
    ],
)
def test_alternative_evidence_requires_ci_and_staging_without_telegram(
    repo: Repo, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tag: str, blocked_at: str | None
) -> None:
    version = V(tag)
    if version.is_patch:
        repo.push(repo.sha("refs/heads/master"), f"refs/tags/{version.previous_patch}")
    create_release(repo.git, version)
    repo.commit(version.branch, "deploy/upgrade.sh", "#!/bin/sh\n")
    candidate, _ = create_rc(repo.git, gh, version)
    sha = candidate.sha
    gh.statuses[sha] = "failure"
    if blocked_at != "ci":
        gh.staging_ci.add((sha, version.branch))
    monkeypatch.setattr(deploy, "template_environment", lambda: {})
    monkeypatch.setattr(
        deploy, "http_ok", lambda url: blocked_at != "smoke" or not url.endswith("/captcha")
    )
    monkeypatch.setattr(deploy, "fetch_json", lambda url: {"sha": sha})

    def host(
        args: list[str], stdin: str | None, env: dict[str, str] | None
    ) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["op", "run"]:
            assert sha in args
            assert lease.check(repo.git, sha).sha == sha
            return subprocess.CompletedProcess(args, int(blocked_at == "bot-smoke"), "", "")
        if "docker compose config --quiet" in args[-1]:
            assert lease.check(repo.git, sha).sha == sha
            return subprocess.CompletedProcess(args, 0, f"image:{sha}\n", "")
        return subprocess.CompletedProcess(args, 0, sha if stdin is None else "", "")

    def run() -> deploy.StagingResult:
        return deploy.release_staging(
            repo.git,
            gh,
            example_target("staging"),
            candidate.tag,
            scenarios=None,
            accept=blocked_at == "telegram",
            alternative=True,
            run=host,
            accept_run=lambda _: pytest.fail("真实 Telegram 验收被执行"),
        )

    if blocked_at == "bot-smoke":
        assert run().code == 1
        assert gh.smoke_statuses == {sha: "failure"}
        assert not gh.alternative_statuses
    elif blocked_at:
        errors = {"ci": "push CI", "smoke": "冒烟失败", "telegram": "不能与真实 Telegram 验收同用"}
        with pytest.raises(ReleaseError, match=errors[blocked_at]):
            run()
        assert not gh.alternative_statuses
    else:
        assert run().code == 0
        assert gh.alternative_statuses == {sha: "success"}
        if version >= V("v1.6.0"):
            assert gh.smoke_statuses == {sha: "success"}
    assert gh.statuses[sha] == "failure"
    assert lease.read_lease(repo.git) is None
