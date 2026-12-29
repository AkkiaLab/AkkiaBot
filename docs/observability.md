# 可观测性：Grafana Alloy、dashboard 与告警

本文说明日志和指标如何从服务器进入 Grafana Cloud，以及版本化的 dashboard、告警规则如何维护和发布。异常走 Sentry、LLM 调用走 Langfuse，见 `docs/architecture.md` §5.5；Sentry 报错 webhook 的签名中继见 `docs/sentry-webhook.md`；部署步骤见 `docs/operations.md`。

## 1. 数据流

```mermaid
flowchart LR
  subgraph host[服务器 · docker compose]
    app[app<br/>stdout JSON 日志<br/>:9464 /metrics · :8000 /readyz]
    others[postgres · redis · cloudflared · migrate]
    alloy[alloy]
    app -. 抓取 /metrics、探测 /readyz .-> alloy
    app -- 容器日志 --> alloy
    others -- 容器日志 --> alloy
  end
  alloy -- remote_write --> prom[(Grafana Cloud<br/>Prometheus)]
  alloy -- push --> loki[(Grafana Cloud<br/>Loki)]
  prom --> grafana[Grafana：dashboard、告警]
  loki --> grafana
```

`deploy/observability/` 下的文件：

| 文件 | 用途 |
| --- | --- |
| `config.alloy` | Alloy 配置。生产、预发布与本地开发共用，环境差异全部来自环境变量。 |
| `dashboards/akkiabot.json` | dashboard（uid `akkiabot-overview`），JSON 是唯一来源。 |
| `alerting/akkiabot.yaml` | 告警规则组 `akkiabot`，Grafana 文件预置格式。 |
| `alerting/env-missing.yaml` | “环境停止上报”规则模板和预期环境列表（`environments`），由同步脚本按环境展开，追加到同一个规则组。 |
| `dev/dashboards.yaml` | 本地 `grafana/otel-lgtm` 的 dashboard provider。 |
| `grafana-sync.env.tpl` | `scripts/grafana_sync.py` 的 1Password 引用（`staging-grafana`）。 |
| `alerting/notifications.yaml` | 签名 webhook 与 Gotify 告警 contact point 及通知路由（`grafana-sync notifications`，§5.1）。 |
| `grafana-notify.env.tpl` | `grafana-sync notifications`、`routes` 的 1Password 引用：指向评估生产规则的 stack（`prod-grafana`），另含 `grafana-webhook`、`prod-alert-gotify`。 |

### 1.1 日志

- Alloy 通过只读挂载的 `/var/run/docker.sock` 发现容器，只采集 `com.docker.compose.project` 等于 `COMPOSE_PROJECT_NAME` 的容器。同一台机器上的生产栈和预发布栈各自有一个 Alloy，互不重复采集。
- 标签只保留低基数字段：`env`、`service`（compose 服务名）、`container`、`level`。
- app 和 migrate 输出的 JSON 日志会被解析，`chat_id`、`user_id`、`update_id`、`trace_id`、`handler`、`logger`、`challenge_id` 写入 Loki 的 structured metadata，不作为标签，避免基数爆炸。查询方式和标签一样：

  ```logql
  {env="staging", service="app"} | chat_id="-1001234567890"
  {env="staging", service="app"} | trace_id="3f2a…"
  {env="staging", service="app"} | challenge_id="6a1f9a52-…"
  {env="staging", service="app", level="error"}
  ```

- 日志内容原样推送，不做脱敏，遵守仓库日志约定：调用方在打日志前自行改写已知密钥（`AGENTS.md`）。

### 1.2 指标

- `prometheus.scrape` 每 30 秒抓取 `app:9464/metrics`（job `akkiabot`），同时用 Alloy 内置的 blackbox exporter 探测 `http://app:8000/readyz`（job `akkiabot-readyz`，指标 `probe_success`）。
- `remote_write` 给所有序列加上外部标签 `env`。
- 业务指标的定义见 `packages/core/src/akkiabot_core/observability/metrics.py`，清单见 `docs/architecture.md` §5.5。其中两组需要额外说明：
  - `akkiabot_captcha_started_total`：入群验证漏斗的起点（新成员被禁言，并收到验证）。
  - `akkiabot_captcha_client_events_total{event,outcome}`、`akkiabot_captcha_client_event_rejects_total{reason}`：Mini App 验证页上报的生命周期事件和被拒绝的上报，见 §1.4。
  - `akkiabot_telegram_poll_total{result}`、`akkiabot_telegram_poll_last_success_timestamp_seconds`：polling 心跳。群里没人说话时 `updates_total` 本来就不会增长，但长轮询每次超时都会返回，所以用心跳判断“bot 是否停止接收 update”比用 update 量更可靠。webhook 模式不安装心跳，时间戳保持 0，告警规则会排除这种情况。

### 1.3 环境变量

`config.alloy` 读取的变量都由 compose 设置：生产和预发布使用 `deploy/compose.yaml`，取值来自 `.env`（`docs/operations.md` §3.1）；本地开发使用 `deploy/compose.dev.yaml`。

