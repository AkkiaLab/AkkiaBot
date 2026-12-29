"""Upload the versioned dashboards and alert rules to a Grafana instance.

The repository is the source of truth (``deploy/observability/``); this script
makes a Grafana Cloud stack match it:

* ``discover`` — print the stack's Prometheus / Loki data sources and the
  push endpoints Alloy needs (URLs and instance ids, no secrets);
* ``sync`` — create the ``AkkiaBot`` folder, upload every dashboard
  (overwriting) and replace the ``akkiabot`` alert rule group;
* ``notifications`` — create or update the signed webhook and Gotify
  contact points and merge their routes into the notification policy tree
  (``alerting/notifications.yaml``, docs/observability.md §5.1). Skipped when
  neither is configured.
* ``message-check`` — read-only check: render long synthetic alerts with
  ``alerting/gotify-message.tmpl`` on the Grafana instance and verify the
  forwarded Telegram text stays within one chunk (docs/observability.md §5.1);
* ``routes`` — read-only check: walk the live notification policy tree for
  every akkiabot rule in each expected environment and verify it reaches the
  webhook and the Gotify contact point (docs/observability.md §5.1);
* ``test-notification`` — send one test notification through the saved
  Gotify contact point (its stored token, nothing read from the
  environment) with Grafana's receiver test API, for the delivery check in
  docs/observability.md §5.1.

Credentials come from the environment, never from arguments::

    GRAFANA_URL       https://<stack>.grafana.net
    GRAFANA_SA_TOKEN  service account token (role Admin, or Editor + alerting
                      provisioning rights)

Typical use (1Password item ``staging-grafana``)::

    op run --env-file deploy/observability/grafana-sync.env.tpl -- just grafana-sync sync

Local grafana/otel-lgtm needs no token: ``GRAFANA_URL=http://127.0.0.1:3000``.

``notifications`` reads the webhook endpoint and its HMAC secret from
``GRAFANA_DISPATCH_WEBHOOK_URL`` / ``GRAFANA_DISPATCH_HMAC_SECRET`` and the
Gotify application from ``GRAFANA_ALERT_GOTIFY_URL`` /
``GRAFANA_ALERT_GOTIFY_TOKEN`` (see ``grafana-notify.env.tpl``); with none
of them set it changes nothing, with only some of them it refuses to write.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
OBSERVABILITY = ROOT / "deploy" / "observability"
DASHBOARDS = OBSERVABILITY / "dashboards"
ALERT_RULES = OBSERVABILITY / "alerting" / "akkiabot.yaml"
ENV_MISSING = OBSERVABILITY / "alerting" / "env-missing.yaml"
NOTIFICATIONS = OBSERVABILITY / "alerting" / "notifications.yaml"
#: Every rule carries its uid as a label: notifications drop internal labels
#: (``__alert_rule_uid__``); webhook routes and receivers can match on it.
RULE_LABEL = "akkiabot_rule"
ENV_PLACEHOLDER = "__ENV__"
# Minutes from the last sample to firing: Prometheus lookback (5m) plus `for`.
MINUTES_PLACEHOLDER = "__MINUTES__"
_LOOKBACK_SECONDS = 300
_ENV_NAME = re.compile(r"^[a-z][a-z0-9-]*$")

FOLDER_UID = "akkiabot"
FOLDER_TITLE = "AkkiaBot"
#: Data source uids the rule files use (the ones grafana/otel-lgtm provisions).
LOCAL_PROMETHEUS_UID = "prometheus"
LOCAL_LOKI_UID = "loki"

_DURATION = re.compile(r"^(\d+)([smh])$")
_SECONDS = {"s": 1, "m": 60, "h": 3600}


class SyncError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class DataSource:
    uid: str
    name: str
    type: str
    url: str
    user: str

    @property
    def push_url(self) -> str:
        """Where Alloy writes to (Grafana Cloud layout)."""
        base = self.url.rstrip("/")
        return f"{base}/push" if self.type == "prometheus" else f"{base}/loki/api/v1/push"


def parse_duration(value: str | int) -> int:
    if isinstance(value, int):
        return value
    match = _DURATION.match(value)
    if match is None:
        raise SyncError(f"无法解析时长：{value!r}")
    return int(match.group(1)) * _SECONDS[match.group(2)]


def pick_datasource(sources: Sequence[dict[str, Any]], kind: str) -> DataSource:
    """The stack's own Prometheus / Loki data source.

    Grafana Cloud provisions ``grafanacloud-<stack>-prom`` / ``-logs`` next to
    usage-insights and alert-state-history sources of the same type; prefer
    those names, then the default source, then the only one.
    """
    candidates = [s for s in sources if s.get("type") == kind]
    suffix = "-prom" if kind == "prometheus" else "-logs"
    for pool in (
        [s for s in candidates if str(s.get("name", "")).endswith(suffix)],
        [s for s in candidates if s.get("isDefault")],
        candidates,
    ):
        if len(pool) == 1:
            s = pool[0]
            return DataSource(
                uid=str(s["uid"]),
                name=str(s.get("name", "")),
                type=kind,
                url=str(s.get("url", "")),
                user=str(s.get("basicAuthUser", "")),
            )
    names = sorted(str(s.get("name")) for s in candidates)
    raise SyncError(f"找不到唯一的 {kind} 数据源（候选：{names}），用 --{kind}-uid 指定")


def load_dashboards(directory: Path = DASHBOARDS) -> list[dict[str, Any]]:
    return [
        json.loads(path.read_text(encoding="utf-8")) for path in sorted(directory.glob("*.json"))
    ]


def load_rule_group(path: Path = ALERT_RULES) -> dict[str, Any]:
    (group,) = yaml.safe_load(path.read_text(encoding="utf-8"))["groups"]
    return group


def load_env_missing(path: Path = ENV_MISSING) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def env_missing_rules(template: dict[str, Any], envs: Sequence[str]) -> list[dict[str, Any]]:
    """One "environment stopped reporting" rule per expected environment."""
    overrides = template.get("for_by_env") or {}
    rules = []
    for env in envs:
        if not _ENV_NAME.match(env):
            raise SyncError(f"环境名不合法：{env!r}")
        rule = copy.deepcopy(template["rule"])
        rule["for"] = overrides.get(env, rule["for"])
        minutes = (_LOOKBACK_SECONDS + parse_duration(rule["for"])) // 60
        text = (
            json.dumps(rule, ensure_ascii=False)
            .replace(ENV_PLACEHOLDER, env)
            .replace(MINUTES_PLACEHOLDER, str(minutes))
        )
        rules.append(json.loads(text))
    return rules


def pin_datasources(dashboard: dict[str, Any], uids: dict[str, DataSource]) -> dict[str, Any]:
    """Preselect the stack's data sources in the ``prometheus`` / ``loki`` variables."""
    pinned = copy.deepcopy(dashboard)
    pinned.pop("id", None)
    for variable in pinned.get("templating", {}).get("list", []):
        source = (
            uids.get(variable.get("query", "")) if variable.get("type") == "datasource" else None
        )
        if source is not None:
            variable["current"] = {"text": source.name, "value": source.uid}
    return pinned


