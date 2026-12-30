---
{
  "description": "密钥归属与脱敏",
  "next_rule": 6
}
---

# harness-secret

## Rules

- [RULE-secret-001] 密钥明文存于各 Owner 表（模型 `control.model_credential.api_key`、Bot `secret`、MCP `auth_secret`、用户/共享凭据 `credential_json`；平台侧只有历史休眠列 `project_platform.auth_secret`，不得读写），跨表以主键引用，不再使用 `secret_ref`/SecretProvider；**平台 Owner 密钥**不得进入日志、`config_audit_log`、Snapshot、LLM Prompt 或 API 响应（对外以 `*_configured` 表达）；仅允许以下受控明文例外：内部 bot 快照（仅带 `X-Internal-Service` 的内部调用可见，匿名/越权必须 403）、`POST /internal/runtime/resolve-definition` 内部门控解析响应（`require_service_identity` 门控，调用方 Worker/Runtime 必须发 `X-Internal-Service`，与 API-08/09 并列）、Console 平台用户凭据编辑弹窗的按需回显（`GET /api/v1/project-platforms/{platform_id}/users/{user_id}/credential?include_secret=true`，ADMIN 组 + 登录租户 + 响应 `no-store`，默认读取/列表/保存/审计仍不回明文）、以及模型凭据 ADMIN 编辑回显（既有 `GET /api/v1/model-credentials/{credential_id}?include_secret=true`，ADMIN 组 + 登录租户 + 响应 `no-store`，列表/默认读取仍只返回 `configured`/`*_configured`，审计/日志不落明文）；Conventions 中旧的『唯一受控例外』『第三条』『第四条』标签口径以本条完整例外清单为准；第三方响应回传前的 Cookie 值擦除按 RULE-003 执行；日志/审计/Snapshot 在全部路径均不得落明文；**Skill 自带业务配置/密钥不在此禁令范围**，允许随 Skill 包、草稿、`SKILL_DATA_DIR` 上传、保存、读取、执行，平台文件链路不因业务密钥拒绝或强制脱敏；平台全局日志/事件/导出仍按既有 `muad_logging.redaction` 脱敏。

- [RULE-001] 平台 Owner 密钥不得进入 CanonicalEvent、`tool_call_audit`、`egress_audit`、`model_invocation_audit`、IM 出站消息；Skill 自带业务配置/密钥允许随 Skill 包、草稿及 `SKILL_DATA_DIR` 上传、保存、读取、执行，不因业务凭据被平台或 `self-skill-review` 按凭据拒绝；平台全局日志/事件/导出仍按既有 redaction 脱敏；验收以 canary 反查的实际表范围为准。

- [RULE-002] 平台失败原因在离开适配器前必须把本次 `ak`/`sk`/`headers` 的具体值替换为 `***`，再进入 Skill stderr 或工具结果；日志只记 code 与状态，不记原文。

- [RULE-secret-002] **外部平台验签因子只放 Secret，不进数据库**：公钥、issuer、audience、salt 等因子来自环境变量 / K8s Secret，不得落 Owner 表、不回显、不写日志，也不进入审计快照；管理员可见的只有平台元数据（是否已配置、`identity_keys`、字段中文名），不含任何因子值。
  - **缺失只影响该通道**：Secret 缺失或损坏时进程仍须启动，仅使该通道的认证返回不可用（503）；不得因一个外部平台未配置而阻断启动或影响其它通道。
  - **配置错误在启动期暴露**：因子能加载但解析失败（如公钥格式错误、`identity_keys` 为空）应在启动期显式报错，而不是等到首个请求才 500。
  - ✅ 因子经 `Secret` 注入、加载进 `repr=False` 的设置对象；对外接口只回 `configured` 与键名。
  - ❌ 把公钥或 salt 写进表、写进快照、写进响应；缺因子时整个服务起不来。

- [RULE-003] 平台失败原因在离开适配器前，除 `ak`/`sk`/`headers` 外还须擦除本次 CSRF token 与登录响应中可取得的 Cookie 值；进入 Skill stderr、工具错误 `platform_sessions`、有界摘要或日志前完成替换，日志只记 code 与状态。

- [RULE-005] Redis 模型控制 key/value 只允许非密控制字段（容量/dispatch 计数、租约状态/owner/资源标识、routing 最小身份、时间戳、UNKNOWN/SETTLED 索引与 tombstone）；API key、token、Cookie、base64 凭据、消息正文与凭据明文/指纹不得进入任何 Redis 控制 key/value、脚本 ARGV、日志或审计摘要；验收以 Redis key 扫描与 secret canary 反查覆盖。