| 变量 | 生产 / 预发布 | 本地 |
| --- | --- | --- |
| `AKKIABOT_ENV` | `.env` 的 `AKKIABOT_ENV`（`production` / `staging`） | `dev` |
| `AKKIABOT_COMPOSE_PROJECT` | `COMPOSE_PROJECT_NAME` | `akkiabot-dev` |
| `AKKIABOT_METRICS_TARGET`、`AKKIABOT_READYZ_URL` | `app:9464`、`http://app:8000/readyz` | `127.0.0.1:9464`、`http://127.0.0.1:8000/readyz`（`just serve`） |
| `GRAFANA_CLOUD_*` | `.env`，来自 1Password | 本地 lgtm 的地址，不校验凭据 |

### 1.4 入群验证页面事件

服务端只能看到验证请求本身；“打开了页面但没提交”“Turnstile 卡住”“重新打开页面又提交了一次”需要页面自己报告。Mini App 验证页（`docs/webapp.md`“页面事件上报”）在关键节点调用 `POST /api/v1/captcha/events`，后端写一条日志 `captcha client event` 并计数，不落库。

- 接口只接受固定字段（`extra="forbid"`），`event`、`outcome` 是固定枚举，`client_platform`、`client_version` 按格式校验，其余一律 422，响应体与 OpenAPI 声明一致（`{"error": "invalid_event", "message": …}`），不回显提交的字段值。
- 先校验 initData（签名与 `auth_date` 过期，与验证接口相同）；再按发送者（initData 中的用户）限制查库次数（每人 10 分钟内最多 60 次）；然后要求 challenge 存在且 initData 用户就是被验证成员；最后才扣该 challenge 的额度（10 分钟内最多 40 条）。所以伪造或他人的上报只消耗发送者自己的查库额度，不会占用或耗尽真实验证的额度。计数都在进程内。不符合时分别返回 401 / 429 / 404 / 429，并计入 `captcha_client_event_rejects_total{reason}`。challenge 处于任何状态（通过、超时）都接受，页面在验证完成后被重新打开正是要观察的情况，日志里的 `challenge_status` 记录当时的状态。
- 不记录 Turnstile token 和 initData 原文；日志只带 challenge 所属的 `chat_id`、`user_id`（与其他入群验证日志一致），加上 `challenge_id`、`page_id`、`attempt`、`client_platform`、`client_version`、`init_data_auth_date`（Telegram 签名的打开时间）。
- `captcha_client_events_total` 的 `outcome` 只在 `event="result"` 时有值，其他事件为 `none`。所有 `event`/`outcome` 组合和拒绝原因在进程启动时以 0 导出（原因见 §5）。

验证请求（`POST /api/v1/captcha/verify`）的每条日志也带上 `challenge_id`、`page_id`、`attempt`、`client_platform`、`client_version`，以及服务端计算的 `since_previous_attempt_seconds`（距同一 challenge 上一次验证请求的秒数，进程内记录）；通过 initData 校验之后的结果日志另带 `init_data_auth_date`。判断方法：

| 现象 | 结论 |
| --- | --- |
| 两次请求 `page_id` 相同，`attempt` 递增 | 同一页面内重复提交（例如重试） |
| `page_id` 不同、`init_data_auth_date` 不同 | 成员重新打开了 Mini App 后再次提交 |
| 有 `page_loaded`，没有 `submitted` | 打开后没有完成人机验证；看是否有 `turnstile_error` / `turnstile_expired` / `closed` |

旧版本页面（升级前已打开的）不带这些字段，日志里相应字段缺失，验证照常进行。

## 2. Grafana Cloud 与 1Password

dev、staging 和生产目前写入同一个 Grafana Cloud stack（`staging-grafana` 与 `prod-grafana` 的 `grafana_url` 相同），各用一组凭据，同 Cloudflare 的划分方式一致。dashboard 和告警按 `env` 标签区分环境：同一组规则同时评估 staging 和 production 的序列，所以 production critical 告警也在这个 stack 中产生。将来生产改用独立 stack 时，§3 的 `sync` 和 §5.1 的 `notifications`、`routes` 都要对生产 stack 再执行一次。

1Password vault `AkkiaBot` 中的条目：

| 条目 | 字段 | 用途 |
| --- | --- | --- |
| `staging-grafana` | `grafana_url` | stack 地址，例如 `https://<stack>.grafana.net` |
| | `cloud_token` | Access policy token，scope 为 `metrics:write`、`logs:write`（可以另加 `metrics:read`、`logs:read`，方便排障时查询）。Alloy 用它推送数据。 |
| | `grafana_sa_token` | Grafana 实例内的 service account token，角色为 Admin。`grafana_sync.py` 用它上传 dashboard 和告警。 |
| | `prometheus_url`、`prometheus_user`、`loki_url`、`loki_user` | Alloy 的推送地址和实例 ID。不是密钥，可以用 `grafana_sync.py discover` 查出来再填入。 |
| `prod-grafana` | 同上 | 生产。 |
| `prod-alert-gotify` | `url`、`app_token` | 告警推送用的 Gotify（§5.1）：`url` 是 Gotify 根地址，`app_token` 是专为 AkkiaBot 建的 application 的 token。它只能往这个 application 发消息，删除该 application 即失效。 |

预发布机器上，`deploy/staging/grafana.env.tpl` 会把这些值渲染进 `.env`（`docs/operations.md` §8）。

## 3. 发布 dashboard 与告警