def rule_group_payload(
    group: dict[str, Any], prometheus_uid: str, loki_uid: str | None = None
) -> dict[str, Any]:
    """Convert a file-provisioning rule group into the provisioning API body."""
    swap = {LOCAL_PROMETHEUS_UID: prometheus_uid}
    if loki_uid:
        swap[LOCAL_LOKI_UID] = loki_uid
    rules = []
    for rule in group["rules"]:
        data = []
        for query in rule["data"]:
            query = copy.deepcopy(query)
            if query["datasourceUid"] in swap:
                query["datasourceUid"] = swap[query["datasourceUid"]]
            elif query["datasourceUid"] == LOCAL_LOKI_UID:
                raise SyncError(f"规则 {rule['uid']} 使用 Loki，需要 Loki 数据源 uid")
            data.append(query)
        rules.append(
            {
                "uid": rule["uid"],
                "title": rule["title"],
                "condition": rule["condition"],
                "data": data,
                "noDataState": rule["noDataState"],
                "execErrState": rule["execErrState"],
                "for": rule["for"],
                **(
                    {"keep_firing_for": rule["keep_firing_for"]}
                    if "keep_firing_for" in rule
                    else {}
                ),
                "labels": {**rule.get("labels", {}), RULE_LABEL: rule["uid"]},
                "annotations": rule.get("annotations", {}),
                "folderUID": FOLDER_UID,
                "ruleGroup": group["name"],
                "orgID": group.get("orgId", 1),
            }
        )
    return {
        "title": group["name"],
        "folderUid": FOLDER_UID,
        "interval": parse_duration(group["interval"]),
        "rules": rules,
    }


