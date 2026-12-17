"""Failure diagnostics from the staging version checks."""

import subprocess
from unittest.mock import Mock

import httpx
import pytest

from scripts.release import staging_smoke
from scripts.release.versions import ReleaseError
from tests.release.conftest import example_target

SHA = "a" * 40
OTHER_SHA = "b" * 40
# mock: synthetic sensitive text used to detect accidental logging.
MOCK_SENSITIVE = "fake-sensitive-for-tests"
IMAGE = f"registry.example.test/{MOCK_SENSITIVE}/app"
GOOD_FRONTEND = httpx.Response(200, json={"environment": "staging", "sha": SHA})
GOOD_COMPOSE = subprocess.CompletedProcess([], 0, f"{IMAGE}:{SHA}\n", "")


@pytest.mark.parametrize(
    ("frontend", "expected"),
    [
        (httpx.Response(503, text=MOCK_SENSITIVE), "version.json HTTP 503"),
        (httpx.ReadTimeout(MOCK_SENSITIVE), "version.json 请求异常（ReadTimeout）"),
        (httpx.Response(200, text=MOCK_SENSITIVE), "version.json JSON 解析失败"),
        (httpx.Response(200, json=[MOCK_SENSITIVE]), "version.json JSON 根节点不是对象"),
        (
            httpx.Response(200, json={"environment": MOCK_SENSITIVE, "sha": SHA}),
            "version.json 环境不匹配，SHA 与预期匹配",
        ),
        (
            httpx.Response(200, json={"environment": "staging", "sha": OTHER_SHA}),
            "version.json 环境匹配，SHA 与预期不匹配",
        ),
    ],
)
def test_frontend_version_failure(
    frontend: httpx.Response | Exception,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = Mock(spec=httpx.Client)
    if isinstance(frontend, Exception):
        client.get.side_effect = frontend
    else:
        client.get.return_value = frontend
    compose = Mock(return_value=GOOD_COMPOSE)
    monkeypatch.setattr(subprocess, "run", compose)

    with pytest.raises(ReleaseError, match=r"^staging 冒烟失败（前后端 SHA（开始））$"):
        staging_smoke.run(SHA, example_target("staging"), client)

    output = capsys.readouterr()
    assert output.out == f"staging 冒烟诊断（前后端 SHA（开始），前端）{expected}\n"
    assert output.err == ""
    client.get.assert_called_once()
    compose.assert_called_once()


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (
            subprocess.CompletedProcess([], 7, MOCK_SENSITIVE, MOCK_SENSITIVE),
            "Compose 查询失败（退出码 7）",
        ),
        (
            subprocess.TimeoutExpired(
                [MOCK_SENSITIVE], 15, output=MOCK_SENSITIVE, stderr=MOCK_SENSITIVE
            ),
            "Compose 查询等待超过 15 秒",
        ),
        (FileNotFoundError(MOCK_SENSITIVE), "Compose 查询异常（FileNotFoundError）"),
        (
            subprocess.CompletedProcess([], 0, f"{IMAGE}:{OTHER_SHA}\n", ""),
            "Compose 退出码 0，运行镜像标签与预期不匹配",
        ),
    ],
)
def test_backend_version_failure(
    result: subprocess.CompletedProcess[str] | Exception,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = Mock(spec=httpx.Client)
    client.get.return_value = GOOD_FRONTEND
    compose = Mock()
    if isinstance(result, Exception):
        compose.side_effect = result
    else:
        compose.return_value = result
    monkeypatch.setattr(subprocess, "run", compose)

    with pytest.raises(ReleaseError, match=r"^staging 冒烟失败（前后端 SHA（开始））$"):
        staging_smoke.run(SHA, example_target("staging"), client)

    output = capsys.readouterr()
    assert output.out == f"staging 冒烟诊断（前后端 SHA（开始），后端）{expected}\n"
    assert output.err == ""
    client.get.assert_called_once()
    compose.assert_called_once()