仓库中的文件是唯一来源。修改 JSON 或 YAML 并合并后，执行一次同步。在 Grafana UI 里做的修改会在下次同步时被覆盖。通过 API 上传的告警规则在 UI 中是只读的。

```bash
# 在仓库根目录；需要能读取 AkkiaBot vault 的 1Password CLI
op run --env-file deploy/observability/grafana-sync.env.tpl -- just grafana-sync discover
op run --env-file deploy/observability/grafana-sync.env.tpl -- just grafana-sync sync
```

- `discover` 打印 stack 的 Prometheus 和 Loki 数据源（uid、Alloy 推送地址、实例 ID），不包含任何密钥。
- `sync` 给每条规则加上标签 `akkiabot_rule=<规则 uid>`（通知里不包含 Grafana 内部的规则 uid，webhook 路由和接收方按它识别规则），会把 `env-missing.yaml` 按预期环境展开，与 `akkiabot.yaml` 一起作为规则组上传；`sync` 会创建文件夹 `AkkiaBot`（uid `akkiabot`），覆盖上传 dashboard，并把 dashboard 的数据源变量预选为本 stack 的 `grafanacloud-*-prom`、`grafanacloud-*-logs`；然后整体替换告警规则组 `akkiabot`，同时把规则里的数据源 uid `prometheus` 换成本 stack 的 Prometheus uid。
- 数据源无法自动识别时，用 `--prometheus-uid`、`--loki-uid` 指定。

在 dashboard 里编辑后，想保存回仓库：在 Grafana 中选择 Export → Export as JSON，**不要**勾选 “Export for sharing externally”，覆盖 `dashboards/akkiabot.json`，再执行 `pnpm exec biome format --write deploy/observability/dashboards`。`tests/test_observability_config.py` 会检查面板引用的指标都确实存在、查询都带有 `env="$env"`。

## 4. dashboard

dashboard 名为 **AkkiaBot**，顶部变量依次是数据源、`env`、日志的服务与级别，以及 `chat_id`、`user_id`、`trace_id`、`challenge_id` 和搜索（均为正则，默认 `.*` 表示全部）。

| 区块 | 面板 |
| --- | --- |
| 总览 | 按类型统计的 update 速率；handler 耗时 P50/P95（整体及按 handler）；handler 错误率；`/readyz` 状态；距上次成功轮询的时间；Telegram API 失败次数 |
| 入群验证 | 漏斗：发起 → 通过 / 超时 / 失败（失败指被拒绝的验证尝试，一次验证可能失败多次）；趋势；通过耗时 P50/P95；验证页面漏斗：打开 → 求解 → 提交 → 通过（页面上报，§1.4）；页面事件趋势（含组件报错、重试、关闭）；页面看到的结果与被拒上报 |
| 反垃圾 | 按判定结果和处置统计的判定量；命中率 = spam / (spam + ham)；LLM 耗时 P50/P95；按类型统计的 LLM 错误 |
| 群管理 | ban / warn / mute / delete 的次数和趋势；按命令和结果统计的命令量 |
| 日志 | 按级别统计的日志量，以及日志列表；都受顶部筛选变量控制 |

按 `chat_id` 查一次完整的入群验证：在日志区把 `chat_id` 设为群 ID，时间范围覆盖入群时刻。可以依次看到 `member joined` → `captcha challenge created`（禁言并发出提示）→ 结果：`captcha passed`（Mini App 提交，经 HTTP API），或者 `captcha verification rejected`（附 `reason`；在加载验证之前就被拒绝的请求，例如 Turnstile 失败，也会补查所属的群并打上 `chat_id`），或者 `captcha timed out; member stays muted`。验证 API 和超时任务不是由群消息触发的，所以会额外绑定该验证所属的群 `chat_id` 和成员 `user_id`。成员在私聊中点击深链的 `/start` 属于私聊，`chat_id` 是私聊 ID；要看到这一步，改为按 `user_id` 筛选。

按 challenge 看单次验证的完整链路：从 `captcha challenge created` 日志取 `challenge_id`，填入顶部 `challenge_id` 变量，可以依次看到页面事件 `captcha client event`（`event` 为 `page_loaded` → `turnstile_solved` → `submitted` → `result`，以及 `closed`）和验证请求的结果日志，用 `page_id`、`attempt`、`init_data_auth_date` 区分重复提交和重新打开（§1.4）。

计数器类面板用 `or vector(0)` 兜底，所以没有发生过的事件显示为 0，而不是 No data。比值面板（命中率）和耗时分位数在分母为 0、或者还没有样本时显示 No data，这是正常的。

## 5. 告警

规则组 `akkiabot`，每分钟评估一次。告警通过 `env` 区分环境。