## Conventions

- 所有密钥明文存于各 Owner 表并以主键引用：模型 `control.model_credential.api_key`（逻辑模型 `model_definition` 只保留 `provider_key`，经 `model_deployment` 复合 FK 引用同租户凭据；旧 `model_definition.api_key`/`base_url` 已由 0027 物理删除）、Bot `bot_account.secret`、MCP `mcp_server.auth_secret`、用户/共享凭据 `user_credential_ref.credential_json` / `shared_credential_ref.credential_json`。**平台侧例外**：`project_platform.auth_secret` 是历史遗留的**休眠列**——模型与迁移里确有该列，但 `platform_service.create/update` 从不读写、平台快照不回显、`tests/console_platform/test_platforms_api.py` 断言响应不含它。平台凭据一律走用户/共享凭据表；该列**不得读写，待迁移剔除**。与 `harness-project-platform` 的同名条目对称（两处必须一起改）。
- 不再有 SecretRef/SecretProvider；跨表引用只使用主键（model_id/bot_account_id/mcp_server_id/platform_id/user_id）。
- 脱敏边界不变：**平台 Owner 密钥**不得进入日志、`config_audit_log`、RuntimeSnapshot、LLM Prompt、IM 消息与 API 响应（对外只回 `*_configured`）；Skill 自带业务配置/密钥允许随 Skill 包、草稿及 `SKILL_DATA_DIR` 原样上传/保存/读取/执行，平台不因业务密钥拒绝或强制脱敏；全局日志/事件/导出仍按既有 `muad_logging.redaction` 脱敏。
- **禁止面比上述更宽**：**平台 Owner 密钥**不得进入 CanonicalEvent、`tool_call_audit`、`egress_audit`、`model_invocation_audit`、IM 出站消息；Skill 自带业务配置/密钥允许随 Skill 包、草稿及 `SKILL_DATA_DIR` 上传、保存、读取、执行，不因业务凭据被平台或 `self-skill-review` 按凭据拒绝；平台全局日志/事件/导出仍按既有 redaction 脱敏。**验收覆盖面以 canary 反查的实际范围为准，勿高估**：`tests/acceptance/im_gateway/test_secrets_and_readiness.py` 的 canary 清单恰为 `runtime.runtime_snapshot` / `runtime.egress_audit` / `runtime.tool_call_audit` / `runtime.model_invocation_audit` 四张表（另加 IM 出站文本与 bot 快照两侧），**不含** `runtime.canonical_event`、`control.config_audit_log`。因此「不得进入」是约定，其中一部分**未被机检**——新增落库面时必须自查，不要因为「canary 全绿」就认为已覆盖。
- **唯一受控例外**：内部 bot 快照按最小凭据边界携带 secret，且仅对带 `X-Internal-Service` 的内部调用可见；匿名/越权访问必须 `403 FORBIDDEN`（同上用例断言 canary 存在与不存在两侧）。除该例外，任何"为了联调/调试带上密钥"的做法都属违规。
- **第三条明文出口（受控例外，与 API-08/09 并列）**：`POST /internal/runtime/resolve-definition` 的响应含模型明文 `api_key`，这是**有意契约**（`tests/console_internal/test_resolve_definition_api.py` 断言该字段必在响应里），故只能门控、不能删字段。Console 的内部解析端点统一由 `require_service_identity` 门控（`internal_runtime` 的 `resolve-definition`/`admission-materials`/`resolve-model`/`resolve-credentials`/`resolve-egress-access`，以及 `internal_platform_settings`；2026-09-28 补齐），调用方 Worker/Runtime 必须发 `X-Internal-Service`。
  - ✅ 端点带 `require_service_identity` + 调用方带 `X-Internal-Service` 头。
  - ❌ 裸端点（修复前状态）：无门控却回明文密钥 ⇒ 任意可达该端口的调用方都能取走模型密钥。