class Grafana:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def _check(self, response: httpx.Response, action: str) -> httpx.Response:
        if response.is_error:
            # The body is Grafana's error message; it never echoes the token.
            raise SyncError(f"{action} 失败：HTTP {response.status_code} {response.text[:300]}")
        return response

    def datasources(self) -> list[dict[str, Any]]:
        return self._check(self.client.get("/api/datasources"), "读取数据源").json()

    def datasource(self, uid: str) -> dict[str, Any]:
        return self._check(
            self.client.get(f"/api/datasources/uid/{uid}"), f"读取数据源 {uid}"
        ).json()

    def ensure_folder(self) -> None:
        response = self.client.get(f"/api/folders/{FOLDER_UID}")
        if response.status_code == 404:
            self._check(
                self.client.post("/api/folders", json={"uid": FOLDER_UID, "title": FOLDER_TITLE}),
                "创建文件夹",
            )
        else:
            self._check(response, "读取文件夹")

    def put_dashboard(self, dashboard: dict[str, Any]) -> str:
        body = {
            "dashboard": dashboard,
            "folderUid": FOLDER_UID,
            "overwrite": True,
            "message": "scripts/grafana_sync.py",
        }
        response = self._check(
            self.client.post("/api/dashboards/db", json=body), f"上传 dashboard {dashboard['uid']}"
        )
        return str(response.json().get("url", ""))

    def put_rule_group(self, payload: dict[str, Any]) -> None:
        self._check(
            self.client.put(
                f"/api/v1/provisioning/folder/{FOLDER_UID}/rule-groups/{payload['title']}",
                json=payload,
            ),
            f"上传告警规则组 {payload['title']}",
        )

    def delete_rule_group(self, name: str) -> bool:
        response = self.client.delete(
            f"/api/v1/provisioning/folder/{FOLDER_UID}/rule-groups/{name}"
        )
        if response.status_code == 404:
            return False
        self._check(response, f"删除告警规则组 {name}")
        return True

    def alert_rules(self) -> list[dict[str, Any]]:
        return self._check(
            self.client.get("/api/v1/provisioning/alert-rules"), "读取告警规则"
        ).json()

    def put_template(self, name: str, template: str) -> None:
        self._check(
            self.client.put(
                f"/api/v1/provisioning/templates/{name}", json={"name": name, "template": template}
            ),
            f"上传通知模板 {name}",
        )

    def test_template(
        self, name: str, template: str, alerts: list[dict[str, Any]]
    ) -> dict[str, Any]:
        # Renders only; nothing is stored on the instance.
        return self._check(
            self.client.post(
                "/api/alertmanager/grafana/config/api/v1/templates/test",
                json={"name": name, "template": template, "alerts": alerts},
            ),
            f"试渲染通知模板 {name}",
        ).json()

    def contact_points(self) -> list[dict[str, Any]]:
        return self._check(
            self.client.get("/api/v1/provisioning/contact-points"), "读取 contact point"
        ).json()

    def put_contact_point(self, contact_point: dict[str, Any], *, exists: bool) -> None:
        if exists:
            response = self.client.put(
                f"/api/v1/provisioning/contact-points/{contact_point['uid']}", json=contact_point
            )
        else:
            response = self.client.post("/api/v1/provisioning/contact-points", json=contact_point)
        # The request carries the webhook URL, HMAC secret or Gotify token, and an error body
        # may echo request fields: report the operation and status only.
        if response.is_error:
            raise SyncError(
                f"写入 contact point {contact_point['uid']} 失败：HTTP {response.status_code}"
            )

    @staticmethod
    def _check_status(response: httpx.Response, action: str) -> httpx.Response:
        # For responses about contact points: the body may quote their
        # settings or a downstream reply, so report the operation and status only.
        if response.is_error:
            raise SyncError(f"{action} 失败：HTTP {response.status_code}")
        return response

    def namespace(self) -> str:
        # "stacks-<id>" on Grafana Cloud, "default" on a local instance.
        response = self._check_status(self.client.get("/api/frontend/settings"), "读取实例设置")
        return str(response.json().get("namespace") or "default")

    def receivers(self, namespace: str) -> list[dict[str, Any]]:
        # Secure settings come back only as `secureFields` flags, never as values.
        return self._check_status(
            self.client.get(RECEIVERS_API.format(namespace=namespace)), "读取 receiver"
        ).json()["items"]

    def send_receiver_test(
        self, namespace: str, name: str, integration: dict[str, Any], alert: dict[str, Any]
    ) -> dict[str, Any]:
        response = self.client.post(
            f"{RECEIVERS_API.format(namespace=namespace)}/{name}/test",
            json={"integration": integration, "alert": alert},
        )
        return self._check_status(response, "发送测试通知").json()

    def policies(self) -> dict[str, Any]:
        return self._check(
            self.client.get("/api/v1/provisioning/policies"), "读取 notification policy"
        ).json()

    def put_policies(self, tree: dict[str, Any]) -> None:
        # Without provenance the tree stays editable in the Grafana UI (the
        # owner's email routing); the next run re-applies only our routes.
        self._check(
            self.client.put(
                "/api/v1/provisioning/policies",
                json=tree,
                headers={"X-Disable-Provenance": "true"},
            ),
            "写入 notification policy",
        )


#: Grafana 13 receiver API. Its ``/test`` subresource replaced the
#: Alertmanager-compatible receiver test endpoint, which now answers 410.
RECEIVERS_API = "/apis/notifications.alerting.grafana.app/v1beta1/namespaces/{namespace}/receivers"