| 规则 | 条件 | 持续 | 无数据时 |
| --- | --- | --- | --- |
| bot 停止接收 update | `time() - telegram_poll_last_success_timestamp_seconds > 120` | 1 分钟（polling 停止后约 3–4 分钟触发，§5.2） | OK（webhook 模式、app 停止时由 `/readyz` 告警覆盖） |
| `/readyz` 失败 | `min(probe_success{job="akkiabot-readyz"}) < 1` | 2 分钟 | **告警**（所有环境都没有数据时） |
| 环境停止上报（每个预期环境一条） | `absent(probe_success{job="akkiabot-readyz", env="<env>"})` | production 2 分钟（加上 5 分钟回溯，约 7 分钟触发）；staging 5 分钟（约 10 分钟触发，容忍短时采集或推送积压）。按环境的值在 `env-missing.yaml` 的 `for_by_env` 中配置 | OK（正常上报时 absent 没有结果） |
| handler 错误率升高 | 最近 5 分钟 `handler_errors_total / handler 调用次数 > 5%` | 1 分钟 | OK |
| LLM 错误或超时持续出现 | 2 小时或 12 小时内错误增量 ≥ 1.5 且错误率 ≥ 50%（调用增量按至少 1 计算），或 15 分钟内错误增量 ≥ 2.5 | 5 分钟，条件消失后保持告警 1 小时 | OK |
| 验证页面人机验证组件持续报错 | 30 分钟内 `captcha_client_events_total{event="turnstile_error"}` 增加 ≥ 3 | 5 分钟 | OK（没有页面上报时不告警） |
| 删除系统消息出现未知失败 | 生产 app 最近 5 分钟至少一条 `failed to delete service message` warning | 1 分钟（日志进入 Loki 后约 1–2 分钟触发） | 无匹配时查询返回 0，状态为 Normal |
| 关联频道查询反复失败 | 生产 app 最近 15 分钟关联频道查询失败 ≥ 3 次 | 2 分钟 | 无匹配时返回 0 |
| 外部频道封禁反复失败 | 生产 app 最近 15 分钟频道封禁最终失败 ≥ 3 次 | 2 分钟 | 无匹配时返回 0 |

两类频道失败分别计数。Loki 按 JSON 的 `message` 和 `method` 区分调用点：自动检查关联频道失败有独立消息，命令查询还须匹配 `getChat`，排除成员查询和举报对象简介读取。封禁只匹配自动处置、管理员命令和举报处理最终失败的 `banChatSenderChat`，不计限流退避日志和普通成员封禁。直接按 API 错误计数器统计会混入简介读取和中间重试，且漏掉命令查询失败。

单次超时不触发，持续超时仍计入。每分钟评估，达到阈值并保持 2 分钟后通知，窗口内次数降至阈值以下就恢复。日志未送达 Loki 时无法统计。仅同步规则即可识别原有自动检查和自动封禁失败，命令和举报路径需应用同时提供上述方法字段。

“LLM 错误或超时持续出现”触发后，先按计数器的 `error` 标签区分超时、API 错误和无法解析的回答。API 错误对应 warning `antispam: llm api error`，结构化输出被端点拒绝时另有 warning `antispam: structured output rejected by the endpoint, using 0/1 answers`，两者带相同的错误字段：

- `error_type`：SDK 异常类名，如 `PermissionDeniedError`、`APITimeoutError`。
- `status_code`：HTTP 状态码。
- `error_code`：上游响应体的 `error.code`，如欠费、封禁或模型无权限的错误码。
- `request_id`：响应头 `x-request-id`，网关没有时取 `x-oneapi-request-id`，用于到上游或网关日志里查同一次请求。
- `error_summary`：固定文案，先按已知错误码（如 `insufficient_quota` → `quota or balance exhausted`），再按状态码（如 403 → `permission denied`、5xx → `upstream server error`），最后按异常类（`connection error`、`request timed out`）生成。

上游的 `error.message` 和响应体不进日志：网关会在其中回显请求内容（消息正文）甚至 API key。`error_code` 只接受 64 个字符以内、`request_id` 只接受 128 个字符以内的标识符（字母、数字和 `_.:-`），且不能含已配置的 API key 或以 `sk-` 等密钥前缀开头，否则记为 `[redacted]`。连接失败和 HTTP 超时没有响应，只有 `error_type` 和 `error_summary`；其他字段只在有值时出现。需要上游原始错误文本时，用 `request_id` 到上游或网关的日志里查。查询示例：

```logql
{env="production", service="app"} | json log_message="message", status_code, error_code, request_id, error_summary
  | log_message="antispam: llm api error"
  | line_format "{{.status_code}} {{.error_code}} {{.request_id}} {{.error_summary}}"
```

Langfuse 中失败的调用以 `ERROR` 级别记录，状态信息是同样字段的单行形式（`PermissionDeniedError status_code=403 error_code=… request_id=…: permission denied`）。

删除系统消息的告警只匹配 JSON 日志的 `message` 字段。预期删除失败和验证码提示删除失败各有独立的日志消息。

传输层失败（请求超时 `TimedOut`，或 PTB 由 `httpx.TransportError` 引发的 `NetworkError`，如连接被拒绝、被重置）记为 warning `service message delete transient failure`，只带异常类名，仍计入 `telegram_api_errors_total{method="deleteMessage"}`，但不触发上表的告警：单次出现无需处理。Telegram 的 HTTP 应答都不属于这一类，包括 5xx、413、没有 `retry_after` 的 429 等 PTB 没有专门异常类、只抛出裸 `NetworkError` 的应答，它们仍记为 `failed to delete service message` 并告警。

