"""Read-only staging checks for an already deployed commit."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx

from scripts.release import deploy
from scripts.release.versions import ReleaseError

# mock: synthetic request values that cannot authenticate.
MOCK_INIT_DATA = "not-signed-init-data"
# mock: synthetic response that Turnstile must reject.
MOCK_TURNSTILE_RESPONSE = "invalid-smoke-response"


def _check(label: str, probe: Callable[[], bool]) -> None:
    try:
        passed = probe()
    except (httpx.HTTPError, ValueError, TypeError, AttributeError, OSError):
        # Never propagate request errors containing the Bot API URL or response bodies.
        passed = False
    if not passed:
        raise ReleaseError(f"staging 冒烟失败（{label}）")
    print(f"staging 冒烟通过（{label}）", flush=True)


def _frontend_version_error(client: httpx.Client, url: str, sha: str) -> str | None:
    try:
        response = client.get(url, headers={"Cache-Control": "no-cache"})
    except (httpx.HTTPError, httpx.InvalidURL, OSError) as error:
        return f"version.json 请求异常（{type(error).__name__}）"
    if response.status_code != 200:
        return f"version.json HTTP {response.status_code}"
    try:
        version = response.json()
    except ValueError:
        return "version.json JSON 解析失败"
    if not isinstance(version, dict):
        return "version.json JSON 根节点不是对象"
    environment_matches = version.get("environment") == "staging"
    sha_matches = version.get("sha") == sha
    if environment_matches and sha_matches:
        return None
    environment_result = "匹配" if environment_matches else "不匹配"
    sha_result = "匹配" if sha_matches else "不匹配"
    return f"version.json 环境{environment_result}，SHA 与预期{sha_result}"


def _backend_version_error(target: deploy.Target, sha: str) -> str | None:
    try:
        compose = subprocess.run(  # noqa: S603
            deploy.host_shell(
                target, "docker compose ps --status running --format '{{.Image}}' app"
            ),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        return "Compose 查询等待超过 15 秒"
    except (OSError, UnicodeError) as error:
        return f"Compose 查询异常（{type(error).__name__}）"
    if compose.returncode != 0:
        return f"Compose 查询失败（退出码 {compose.returncode}）"
    if not compose.stdout.strip().endswith(f":{sha}"):
        return "Compose 退出码 0，运行镜像标签与预期不匹配"
    return None


def run(sha: str, target: deploy.Target, client: httpx.Client) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ReleaseError("staging 冒烟要求完整 commit SHA")
    if target.name != "staging" or target.webapp_version_url is None:
        raise ReleaseError("staging 冒烟要求 staging 后端及 Mini App")
    webapp_version_url = target.webapp_version_url
    origin = webapp_version_url.removesuffix("/version.json")
    captcha_api = target.health_url.removesuffix("/readyz") + "/api/v1/captcha"

    def check_versions(label: str) -> None:
        def same_version() -> bool:
            frontend_error = _frontend_version_error(client, webapp_version_url, sha)
            backend_error = _backend_version_error(target, sha)
            # The deployment runner forwards only lines with this prefix.
            if frontend_error:
                print(f"staging 冒烟诊断（{label}，前端）{frontend_error}", flush=True)
            if backend_error:
                print(f"staging 冒烟诊断（{label}，后端）{backend_error}", flush=True)
            return frontend_error is None and backend_error is None

        _check(label, same_version)

    def ready() -> bool:
        response = client.get(target.health_url)
        return response.status_code == 200 and response.json().get("status") == "ok"

    def cors() -> bool:
        response = client.options(
            f"{captcha_api}/verify",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        methods = response.headers.get("access-control-allow-methods", "").split(",")
        headers = response.headers.get("access-control-allow-headers", "").split(",")
        return (
            response.is_success
            and response.headers.get("access-control-allow-origin") == origin
            and "POST" in [method.strip() for method in methods]
            and "content-type" in [header.strip().lower() for header in headers]
        )

    challenge = str(uuid.uuid4())
    payload = {"challenge_id": challenge, "init_data": MOCK_INIT_DATA}

    def rejects(path: str, fields: dict[str, str], status: int, error: str) -> bool:
        response = client.post(
            f"{captcha_api}/{path}", json=payload | fields, headers={"Origin": origin}
        )
        return response.status_code == status and response.json().get("error") == error

    def bot_identity() -> bool:
        token = os.environ["TELEGRAM_BOT_TOKEN"]
        response = client.get(f"https://api.telegram.org/bot{token}/test/getMe")
        result = response.json()
        bot = result.get("result", {})
        return (
            response.status_code == 200
            and result.get("ok") is True
            and bot.get("is_bot") is True
            and bot.get("username", "").casefold() == os.environ["E2E_BOT_USERNAME"].casefold()
        )

    start = time.time_ns()

    def loki() -> bool:
        base = os.environ["GRAFANA_CLOUD_LOKI_URL"].split("/loki/")[0]
        auth = (os.environ["GRAFANA_CLOUD_LOKI_USER"], os.environ["GRAFANA_CLOUD_TOKEN"])
        query = f'{{env="staging",service="app"}} | challenge_id="{challenge}"'
        query += ' |= "captcha verification rejected"'
        deadline = time.monotonic() + 45
        while True:
            try:
                response = client.get(
                    f"{base}/loki/api/v1/query_range",
                    auth=auth,
                    params={"query": query, "start": start, "end": time.time_ns(), "limit": 1},
                )
                if response.is_success and _has_log(response.json()):
                    return True
                if response.status_code in (400, 401, 403):
                    return False
            except httpx.TransportError:
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(3)

    check_versions("前后端 SHA（开始）")
    _check("/readyz", ready)
    _check("Mini App CORS", cors)
    _check(
        "验证请求被拒",
        lambda: rejects(
            "verify", {"turnstile_token": MOCK_TURNSTILE_RESPONSE}, 400, "turnstile_failed"
        ),
    )
    _check(
        "伪造 initData 被拒",
        lambda: rejects("events", {"event": "page_loaded"}, 401, "init_data_invalid"),
    )
    _check("Telegram 测试端点 getMe", bot_identity)
    _check("Loki 收到本次 staging 日志", loki)
    check_versions("前后端 SHA（结束）")


def _has_log(payload: dict[str, Any]) -> bool:
    return payload.get("status") == "success" and any(
        stream.get("values") for stream in payload.get("data", {}).get("result", [])
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sha")
    parser.add_argument("--dir")
    parser.add_argument("--ssh")
    args = parser.parse_args()
    required = (
        "TELEGRAM_BOT_TOKEN",
        "E2E_BOT_USERNAME",
        "GRAFANA_CLOUD_LOKI_URL",
        "GRAFANA_CLOUD_LOKI_USER",
        "GRAFANA_CLOUD_TOKEN",
    )
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        parser.exit(1, f"staging 冒烟失败（缺少凭据字段 {', '.join(missing)}）\n")
    try:
        with httpx.Client(headers={"User-Agent": deploy.USER_AGENT}, timeout=10) as client:
            run(
                args.sha, deploy.resolve_target("staging", ssh=args.ssh, directory=args.dir), client
            )
    except (ReleaseError, subprocess.TimeoutExpired) as error:
        message = str(error) if isinstance(error, ReleaseError) else "检查 staging 容器超时"
        parser.exit(1, f"{message}\n")


if __name__ == "__main__":
    main()
