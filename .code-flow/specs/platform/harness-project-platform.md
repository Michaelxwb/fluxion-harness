---
{
  "description": "项目平台与凭据",
  "next_rule": 6
}
---

# harness-project-platform

## Rules

- [RULE-platform-001] ProjectPlatform 只保存实例与寻址配置，认证/Session 由 PlatformAdapter 承担（SPI 无独立 `refresh`，刷新属于 `authenticate` 内部）；凭据明文存于凭据表并由主键引用，`credential_mode` 仅表达选择策略（USER_ONLY/SHARED_ONLY/USER_THEN_SHARED/NONE）；PlatformSession 为可重建 Redis 缓存，键为 `platform_session:{tenant_id:platform_id}:{actor_scope}:{credential_version}:{adapter_key}:{adapter_version}`（`{tenant_id:platform_id}` 是字面 hash tag，session/index/generation/lock 同 slot，保证 4-key Lua 在 Redis Cluster 可执行），索引 `platform_sessions:{tenant_id:platform_id}` 以 Set 清理；更换 adapter_key 必须使旧凭据与会话失效。

- [RULE-001] 执行期 `session-manager list-platforms` 按本次查询范围逐平台检查实际登录态：返回实际 `available`、有效期或失败原因；CLI `available` 不再只表示有凭据配置；Console 内部目录仍只提供候选范围；`get-state`/`refresh` 的交付与失败出口保持。

- [RULE-002] 平台失败的 detail 只进入技术信息；用户可见主句使用固定直白描述（平台登录、凭据缺失、业务错误等），错误码与脱敏平台原文保留供支持排查，不得把平台原文或内部平台 key 当作主文案。

- [RULE-003] Skill 的平台会话范围只由 manifest 声明的 platforms 决定：空声明不获得任何平台会话，调用 session-manager 返回 PLATFORM_ACCESS_UNAVAILABLE；不得通过 legacy/发现接口扩大到未声明平台；list-platforms 只返回声明范围。

- [RULE-004] MSSW HMAC 登录的实际请求路径由平台登录入口确定，签名路径必须在平台配置中明确提供。适配器原样采用该路径计算 HMAC，签名查询参数来自实际请求 URL。

- [RULE-005] 交互式 workspace 省略 platforms 时，宿主仅允许 session-manager list-platforms 根据受信 Run 的租户和用户查询获授权平台的实际会话状态。自动发现的范围只用于本次状态查询。获取或刷新会话须使用显式授权范围，Skill 的平台访问以 manifest 声明为上界。

## Conventions

- **交互式 workspace 的自动查询范围限于状态**。
  - ✅ 省略 `platforms` 运行 `session-manager list-platforms`，只返回当前用户有权查询的平台状态。
  - ❌ 把自动发现的平台范围交给 `get-state`、`refresh` 或空声明 Skill 使用。

- MSSP/MSSW 统一使用 `mss-session` Adapter 标识，显示名为 `mss-session`；平台实例及协议头配置仍分别维护。
  - ✅ 两个平台实例选择同一个 `mss-session` Adapter，Session 按平台实例隔离。
  - ❌ 为 MSSW 单独注册重复 Adapter。

- MSS 登录仅将平台 `login_body` 与用户/共享凭据的 `body` 顶层合并，同名键由凭据 body 覆盖。未显式配置 body 时沿用 MSSClaw 空请求体。凭据顶层只接受 `ak`/`sk`/`headers`/`body`；AK/SK 只用于 HMAC 签名，headers 用于登录请求头，不自动转成 body。非空 body 摘要遵循 MSSClaw 签名规则。JSON 模式不要求 AK/SK。Redis 会话管理协议保持一致。
  - ✅ body 下的自定义嵌套字段实际进入登录请求体，获取 Cookie 后仍通过 Redis acquire 存取和续期。
  - ❌ 只放开输入框，保存或登录仍拒绝自定义字段；或修改请求体却不更新 HMAC body 摘要。

- 用户凭据、共享凭据与用户详情页凭据入口统一使用自由 JSON 对象编辑器，不按 Adapter schema 生成 AK/SK 等固定字段。前端只校验 JSON 语法与对象根类型，原样提交字段及嵌套值；认证协议所需字段由后端 Adapter 校验。编辑新值关闭弹窗后清空；**用户详情页（用户级凭据）点「编辑」按需回显已存明文**（`GET …/credential?include_secret=true`，仅 ADMIN 组、租户取登录账号、响应 `no-store`），共享凭据编辑入口仍不回显。明文不得进入日志、审计与快照。
  - ✅ 用户输入自定义 JSON 对象，经同一编辑器保存用户或共享凭据。
  - ❌ 从 `credential_schema.properties` 生成固定凭据输入栏，或丢弃未识别的 JSON 字段。