覆盖范围与盲区：传输层问题如果同时让 `getUpdates` 持续失败，会由“bot 停止接收 update”发现；如果让没有捕获 Telegram 错误的 handler 失败，并且失败比例超过 5%，会由“handler 错误率升高”发现。删除系统消息的 handler 会吞掉异常，不计入 handler 错误。因此只有 `deleteMessage` 持续传输失败、轮询和其他 handler 正常时，没有任何告警，影响限于系统消息未被删除。目前不为此按 `telegram_api_errors_total` 增量另加阈值规则：单次传输失败无需处理，不应告警；只影响删除接口的持续失败可以通过 `telegram_api_errors_total{method="deleteMessage"}` 和上述日志观察，出现这种模式时再考虑基于该计数器的增量规则。

告警依赖的带标签计数器在进程启动时就以 0 导出：`rate()` / `increase()` 看不到“首次出现就已经是 1”的序列，否则重启后第一次错误会被漏算。`handler_errors_total` 和 `handler_duration_seconds` 的 `handler` 序列在 `track_handler` 装饰（即 handler 注册）时创建，新增 handler 无需另外登记；`antispam_llm_errors_total` 的 `error` 取值来自 `akkiabot_antispam.FAIL_OPEN_ERRORS`（分类器 `FailOpenError` 的全部取值）；`captcha_client_events_total`、`captcha_client_event_rejects_total` 的取值来自事件接口的枚举（`services/captcha_telemetry.py`），由 `CaptchaService` 创建时导出。给告警新增带标签的计数器时，按同样方式从取值的来源预先初始化。

边界：预初始化只保证序列在进程中以 0 创建。若 Alloy（抓取间隔 30 秒）在第一次错误发生前采到 0，且查询窗口内同时包含错误前后的样本，`increase()` / `rate()` 可以识别该增量；这是本改动的保证范围。新进程在第一次被抓取之前就出错时，第一个样本已经大于 0，结果取决于查询窗口内重启前的样本，不作保证：新值小于旧值（计数器重置）时计入；新值大于旧值时只计差值，例如旧值和新值都是 1 时漏算；窗口内没有旧样本（停机时间长于窗口，或全新环境）时也漏算。这些情况用 promtool 单元测试固定在 `deploy/observability/tests/counter-prewarm.test.yaml`，`just promql-test` 运行（需要 docker，使用开发栈同一个 otel-lgtm 镜像中的 promtool）。