def load_notifications(path: Path = NOTIFICATIONS) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_message_template(config: dict[str, Any]) -> tuple[str, str]:
    spec = config["message_template"]
    return str(spec["name"]), (NOTIFICATIONS.parent / spec["file"]).read_text(encoding="utf-8")


#: Limits in alerting/gotify-message.tmpl (characters = Go runes) and the
#: forwarder's view: gotify2telegram sends "<date>\n<title>\n\n<message>" in
#: 4090-byte chunks; Telegram accepts at most 4096 characters per message.
GOTIFY_TITLE_CHARS = 91
GOTIFY_MESSAGE_CHARS = 886
GOTIFY_CHUNK_BYTES = 4090
TELEGRAM_MAX_CHARS = 4096
# Longest Gotify date: RFC 3339 with nanoseconds and a numeric zone.
_GOTIFY_DATE = "2006-01-02T15:04:05.999999999+08:00"


def forwarded_text(title: str, message: str) -> str:
    """The text a Gotify Telegram forwarder posts for one message."""
    return f"{_GOTIFY_DATE}\n{title}\n\n{message}"


#: Truncation markers in alerting/gotify-message.tmpl.
GOTIFY_SUMMARY_CHARS = 200
GOTIFY_CUT = "…"
GOTIFY_BODY_CUT = "…（已截断）"


@dataclass(frozen=True, slots=True)
class MessageCase:
    """Synthetic alerts plus which truncation stage each must trigger.

    ``None`` means "either way"; the delivery test in docs/observability.md
    §5.1 sends the single-alert cases, so both stages are seen end to end.
    """

    alerts: list[dict[str, Any]]
    title_cut: bool | None
    summary_cut: bool
    body_cut: bool


def _alert(
    i: int, *, summary: str, name: str = "akkiabot-fictional", url: str = "", status: str = "firing"
) -> dict[str, Any]:
    return {
        "status": status,
        "labels": {
            "alertname": name,
            "akkiabot_rule": f"akkiabot-fictional-{i}",
            "env": "production",
            "severity": "critical",
        },
        "annotations": {"summary": summary},
        "startsAt": "2026-01-01T00:00:00Z",
        "generatorURL": url or "https://grafana.example.invalid/alerting/grafana/fictional/view",
    }


def message_cases() -> dict[str, MessageCase]:
    """Fictional alerts that drive each truncation stage separately."""
    long_url = "https://grafana.example.invalid/alerting/grafana/fictional/view?" + "q" * 400
    return {
        # Delivery test 1: only the summary is cut (ends with a bare "…").
        "single alert, long summary": MessageCase(
            [_alert(0, summary="长" * 1000)], title_cut=None, summary_cut=True, body_cut=False
        ),
        # Delivery test 2: the body is cut (ends with "…（已截断）"), title too.
        "single alert, long alertname": MessageCase(
            [_alert(0, summary="fictional summary", name="长" * 1000)],
            title_cut=True,
            summary_cut=False,
            body_cut=True,
        ),
        "50 alerts, 4-byte characters": MessageCase(
            [
                _alert(
                    i,
                    summary="\U0001f525" * 1000,
                    name="\U0001f525" * 50,
                    url=long_url,
                    status="firing" if i % 2 else "resolved",
                )
                for i in range(50)
            ],
            title_cut=None,
            summary_cut=True,
            body_cut=True,
        ),
        "short alert": MessageCase(
            [_alert(0, summary="fictional summary")],
            title_cut=None,
            summary_cut=False,
            body_cut=False,
        ),
    }


def check_message(case: MessageCase, title: str, message: str) -> list[str]:
    """Problems with one rendered title/message, empty when it is as expected."""
    problems = []
    text = forwarded_text(title, message)
    if not 0 < len(title) <= GOTIFY_TITLE_CHARS:
        problems.append(f"title {len(title)} chars")
    if not 0 < len(message) <= GOTIFY_MESSAGE_CHARS:
        problems.append(f"message {len(message)} chars")
    if len(text.encode("utf-8")) > GOTIFY_CHUNK_BYTES:
        problems.append("more than one forwarded chunk")
    if len(text.encode("utf-16-le")) // 2 > TELEGRAM_MAX_CHARS:
        problems.append("over the Telegram limit")
    title_cut = len(title) == GOTIFY_TITLE_CHARS and title.endswith(GOTIFY_CUT)
    if case.title_cut is not None and title_cut != case.title_cut:
        problems.append(f"title cut: {title_cut}")
    body_cut = message.endswith(GOTIFY_BODY_CUT)
    if body_cut != case.body_cut:
        problems.append(f"body cut marker: {body_cut}")
    if body_cut and len(message) != GOTIFY_MESSAGE_CHARS:
        problems.append(f"cut body {len(message)} chars")
    if GOTIFY_BODY_CUT in message[: -len(GOTIFY_BODY_CUT)]:
        problems.append("body cut marker inside the message")
    summary = case.alerts[0]["annotations"]["summary"]
    summary_cut = summary[:GOTIFY_SUMMARY_CHARS] + GOTIFY_CUT + "\n" in message
    if summary_cut != case.summary_cut:
        problems.append(f"summary cut: {summary_cut}")
    return problems


