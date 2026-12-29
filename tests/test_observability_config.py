"""Guards for deploy/observability: dashboards, alert rules, the Alloy config,
and the script that uploads them (scripts/grafana_sync.py)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from akkiabot_core.observability import REGISTRY
from akkiabot_server.bot.handlers.group import DELETE_FAILED, DELETE_TRANSIENT_FAILURE
from scripts import grafana_sync
from scripts.grafana_sync import (
    DataSource,
    SyncError,
    env_missing_rules,
    load_dashboards,
    load_env_missing,
    load_rule_group,
    parse_duration,
    pick_datasource,
    rule_group_payload,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY = REPO_ROOT / "deploy"
OBSERVABILITY = DEPLOY / "observability"
ALLOY = OBSERVABILITY / "config.alloy"
METRIC = re.compile(r"\bakkiabot_[a-z_]+")


def _exported_series() -> set[str]:
    """Every series name the app can expose, whether or not it has samples yet."""
    names: set[str] = set()
    for family in REGISTRY.collect():
        match family.type:
            case "counter":
                names.add(f"{family.name}_total")
            case "histogram":
                names.update(f"{family.name}_{s}" for s in ("bucket", "count", "sum"))
            case _:
                names.add(family.name)
    return names


def _panels() -> list[dict[str, Any]]:
    (dashboard,) = load_dashboards()
    return [p for p in dashboard["panels"] if p["type"] != "row"]


def _exprs(panels: list[dict[str, Any]], ds_type: str) -> list[str]:
    return [t["expr"] for p in panels if p["datasource"]["type"] == ds_type for t in p["targets"]]


def _prometheus_rule_exprs() -> list[str]:
    return [
        q["model"]["expr"]
        for rule in load_rule_group()["rules"]
        for q in rule["data"]
        if q["datasourceUid"] == "prometheus"
    ]


# ------------------------------------------------------------- dashboards


def test_dashboard_sections() -> None:
    (dashboard,) = load_dashboards()
    rows = [p["title"] for p in dashboard["panels"] if p["type"] == "row"]
    assert rows == ["总览", "入群验证", "反垃圾", "群管理", "日志"]
    ids = [p["id"] for p in dashboard["panels"]]
    assert len(ids) == len(set(ids))
    assert dashboard["uid"] == "akkiabot-overview"


def test_dashboard_metrics_exist() -> None:
    used = {m for expr in _exprs(_panels(), "prometheus") for m in METRIC.findall(expr)}
    assert used, "no akkiabot_ metrics referenced"
    assert used <= _exported_series(), sorted(used - _exported_series())


def test_dashboard_covers_required_signals() -> None:
    used = " ".join(_exprs(_panels(), "prometheus"))
    for metric in (
        "akkiabot_updates_total",
        "akkiabot_handler_duration_seconds_bucket",
        "akkiabot_handler_errors_total",
        "akkiabot_captcha_started_total",
        "akkiabot_captcha_total",
        "akkiabot_captcha_client_events_total",
        "akkiabot_captcha_client_event_rejects_total",
        "akkiabot_antispam_verdict_total",
        "akkiabot_antispam_llm_duration_seconds_bucket",
        "akkiabot_antispam_llm_errors_total",
        "akkiabot_moderation_actions_total",
        "probe_success",
    ):
        assert metric in used, metric
    for result in ("passed", "timeout", "failed"):
        assert f'result="{result}"' in used
    # Page funnel: opened -> solved -> submitted -> passed.
    for event in ("page_loaded", "turnstile_solved", "submitted", "result"):
        assert f'event="{event}"' in used


def test_dashboard_queries_are_scoped_to_env_and_use_variables() -> None:
    panels = _panels()
    for panel in panels:
        assert panel["datasource"]["uid"] in {"${prometheus}", "${loki}"}, panel["title"]
        assert panel["targets"], panel["title"]
    for expr in _exprs(panels, "prometheus") + _exprs(panels, "loki"):
        assert 'env="$env"' in expr, expr


def test_logs_filter_by_chat_user_trace_and_challenge() -> None:
    (logs,) = [p for p in _panels() if p["type"] == "logs"]
    (expr,) = [t["expr"] for t in logs["targets"]]
    for field in ("chat_id", "user_id", "trace_id", "challenge_id"):
        assert f'{field}=~"${field}"' in expr
    (dashboard,) = load_dashboards()
    variables = {v["name"]: v for v in dashboard["templating"]["list"]}
    for field in ("chat_id", "user_id", "trace_id", "challenge_id"):
        assert variables[field]["type"] == "textbox"
        assert variables[field]["query"] == ".*"  # default: everything


# ------------------------------------------------------------ alert rules


def test_alert_rules_cover_required_conditions() -> None:
    rules = {r["uid"]: r for r in load_rule_group()["rules"]}
    assert set(rules) == {
        "akkiabot-polling-stalled",
        "akkiabot-readyz-failing",
        "akkiabot-handler-error-rate",
        "akkiabot-llm-errors",
        "akkiabot-captcha-widget-errors",
        "akkiabot-service-message-delete-failed",
        "akkiabot-channel-lookup-failed",
        "akkiabot-channel-ban-failed",
    }
    for rule in rules.values():
        ref_ids = {q["refId"] for q in rule["data"]}
        assert rule["condition"] in ref_ids
        for query in rule["data"]:
            assert query["datasourceUid"] in {"prometheus", "loki", "__expr__"}
            assert query["model"]["refId"] == query["refId"]
            if (
                query["datasourceUid"] != "__expr__"
                and rule["labels"].get("dispatch_only") != "true"
            ):
                expr = query["model"]["expr"]
                if env := rule["labels"].get("env"):
                    assert f'env="{env}"' in expr
                else:
                    assert "by (env)" in expr
        assert rule["annotations"]["summary"]
        # Webhook receivers tell environments apart by this label.
        assert rule["labels"].get("env", "production") in {"production", "staging"}
        if rule["labels"].get("dispatch_only") != "true":
            assert parse_duration(rule["for"]) >= 60
    # Monitoring down (no probe data) must page too.
    assert rules["akkiabot-readyz-failing"]["noDataState"] == "Alerting"


def test_llm_alert_sync_preserves_windows_and_recovery_delay() -> None:
    payload = rule_group_payload(load_rule_group(), "prometheus", "loki")
    assert payload["interval"] == 60
    rules = {r["uid"]: r for r in payload["rules"]}
    rule = rules["akkiabot-llm-errors"]
    assert rule["for"] == "5m"
    assert rule["keep_firing_for"] == "1h"
    assert "keep_firing_for" not in rules["akkiabot-polling-stalled"]
    models = {q["refId"]: q["model"] for q in rule["data"]}
    expr = models["A"]["expr"]
    for window in ("2h", "12h"):
        errors = f"sum by (env) (increase(akkiabot_antispam_llm_errors_total[{window}]))"
        calls = f"sum by (env) (increase(akkiabot_antispam_llm_duration_seconds_count[{window}]))"
        assert f"{errors} >= bool 1.5" in expr
        assert f"{errors} / clamp_min({calls}, 1) >= bool 0.5" in expr
    assert "sum by (env) (increase(akkiabot_antispam_llm_errors_total[15m])) >= bool 2.5" in expr
    assert models["B"]["reducer"] == "last"
    assert models["C"]["conditions"][0]["evaluator"] == {"type": "gt", "params": [0]}


def test_polling_stalled_threshold_matches_docs_and_dashboard() -> None:
    """docs/observability.md §5.2: 120s + for 1m, fires 3-4 minutes after the last poll."""
    rule = next(r for r in load_rule_group()["rules"] if r["uid"] == "akkiabot-polling-stalled")
    (threshold,) = [q for q in rule["data"] if q["model"].get("type") == "threshold"]
    (condition,) = threshold["model"]["conditions"]
    assert condition["evaluator"] == {"type": "gt", "params": [120]}
    assert parse_duration(rule["for"]) == 60
    (panel,) = [
        p
        for p in _panels()
        if any("poll_last_success" in t.get("expr", "") for t in p.get("targets", []))
    ]
    steps = panel["fieldConfig"]["defaults"]["thresholds"]["steps"]
    assert steps[-1] == {"color": "red", "value": 120}
    assert "120 秒" in panel["description"]


def test_service_message_delete_rule_matches_unknown_failures_only() -> None:
    """The rule matches the exact log message the handler uses for unknown
    failures; transient network failures (timeouts, 5xx) use another message
    and must not fire it."""
    rule = next(
        r
        for r in load_rule_group()["rules"]
        if r["uid"] == "akkiabot-service-message-delete-failed"
    )
    (query,) = [q for q in rule["data"] if q["datasourceUid"] == "loki"]
    expr = query["model"]["expr"]
    assert f'|= "{DELETE_FAILED}"' in expr
    assert f'log_message="{DELETE_FAILED}"' in expr
    assert DELETE_TRANSIENT_FAILURE not in expr
    assert not DELETE_TRANSIENT_FAILURE.startswith(DELETE_FAILED)
    assert DELETE_FAILED not in DELETE_TRANSIENT_FAILURE
    assert DELETE_TRANSIENT_FAILURE in rule["annotations"]["description"]


@pytest.mark.parametrize(
    ("uid", "method", "messages"),
    [
        (
            "akkiabot-channel-lookup-failed",
            "getChat",
            [
                "antispam: linked channel lookup failed, not checking",
                "moderation: member or linked channel lookup failed",
            ],
        ),
        (
            "akkiabot-channel-ban-failed",
            "banChatSenderChat",
            [
                "antispam: telegram call failed",
                "ban failed",
                "antispam: ban after report failed",
            ],
        ),
    ],
)
def test_channel_alerts_count_repeated_failures(uid: str, method: str, messages: list[str]) -> None:
    rule = next(r for r in load_rule_group()["rules"] if r["uid"] == uid)
    query, threshold = rule["data"]
    expr = query["model"]["expr"]
    assert query["model"]["queryType"] == "instant"
    assert '{env="production",service="app",level="warning"}' in expr
    assert f'api_method="{method}"' in expr
    assert all(message in expr for message in messages)
    assert "[15m]" in expr
    assert expr.endswith("or vector(0)")
    assert threshold["model"]["conditions"][0]["evaluator"] == {"type": "gt", "params": [2]}
    assert rule["for"] == "2m"
    assert rule["noDataState"] == "OK"


def test_alert_rule_metrics_exist() -> None:
    used = {m for expr in _prometheus_rule_exprs() for m in METRIC.findall(expr)}
    assert used <= _exported_series(), sorted(used - _exported_series())


def test_alert_file_has_no_env_interpolation() -> None:
    """Grafana expands $VARS in provisioning files."""
    assert "$" not in (OBSERVABILITY / "alerting" / "akkiabot.yaml").read_text(encoding="utf-8")


# ------------------------------------------------------------------ alloy


def _alloy_env_names() -> set[str]:
    return set(re.findall(r'sys\.env\("([A-Z_]+)"\)', ALLOY.read_text(encoding="utf-8")))


@pytest.mark.parametrize("compose", ["compose.yaml", "compose.dev.yaml"])
def test_alloy_env_is_wired_by_compose(compose: str) -> None:
    services = yaml.safe_load((DEPLOY / compose).read_text(encoding="utf-8"))["services"]
    alloy = services["alloy"]
    assert set(alloy["environment"]) == _alloy_env_names()
    assert alloy["image"] == services["alloy"]["image"]
    assert "./observability/config.alloy:/etc/alloy/config.alloy:ro" in alloy["volumes"]


def test_alloy_and_lgtm_images_are_pinned() -> None:
    prod = yaml.safe_load((DEPLOY / "compose.yaml").read_text(encoding="utf-8"))["services"]
    dev = yaml.safe_load((DEPLOY / "compose.dev.yaml").read_text(encoding="utf-8"))["services"]
    assert prod["alloy"]["image"] == dev["alloy"]["image"]
    for image in (prod["alloy"]["image"], dev["lgtm"]["image"]):
        assert re.search(r":v?\d+\.\d+\.\d+$", image), image
    assert dev["alloy"]["profiles"] == dev["lgtm"]["profiles"] == ["observability"]


def test_alloy_keeps_ids_out_of_labels() -> None:
    text = ALLOY.read_text(encoding="utf-8")
    labels = re.search(r"stage\.labels \{(.*?)\n\t\t\}", text, re.S)
    metadata = re.search(r"stage\.structured_metadata \{(.*?)\n\t\t\}", text, re.S)
    assert labels is not None
    assert metadata is not None
    for field in ("chat_id", "user_id", "trace_id", "challenge_id"):
        assert field not in labels.group(1), "high-cardinality ids must not become labels"
        assert field in metadata.group(1)


def test_alloy_config_has_no_credentials() -> None:
    text = ALLOY.read_text(encoding="utf-8")
    for line in text.splitlines():
        if "password" in line or "username" in line:
            assert "sys.env(" in line, line


def test_dev_provisioning_mounts_exist() -> None:
    dev = yaml.safe_load((DEPLOY / "compose.dev.yaml").read_text(encoding="utf-8"))["services"]
    for volume in dev["lgtm"]["volumes"]:
        source = volume.split(":")[0]
        if source.startswith("./"):
            assert (DEPLOY / source).exists(), source


# ---------------------------------------------------------- grafana_sync

CLOUD_SOURCES: list[dict[str, Any]] = [
    {"uid": "grafanacloud-prom", "name": "grafanacloud-akkia-prom", "type": "prometheus",
     "url": "https://prometheus-prod.example.net/api/prom", "basicAuthUser": "111", "isDefault": True},
    {"uid": "grafanacloud-usage", "name": "grafanacloud-usage", "type": "prometheus",
     "url": "https://usage.example.net", "basicAuthUser": "9"},
    {"uid": "grafanacloud-logs", "name": "grafanacloud-akkia-logs", "type": "loki",
     "url": "https://logs-prod.example.net", "basicAuthUser": "222"},
    {"uid": "grafanacloud-alert-state-history", "name": "grafanacloud-akkia-alert-state-history",
     "type": "loki", "url": "https://logs-prod.example.net", "basicAuthUser": "222"},
]  # fmt: skip


def test_pick_datasource_prefers_stack_sources() -> None:
    prom = pick_datasource(CLOUD_SOURCES, "prometheus")
    loki = pick_datasource(CLOUD_SOURCES, "loki")
    assert (prom.uid, prom.user) == ("grafanacloud-prom", "111")
    assert prom.push_url == "https://prometheus-prod.example.net/api/prom/push"
    assert loki.push_url == "https://logs-prod.example.net/loki/api/v1/push"
    # otel-lgtm: one source per type, no Cloud naming.
    local = [{"uid": "prometheus", "name": "Prometheus", "type": "prometheus", "url": "x"}]
    assert pick_datasource(local, "prometheus").uid == "prometheus"
    with pytest.raises(SyncError, match="loki"):
        pick_datasource(local, "loki")


def test_rule_group_payload_swaps_datasource() -> None:
    payload = rule_group_payload(load_rule_group(), "grafanacloud-prom", "grafanacloud-logs")
    assert payload["title"] == "akkiabot"
    assert payload["interval"] == 60
    for rule in payload["rules"]:
        assert rule["folderUID"] == "akkiabot"
        assert rule["ruleGroup"] == "akkiabot"
        uids = {q["datasourceUid"] for q in rule["data"]}
        datasource = (
            "grafanacloud-logs"
            if rule["uid"]
            in {
                "akkiabot-service-message-delete-failed",
                "akkiabot-channel-lookup-failed",
                "akkiabot-channel-ban-failed",
            }
            else "grafanacloud-prom"
        )
        assert uids == {datasource, "__expr__"}
        assert rule["labels"]["akkiabot_rule"] == rule["uid"]
    # The loaded file is not mutated.
    assert {q["datasourceUid"] for q in load_rule_group()["rules"][0]["data"]} == {
        "prometheus",
        "__expr__",
    }


def test_parse_duration() -> None:
    assert parse_duration("90s") == 90
    assert parse_duration("2m") == 120
    assert parse_duration("1h") == 3600
    with pytest.raises(SyncError):
        parse_duration("soon")


class FakeGrafana:
    def __init__(self, *, folder_exists: bool = False, list_hides_user: bool = False) -> None:
        self.folder_exists = folder_exists
        self.list_hides_user = list_hides_user
        self.requests: list[tuple[str, str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body))
        assert request.headers["Authorization"] == "Bearer fake-grafana-token-for-tests"
        match request.method, request.url.path:
            case "GET", "/api/datasources":
                if self.list_hides_user:
                    hidden = [
                        {k: v for k, v in s.items() if k != "basicAuthUser"} for s in CLOUD_SOURCES
                    ]
                    return httpx.Response(200, json=hidden)
                return httpx.Response(200, json=CLOUD_SOURCES)
            case "GET", path if path.startswith("/api/datasources/uid/"):
                uid = path.rsplit("/", 1)[-1]
                return httpx.Response(200, json=next(s for s in CLOUD_SOURCES if s["uid"] == uid))
            case "GET", "/api/folders/akkiabot":
                return httpx.Response(200 if self.folder_exists else 404, json={})
            case "POST", "/api/dashboards/db":
                return httpx.Response(200, json={"url": "/d/akkiabot-overview/akkiabot"})
            case _:
                return httpx.Response(202, json={})


@pytest.fixture
def grafana_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAFANA_URL", "https://akkia.grafana.example/")
    monkeypatch.setenv("GRAFANA_SA_TOKEN", "fake-grafana-token-for-tests")


@pytest.mark.usefixtures("grafana_env")
def test_sync_uploads_dashboards_and_rules(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeGrafana()
    assert grafana_sync.main(["sync"], transport=httpx.MockTransport(fake)) == 0

    calls = [(m, p) for m, p, _ in fake.requests]
    assert calls == [
        ("GET", "/api/datasources"),
        ("GET", "/api/folders/akkiabot"),
        ("POST", "/api/folders"),
        ("POST", "/api/dashboards/db"),
        ("PUT", "/api/v1/provisioning/folder/akkiabot/rule-groups/akkiabot"),
    ]
    _, _, dashboard_body = fake.requests[3]
    assert dashboard_body["overwrite"] is True
    assert dashboard_body["folderUid"] == "akkiabot"
    variables = {v["name"]: v for v in dashboard_body["dashboard"]["templating"]["list"]}
    assert variables["prometheus"]["current"]["value"] == "grafanacloud-prom"
    assert variables["loki"]["current"]["value"] == "grafanacloud-logs"
    _, _, rules = fake.requests[4]
    uids = [r["uid"] for r in rules["rules"]]
    assert len(uids) == 10
    assert all(r["labels"]["akkiabot_rule"] == r["uid"] for r in rules["rules"])
    assert uids[-2:] == [  # default expected envs
        "akkiabot-env-missing-staging",
        "akkiabot-env-missing-production",
    ]
    out = capsys.readouterr().out
    assert "10 rules" in out
    assert "fake-grafana-token" not in out


@pytest.mark.usefixtures("grafana_env")
def test_sync_reuses_existing_folder() -> None:
    fake = FakeGrafana(folder_exists=True)
    assert grafana_sync.main(["sync"], transport=httpx.MockTransport(fake)) == 0
    assert ("POST", "/api/folders") not in [(m, p) for m, p, _ in fake.requests]


@pytest.mark.usefixtures("grafana_env")
def test_discover_prints_alloy_endpoints(capsys: pytest.CaptureFixture[str]) -> None:
    assert grafana_sync.main(["discover"], transport=httpx.MockTransport(FakeGrafana())) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["prometheus"]["push_url"].endswith("/api/prom/push")
    assert found["loki"] == {
        "uid": "grafanacloud-logs",
        "name": "grafanacloud-akkia-logs",
        "push_url": "https://logs-prod.example.net/loki/api/v1/push",
        "user": "222",
    }


@pytest.mark.usefixtures("grafana_env")
def test_discover_reads_instance_id_from_datasource_detail(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Regression: Grafana Cloud's /api/datasources list has no basicAuthUser
    # (seen 2026-11-15), so discover printed an empty Alloy user.
    fake = FakeGrafana(list_hides_user=True)
    assert grafana_sync.main(["discover"], transport=httpx.MockTransport(fake)) == 0
    found = json.loads(capsys.readouterr().out)
    assert (found["prometheus"]["user"], found["loki"]["user"]) == ("111", "222")
    paths = [p for _, p, _ in fake.requests]
    assert "/api/datasources/uid/grafanacloud-prom" in paths


@pytest.mark.usefixtures("grafana_env")
def test_errors_are_reported_without_traceback(capsys: pytest.CaptureFixture[str]) -> None:
    def deny(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "invalid API key"})

    assert grafana_sync.main(["sync"], transport=httpx.MockTransport(deny)) == 1
    err = capsys.readouterr().err
    assert "HTTP 401" in err
    assert "fake-grafana-token" not in err


def test_missing_url(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("GRAFANA_URL", raising=False)
    assert grafana_sync.main(["discover"]) == 1
    assert "GRAFANA_URL" in capsys.readouterr().err


def test_datasource_dataclass_push_url() -> None:
    prom = DataSource("u", "n", "prometheus", "https://p.example/api/prom/", "1")
    assert prom.push_url == "https://p.example/api/prom/push"


def test_readyz_probe_has_the_job_the_queries_use() -> None:
    """The blackbox exporter would label it job="integrations/blackbox/readyz"."""
    text = ALLOY.read_text(encoding="utf-8")
    assert 'replacement  = "akkiabot-readyz"' in text
    assert "targets         = discovery.relabel.readyz.output" in text
    exprs = _exprs(_panels(), "prometheus") + _prometheus_rule_exprs()
    probes = [e for e in exprs if "probe_success" in e]
    assert probes
    assert all('job="akkiabot-readyz"' in e for e in probes)


# ------------------------------------------------- per-environment absence


def test_env_missing_rule_per_expected_environment() -> None:
    template = load_env_missing()
    assert template["environments"] == ["staging", "production"]
    rules = env_missing_rules(template, ["staging", "production"])
    assert [r["uid"] for r in rules] == [
        "akkiabot-env-missing-staging",
        "akkiabot-env-missing-production",
    ]
    for rule, env in zip(rules, ["staging", "production"], strict=True):
        (expr,) = [q["model"]["expr"] for q in rule["data"] if q["datasourceUid"] == "prometheus"]
        assert expr == f'absent(probe_success{{job="akkiabot-readyz", env="{env}"}})'
        assert "__ENV__" not in json.dumps(rule, ensure_ascii=False)
        assert env in rule["title"]
        assert rule["noDataState"] == "OK"  # present = absent() returns nothing
        assert "__MINUTES__" not in json.dumps(rule, ensure_ascii=False)
    # docs/observability.md §5: staging tolerates short scrape or push backlogs;
    # production keeps 2m because this rule is its only signal when it alone goes away.
    staging, production = rules
    assert parse_duration(staging["for"]) == 300
    assert "约 10 分钟" in staging["annotations"]["summary"]
    assert parse_duration(production["for"]) == 120
    assert "约 7 分钟" in production["annotations"]["summary"]
    with pytest.raises(SyncError):
        env_missing_rules(template, ['staging"} or vector(1) #'])


def test_env_missing_template_is_kept_out_of_provisioning() -> None:
    """lgtm only loads akkiabot.yaml; the template must not leak an __ENV__ rule there."""
    dev = yaml.safe_load((DEPLOY / "compose.dev.yaml").read_text(encoding="utf-8"))["services"]
    assert not any("env-missing" in v for v in dev["lgtm"]["volumes"])
    assert "$" not in (OBSERVABILITY / "alerting" / "env-missing.yaml").read_text(encoding="utf-8")


@pytest.mark.usefixtures("grafana_env")
def test_sync_env_option_overrides_expected_envs() -> None:
    fake = FakeGrafana()
    argv = ["sync", "--env", "staging"]
    assert grafana_sync.main(argv, transport=httpx.MockTransport(fake)) == 0
    _, _, rules = fake.requests[-1]
    uids = [r["uid"] for r in rules["rules"]]
    assert uids[-1] == "akkiabot-env-missing-staging"
    assert "akkiabot-env-missing-production" not in uids
    assert all(r["ruleGroup"] == "akkiabot" for r in rules["rules"])


# ------------------------------------------------- webhook and Gotify notifications


def test_rule_group_payload_maps_loki_and_refuses_unmapped_loki() -> None:
    group = {
        "name": "g",
        "interval": "1m",
        "rules": [
            {
                "uid": "akkiabot-fictional",
                "title": "t",
                "condition": "A",
                "data": [{"refId": "A", "datasourceUid": "loki", "model": {"refId": "A"}}],
                "noDataState": "OK",
                "execErrState": "Error",
                "for": "0s",
            }
        ],
    }
    payload = rule_group_payload(group, "grafanacloud-prom", "grafanacloud-logs")
    assert payload["rules"][0]["data"][0]["datasourceUid"] == "grafanacloud-logs"
    with pytest.raises(SyncError, match="Loki"):
        rule_group_payload(group, "grafanacloud-prom")


EXISTING_TREE = {
    "receiver": "grafana-default-email",
    "group_by": ["grafana_folder", "alertname"],
    "routes": [
        {"receiver": "someone-else", "object_matchers": [["team", "=", "fictional"]]},
    ],
}

# Fictional deployer routes: an on-call route keyed on our rule label, one keyed
# on another label (both stop matching), and a `continue` route with two
# matchers that also lets alerts fall through.
ONCALL_TREE = {
    "receiver": "grafana-default-email",
    "routes": [
        {"receiver": "oncall", "object_matchers": [["akkiabot_rule", "=", "akkiabot-readyz"]]},
        {"receiver": "pager", "object_matchers": [["severity", "=", "critical"]]},
        {
            "receiver": "audit",
            "object_matchers": [["env", "=", "production"], ["team", "=~", "ops|sre"]],
            "continue": True,
        },
    ],
}


def _matches(alert: dict[str, str], matchers: list[list[str]]) -> bool:
    for name, op, value in matchers:
        actual = alert.get(name, "")
        ok = {
            "=": actual == value,
            "!=": actual != value,
            "=~": re.fullmatch(value, actual) is not None,
            "!~": re.fullmatch(value, actual) is None,
        }[op]
        if not ok:
            return False
    return True


def _route(tree: dict[str, Any], alert: dict[str, str]) -> list[str]:
    """Alertmanager routing over the top-level children."""
    hit = []
    for route in tree.get("routes") or []:
        if _matches(alert, route.get("object_matchers") or []):
            hit.append(route["receiver"])
            if not route.get("continue"):
                break
    return hit or [tree["receiver"]]


ALERTS = [
    {"akkiabot_rule": rule, **extra}
    for rule in ("akkiabot-readyz", "akkiabot-errors", "other-rule", "")
    for extra in (
        {},
        {"severity": "critical"},
        {"env": "production", "team": "ops"},
        {"env": "production", "team": "dev"},
        {"env": "staging", "team": "sre"},
        {"team": "fictional"},
        {"dispatch_only": "true"},
        {"drill": "true", "env": "production", "team": "sre"},
        {"akkiabot_sync": "off"},
    )
]


@pytest.mark.parametrize("tree", [EXISTING_TREE, ONCALL_TREE], ids=["simple", "oncall"])
def test_policy_merge_keeps_every_other_delivery(tree: dict[str, Any]) -> None:
    config = grafana_sync.load_notifications()
    merged = grafana_sync.merge_policy_tree(tree, config)
    assert merged["receiver"] == tree["receiver"]
    assert merged.get("group_by") == tree.get("group_by")
    assert merged["routes"][0]["receiver"] == "akkiabot-dispatch"
    assert merged["routes"][0]["continue"] is True
    assert merged["routes"][0]["group_by"] == ["..."]
    # Other routes keep their content and order, right after the webhook route.
    assert merged["routes"][1 : 1 + len(tree["routes"])] == tree["routes"]
    for alert in ALERTS:
        before = _route(tree, alert)
        ours = (
            alert["akkiabot_rule"].startswith("akkiabot-") and alert.get("akkiabot_sync") != "off"
        )
        webhook_only = alert.get("dispatch_only") == "true" or alert.get("drill") == "true"
        expected = list(before)
        # Our alerts that used to reach the root email go to Gotify instead.
        if ours and before == [tree["receiver"]]:
            expected = [] if webhook_only else ["akkiabot-gotify"]
        if ours:
            expected = ["akkiabot-dispatch", *expected]
        assert _route(merged, alert) == expected, alert
    # The root receiver stays, but no route of ours points at it any more.
    assert all(
        r["receiver"] != tree["receiver"]
        for r in merged["routes"]
        if grafana_sync._owned_route(r, config["marker"])
    )
    # Idempotent: a second merge replaces our routes instead of stacking them.
    assert grafana_sync.merge_policy_tree(merged, config) == merged
    assert "$" not in (OBSERVABILITY / "alerting" / "notifications.yaml").read_text(
        encoding="utf-8"
    )


def test_policy_merge_refuses_continue_routes_it_cannot_negate() -> None:
    config = grafana_sync.load_notifications()
    legacy = {"receiver": "e", "routes": [{"receiver": "x", "matchers": ["a=b"], "continue": True}]}
    with pytest.raises(SyncError, match="object_matchers"):
        grafana_sync.merge_policy_tree(legacy, config)


class NotifyGrafana(FakeGrafana):
    def __init__(self, *, contact_exists: bool) -> None:
        super().__init__()
        self.contact_exists = contact_exists
        self.headers: list[httpx.Headers] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.headers.append(request.headers)
        match request.method, request.url.path:
            case "GET", "/api/v1/provisioning/contact-points":
                self.requests.append(("GET", request.url.path, None))
                points = [{"uid": "", "name": "email receiver", "type": "email"}]
                if self.contact_exists:
                    points.append({"uid": "akkiabot-dispatch", "name": "akkiabot-dispatch"})
                    points.append({"uid": "akkiabot-gotify", "name": "akkiabot-gotify"})
                return httpx.Response(200, json=points)
            case "GET", "/api/v1/provisioning/policies":
                self.requests.append(("GET", request.url.path, None))
                return httpx.Response(200, json=EXISTING_TREE)
        return super().__call__(request)


# mock: fictional HMAC secret, not a real credential
MOCK_HMAC_SECRET = "mock-hmac-secret-for-tests"
# mock: fictional Gotify application token, not a real credential
MOCK_GOTIFY_TOKEN = "fake-gotify-token-for-tests"


@pytest.fixture
def notify_env(monkeypatch: pytest.MonkeyPatch, grafana_env: None) -> None:
    monkeypatch.setenv("GRAFANA_DISPATCH_WEBHOOK_URL", "https://hook.example.invalid/")
    monkeypatch.setenv("GRAFANA_DISPATCH_HMAC_SECRET", MOCK_HMAC_SECRET)
    monkeypatch.setenv("GRAFANA_ALERT_GOTIFY_URL", "https://gotify.example.invalid")
    monkeypatch.setenv("GRAFANA_ALERT_GOTIFY_TOKEN", MOCK_GOTIFY_TOKEN)


@pytest.mark.usefixtures("notify_env")
@pytest.mark.parametrize("exists", [False, True])
def test_notifications_writes_contact_points_and_policy(
    capsys: pytest.CaptureFixture[str], exists: bool
) -> None:
    mock_secret = MOCK_HMAC_SECRET
    fake = NotifyGrafana(contact_exists=exists)
    assert grafana_sync.main(["notifications"], transport=httpx.MockTransport(fake)) == 0
    calls = [(m, p) for m, p, _ in fake.requests]
    writes = [
        ("PUT", f"/api/v1/provisioning/contact-points/{uid}")
        if exists
        else ("POST", "/api/v1/provisioning/contact-points")
        for uid in ("akkiabot-dispatch", "akkiabot-gotify")
    ]
    assert calls == [
        ("GET", "/api/v1/provisioning/policies"),
        ("GET", "/api/v1/provisioning/contact-points"),
        # The template first: the Gotify contact point references it.
        ("PUT", "/api/v1/provisioning/templates/akkiabot-gotify"),
        *writes,
        ("PUT", "/api/v1/provisioning/policies"),
    ]
    template = fake.requests[2][2]
    assert template["name"] == "akkiabot-gotify"
    assert '{{ define "akkiabot.gotify.message" -}}' in template["template"]
    contact = fake.requests[3][2]
    assert contact["type"] == "webhook"
    assert contact["settings"]["url"] == "https://hook.example.invalid/"
    assert contact["settings"]["hmacConfig"] == {
        "header": "X-Grafana-Alerting-Signature",
        "timestampHeader": "X-Grafana-Alerting-Timestamp",
        "secret": mock_secret,
    }
    gotify = fake.requests[4][2]
    assert gotify["uid"] == "akkiabot-gotify"
    assert gotify["type"] == "webhook"
    # Token in the Authorization header only, never in the URL.
    assert gotify["settings"]["url"] == "https://gotify.example.invalid/message"
    assert gotify["settings"]["authorization_scheme"] == "Bearer"
    assert gotify["settings"]["authorization_credentials"] == MOCK_GOTIFY_TOKEN
    assert MOCK_GOTIFY_TOKEN not in gotify["settings"]["url"]
    assert "hmacConfig" not in gotify["settings"]
    assert "maxAlerts" not in gotify["settings"]
    assert gotify["settings"]["title"] == '{{ template "akkiabot.gotify.title" . }}'
    assert gotify["settings"]["message"] == '{{ template "akkiabot.gotify.message" . }}'
    assert fake.headers[-1]["X-Disable-Provenance"] == "true"
    routes = fake.requests[5][2]["routes"]
    assert routes[0]["receiver"] == "akkiabot-dispatch"
    assert routes[-1]["receiver"] == "akkiabot-gotify"
    out = capsys.readouterr().out
    for leaked in (mock_secret, "hook.example", MOCK_GOTIFY_TOKEN, "gotify.example"):
        assert leaked not in out


@pytest.mark.usefixtures("notify_env")
def test_notifications_require_https(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GRAFANA_DISPATCH_WEBHOOK_URL", "http://insecure.example.invalid/")
    fake = NotifyGrafana(contact_exists=False)
    assert grafana_sync.main(["notifications"], transport=httpx.MockTransport(fake)) == 1
    assert "https" in capsys.readouterr().err
    assert fake.requests == []


class EchoingGrafana(NotifyGrafana):
    """Answers the contact point write with an error body that echoes the request."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith(
            "/api/v1/provisioning/contact-points"
        ) and request.method in {
            "POST",
            "PUT",
        }:
            return httpx.Response(400, text=request.content.decode())
        return super().__call__(request)