为什么需要“环境停止上报”：多个环境共用一个 stack 时，只要还有任一环境在上报，`/readyz 失败` 的查询就有数据，它的 noDataState 不会生效；某个环境的 Alloy 或主机失联后，它的序列只会被当作 MissingSeries 移除，不会告警（[Grafana 官方说明](https://grafana.com/docs/grafana/latest/alerting/guides/missing-data/)）。所以要对每个预期环境单独用 `absent()` 检测。预期环境列在 `alerting/env-missing.yaml` 的 `environments` 中：`staging` 和 `production`。临时指定可以用 `just grafana-sync sync --env staging --env production`。本地 lgtm 不加载这条模板。

akkiabot 告警同时发给签名 webhook（Multica 分派）和 Gotify（转发到 Telegram 告警会话），见 §5.1。其他告警仍走 Grafana Cloud 的默认 notification policy 和 contact point。

### 5.1 签名 webhook 与 Gotify 通知

`grafana-sync notifications` 按 `alerting/notifications.yaml` 写入两个 contact point：签名 webhook（uid `akkiabot-dispatch`，交给 Multica 分派）和 Gotify（uid `akkiabot-gotify`，推送到 Gotify 上专为 AkkiaBot 建的 application，再由 Gotify 的 Telegram 转发插件发到告警会话），并在通知策略树的根下加入自己的子路由；根和其他子路由的内容与顺序保持不变：

| 位置 | 匹配 | receiver | 说明 |
| --- | --- | --- | --- |
| 最前 | `akkiabot_rule =~ akkiabot-.+` | webhook | 每个告警实例单独通知（`group_by: [...]`），`repeat_interval: 24h`，`continue: true` |
| 最后 | 同上，且 `dispatch_only != true`、`drill != true`，并排除其他 `continue` 子路由已匹配的告警 | Gotify | 继承根的分组和间隔 |

部署前提：

- 一个 Grafana Cloud 能通过 https 访问的 Gotify 实例，装有把消息转发到 Telegram 告警会话的插件（例如 [gotify2telegram](https://github.com/anhbh310/gotify2telegram)，它转发该 Gotify 用户下所有 application 的消息）。
- Gotify 及其转发链路不要和 Multica 分派链路部署在同一台主机上，否则那台主机维护或故障时两路通知会一起中断。
- 在 Gotify 上为 AkkiaBot 单独建一个 application，不要复用其他 application 的 token。

- 两条（或多条）路由都带标记匹配 `akkiabot_sync != off`，工具只替换带这个标记的路由，部署者自己的路由（包括按 `akkiabot_rule` 匹配的值班路由）不动。给告警加标签 `akkiabot_sync: "off"` 可让它不进入这些路由。
- 兜底路由为什么这样排：Alertmanager 中只要有子路由匹配，父路由的 receiver 就不再使用。webhook 路由带 `continue`，不影响其他子路由的匹配，但会让原来落到根的告警不再到达根。Gotify 兜底路由只接管这部分告警（原来发给根的默认邮件，邮件不再承担 akkiabot 告警）：它排在其他子路由之后，被不带 `continue` 的子路由匹配的告警到不了它；被带 `continue` 的子路由匹配的告警原本也不会到根，所以按这些子路由的匹配条件取反后排除（取反拆成互不重叠的几条路由，一个告警最多匹配一条）。只给 webhook 接收方用的规则（标签 `dispatch_only: "true"` 或 `drill: "true"`）不发 Gotify。带 `continue` 的子路由若使用旧式 `matchers` 写法，命令会报错退出，不做修改。
- 签名：webhook 使用 Grafana 的 `hmacConfig`，签名头 `X-Grafana-Alerting-Signature` = HMAC-SHA256(`<X-Grafana-Alerting-Timestamp>:<原始 body>`)。接收方应校验签名和时间戳，并按 `fingerprint`、`startsAt`、`status` 对重发去重；载荷中的 `values`、`annotations` 带真实取值，接收方不应原样外传。
- Gotify：普通 webhook contact point，地址为 `<url>/message`，`app_token` 放在 `Authorization: Bearer` 头里，不进 URL（`url` 带查询串、片段或用户信息时命令报错退出）。Gotify 读取 webhook 载荷顶层的 `title` 和 `message`，忽略其他字段。
- 消息长度：`title` 和 `message` 由通知模板 `alerting/gotify-message.tmpl` 生成，`notifications` 会先把它上传为 Grafana 通知模板 `akkiabot-gotify`。gotify2telegram 把 `<日期>\n<title>\n\n<message>` 按 4090 字节切块发送，长通知会被拆成多条 Telegram 消息，切点还可能落在多字节字符中间；Telegram 单条消息最多 4096 字符。模板按字符截断：每个告警的摘要最多 201 个字符，标题最多 91 个，正文最多 886 个，超出部分以“…（已截断）”结尾，完整内容看 Multica 分派或 Grafana。即使全是 4 字节字符，转发文本也不超过一块。告警数量不设上限，标题中的计数始终完整。
- 截断分级：摘要超过 200 个字符时截到 200 个并加“…”（只截摘要，正文末尾没有标记）；整段正文超过 886 个字符时截到 880 个并以“…（已截断）”结尾；标题超过 91 个字符时截到 90 个并加“…”。
- `message-check` 只读：在 Grafana 上用合成告警试渲染仓库里的模板（不保存），每种情况既核对长度（按转发插件的拼接方式计算字节数和 UTF-16 长度），也核对实际触发了哪一级截断：
  - `single alert, long summary`：单个告警、摘要很长 → 只截摘要（摘要以“…”结尾），正文末尾没有“…（已截断）”；
  - `single alert, long alertname`：单个告警、`alertname` 很长 → 标题截断，正文以“…（已截断）”结尾；
  - `50 alerts, 4-byte characters`：50 个告警、4 字节字符 → 摘要和正文都截断；
  - `short alert`：短告警 → 摘要和正文都不截断。

  任一情况超限、截断级别不符或渲染出错时以退出码 1 结束。不需要 Gotify 凭据。
- 配置要求：webhook（`GRAFANA_DISPATCH_WEBHOOK_URL`、`GRAFANA_DISPATCH_HMAC_SECRET`）和 Gotify（`GRAFANA_ALERT_GOTIFY_URL`、`GRAFANA_ALERT_GOTIFY_TOKEN`）四个变量都未设置时命令什么也不改，也不需要 Grafana 地址和 token；只设置了一部分时报错退出，不写入任何内容，避免路由指向不存在的 contact point。地址必须是 https；写入出错时只报告操作和 HTTP 状态，不回显请求内容。
- 策略树写入时带 `X-Disable-Provenance`，Grafana 网页上仍可修改根和其他路由；带 `akkiabot_sync != off` 标记的子路由每次执行都会被替换。contact point 由 API 预置，在网页上只读。

```bash
# 只读：试渲染 Gotify 消息模板，核对转发后的长度
op run --env-file deploy/observability/grafana-notify.env.tpl -- just grafana-sync message-check
op run --env-file deploy/observability/grafana-notify.env.tpl -- just grafana-sync notifications
# 只读回读：按 Grafana 中的策略树和规则，列出每条 akkiabot 规则在各环境下会发到哪些 contact point
op run --env-file deploy/observability/grafana-notify.env.tpl -- just grafana-sync routes
```

测试通知只需要目标 stack 的 Grafana 地址和 token，不要用上面的模板（`op run` 会一并读取 Gotify token 和 webhook HMAC 密钥）。`op run` 会解析环境变量中的 `op://` 引用，所以直接给出这两项：

```bash
# 经已保存的 akkiabot-gotify 发一条测试通知（--case default | long-summary | long-alertname）
GRAFANA_URL=op://AkkiaBot/prod-grafana/grafana_url \
GRAFANA_SA_TOKEN=op://AkkiaBot/prod-grafana/grafana_sa_token \
  op run -- just grafana-sync test-notification --case default
```

- 模板指向评估生产规则的 stack（`prod-grafana`，§2）。在别的 stack 上执行成功不代表生产告警的路由已经改好。
- `routes` 只读，按 Alertmanager 的匹配顺序（含 `continue`、子路由继承 receiver）计算。每条规则用它在 Grafana 中的标签，加上 `alertname`、`grafana_folder` 和要检查的 `env`（默认取 `env-missing.yaml` 的 `environments`，可用 `--env production` 指定）。每条规则应到达 `akkiabot-dispatch` 和 `akkiabot-gotify`（`dispatch_only`/`drill` 规则只要求 webhook），否则标 `MISS`。覆盖以仓库为准：`alerting/akkiabot.yaml` 的规则和该环境的“环境停止上报”规则在 Grafana 中缺少任何一条时，也标 `MISS`（“Grafana 中缺少该规则”），不会因为线上规则少了而静默通过。有 `MISS` 时以退出码 1 结束。修改通知配置后的验收必须包含它对 `production` 的结果。

- `test-notification` 调用 Grafana 13 的 receiver 测试接口 `POST /apis/notifications.alerting.grafana.app/v1beta1/namespaces/<namespace>/receivers/<receiver uid>/test`（`<namespace>` 取 `/api/frontend/settings` 的 `namespace`，Grafana Cloud 为 `stacks-<id>`）。它先从同一路径的 `GET .../receivers` 找到 `akkiabot-gotify`，把其中保存的 integration 原样放进请求体：带 `uid` 和 `secureFields`，Grafana 因此使用已保存的 Gotify token，命令本身只需要 Grafana 地址和 token。contact point 不存在时先执行 `notifications`。验收以 `test-notification` 返回 `success` 为准，视为 Telegram 已收到，无需到告警会话人工核对（维护者于 2026-12-15 确认，AKKIA-383）。返回 `failure` 或 HTTP 错误时以退出码 1 结束。Grafana 的错误字段会带上下游 webhook 的回应，可能含敏感内容，所以命令只输出固定的操作和状态，不输出任何响应原文；失败原因到 Grafana 的 contact point 页面查看。三种 `--case` 的告警内容：
  - `default`：`alert` 的 `labels`、`annotations` 都为空，Grafana 填入自己的默认测试告警；
  - `long-summary`：`message-check` 的 `single alert, long summary` 告警的 `labels`、`annotations`（`summary` 为一千个字符的合成文本）；
  - `long-alertname`：`message-check` 的 `single alert, long alertname` 告警的 `labels`、`annotations`（`alertname` 为一千个字符的合成文本）。
- Grafana 13 起旧的 Alertmanager 兼容测试接口已移除（调用返回 410，不发出任何消息），不要再用。

停用：删除通知策略中带 `akkiabot_sync != off` 标记的子路由，akkiabot 规则回到原来的路由。

#### 启用步骤与验收

1. 在 Gotify 上为 AkkiaBot 建专用 application，把 Gotify 根地址和该 application 的 token 填进 `prod-alert-gotify` 的 `url`、`app_token`。
2. 执行 `grafana-sync message-check`，全部为 `ok`。此步骤验证模板渲染后的截断行为，并检查转发文本能放进一条 Telegram 消息。
3. 执行 `grafana-sync notifications`，再执行 `grafana-sync routes --env production`，确认 production（包括 critical 规则）都到达 `akkiabot-gotify`。
4. 依次执行 `grafana-sync test-notification --case default`、`--case long-summary`、`--case long-alertname`，三种用例均返回 `success` 即通过通知验收（Grafana 的 contact point 页面中，`akkiabot-gotify` 的 Test 按钮仅支持默认用例）。各用例的预期内容如下：
   - `default`：摘要和正文都没有截断标记；
   - `long-summary`（摘要级）：摘要在第 200 个字符后以“…”结束，消息末尾**没有**“…（已截断）”；
   - `long-alertname`（正文级）：标题以“…”结尾，消息末尾是完整的“…（已截断）”。

验证告警（只在预发布环境做）：停掉 redis 制造一次 `/readyz` 失败，大约 3 分钟后 `/readyz 失败` 进入 Firing，然后恢复：

```bash
cd /srv/akkiabot/staging
docker compose stop redis      # /readyz 返回 503，probe_success 变为 0
# Grafana → Alerting → Alert rules → AkkiaBot：/readyz 失败 先 Pending，2 分钟后 Firing
docker compose start redis     # 恢复后规则回到 Normal
```

### 5.2 polling 存活告警

“bot 停止接收 update”只看 polling 心跳，不依赖 app 自己发现故障：进程和 `/readyz` 都正常、但 python-telegram-bot 已经中止了拉取循环（例如收到一次 `InvalidToken` 后不再重试）时，心跳时间戳不再更新，告警照样触发。

- 阈值：python-telegram-bot 的长轮询默认约每 10 秒返回一次，抓取间隔 30 秒，所以健康时 `time() - 心跳` 远低于阈值；取 120 秒是给正常的重启、发布留出余量。规则持续 1 分钟才触发（每分钟评估一次）。
- 触发时间：表达式减去的是最后一次成功 polling 的时间戳，从这一刻起算。只要该样本持续上报、可以查询到，`time() - 心跳` 就会随时间增长：超过 120 秒之后的第一次评估进入 Pending（0–1 分钟内），再过一次评估进入 Firing，合计约 3–4 分钟。抓取间隔只影响最新心跳样本何时可见，不改变这个量级。作为对比，原来的 300 秒 + 2 分钟约需 7–8 分钟，例如一次持续 5 分钟后被重启恢复的中断就不会告警。
- 通知：与其他规则相同，见 §5 末尾和 §5.1（默认 contact point；配置了签名 webhook 时同时发给 webhook）。
- 与 Sentry 的分工：`getUpdates` 的瞬时网络错误（Telegram 返回 5xx、连接失败或断开）由 python-telegram-bot 自动重试，app 只记 warning（`telegram polling failed; retrying`），不再产生 Sentry 事件；这类中断持续下去时由本告警发现（`docs/architecture.md` §5.4）。
- 处置：先看 app 日志中 telegram 相关的错误；拉取循环已中止、进程仍在运行时，重启 app 即可恢复。

演练（只在预发布环境做，且确认没有人在用预发布 bot 做测试）：在 app 容器的网络命名空间里临时丢弃发往 Telegram 的流量，进程、`/readyz` 和指标抓取都不受影响，只有心跳停止更新。用 `DROP` 而不是 `REJECT`：连接超时在 python-telegram-bot 里按 `TimedOut` 静默重试，不会产生 error 日志和 Sentry 事件。

注入前先在本机构建一个带 iptables 的工具镜像，注入和清理都用它，清理时不依赖联网；构建失败就不要注入。

```bash
cd /srv/akkiabot/staging
# 1. 准备：离线可复用的工具镜像（失败则停止，不注入）
printf 'FROM alpine:3\nRUN apk add --no-cache iptables ip6tables\n' | docker build -q -t akkiabot-netdrill - || exit 1
app=$(docker compose ps -q app)
# 按 app 容器内的解析结果取 Telegram Bot API 的地址（经代理或 fake-ip DNS 时不是 Telegram 的公网地址段）
ips=$(docker exec "$app" getent ahosts api.telegram.org | awk '{print $1}' | sort -u | tr '\n' ' ')
[ -n "$ips" ] || exit 1
drill() {  # drill -I 注入 / drill -D 清理；规则留在 app 的网络命名空间里，直到删除或 app 重建
  docker run --rm --net "container:$app" --cap-add NET_ADMIN -e IPS="$ips" -e OP="$1" akkiabot-netdrill sh -c '
    for ip in $IPS; do case $ip in *:*) ip6tables "$OP" OUTPUT -d "$ip" -j DROP;; *) iptables "$OP" OUTPUT -d "$ip" -j DROP;; esac; done'
}
# 2. 注入
drill -I
# Grafana → Alerting → Alert rules → AkkiaBot：bot 停止接收 update（env=staging）约 3–4 分钟后进入 Firing
# 3. 清理，并核对两种地址族都已没有 DROP 规则（两行输出都应为空）
drill -D
docker run --rm --net "container:$app" --cap-add NET_ADMIN akkiabot-netdrill sh -c 'iptables -S OUTPUT | grep DROP; ip6tables -S OUTPUT | grep DROP'
# 4. 心跳在一个长轮询周期内恢复（dashboard“距上次成功轮询的时间”回落），规则回到 Normal
```

演练期间 `/readyz` 保持 200，app 日志没有 error。

## 6. 本地开发

```bash
just dev-observability          # 启动 grafana/otel-lgtm 和 Alloy（profile observability）
just serve                      # 另开一个终端；指标在 127.0.0.1:9464
# 浏览器打开 http://127.0.0.1:3000 → Dashboards → AkkiaBot → AkkiaBot，环境选 dev
just dev-down                   # 连同观测栈一起停止
```

- `lgtm` 是 Grafana、Prometheus、Loki 的一体化镜像。启动时直接挂载并预置仓库里的 dashboard 和告警规则（数据源 uid 就是 `prometheus`、`loki`），修改文件后重启 `lgtm` 即可生效。
- 本地的 Alloy 使用 host 网络，所以可以访问只监听 `127.0.0.1` 的 `just serve`。它只采集 `akkiabot-dev` 这个 compose 项目里的容器日志；`just serve` 的日志在终端里，不会进入本地 Loki。
- 本地 Grafana 匿名登录即为管理员，端口只绑定在 `127.0.0.1`。

## 7. 排障

| 现象 | 排查 |
| --- | --- |
| Grafana 中完全没有数据 | `docker compose logs alloy`。`401`/`403`：token 或实例 ID 错误，或者 token 缺少 `metrics:write`/`logs:write`。`no such host`：推送地址填错。 |
| 有指标、没有日志 | Alloy 日志里出现 `permission denied` 访问 `docker.sock`：宿主机 socket 权限异常；也要确认 `COMPOSE_PROJECT_NAME` 与容器的 compose 项目名一致（`docker inspect <容器> --format '{{index .Config.Labels "com.docker.compose.project"}}'`）。 |
| `env` 变量下拉框为空 | 还没有任何 `up{job="akkiabot"}` 序列：检查 app 的 `OBSERVABILITY_METRICS_ENABLED`，以及 Alloy 能否访问 `app:9464`（两者都在 `telemetry` 网络中）。 |
| `/readyz` 告警但 app 正常 | `docker compose exec app python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/readyz').read())"`，看 `checks` 中是哪一项失败。 |
| 本地看 Alloy 的组件状态 | Alloy UI 只监听容器内的 `127.0.0.1:12345`：`docker compose exec alloy wget -qO- 127.0.0.1:12345/-/ready`。 |