def message_check(grafana: Grafana) -> tuple[list[str], bool]:
    name, template = load_message_template(load_notifications())
    lines, ok = [], True
    for label, case in message_cases().items():
        result = grafana.test_template(name, template, case.alerts)
        if result.get("errors"):
            raise SyncError(f"模板渲染失败（{label}）：{result['errors']}")
        texts = {r.get("name"): str(r.get("text", "")) for r in result.get("results") or []}
        title = texts.get("akkiabot.gotify.title", "")
        message = texts.get("akkiabot.gotify.message", "")
        problems = check_message(case, title, message)
        ok &= not problems
        size = len(forwarded_text(title, message).encode("utf-8"))
        stages = [
            stage
            for stage, cut in (
                ("title", title.endswith(GOTIFY_CUT)),
                ("summary", case.summary_cut and not problems),
                ("body", message.endswith(GOTIFY_BODY_CUT)),
            )
            if cut
        ]
        lines.append(
            f"{'ok  ' if not problems else 'FAIL'} {label}: title {len(title)} chars, message "
            f"{len(message)} chars, forwarded {size} bytes, cut: {', '.join(stages) or 'none'}"
            + (f" ({'; '.join(problems)})" if problems else "")
        )
    return lines, ok


#: Delivery tests (docs/observability.md §5.1): ``default`` sends Grafana's
#: built-in test alert, the others the single-alert ``message-check`` cases.
DELIVERY_TESTS: dict[str, str | None] = {
    "default": None,
    "long-summary": "single alert, long summary",
    "long-alertname": "single alert, long alertname",
}


def send_test_notification(grafana: Grafana, case: str) -> str:
    """Send one delivery test through the saved Gotify contact point."""
    title = load_notifications()["alert_contact_point"]["name"]
    namespace = grafana.namespace()
    receiver = next((r for r in grafana.receivers(namespace) if r["spec"]["title"] == title), None)
    if receiver is None:
        raise SyncError(f"Grafana 中没有 contact point {title}，先执行 notifications")
    integrations = receiver["spec"]["integrations"]
    if len(integrations) != 1:
        raise SyncError(
            f"contact point {title} 应只有 1 个 integration，实际 {len(integrations)} 个"
        )
    # Passing the saved integration (uid + secureFields, no secret values)
    # makes Grafana use the stored token instead of one from the request.
    integration = {
        k: integrations[0][k]
        for k in ("uid", "type", "version", "disableResolveMessage", "settings", "secureFields")
        if k in integrations[0]
    }
    alert: dict[str, Any] = {"labels": {}, "annotations": {}}
    source = DELIVERY_TESTS[case]
    if source is not None:
        synthetic = message_cases()[source].alerts[0]
        alert = {"labels": synthetic["labels"], "annotations": synthetic["annotations"]}
    result = grafana.send_receiver_test(namespace, receiver["metadata"]["name"], integration, alert)
    # Only fixed text reaches the terminal: Grafana's `error` field carries the
    # downstream webhook's reply (status text, body) and may contain anything.
    if result.get("status") != "success":
        status = "failure" if result.get("status") == "failure" else "unexpected status"
        raise SyncError(
            f"{case}: {title} 测试通知未送达（{status}），原因见 Grafana contact point 页面"
        )
    return f"{case}: {title} success"


NEGATED_OP = {"=": "!=", "!=": "=", "=~": "!~", "!~": "=~"}


def _owned_route(route: dict[str, Any], marker: list[str]) -> bool:
    """Routes this script manages carry the marker matcher."""
    return marker in (route.get("object_matchers") or [])


def _not_matched_by(route: dict[str, Any]) -> list[list[list[str]]]:
    """Disjoint matcher sets whose union is "this route does not match".

    NOT(m1 AND m2 AND m3) = [!m1] | [m1, !m2] | [m1, m2, !m3]; the parts never
    overlap, so at most one of the routes built from them matches an alert.
    """
    if route.get("matchers") or route.get("match") or route.get("match_re"):
        raise SyncError(
            "通知策略中有使用旧式 matchers 的 continue 子路由，无法自动合并，请改为 object_matchers"
        )
    matchers = [list(m) for m in route.get("object_matchers") or []]
    parts = []
    for i, (name, op, value) in enumerate(matchers):
        if op not in NEGATED_OP:
            raise SyncError(f"通知策略中 continue 子路由的匹配运算符无法识别：{op}")
        parts.append([*matchers[:i], [name, NEGATED_OP[op], value]])
    return parts


