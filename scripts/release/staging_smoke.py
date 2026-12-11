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


def run(sha: str, target: deploy.Target, client: httpx.Client) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ReleaseError("staging 冒烟要求完整 commit SHA")
    if target.name != "staging" or target.webapp_version_url is None:
        raise ReleaseError("staging 冒烟要求 staging 后端及 Mini App")
    webapp_version_url = target.webapp_version_url
    origin = webapp_version_url.removesuffix("/version.json")
    captcha_api = target.health_url.removesuffix("/readyz") + "/api/v1/captcha"

    def same_version() -> bool:
        frontend = client.get(webapp_version_url, headers={"Cache-Control": "no-cache"})
        compose = subprocess.run(  # noqa: S603
            deploy.host_shell(
                target, "docker compose ps --status running --format '{{.Image}}' app"
            ),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        return (
            frontend.status_code == 200
            and frontend.json().get("environment") == "staging"
            and frontend.json().get("sha") == sha
            and compose.returncode == 0
            and compose.stdout.strip().endswith(f":{sha}")
        )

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

    _check("前后端 SHA（开始）", same_version)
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
    _check("前后端 SHA（结束）", same_version)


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