- **平台失败原因随错误回传（仅非正常响应）**：HTTP 非 2xx 与响应体 `code != 0` 两类失败时，适配器把 `{"http_status", "business_code", "message"}` 作为 `PlatformAuthError.detail` 经 broker/`session-manager` 交到 Skill（stderr JSON），由模型如实转述；成功路径不产生该字段，网络/超时/响应过大/响应非 JSON 一律不带原文。`message` 只取平台 JSON 的 `msg`/`message`/`error`（文本类响应才退回截断正文）、截断到上限并去控制字符；进入模型前必须擦除本次凭据值（`ak`/`sk`/`headers`）。日志只记 code 与 `http_status`/`business_code`，不记原文。✅ 失败时 Skill stderr 里有 `{"error":{"code":"PLATFORM_AUTH_REJECTED","detail":{…}}}`；❌ 成功也带 detail，或把 headers/cookie/请求体塞进 detail。
- **凭据 HTTP API 的访问、出网与密钥面：**

- **凭据类 HTTP API 仅 ADMIN，且租户取自登录账号**：`credentials_router` 挂在 `admin` 组（`api/router.py` 的组装配，非 ADMIN → `403 FORBIDDEN`），路由内 `TenantId = AccountTenantId`（`api/credentials.py`）——租户/RBAC 口径的权威定义在 `harness-auth.md`（RULE-auth-001 的 Console 身份段），本条只记凭据面的落点。修复前是「已登录即可」× 请求头派生租户，任意已登录账号改一个头即可跨租户读写凭据。
  - ✅ `TenantId = AccountTenantId`；❌ `TenantId = Annotated[str, Depends(get_tenant_id)]`
  - 机检：`tests/console_auth/test_rbac.py`、`tests/console_platform/test_credentials_api.py::test_credentials_tenant_comes_from_account_not_header`
- **删除 user/shared 凭据必须同时清空该平台的 Session 索引**：凭据与 Session 生命周期绑定，只软删凭据行会让旧 Session 继续拿失效凭据出网（`application/credential_service.py` 的两条删除路径都调 `self._sessions.clear_platform(...)`）。
  - ✅ 软删凭据行 → `clear_platform`；❌ 只软删凭据行
  - 机检：`tests/console_platform/test_platform_session_invalidation.py`
- **`POST /{platform_id}/test` 只做连通性探测**：返回 `connectivity` 与 `credential_ref_status`（`ACTIVE`/`MISSING`/`NOT_CHECKED`），不得读取或回显凭据明文（`api/platform_test.py`；`application/platform_test_service.py`）。
  - ❌ 响应体里出现 `credential_json` / token 明文
- **经 SDK EgressBoundary 的出网目标双重校验**：Console 侧 HTTP target 的 host 必须落在平台 `resolver_config.base_url` 或 `adapter_config.allowlist` 内，且 method 限于 `GET/POST/PUT/DELETE/PATCH`（`application/resolve_egress_service.py`）；SDK 侧再经 `EgressBoundary`（host allowlist、禁跳转、`max_bytes`/`timeout_sec` 的默认值由 EgressPolicy 定义，拒绝时请求不发出）（`packages/platform-sdk/src/muad_platform_sdk/egress_boundary.py`）。
  - **拒绝路径必须同时落审计**：`max_bytes` 超限等拒绝分支不仅要抛错（`ResponseTooLargeError`），还必须在抛错**之前**写 `DENY` 审计（`error_code=RESPONSE_TOO_LARGE`）——只抛错不审计属违规（曾真实存在，修复即 `egress_boundary.py::_audit_too_large`，提交 `9dff86a`；用例 `tests/acceptance/dfx/test_dfx_security.py::test_e07_egress_response_over_five_mib_is_rejected_and_audited`）。同一口径适用于所有出网拒绝分支：拒绝即审计，不静默降级。