@pytest.mark.usefixtures("notify_env")
def test_contact_point_errors_do_not_echo_the_request(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = EchoingGrafana(contact_exists=False)
    assert grafana_sync.main(["notifications"], transport=httpx.MockTransport(fake)) == 1
    captured = capsys.readouterr()
    assert "HTTP 400" in captured.err
    for leaked in (MOCK_HMAC_SECRET, "hook.example", MOCK_GOTIFY_TOKEN):
        assert leaked not in captured.err + captured.out


@pytest.mark.usefixtures("grafana_env")
def test_notifications_are_optional(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in grafana_sync.NOTIFY_ENV:
        monkeypatch.delenv(name, raising=False)
    fake = NotifyGrafana(contact_exists=False)
    assert grafana_sync.main(["notifications"], transport=httpx.MockTransport(fake)) == 0
    assert "nothing changed" in capsys.readouterr().out
    assert fake.requests == []


@pytest.mark.usefixtures("notify_env")
@pytest.mark.parametrize("name", grafana_sync.NOTIFY_ENV)
def test_notifications_refuse_partial_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    # Without the Gotify contact point the fallback routes would point at
    # nothing (and without the webhook the dispatch route): write nothing.
    monkeypatch.delenv(name)
    fake = NotifyGrafana(contact_exists=False)
    assert grafana_sync.main(["notifications"], transport=httpx.MockTransport(fake)) == 1
    assert name in capsys.readouterr().err
    assert fake.requests == []


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("https://gotify.example.invalid", "https://gotify.example.invalid/message"),
        ("https://gotify.example.invalid/", "https://gotify.example.invalid/message"),
        ("https://gotify.example.invalid/message", "https://gotify.example.invalid/message"),
        ("https://example.invalid/gotify/", "https://example.invalid/gotify/message"),
    ],
)
def test_gotify_message_url(base: str, expected: str) -> None:
    assert grafana_sync.gotify_message_url(base) == expected


