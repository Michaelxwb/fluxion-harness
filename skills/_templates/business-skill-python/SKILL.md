---
name: business-skill-python-template
description: Python 业务 Skill 模板：session-manager 取登录态，requests 调业务接口，交付物写 SKILL_OUTPUT_DIR。
invocation_contract:
  version: 1
  invocation: argv
  schema:
    type: object
    properties:
      company-id:
        type: string
        pattern: "^[0-9]+$"
        description: "客户 ID"
      no-wecom-push:
        type: boolean
        description: "存在型布尔开关：出现为 true，省略为 false"
    required: [company-id]
    additionalProperties: false
---

# Python 业务 Skill 模板

复制整个目录改三处常量即可：`PLATFORM`（平台 key）、`SKILL_NAME`（本 Skill 名）、`EXAMPLE_PATH`（业务接口）。

## 执行方式

模型只调用统一的 `execute`（`target="skill"`）：

```text
execute(target="skill", skill_key="business-skill-python-template", argv=["--company-id", "22921947", "--no-wecom-push"])
```

调用契约与脚本 `argparse` 保持一致：

- `invocation: argv` 只支持长选项（`--company-id value` / `--company-id=value`），位置参数、短选项和未知参数会被拒绝；
- `company-id` 必填，值必须是纯数字（`^[0-9]+$`）；
- `no-wecom-push` 是存在型布尔开关：true 传裸 `--no-wecom-push`，false 省略；**不要**写 `--no-wecom-push=true` / `--no-wecom-push=false`；
- 如改用 stdin，必须把契约改成 `invocation: stdin` 并按 JSON 对象读 `sys.stdin`，不要在一个契约里同时声明两条通道；
- CLI 解析失败（缺必填、非法值、未知参数、位置参数、布尔带值等）也输出统一失败信封并非零退出，不能只在 stderr 打 usage 后直接退出。

脚本从 `session-manager get-state --skill-name <skill>` 读取登录态（单平台/多平台都用这一种；平台集合由 Console 中该 Skill 关联的 `platforms` 决定）。`--platform` 是 agent 工作区/排查工具的单平台入口，不用于 Skill 脚本。

- `platforms.<PLATFORM>.cookies` → `Cookie` 请求头；
- `platforms.<PLATFORM>.requestProfile.baseUrl` → 业务地址；
- `requestProfile.hostHeader` → `Host` 请求头（平台按 vhost 路由，缺了会 404 / 403）；
- `requestProfile.csrf` 声明的 cookie/header 映射 → CSRF 请求头；
- `requestProfile.staticHeaders` → 附加静态头（如 `Timezone`）；
- `requestProfile.referer` → 有则加 `Referer`。

不要在脚本里硬编码 baseUrl、Cookie、Token 或 CSRF 值。

## 目录与输出

- `SKILL_OUTPUT_DIR`：每次执行独立，只放本次要交付的最终产物（报告、图片、表格、数据文件等，格式不限），直接在此生成最终文件，不要先生成再搬运；
- `SKILL_DATA_DIR`：同一 user + Agent 跨执行持久，放状态、缓存、原始响应、过程数据、锁等；同 Agent 正式 Skill 共享，平台 Owner 凭据不得写入；
- 临时文件只写 `/tmp`；Skill 包根只读，不要写包根；不要把过程文件写进输出目录。
- 共享状态文件先写同目录临时文件再 `os.replace` 原子替换；并发读改写按需做版本检查/互斥，具体示例见 `self-skill-creator` 的 `references/skill-output-dir.md`。

## 失败语义与结果边界

真实失败最后一条 stderr 必须是 JSON 错误信封并非零退出：

```json
{"ok":false,"error":{"code":"INVALID_ARGUMENTS","message":"命令行参数不合法：请使用 --company-id <纯数字>","retryable":true}}
```

- `ok` 必须为 `false`；`error.code` 非空稳定；`error.message` 是安全可读文案（不含凭据/令牌/内部地址）；`error.retryable` 必须是布尔值。
- 常见 `code`：参数/CLI 解析失败 `INVALID_ARGUMENTS`；登录态不可用 `PLATFORM_AUTH_REJECTED`；业务请求失败 `PLATFORM_BUSINESS_ERROR`；未分类执行失败 `SKILL_EXECUTION_FAILED`。
- 成功 stdout 只输出一个机器可读 JSON；大结果只输出有界摘要（说明完整内容见附件）并把完整结果写进 `SKILL_OUTPUT_DIR/result.json`。
- 必要交付物（如 `result.json`）写入失败时抛出失败信封并非零退出，**不得先报成功/已交付**。取登录态失败时，CLI 的 stderr 里有 `platform_sessions`，失败文案要从这里读实际失败的平台，不要写死平台名。
- 业务配置/密钥（如包内配置或 `SKILL_DATA_DIR` 独立子目录）可随 Skill 提供，不会按平台凭据被拒绝；不得把平台 Owner 凭据写入包、日志或共享目录。

客户设备查询接入 `customer-devices` 结果契约时，确认无设备后返回 `NO_DEVICES`、`customer_id` 和空的 `devices`。需要选择时返回 `NEEDS_INPUT` 和已获授权的 `candidates`（每项含 `id`、`name`）。两种业务结果均正常退出。查询失败仍按上面的异常协议报告。

## 本地调试

沙箱外没有 `session-manager` 时，把同形状的 state 文件放到 `MUAD_LOCAL_SESSION_STATE` 指向的路径，
脚本会优先使用它；仓库内的 `tools/fake-business-platform/` 可以生成这种 state 并做端到端验证。