- **适配器注册表键唯一且带版本**：重复 key 直接抛 `PlatformAdapterAlreadyRegistered`（`packages/platform-sdk/src/muad_platform_sdk/adapter/registry.py`）；`generic-http` 版本 `"1"`，额外注册的 key 版本 `"2"`（`application/platform_adapter_service.py`；`packages/platform-sdk/src/muad_platform_sdk/adapter/generic_http.py`）。更换 adapter_key 时刷新 `adapter_schema_version` 并使旧凭据/Session 失效（`application/platform_service.py`）。
- **密钥不回显、不入审计、不入日志**：凭据保存审计的 `after` 只含 `credential_schema_version`/`status`（`application/credential_service.py`）；platform 快照不含 `auth_secret`（`tests/console_platform/test_platforms_api.py`）；`PlatformSession` 的 token/cookie 字段 `repr=False`（`packages/platform_sdk` 的 `types.py`）。
- **平台认证配置的唯一合法载体是凭据表**：平台级凭据一律走 `shared_credential_ref.credential_json`、用户级走 `user_credential_ref.credential_json`（`credential_mode` 只是选择策略）。`project_platform.auth_secret` 是历史遗留的**休眠列**——模型与迁移里有列（`infrastructure/models/control.py`、`migrations/versions/0004_secret_plaintext_expand.py`），但 `platform_service.create/update` 从不读写、快照不回显、有测试断言响应不含它（`tests/console_platform/test_platforms_api.py`）。**该列不得读取、不得写入**，待迁移剔除；新增代码不得以它为平台密钥载体。
  - ✅ 平台密钥写 `shared_credential_ref`；❌ 往 `project_platform.auth_secret` 写值或从它读值
- 平台 Session 的 Redis 管理器现位于 `packages/platform-sdk/src/muad_platform_sdk/session/redis_manager.py`：空闲 TTL 由会话管理器定义。平台 Skill 执行开始 acquire，命中且有效则原子续期；普通聊天/加载说明不续期，Redis 过期或平台 Cookie 失效则重新认证。账号与平台配置/凭据版本隔离；失效器 generation 阻止正在登录的旧请求重新发布缓存。
  - ✅ 10:00 执行后 12:00 空闲过期，11:30 再执行后延至 13:30；❌ 每次 Skill 强制登录，或配置页访问/聊天自动保活。
  - 运行身份取受信 Run/Task，Skill 声明 `platforms` 并调用 `session-manager get-state` 读取执行期登录态文件，自行发起业务请求。后台快照只冻结平台 key，不存凭据/Session。MSSP/MSSW 共用认证代码、分别缓存，业务公共请求头来自平台配置。✅ 按当前 Skill 名读取执行期文件；❌ 接受调用参数选择其他用户。
  - 机检：`tests/sdk/test_platform_sliding_session.py`（真实 Redis + 测试 HTTP + Skill 子进程）；真实 MSS 平台仍须内部联调。

## Avoid

- 违反上述任一规则的实现必须修复；与此 Spec 冲突的文档以本 Spec 与 `docs/` V1.4 为准。

## Applied Deltas

- {"source":"2026-11-19/platform-session-reporting/platform-session-reporting.md#TASK-006#DELTA-001","op":"add","rule":"RULE-001","payload_sha256":"a0e5256fc543d536227c21a5bddddb3a648568b148733256602aff33c13f8a3a","at":"2026-11-20T06:07:25.510Z"}

- {"source":"2026-11-21/agent-output-and-platform-defaults/agent-output-and-platform-defaults.md#TASK-007#DELTA-004","op":"add","rule":"RULE-002","payload_sha256":"fe6167bd3512b096e6ae6efb23f199433c59b80ccfbe081a2ce8de372e229910","at":"2026-11-21T07:54:54.594Z"}

- {"source":"2026-12-06/audit-remediation/audit-remediation.md#TASK-003#DELTA-001","op":"add","rule":"RULE-003","payload_sha256":"aef219869575d5dc43cb0dc8fedb003b333ecb74ac48a8c74164929f934d3277","at":"2026-12-09T15:44:42.146Z"}

- {"source":"2026-12-11/mssw-login-sign-path/mssw-login-sign-path.md#TASK-001#DELTA-001","op":"add","rule":"RULE-004","payload_sha256":"471ece59f9808d32990365a3dc35d18e67d9401b9d70657d54281849c2afb55e","at":"2026-12-11T16:49:41.322Z"}

- {"source":"2026-12-12/workspace-session-discovery/workspace-session-discovery.md#TASK-001#DELTA-001","op":"add","rule":"RULE-005","payload_sha256":"f4a2f5244926665485bbbc0583d74b1797b1f22272a734abb5cab540408b8823","at":"2026-12-11T16:49:45.483Z"}