- **第三方原文回传前必须擦除本次凭据值**：平台失败原因（HTTP 非 2xx / 业务 `code != 0`）会经 `PlatformAuthError.detail.message` 进入 Skill stderr 与工具结果（模型可见、可落 canonical/审计）。适配器在离开通道前必须把本次 `ak`/`sk`/`headers` 的具体值替换成 `***`；日志仍只记 code 与状态，不记原文。✅ `message` 里凭据值已变 `***`；❌ 平台回显的 sk 原样进模型/日志/审计。
- **第四条明文出口（受控例外：Console 凭据编辑回显）**：`GET /api/v1/project-platforms/{platform_id}/users/{user_id}/credential?include_secret=true` 在 **ADMIN 组**（非 ADMIN → 403）、租户取登录账号（`AccountTenantId`）、响应 `no-store` 的前提下返回明文 `credential_json`，只服务用户详情页的凭据编辑弹窗。默认读接口（不带该参数）、列表、保存响应与审计、平台连通性探测一律仍只回 `configured`/状态。
  - ✅ 仅带 `include_secret=true` 的 ADMIN 读取回明文，关闭弹窗即清空；❌ 默认读接口回明文，或明文进入日志/审计/Snapshot。
  - 机检：`tests/console_platform/test_credentials_api.py`（默认不回明文 + `include_secret` 才回 + 保存响应/审计不含明文）、`tests/frontend/test_user_credential_tab_contract.py`（编辑时预填、列表不渲染明文）。
- **敏感键清单三处独立维护，无单一来源**：`packages/api-kit/src/muad_api/audit.py`（`SENSITIVE_KEY_MARKERS`，9 键 password/secret/token/api_key/credential/authorization/cookie/muad_chat_session/muad_chat_csrf）、`packages/logging-kit/src/muad_logging/redaction.py`（更宽，另含 `set-cookie`/`id_token`/`passwd`/`private_key`，两枚 CHAT Cookie 名写作 `muad[_-]?chat[_-]?session|muad[_-]?chat[_-]?csrf`）、`apps/agent-runtime/src/muad_agent_runtime/infrastructure/audit_writer.py`（与 api-kit 同 9 键）。新增敏感键必须三处同改。
  - ✅ 一处新增 → 另两处同步补齐。
  - ❌ 只加 api-kit → 日志与 runtime 三张审计表两侧漏脱敏。
  - 实例（2026-10-18 TASK-045）：`Cookie: muad_chat_session=…; muad_chat_csrf=…` 的 `cookie` 前缀键只吃掉第一对，第二对按名字入清单后才被遮蔽/丢键；canary 反查在 `control.config_audit_log` 里真的抓到过 `muad_chat_session` 的会话原文。
- **两类脱敏语义不同，断言不可混用**：审计侧是**丢弃键**（`packages/api-kit/src/muad_api/audit.py` 的 `sanitize_audit_payload` 直接过滤掉键，故敏感键在 before/after 里**整个消失**；`tests/acceptance/test_secret_consumers.py` 断言 `sanitize_audit_payload({"api_key": ..., "secret": ..., "name": "ok"}) == {"name": "ok"}`）；日志侧是**值置换 `***`**（`packages/logging-kit/src/muad_logging/redaction.py` 的 `REDACTED = "***"`）。
  - ❌ 按 `***` 语义写审计断言：键已被丢弃，永远匹配不到该字面量。
- **`*_configured` 命名有一处例外**：用户凭据读接口回的是 `"configured": True` + `credential_schema_version`/`status`/`last_verified_at`（`apps/console-platform/backend/src/muad_console_platform/application/credential_service.py` 的 `_user_credential_payload`），字段名不是 `*_configured`。该例外只表达「已配置」这一事实，仍不得回明文。

✅ 正确：

```python
credential = ModelCredential(key="gpt-4o", provider_key=..., base_url=..., api_key=payload.api_key)  # 明文列
```

```python
bot = BotAccount(tenant_id=..., bot_id=..., secret=payload.secret, agent_id=agent_id)  # 明文列
```

❌ 错误：

```python
logger.info("model created api_key=%s", payload.api_key)               # 进入日志
await session.execute(audit_insert, {"after": {"api_key": ...}})      # 进入审计
return {"api_key": model.api_key}                                     # 出现在 API 响应
```

- 运行时凭据解析走内部 API-09（`POST /internal/runtime/resolve-credentials`）：按冻结引用（`deployment_id`/`credential_id`/`expected_revision` 三个同生同灭；缺省时按模型级首个可用成员作过渡解析）实时读取 Owner 表当前密钥，仅在执行内存使用；模型密钥清空明确 `CREDENTIAL_MISSING`，资源移除明确 `COMMON_NOT_FOUND`，禁止退回环境变量。MCP 鉴权可选，未配置时返回 `auth_secret: null`，客户端不发送 Authorization；已配置时读取当前值，轮换即时生效。新 Run 与 resume/重试均按运行流程实时解析。
  - ✅ 无鉴权 MCP 的 Owner 行存在且 `auth_secret=None` 时正常返回；❌ 把可选 MCP 凭据缺失当成模型密钥缺失。
  - 机检：`tests/console_internal/test_runtime_credentials.py::test_runtime_credentials_support_mcp_without_auth`。
