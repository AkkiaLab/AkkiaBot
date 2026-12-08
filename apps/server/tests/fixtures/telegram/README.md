# Telegram 契约夹具

这里存放 Bot API 原始 JSON：`updates/` 里是 update，`errors/` 里是错误响应。`apps/server/tests/test_telegram_contract.py` 把它们直接交给 python-telegram-bot（PTB）解析，再交给真实的 handler 处理，用来验证两件事：

- PTB 能解析 Telegram 实际下发的 update 形态，handler 对入群、解除禁言、解封、管理员禁言等变化的判定符合预期；
- 代码里按 Telegram 错误文案判定“预期失败”的逻辑（`expected_delete_failure`、`message_not_modified`、`translate_errors`），对这些文案仍然得到预期的异常类型和原因。

其余测试用 `akkiabot_server.testing.UpdateFactory` 合成 update，覆盖业务分支。本目录只负责把 Telegram 的真实形态固定下来。

## 文件格式

每个文件都是一个 JSON 对象：

| 字段 | 说明 |
| --- | --- |
| `source` | 来源分级，见下一节：`observed` 或 `documented` |
| `reference` | 对应的 Bot API 文档链接 |
| `note` | 场景说明；`observed` 要写明哪一部分是实际观测到的 |
| `payload` | （update）原始 update，含 `update_id` |
| `unparsed_fields` | （update）PTB 不认识、会放进 `api_kwargs` 的字段路径，例如 Telegram 仍在发送的旧字段 `new_chat_participant`。测试要求实际结果与这里完全一致：不一致说明 PTB 对这些夹具字段的映射变了（固定夹具观测不到 Telegram 线上新增的字段） |
| `method`、`status`、`body` | （错误）调用的方法、HTTP 状态码和原始响应体 |

测试中的 `UPDATE_KINDS`、`ERRORS` 两张表写明每个夹具的期望结果。新增夹具必须同时在表里登记，否则 `test_every_fixture_has_an_expectation` 会失败。

## 来源分级

- **`observed`**：关键内容在本 bot 自己的运行日志中实际出现过。日志只保存 PTB 规范化后的错误文本（去掉 `Bad Request: ` 前缀、首字母大写），所以原始 `description` 按 PTB 的规则还原，响应外层结构按文档构造。`note` 写明哪一部分来自观测。
- **`documented`**：按 Bot API 文档和社区常见的报错文案构造，没有经过真实录制。

目前没有整条 update 的真实录制，所有 update 夹具都是 `documented`。拿到真实样本后按下文的脱敏规则替换，并把 `source` 改为 `observed`。

## 脱敏规则

夹具会提交到公开仓库，不得包含任何真实运行标识：

- 只用固定的占位 id：用户 `10001`、`10002`，bot 用 `akkiabot_server.testing.BOT_ID`（`100000`），群 `-1001000000001`，入群申请的私聊 `user_chat_id` 用 `20001`（故意与申请人 id 不同，能发现误用 `from.id` 的代码）。`test_fixture_metadata_and_sanitising` 会检查所有 `id`、`chat_id`、`user_chat_id` 都在这组占位值里。
- 名字用 `Alice`、`Bob` 这类明显虚构的值；用户名只能是测试 bot 的 `akkiabot_test_bot`；群标题用 `Fixture Group`。
- 限流等待时长等数值、邀请链接、`file_id`、消息正文等一律换成虚构占位值（如 `https://t.me/+fixtureInviteLink...`），日期统一用固定时间戳。
- 不写 token、会话、密钥这类凭据形字符串（规则见仓库根目录 `AGENTS.md` 的“密钥与配置”）。
- 真实录制的原始数据不提交，只提交脱敏后的结果；`note` 只写来源类型（例如“生产日志中的错误文案”），不写时间、群、用户、条数等运行信息。

## 何时更新

改动以下代码时，同时新增或更新夹具和期望表：

- handler 依赖的 update 字段或判定（`bot/captcha.py` 的入群、解除禁言、解封判定，`bot/handlers/` 下的系统消息、入群申请、bot 自身成员变化、反垃圾读取的自定义表情 entity）；
- 按 Telegram 错误文案判定预期失败的逻辑（`bot/handlers/group.py` 的 `_EXPECTED_*` 表、`bot/commands/config.py` 的 `message_not_modified`、`bot/moderation_api.py` 的错误转换）；
- 升级 python-telegram-bot 的主版本或次版本：新版本可能把 Bot API 新增的字段设为必填（例如 `ChatMemberRestricted` 的 `can_edit_tag`、`can_react_to_messages`），这时要按新文档补全夹具，并核对 Telegram 实际是否已经下发这些字段。

## 已知缺口

- 没有整条 update 的真实录制。`chat_member` 的字段组合、`new_chat_members` 与 `chat_member` 的先后顺序、`invite_link` 被截断的具体形式，都按文档构造。
- 错误文案中，只有 `message can't be deleted`、`message to delete not found` 在日志中观测到，429 响应只观测到带有 `retry_after` 字段（等待时长与文案为虚构值）；其余文案（`not enough rights ...`、`bot was kicked ...`、`bot is not a member ...`、`bot was blocked by the user`、`message is not modified ...`）是构造值。
- Telegram 测试环境的 Bot API 是否与生产同步下发新字段，没有验证。