@pytest.mark.usefixtures("notify_env")
@pytest.mark.parametrize(
    "base",
    [
        "http://gotify.example.invalid",
        "https://gotify.example.invalid/message?token=fictional",
        "https://user:pass@gotify.example.invalid",
        "gotify.example.invalid",
    ],
)
def test_notifications_refuse_unsafe_gotify_urls(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], base: str
) -> None:
    monkeypatch.setenv("GRAFANA_ALERT_GOTIFY_URL", base)
    fake = NotifyGrafana(contact_exists=False)
    assert grafana_sync.main(["notifications"], transport=httpx.MockTransport(fake)) == 1
    err = capsys.readouterr().err
    assert "GRAFANA_ALERT_GOTIFY_URL" in err
    assert "fictional" not in err
    assert fake.requests == []


def test_notifications_skip_without_any_grafana_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("GRAFANA_URL", "GRAFANA_SA_TOKEN", *grafana_sync.NOTIFY_ENV):
        monkeypatch.delenv(name, raising=False)
    fake = NotifyGrafana(contact_exists=False)
    assert grafana_sync.main(["notifications"], transport=httpx.MockTransport(fake)) == 0
    assert "nothing changed" in capsys.readouterr().out
    assert fake.requests == []


class LegacyPolicyGrafana(NotifyGrafana):
    """Policy tree with a `continue` route in the legacy `matchers` form."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v1/provisioning/policies":
            self.requests.append(("GET", request.url.path, None))
            tree = {
                "receiver": "grafana-default-email",
                "routes": [{"receiver": "x", "matchers": ["team=fictional"], "continue": True}],
            }
            return httpx.Response(200, json=tree)
        return super().__call__(request)


@pytest.mark.usefixtures("notify_env")
def test_refused_policy_tree_writes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    fake = LegacyPolicyGrafana(contact_exists=True)
    assert grafana_sync.main(["notifications"], transport=httpx.MockTransport(fake)) == 1
    assert "object_matchers" in capsys.readouterr().err
    assert [m for m, _, _ in fake.requests if m != "GET"] == []


# ------------------------------------------------- read-only route check


def _live_rules(drop: set[str]) -> list[dict[str, Any]]:
    """What `sync` leaves in Grafana, plus an extra webhook-only rule."""
    rules = [
        *grafana_sync.load_rule_group()["rules"],
        *grafana_sync.env_missing_rules(grafana_sync.load_env_missing(), ["staging", "production"]),
        {
            "uid": "akkiabot-dispatch-heartbeat",
            "title": "heartbeat",
            "labels": {
                "akkiabot_rule": "akkiabot-dispatch-heartbeat",
                "severity": "info",
                "dispatch_only": "true",
            },
        },
    ]
    live = [
        {
            "uid": r["uid"],
            "title": r["title"],
            "folderUID": "akkiabot",
            "labels": {"akkiabot_rule": r["uid"], **(r.get("labels") or {})},
        }
        for r in rules
        if r["uid"] not in drop
    ]
    return [*live, {"uid": "x", "title": "x", "folderUID": "other", "labels": {}}]


class RoutesGrafana(FakeGrafana):
    """A stack after `sync` and `notifications`: policy tree and live rules."""

    def __init__(self, tree: dict[str, Any], drop: set[str] | None = None) -> None:
        super().__init__()
        self.tree = tree
        self.drop = drop or set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path, None))
        match request.method, request.url.path:
            case "GET", "/api/v1/provisioning/policies":
                return httpx.Response(200, json=self.tree)
            case "GET", "/api/v1/provisioning/alert-rules":
                return httpx.Response(200, json=_live_rules(self.drop))
        return httpx.Response(404)


def test_route_receivers_follow_alertmanager_semantics() -> None:
    tree = {
        "receiver": "root",
        "routes": [
            {"receiver": "a", "object_matchers": [["x", "=", "1"]], "continue": True},
            {
                "object_matchers": [["y", "=~", "p|q"]],
                "routes": [{"receiver": "c", "object_matchers": [["z", "!=", "0"]]}],
            },
            {"receiver": "d", "object_matchers": [["y", "=", "p"]]},
        ],
    }
    assert grafana_sync.route_receivers(tree, {"x": "1"}) == ["a"]
    assert grafana_sync.route_receivers(tree, {}) == ["root"]
    # Child without a receiver inherits the parent's; first non-continue match stops.
    assert grafana_sync.route_receivers(tree, {"y": "p", "z": "0"}) == ["root"]
    assert grafana_sync.route_receivers(tree, {"x": "1", "y": "q", "z": "1"}) == ["a", "c"]
    # Regular expressions are anchored.
    assert grafana_sync.route_receivers(tree, {"y": "pp"}) == ["root"]


@pytest.mark.usefixtures("grafana_env")
def test_routes_check_passes_after_merge(capsys: pytest.CaptureFixture[str]) -> None:
    config = grafana_sync.load_notifications()
    fake = RoutesGrafana(grafana_sync.merge_policy_tree(EXISTING_TREE, config))
    argv = ["routes", "--env", "production"]
    assert grafana_sync.main(argv, transport=httpx.MockTransport(fake)) == 0
    out = capsys.readouterr().out.splitlines()
    expected = grafana_sync.expected_rules("production")
    assert len(out) == len(expected) + 1  # plus the live-only heartbeat rule
    assert all(line.startswith("ok") for line in out)
    assert (
        "ok   production akkiabot-readyz-failing (critical): akkiabot-dispatch, akkiabot-gotify"
        in out
    )
    assert "ok   production akkiabot-dispatch-heartbeat (info): akkiabot-dispatch" in out
    assert not any("env-missing-staging" in line for line in out)
    assert all(m == "GET" for m, _, _ in fake.requests)


@pytest.mark.usefixtures("grafana_env")
@pytest.mark.parametrize("missing", ["akkiabot-env-missing-production", "akkiabot-readyz-failing"])
def test_routes_check_fails_when_an_expected_rule_is_missing(
    capsys: pytest.CaptureFixture[str], missing: str
) -> None:
    # Only staging's "stopped reporting" rule (or no readyz rule) in Grafana:
    # the production check must not pass silently.
    config = grafana_sync.load_notifications()
    fake = RoutesGrafana(grafana_sync.merge_policy_tree(EXISTING_TREE, config), drop={missing})
    argv = ["routes", "--env", "production"]
    assert grafana_sync.main(argv, transport=httpx.MockTransport(fake)) == 1
    captured = capsys.readouterr()
    assert f"MISS production {missing} (critical): Grafana 中缺少该规则" in captured.out
    assert "contact point" in captured.err


def test_expected_rules_cover_every_critical_rule_per_env() -> None:
    expected = grafana_sync.expected_rules("production")
    assert expected["akkiabot-env-missing-production"] == "critical"
    assert "akkiabot-env-missing-staging" not in expected
    assert {"akkiabot-readyz-failing", "akkiabot-polling-stalled"} <= {
        uid for uid, severity in expected.items() if severity == "critical"
    }


@pytest.mark.usefixtures("grafana_env")
@pytest.mark.parametrize(
    "uid",
    [
        "akkiabot-service-message-delete-failed",
        "akkiabot-channel-lookup-failed",
        "akkiabot-channel-ban-failed",
    ],
)
def test_routes_check_respects_fixed_rule_environment(
    uid: str, capsys: pytest.CaptureFixture[str]
) -> None:
    config = grafana_sync.load_notifications()
    fake = RoutesGrafana(grafana_sync.merge_policy_tree(EXISTING_TREE, config))
    argv = ["routes", "--env", "staging", "--env", "production"]
    assert grafana_sync.main(argv, transport=httpx.MockTransport(fake)) == 0
    assert [line for line in capsys.readouterr().out.splitlines() if uid in line] == [
        f"ok   production {uid} (warning): akkiabot-dispatch, akkiabot-gotify"
    ]


@pytest.mark.usefixtures("grafana_env")
def test_routes_check_reports_deployer_routes_that_intercept(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A deployer route without `continue` (fictional pager on severity=critical)
    # stops critical alerts before the Gotify fallback: the check says so.
    config = grafana_sync.load_notifications()
    fake = RoutesGrafana(grafana_sync.merge_policy_tree(ONCALL_TREE, config))
    argv = ["routes", "--env", "production"]
    assert grafana_sync.main(argv, transport=httpx.MockTransport(fake)) == 1
    out = capsys.readouterr().out
    assert "MISS production akkiabot-readyz-failing (critical): akkiabot-dispatch, pager" in out
    assert (
        "MISS production akkiabot-env-missing-production (critical): akkiabot-dispatch, pager"
        in out
    )


@pytest.mark.usefixtures("grafana_env")
def test_routes_check_fails_while_alerts_still_reach_the_root(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = RoutesGrafana(EXISTING_TREE)
    assert (
        grafana_sync.main(["routes", "--env", "production"], transport=httpx.MockTransport(fake))
        == 1
    )
    captured = capsys.readouterr()
    assert (
        "MISS production akkiabot-readyz-failing (critical): grafana-default-email" in captured.out
    )
    assert "contact point" in captured.err


# ------------------------------------------------- Gotify message length


GOTIFY_TEMPLATE = (OBSERVABILITY / "alerting" / "gotify-message.tmpl").read_text(encoding="utf-8")
# reReplaceAll "<pattern>" "<replacement>" in the template file.
_RE_REPLACE = re.compile(r'reReplaceAll "([^"]+)" "([^"]+)"')


def _go_replace(pattern: str, replacement: str, text: str) -> str:
    """Apply one of the template's reReplaceAll calls with Python's re.

    Go's regexp `.` is one rune and Python's one code point, so character
    counts agree; only the group syntax differs.
    """
    return re.sub(pattern, replacement.replace("${1}", r"\1"), text)


def _template_caps() -> dict[str, tuple[str, str]]:
    caps = {}
    for block in re.findall(
        r'\{\{ define "([^"]+)" -\}\}(.*?)\{\{- end \}\}', GOTIFY_TEMPLATE, re.S
    ):
        name, body = block
        found = _RE_REPLACE.search(body)
        if found:
            caps[name] = (found.group(1), found.group(2))
    return caps


@pytest.mark.parametrize(
    ("name", "limit"),
    [
        ("akkiabot.gotify.title", grafana_sync.GOTIFY_TITLE_CHARS),
        ("akkiabot.gotify.message", grafana_sync.GOTIFY_MESSAGE_CHARS),
    ],
)
def test_gotify_template_caps_match_the_budget(name: str, limit: int) -> None:
    pattern, replacement = _template_caps()[name]
    for text in ("\U0001f525" * 5000, "长" * 1000 + "\n" * 50, "x" * limit, "x" * (limit + 1)):
        capped = _go_replace(pattern, replacement, text)
        assert len(capped) <= limit, (name, len(text))
    # Short texts stay untouched.
    assert _go_replace(pattern, replacement, "short\ntext") == "short\ntext"


def test_gotify_budget_fits_one_forwarded_chunk() -> None:
    # Worst case: every character is a 4-byte rune.
    worst = grafana_sync.forwarded_text(
        "\U0001f525" * grafana_sync.GOTIFY_TITLE_CHARS,
        "\U0001f525" * grafana_sync.GOTIFY_MESSAGE_CHARS,
    )
    assert len(worst.encode("utf-8")) <= grafana_sync.GOTIFY_CHUNK_BYTES
    assert len(worst.encode("utf-16-le")) // 2 <= grafana_sync.TELEGRAM_MAX_CHARS


def _render(case: grafana_sync.MessageCase, *, drop: str = "") -> tuple[str, str]:
    """A rendering that meets ``case`` (minus the stage named in ``drop``)."""
    title_cut = case.title_cut and drop != "title"
    title = "t" * 90 + "…" if title_cut else "[FIRING:1] fictional"
    summary = case.alerts[0]["annotations"]["summary"]
    if case.summary_cut and drop != "summary":
        summary = summary[: grafana_sync.GOTIFY_SUMMARY_CHARS] + "…"
    else:
        summary = summary[: grafana_sync.GOTIFY_SUMMARY_CHARS]
    message = f"1 条触发，0 条恢复\n\n[触发] fictional\n{summary}\n"
    if case.body_cut and drop != "body":
        message = (message + "x" * 2000)[:880] + grafana_sync.GOTIFY_BODY_CUT
    return title, message


class TemplateTestGrafana(FakeGrafana):
    """Answers the template test endpoint per synthetic case, in request order."""

    def __init__(
        self,
        render: Any = _render,
        errors: list[Any] | None = None,
    ) -> None:
        super().__init__()
        self.cases = list(grafana_sync.message_cases().values())
        self.render = render
        self.errors = errors

    def __call__(self, request: httpx.Request) -> httpx.Response:
        super().__call__(request)
        if request.url.path != "/api/alertmanager/grafana/config/api/v1/templates/test":
            return httpx.Response(404)
        title, message = self.render(self.cases[len(self.requests) - 1])
        results = [
            {"name": "akkiabot.gotify.title", "text": title},
            {"name": "akkiabot.gotify.message", "text": message},
        ]
        return httpx.Response(200, json={"results": results, "errors": self.errors})


def test_message_cases_cover_each_truncation_stage() -> None:
    cases = grafana_sync.message_cases()
    # The two delivery tests in docs/observability.md §5.1: one per stage.
    summary_only = cases["single alert, long summary"]
    assert (summary_only.summary_cut, summary_only.body_cut) == (True, False)
    body = cases["single alert, long alertname"]
    assert (body.body_cut, body.title_cut, body.summary_cut) == (True, True, False)
    assert len(summary_only.alerts) == len(body.alerts) == 1
    short = cases["short alert"]
    assert (short.summary_cut, short.body_cut) == (False, False)


@pytest.mark.usefixtures("grafana_env")
def test_message_check_renders_synthetic_alerts(capsys: pytest.CaptureFixture[str]) -> None:
    fake = TemplateTestGrafana()
    assert grafana_sync.main(["message-check"], transport=httpx.MockTransport(fake)) == 0
    assert len(fake.requests) == len(grafana_sync.message_cases())
    for (method, path, body), case in zip(fake.requests, fake.cases, strict=True):
        assert (method, path) == ("POST", "/api/alertmanager/grafana/config/api/v1/templates/test")
        assert body["template"] == GOTIFY_TEMPLATE
        assert body["alerts"] == case.alerts
    out = capsys.readouterr().out
    assert "ok   single alert, long summary:" in out
    assert out.count("ok  ") == len(grafana_sync.message_cases())
    assert "cut: summary" in out
    assert "cut: title, body" in out


@pytest.mark.usefixtures("grafana_env")
@pytest.mark.parametrize("drop", ["summary", "body", "title"])
def test_message_check_fails_when_a_stage_does_not_cut(
    capsys: pytest.CaptureFixture[str], drop: str
) -> None:
    # Length alone would pass: the expected marker is just missing.
    fake = TemplateTestGrafana(render=lambda case: _render(case, drop=drop))
    assert grafana_sync.main(["message-check"], transport=httpx.MockTransport(fake)) == 1
    captured = capsys.readouterr()
    assert f"{drop} cut" in captured.out
    assert "FAIL" in captured.out


@pytest.mark.usefixtures("grafana_env")
@pytest.mark.parametrize(
    ("title", "message"),
    [
        ("t", "\U0001f525" * (grafana_sync.GOTIFY_MESSAGE_CHARS + 1)),
        ("t" * (grafana_sync.GOTIFY_TITLE_CHARS + 1), "m"),
        ("t", ""),
        ("t", "x…（已截断）y"),
    ],
)
def test_message_check_fails_over_the_limits(
    capsys: pytest.CaptureFixture[str], title: str, message: str
) -> None:
    fake = TemplateTestGrafana(render=lambda case: (title, message))
    assert grafana_sync.main(["message-check"], transport=httpx.MockTransport(fake)) == 1
    captured = capsys.readouterr()
    assert "FAIL" in captured.out
    assert "上限" in captured.err


@pytest.mark.usefixtures("grafana_env")
def test_message_check_reports_template_errors(capsys: pytest.CaptureFixture[str]) -> None:
    fake = TemplateTestGrafana(errors=[{"name": "x", "message": "fictional"}])
    assert grafana_sync.main(["message-check"], transport=httpx.MockTransport(fake)) == 1
    assert "模板渲染失败" in capsys.readouterr().err


RECEIVERS = "/apis/notifications.alerting.grafana.app/v1beta1/namespaces/stacks-fictional/receivers"
GOTIFY_INTEGRATION = {
    "uid": "akkiabot-gotify",
    "type": "webhook",
    "version": "v1",
    "disableResolveMessage": False,
    "settings": {"url": "https://gotify.example.invalid/message", "httpMethod": "POST"},
    "secureFields": {"authorization_credentials": True},
}

RECEIVER_ITEMS = [
    {
        "metadata": {"name": "fictional-other"},
        "spec": {"title": "akkiabot-dispatch", "integrations": [{}]},
    },
    {
        "metadata": {"name": "fictional-uid"},
        "spec": {"title": "akkiabot-gotify", "integrations": [GOTIFY_INTEGRATION]},
    },
]


class ReceiverTestGrafana(FakeGrafana):
    """Grafana 13 receiver API: list receivers and answer the test subresource."""

    def __init__(
        self,
        *,
        result: dict[str, Any] | None = None,
        status: int = 200,
        items: list[dict[str, Any]] | None = None,
        fail_path: str | None = None,
    ) -> None:
        super().__init__()
        self.fail_path = fail_path
        self.result = result or {"status": "success", "duration": "120ms"}
        self.status = status
        self.items = RECEIVER_ITEMS if items is None else items

    def __call__(self, request: httpx.Request) -> httpx.Response:
        super().__call__(request)
        if request.url.path == self.fail_path:
            return httpx.Response(400, json={"message": LEAK})
        match request.method, request.url.path:
            case "GET", "/api/frontend/settings":
                return httpx.Response(200, json={"namespace": "stacks-fictional"})
            case "GET", path if path == RECEIVERS:
                return httpx.Response(200, json={"items": self.items})
            case "POST", path if path == f"{RECEIVERS}/fictional-uid/test":
                return httpx.Response(self.status, json=self.result)
        return httpx.Response(404)


@pytest.mark.usefixtures("grafana_env")
@pytest.mark.parametrize("case", list(grafana_sync.DELIVERY_TESTS))
def test_test_notification_uses_the_saved_contact_point(
    capsys: pytest.CaptureFixture[str], case: str
) -> None:
    fake = ReceiverTestGrafana()
    argv = ["test-notification", "--case", case]
    assert grafana_sync.main(argv, transport=httpx.MockTransport(fake)) == 0
    method, path, body = fake.requests[-1]
    assert (method, path) == ("POST", f"{RECEIVERS}/fictional-uid/test")
    # The saved integration as Grafana returned it: uid + secureFields, no token.
    assert body["integration"] == GOTIFY_INTEGRATION
    source = grafana_sync.DELIVERY_TESTS[case]
    if source is None:
        assert body["alert"] == {"labels": {}, "annotations": {}}
    else:
        alert = grafana_sync.message_cases()[source].alerts[0]
        assert body["alert"] == {"labels": alert["labels"], "annotations": alert["annotations"]}
    assert [p for m, p, _ in fake.requests if m == "POST"] == [f"{RECEIVERS}/fictional-uid/test"]
    assert capsys.readouterr().out.strip() == f"{case}: akkiabot-gotify success"


#: Stands in for whatever a downstream reply or Grafana error body may carry.
LEAK = "fictional-leaked-detail https://gotify.example.invalid/message"


@pytest.mark.usefixtures("grafana_env")
@pytest.mark.parametrize(
    "result",
    [
        {"status": "failure", "error": f"unexpected status code 401: {LEAK}"},
        {"status": LEAK, "duration": LEAK},
    ],
)
def test_test_notification_hides_delivery_errors(
    capsys: pytest.CaptureFixture[str], result: dict[str, Any]
) -> None:
    fake = ReceiverTestGrafana(result=result)
    assert grafana_sync.main(["test-notification"], transport=httpx.MockTransport(fake)) == 1
    captured = capsys.readouterr()
    assert "测试通知未送达" in captured.err
    assert "fictional-leaked-detail" not in captured.out + captured.err
    assert "gotify.example.invalid" not in captured.out + captured.err


@pytest.mark.usefixtures("grafana_env")
@pytest.mark.parametrize(
    "failing",
    ["/api/frontend/settings", RECEIVERS, f"{RECEIVERS}/fictional-uid/test"],
)
def test_test_notification_hides_http_error_bodies(
    capsys: pytest.CaptureFixture[str], failing: str
) -> None:
    fake = ReceiverTestGrafana(fail_path=failing)
    assert grafana_sync.main(["test-notification"], transport=httpx.MockTransport(fake)) == 1
    captured = capsys.readouterr()
    assert "HTTP 400" in captured.err
    assert "fictional-leaked-detail" not in captured.out + captured.err
    assert "gotify.example.invalid" not in captured.out + captured.err


@pytest.mark.usefixtures("grafana_env")
def test_test_notification_needs_the_contact_point(capsys: pytest.CaptureFixture[str]) -> None:
    fake = ReceiverTestGrafana(items=[])
    assert grafana_sync.main(["test-notification"], transport=httpx.MockTransport(fake)) == 1
    assert "先执行 notifications" in capsys.readouterr().err
    assert all(m == "GET" for m, _, _ in fake.requests)