- **Redis 凭据在 Secret、拓扑在 ConfigMap**：`REDIS_URL` 只承载密码 + 一个 seed，集群只支持 db 0，使用方 Secret 的值必须一致；`REDIS_MODE`/`REDIS_CLUSTER_SEEDS` 属于非敏感拓扑，放 ConfigMap。集群客户端会连接 `CLUSTER SLOTS` 通告的全部 master，部署前必须放行所有通告地址；预检在能访问这些地址的运维机执行，不打进镜像。✅ ConfigMap 变更后显式重启工作负载；❌ 把 seeds 或完整 DSN 写进 ConfigMap/镜像。

✅ 内存凭据（轮换后 resume 用新值）：

```python
data = await credentials_client.resolve_credentials(tenant_id=t, payload={"execution_ref": {"type": "RUN", "id": run_id}, "model_id": model_id, "mcp_server_ids": ids})
api_key = data["model"]["api_key"]           # 只在内存，不落 Snapshot/日志/审计
```

❌ 环境变量兜底（设计明确禁止）：

```python
api_key = model.api_key or os.environ.get("MODEL_API_KEY")   # 密钥清空时应 CREDENTIAL_MISSING
```

## Avoid

- 违反上述任一规则的实现必须修复；与此 Spec 冲突的文档以本 Spec 与 `docs/` V1.4 为准。

## Applied Deltas

- {"source":"2026-11-18/spec-rule-promotion/spec-rule-promotion.md#TASK-002#DELTA-001","op":"add","rule":"RULE-001","payload_sha256":"90929baf37c38af503d5d933c6cdc284719895384ad3d0a87b6fc8f431d83e34","at":"2026-11-18T14:06:44.263Z"}

- {"source":"2026-11-18/spec-rule-promotion/spec-rule-promotion.md#TASK-002#DELTA-002","op":"add","rule":"RULE-002","payload_sha256":"0dc4d1cfe9328f378c5de37fc135a6a7ea765d4aa5857b764356ba619911b353","at":"2026-11-18T14:06:44.263Z"}

- {"source":"2026-11-19/platform-session-reporting/platform-session-reporting.md#TASK-006#DELTA-002","op":"add","rule":"RULE-003","payload_sha256":"5e35118e452ff87b44dbd428e0bab256d040be1ddc5517c350c2ae018f45e45e","at":"2026-11-20T06:07:25.510Z"}

- {"source":"2026-11-13/mssw-external-im-channel/mssw-external-im-channel.md#TASK-002#DELTA-003","op":"add","rule":"RULE-004","payload_sha256":"2dabb8ade23a6f532a05ba38fb2aba0624b5f6b83c298a009583078a02a8df9e","at":"2026-11-24T03:55:12.843Z"}

- {"source":"2026-12-09/spec-cleanup/spec-cleanup.md#TASK-001#DELTA-004","op":"remove","rule":"RULE-004","payload_sha256":"c0cf16381f8ff5c64ec139e2cfda6fddb9b2bc80f9b9e8e71bbd6057b4865730","at":"2026-12-09T16:00:36.491Z"}

- {"source":"2026-12-16/runtime-pg-io-reduction/runtime-pg-io-reduction.md#TASK-002#DELTA-002","op":"add","rule":"RULE-005","payload_sha256":"261612bbe6b650e982c56e662d9a71f73f11b512ec1f55f27c89e9499ee86fbc","at":"2026-12-18T17:59:03.847Z"}

- {"source":"2026-12-21/agent-run-efficiency/agent-run-efficiency.md#TASK-009#DELTA-001","op":"update","rule":"RULE-secret-001","payload_sha256":"cbfa45a3bc85030a1fa3273c9bd0560e1fb2f29139f522e0fb3a077f68016960","at":"2026-12-23T12:56:55.550Z"}

- {"source":"2026-12-21/agent-run-efficiency/agent-run-efficiency.md#TASK-009#DELTA-002","op":"update","rule":"RULE-001","payload_sha256":"2931b2a82b6115e91887de860207c57732dd19c9200c0300e15b4fecec9b71c0","at":"2026-12-23T12:56:55.551Z"}

- {"source":"2026-12-23/agent-run-effectiveness/agent-run-effectiveness.md#TASK-005#DELTA-001","op":"update","rule":"RULE-secret-001","payload_sha256":"26ce908e644bfc17e11c3654b4381d5811d770cf865fbcaac5812b1306f518ee","at":"2026-12-26T13:49:28.843Z"}