def merge_policy_tree(tree: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Dispatch route first, other routes untouched, Gotify fallback last.

    The fallback routes take over exactly the akkiabot alerts that used to
    reach the root receiver: they come after every other route (so a matching
    route without `continue` still stops them) and exclude alerts matched by
    other routes with `continue`, which never reached the root either.
    """
    merged = copy.deepcopy(tree)
    if not merged.get("receiver"):
        raise SyncError("notification policy 没有根 receiver")
    marker = list(config["marker"])
    others = [r for r in merged.get("routes") or [] if not _owned_route(r, marker)]
    dispatch = copy.deepcopy(config["dispatch_route"])
    dispatch["object_matchers"] = [*dispatch["object_matchers"], marker]
    alert = config["alert_route"]
    base = [*alert["object_matchers"], marker]
    combos: list[list[list[str]]] = [[]]
    for route in others:
        if route.get("continue"):
            combos = [c + part for c in combos for part in _not_matched_by(route)]
    fallbacks = [
        {"receiver": alert["receiver"], "object_matchers": base + combo} for combo in combos
    ]
    merged["routes"] = [dispatch, *others, *fallbacks]
    return merged


NOTIFY_ENV = (
    "GRAFANA_DISPATCH_WEBHOOK_URL",
    "GRAFANA_DISPATCH_HMAC_SECRET",
    "GRAFANA_ALERT_GOTIFY_URL",
    "GRAFANA_ALERT_GOTIFY_TOKEN",
)


def gotify_message_url(base: str) -> str:
    """``<Gotify URL>/message``; the token must not travel in the URL."""
    parts = urlsplit(base)
    if parts.scheme != "https" or not parts.hostname:
        raise SyncError("GRAFANA_ALERT_GOTIFY_URL 必须是 https 地址")
    if parts.query or parts.fragment or parts.username or parts.password:
        # `?token=` would put the application token into the URL (and logs).
        raise SyncError(
            "GRAFANA_ALERT_GOTIFY_URL 不能带查询串、片段或用户信息，token 只走 Authorization 头"
        )
    path = parts.path.rstrip("/")
    if not path.endswith("/message"):
        path = f"{path}/message"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def notifications(
    grafana: Grafana, *, url: str, secret: str, gotify_url: str, gotify_token: str
) -> list[str]:
    # Both receivers or none: writing the routes without the Gotify contact
    # point would leave the fallback routes pointing at nothing.
    missing = [
        name
        for name, value in zip(NOTIFY_ENV, (url, secret, gotify_url, gotify_token), strict=True)
        if not value
    ]
    if missing:
        raise SyncError(f"缺少环境变量 {', '.join(missing)}")
    if not url.startswith("https://"):
        raise SyncError("GRAFANA_DISPATCH_WEBHOOK_URL 必须是 https 地址")
    config = load_notifications()
    dispatch = copy.deepcopy(config["contact_point"])
    dispatch["settings"]["url"] = url
    dispatch["settings"]["hmacConfig"]["secret"] = secret
    gotify = copy.deepcopy(config["alert_contact_point"])
    gotify["settings"]["url"] = gotify_message_url(gotify_url)
    gotify["settings"]["authorization_credentials"] = gotify_token
    # Read and validate everything before the first write, so a refused
    # policy tree leaves Grafana untouched.
    tree = merge_policy_tree(grafana.policies(), config)
    existing = {c.get("uid") for c in grafana.contact_points()}
    template_name, template = load_message_template(config)
    # The contact point's title/message reference this template.
    grafana.put_template(template_name, template)
    lines = [f"notification template {template_name}: uploaded"]
    # Contact points first: the policy tree may only reference existing ones.
    for contact_point in (dispatch, gotify):
        exists = contact_point["uid"] in existing
        grafana.put_contact_point(contact_point, exists=exists)
        lines.append(f"contact point {contact_point['uid']}: {'updated' if exists else 'created'}")
    grafana.put_policies(tree)
    marker = list(config["marker"])
    owned = sum(_owned_route(r, marker) for r in tree["routes"])
    lines.append(
        f"notification policy: webhook route first, {owned - 1} {gotify['uid']} fallback "
        f"route(s) last, {len(tree['routes']) - owned} other routes and root receiver "
        f"{tree['receiver']} kept"
    )
    return lines


def _matches(labels: dict[str, str], matchers: Sequence[Sequence[str]]) -> bool:
    for name, op, value in matchers:
        actual = labels.get(name, "")
        if op == "=":
            ok = actual == value
        elif op == "!=":
            ok = actual != value
        elif op in ("=~", "!~"):
            # Alertmanager anchors regular expressions.
            ok = (re.fullmatch(value, actual) is not None) == (op == "=~")
        else:
            raise SyncError(f"通知策略中的匹配运算符无法识别：{op}")
        if not ok:
            return False
    return True


def route_receivers(node: dict[str, Any], labels: dict[str, str]) -> list[str]:
    """Receivers Alertmanager notifies for ``labels`` under ``node``.

    Children are tried in order; a match stops the walk unless it has
    ``continue``. Without a matching child the node's own receiver is used;
    children inherit the receiver of their parent.
    """
    hit: list[str] = []
    for child in node.get("routes") or []:
        if child.get("matchers") or child.get("match") or child.get("match_re"):
            raise SyncError(
                "通知策略中有使用旧式 matchers 的子路由，无法回读，请改为 object_matchers"
            )
        if not _matches(labels, child.get("object_matchers") or []):
            continue
        inherited = {**child, "receiver": child.get("receiver") or node.get("receiver")}
        hit.extend(route_receivers(inherited, labels))
        if not child.get("continue"):
            break
    return hit or [str(node.get("receiver"))]


def expected_rules(env: str) -> dict[str, str]:
    """uid -> severity of every rule the repository expects for ``env``."""
    rules = [*load_rule_group()["rules"], *env_missing_rules(load_env_missing(), [env])]
    return {
        str(rule["uid"]): str(labels.get("severity", "-"))
        for rule in rules
        if (labels := rule.get("labels") or {}).get("env", env) == env
    }


def check_routes(grafana: Grafana, envs: Sequence[str]) -> tuple[list[str], bool]:
    """Route every live akkiabot rule, as each environment would fire it.

    Coverage comes from the repository: a rule expected for an environment but
    missing in Grafana is reported (and fails the check) instead of being
    silently skipped.
    """
    config = load_notifications()
    dispatch = config["contact_point"]["uid"]
    fallback = config["alert_contact_point"]["uid"]
    tree = grafana.policies()
    rules = [
        r
        for r in grafana.alert_rules()
        if r.get("folderUID") == FOLDER_UID
        and str((r.get("labels") or {}).get(RULE_LABEL, "")).startswith("akkiabot-")
    ]
    if not rules:
        raise SyncError(f"文件夹 {FOLDER_UID} 中没有 akkiabot 告警规则，请先执行 sync")
    lines, ok = [], True
    for env in envs:
        env_rules = [rule for rule in rules if (rule.get("labels") or {}).get("env", env) == env]
        live = {str(rule["uid"]) for rule in env_rules}
        for uid, severity in sorted(expected_rules(env).items()):
            if uid not in live:
                ok = False
                lines.append(f"MISS {env} {uid} ({severity}): Grafana 中缺少该规则")
        for rule in sorted(env_rules, key=lambda r: str(r["uid"])):
            uid = str(rule["uid"])
            # The env-missing rules get env from the query, without a static label.
            if uid.startswith("akkiabot-env-missing-") and uid != f"akkiabot-env-missing-{env}":
                continue
            labels = {
                **{k: str(v) for k, v in (rule.get("labels") or {}).items()},
                "alertname": str(rule.get("title", "")),
                "grafana_folder": FOLDER_TITLE,
                "env": env,
            }
            got = route_receivers(tree, labels)
            webhook_only = labels.get("dispatch_only") == "true" or labels.get("drill") == "true"
            want = [dispatch] if webhook_only else [dispatch, fallback]
            good = all(r in got for r in want)
            ok &= good
            severity = labels.get("severity", "-")
            lines.append(f"{'ok  ' if good else 'MISS'} {env} {uid} ({severity}): {', '.join(got)}")
    return lines, ok


def discover(grafana: Grafana) -> dict[str, dict[str, str]]:
    sources = grafana.datasources()
    out: dict[str, dict[str, str]] = {}
    for kind in ("prometheus", "loki"):
        ds = pick_datasource(sources, kind)
        # Grafana Cloud's list endpoint omits basicAuthUser (the instance id Alloy
        # authenticates as); only the per-uid endpoint returns it.
        user = ds.user or str(grafana.datasource(ds.uid).get("basicAuthUser", ""))
        out[kind] = {"uid": ds.uid, "name": ds.name, "push_url": ds.push_url, "user": user}
    return out


def sync(
    grafana: Grafana,
    *,
    prometheus_uid: str | None = None,
    loki_uid: str | None = None,
    envs: Sequence[str] | None = None,
) -> list[str]:
    sources = grafana.datasources()
    picked = {
        "prometheus": _override(sources, "prometheus", prometheus_uid),
        "loki": _override(sources, "loki", loki_uid),
    }
    grafana.ensure_folder()
    report = []
    for dashboard in load_dashboards():
        url = grafana.put_dashboard(pin_datasources(dashboard, picked))
        report.append(f"dashboard {dashboard['uid']}: {url}")
    template = load_env_missing()
    expected = list(envs) if envs else list(template["environments"])
    group = load_rule_group()
    group["rules"] = [*group["rules"], *env_missing_rules(template, expected)]
    payload = rule_group_payload(group, picked["prometheus"].uid, picked["loki"].uid)
    grafana.put_rule_group(payload)
    report.append(
        f"alert rule group {payload['title']}: {len(payload['rules'])} rules "
        f"(expected envs: {', '.join(expected)})"
    )
    return report


def _override(sources: Sequence[dict[str, Any]], kind: str, uid: str | None) -> DataSource:
    if uid is None:
        return pick_datasource(sources, kind)
    return pick_datasource([s for s in sources if s.get("uid") == uid], kind)


def client_from_env(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    url = os.environ.get("GRAFANA_URL", "").strip()
    if not url:
        raise SyncError("缺少环境变量 GRAFANA_URL")
    token = os.environ.get("GRAFANA_SA_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.Client(base_url=url.rstrip("/"), headers=headers, timeout=30, transport=transport)


def main(argv: Sequence[str] | None = None, transport: httpx.BaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="grafana_sync", description="Upload AkkiaBot dashboards and alert rules to Grafana."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("discover", help="打印 Prometheus / Loki 数据源与 Alloy 推送地址")
    sync_cmd = sub.add_parser("sync", help="上传 dashboard 与告警规则")
    sync_cmd.add_argument("--prometheus-uid")
    sync_cmd.add_argument("--loki-uid")
    sync_cmd.add_argument(
        "--env",
        action="append",
        dest="envs",
        help="必须持续上报的环境（可重复），默认取 alerting/env-missing.yaml 的 environments",
    )
    sub.add_parser(
        "notifications",
        help="写入签名 webhook 与 Gotify contact point 并合并通知策略路由（均未配置时跳过）",
    )
    sub.add_parser(
        "message-check",
        help="只读：在 Grafana 上用合成长告警试渲染 Gotify 消息模板，核对转发后的长度上限",
    )
    routes_cmd = sub.add_parser(
        "routes",
        help="只读：按当前通知策略回读每条 akkiabot 规则在各环境下会发到哪些 contact point",
    )
    routes_cmd.add_argument(
        "--env",
        action="append",
        dest="envs",
        help="要检查的环境（可重复），默认取 alerting/env-missing.yaml 的 environments",
    )
    test_cmd = sub.add_parser(
        "test-notification",
        help="经已保存的 Gotify contact point 发一条测试通知（Grafana 13 receiver 测试接口）",
    )
    test_cmd.add_argument("--case", choices=list(DELIVERY_TESTS), default="default")
    args = parser.parse_args(argv)
    notify = {name: os.environ.get(name, "").strip() for name in NOTIFY_ENV}
    if args.command == "notifications" and not any(notify.values()):
        print("notifications: no webhook or Gotify settings, nothing changed")
        return 0
    try:
        with client_from_env(transport) as client:
            grafana = Grafana(client)
            if args.command == "discover":
                print(json.dumps(discover(grafana), ensure_ascii=False, indent=2))
            elif args.command == "message-check":
                lines, ok = message_check(grafana)
                for line in lines:
                    print(line)
                if not ok:
                    print("grafana_sync: 转发后的消息超出上限或截断不符合预期", file=sys.stderr)
                    return 1
            elif args.command == "routes":
                envs = args.envs or list(load_env_missing()["environments"])
                lines, ok = check_routes(grafana, envs)
                for line in lines:
                    print(line)
                if not ok:
                    print("grafana_sync: 有规则未到达预期的 contact point", file=sys.stderr)
                    return 1
            elif args.command == "test-notification":
                print(send_test_notification(grafana, args.case))
            elif args.command == "notifications":
                for line in notifications(
                    grafana,
                    url=notify["GRAFANA_DISPATCH_WEBHOOK_URL"],
                    secret=notify["GRAFANA_DISPATCH_HMAC_SECRET"],
                    gotify_url=notify["GRAFANA_ALERT_GOTIFY_URL"],
                    gotify_token=notify["GRAFANA_ALERT_GOTIFY_TOKEN"],
                ):
                    print(line)
            else:
                for line in sync(
                    grafana,
                    prometheus_uid=args.prometheus_uid,
                    loki_uid=args.loki_uid,
                    envs=args.envs,
                ):
                    print(line)
    except (SyncError, httpx.HTTPError) as exc:
        print(f"grafana_sync: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
