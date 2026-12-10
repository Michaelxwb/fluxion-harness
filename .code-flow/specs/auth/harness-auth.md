---
{
  "description": "认证、会话、RBAC 与 CHAT",
  "next_rule": 6
}
---

# harness-auth

## Rules

- [RULE-auth-001] 授权为三层关系：User→Agent（AgentAccessGrant）、Agent→Skill/MCP（Binding）、SELECTED 资源再叠加 SkillUserGrant/McpUserGrant；Effective Capability 公式必须含 `is_deleted=false` 与资源/Agent `enabled`；绑定无启停开关、授权无到期时间；不建三元授权、不做 MCP Tool 级授权；未授权资源不得进入 Prompt/ToolRegistry/Skill Catalog。

- [RULE-auth-002] **外部断言按固定五步链校验**：① 验签（算法白名单，拒绝 `none` 等非预期算法）→ ② AES 因子以「加密期望值 + 密文比对」校验 `aud`/`iss`（不解密 padding 非标准的密文）→ ③ claim 策略（最大会话年龄等，兜底 `exp` 不可信的情形）→ ④ 按平台配置的 `identity_keys` 提取身份字段（全部必填、集合完全一致、值非空）并计算 `identity_hash` → ⑤ 按 `(tenant, platform_key, identity_hash)` 查外部身份与入口授权。任一步失败即 fail-closed。
  - **未绑定不得伪造主体**：验签通过但查无外部身份时返回可空主体 + `reason=UNBOUND`，绝不虚构 `platform_user`。
  - **身份命中不等于可访问**：身份存在但当前入口无授权时，主体照常返回、`allowed=false` + `reason=NO_ENTRY_GRANT`。两者必须可区分，不得都报成未绑定。
  - ✅ 五步顺序执行、失败即拒；`UNBOUND` / `NO_ENTRY_GRANT` / `USER_DISABLED` / `NO_AGENT_GRANT` 各有独立 reason。
  - ❌ 跳过算法白名单；用解码而非密文比对校验 `aud`/`iss`；身份查无就临时建档；把「无入口授权」报成 `UNBOUND`。

- [RULE-auth-003] **外部断言缓存必须分层：凭证层以断言完整哈希为键，权限层复用既有 `perm:` 失效链路**：凭证层可缓存验签结论（命中即跳过五步链），安全性来自「键是断言原文的 SHA-256」——任何改动都会 miss 并回源完整校验；权限层（Agent 与入口授权）**不得**与凭证同键，必须走既有 `perm:<user_id>` 层，使撤销授权/停用用户或 Agent/删除身份等变更**即时生效**。凭证项必须自带绝对到期（首次校验时按 claim 策略算出，续期不得延长），续期只重置闲置窗口。不得以用户 ID、身份字段等可预测值作凭证键。凭证键必须含**平台标识**（置于租户 hash tag 之后，不得放在之前而打散同租户槽位），使反向索引可按平台区分，避免解绑某平台身份时连带清除其它平台凭证；权限层键不加平台段（跨平台共用）。凭证反向索引必须可回收，不得无界增长。Redis 不可用时回源完整校验，不得因「缓存读不到」而放行。凭证层与权限层**只能由 Console 写入**（验签与授权解析的唯一权威），网关只读与续期；缺失任一层的生产者会让读取端永远回源，等同于没有缓存。
    - ✅ 凭证命中跳过验签但仍读权限层；撤权后权限层失效即回源 PG；`touch` 后 TTL = `min(闲置窗口, expires_at - now)`，闲置窗口取既有缓存 TTL 配置，不新增同名键。
  - ❌ 把授权快照塞进凭证缓存（撤权将延迟到 TTL 到期）；用 `platform_user_id` 或身份字段做凭证键；凭证键缺平台段；把平台段放到租户 hash tag 之前；`touch` 越过 `expires_at`；Redis 失败时按「无缓存即可信」放行；外部断言凭证与 WebChat 会话键混用。

- [RULE-004] 外部断言认证按固定五步链校验：验签（算法白名单）→ AES 因子加密期望值比对 → claim 策略（最大会话年龄等）→ 按平台配置的 identity_keys 提取身份字段并计算 identity_hash → 按 (tenant, platform_key, identity_hash) 查外部身份。验签通过但无身份记录时返回可空主体（allowed=false + reason），不得伪造 platform_user 身份继续处理。

- [RULE-005] Console 的 `/internal/channel/*` 与其他 `/internal/*` 业务路由一样必须挂服务身份门控；`require_service_identity` 必须使用常量时间比较，缺失/空 token 与空 expected 一律拒绝。

## Conventions

- **Hook 改写后的参数必须重新校验和授权**：默认 Runner 使用 `tools/pipeline.py`，原参数 schema → PRE_TOOL_USE → 最终参数 schema → 冻结能力策略 → handler；Runtime 再在 Run 行锁内核对冻结 Skill 与主体并预留 operation 容量。DENY/ERROR 由同一审计端口记录最终参数 hash；tenant/actor/run/snapshot 不进入工具顶层 schema。✅ 改写 skill_key 后重新查本 Run 冻结能力；❌ 沿用改写前的授权结论，或绕过默认 pipeline 直接调用 handler。

Console 身份、会话与凭据管理（每条末附机器检查）：

- **仅两级角色，管理面路由必须挂 `admin` 组**：角色只有 `ADMIN`/`BUILDER`（`infrastructure/models/auth.py` 的角色常量），创建账号按 `ROLES` 白名单校验（`application/auth_service.py`）。`admin` 组（`require_admin`，非 ADMIN → `403 FORBIDDEN`）承载账号、用户、凭据、模型凭据/额度组、平台设置写与历史；配置读取与业务面挂 `authenticated`；取件端点不在两组内，由令牌二选一鉴权（`api/router.py` 的组装配）。凭据管理的 ADMIN 门控是**前端隐藏 + 后端 403 兜底**的双层要求，缺一不可。
  - ✅ `admin.include_router(credentials_router)`
  - ❌ 把 `credentials_router` 挂回 `authenticated`（越权修复前状态：任意已登录账号可读写凭据）
  - 机检：`tests/console_auth/test_rbac.py::test_builder_cannot_access_credentials_routes`
- **授权维护只允许 ADMIN**：Agent 用户授权 POST/DELETE 使用 `AdminAccount`；MCP 范围变更只经 `/user-scope` 管理员端点，普通编辑 DTO 不接受 `user_scope`，BUILDER 注册也不能声明 `ALL`。前端对 BUILDER 隐藏授权维护控件，读取列表仍走原接口。
  - ✅ 普通 MCP 编辑只改配置，ADMIN 在专用接口改范围；❌ 在普通编辑 DTO 加回 `user_scope` 绕过管理员门控。
  - 机检：`tests/console_auth/test_review_regressions.py`。
- **租户是主体属性，不是请求属性**（2026-09-28 全量收敛）：用户态/管理态路由的租户**只能**取自登录账号——`deps.TenantId` 的默认实现就是 `AccountTenantId`（`account.tenant_id`）。请求头 `X-Tenant-Id` 由中间件写入 contextvar（`packages/api-kit/src/muad_api/middleware.py` 的上下文中间件），**可被客户端任意改写**，故只允许显式 opt-in 的内部服务路由（`/internal/*`，另有服务身份门控）与公开登录（`/auth/login` 没有会话可依，只能按租户定位账号）——内部模块用 `HeaderTenantId`；登录端点直接读请求头，不复用该依赖。`get_tenant_id` 已从 deps 删除，残留调用会 import 失败而非静默降级。
  - 现状：业务/配置路由（accounts、agents、audits、auth 已认证端点、credentials、mcp_servers、model_resources、models、overview、platform_settings、platform_test、platforms、runs、schedules、skills、tasks、users）一律 `AccountTenantId`；`internal_runtime` / `internal_channel` / `internal_artifacts` / `internal_platform_settings` 四个内部模块用 `HeaderTenantId`；`platform_adapters` 不携带租户。
  - ✅ `TenantId = AccountTenantId`（默认即安全）；内部/公开入口显式取请求头租户
  - ❌ 已认证路由上用 `HeaderTenantId`：各 service 的 `row.tenant_id != tenant_id` 只校验「这行属不属于你**要**的租户」，拦不住「你要的租户是不是**你的**」——伪造头即可读写他租户数据
  - 机检：`tests/console_auth/test_rbac.py::test_authenticated_tenant_comes_from_account_not_header`（带伪造头时列表仍须含本账号租户的数据）
  - 机检：`tests/console_platform/test_credentials_api.py::test_credentials_tenant_comes_from_account_not_header`
- **CSRF 双提交 + Cookie 属性**：非安全方法（`GET/HEAD/OPTIONS/TRACE` 之外）必须比对 `muad_csrf` Cookie 与 `X-CSRF-Token` 头（`hmac.compare_digest`，失败 `403`）；会话 Cookie `muad_session` 为 `httponly`、CSRF Cookie 必须可读、两者 `samesite=strict`、`secure` 仅非 dev 打开。`authenticated` 与 `admin` 两组都挂 `require_csrf`（`api/security.py` 的常量、`set_auth_cookies` 与 `require_csrf`；写 Cookie 见 `api/auth.py`）。
- **会话唯一权威源是 PG `control.console_session`**：令牌只存 `sha256` 摘要、库里无明文列；登录按当前平台设置 `auth.session_ttl_hours`（默认值由设置定义）签发，**滑动阈值是派生值**——本会话签发窗口（`expires_at - issued_at`）的一半，剩余低于一半时续期到 `now + 当前平台 TTL`；登出置 `revoked_at` 且幂等（重复登出不报错）。无状态 JWT 会绕过吊销与滑动续期，禁止引入（`application/auth_service.py` 的 `resolve_session`；`infrastructure/models/auth.py`）。
  - ✅ 库里只有 sha256 摘要；❌ 存明文或改用无状态 JWT
  - 机检：`tests/console_auth/test_login.py`（会话摘要）
- **续期窗口与浏览器 Cookie 同步**：续期同时重置 `issued_at=now`、`expires_at=now+当前 TTL`，普通 JSON 与文件响应均刷新两枚原值 Cookie 的 `Max-Age`。同一请求只校验一次会话，角色检查复用主体与续期结果；Bearer 认证不写 Cookie，登出只清 Cookie。下一请求未达到新窗口一半时不再续期。
  - ✅ 续期结果传到最终响应，以同一 TTL 刷新 session/CSRF Cookie；❌ 只延长数据库期限，或保留旧 `issued_at` 导致窗口不断增长。
  - 机检：`tests/console_auth/test_review_regressions.py`、`tests/console_channel/test_artifact_fetch.py::test_file_response_refreshes_renewed_session_cookies`。
- **已认证会话的解析不得依赖设置可读（ADR-12）**：会话解析发生在**每个**请求上，若它也读平台设置，一条 schema 坏掉的 `platform_setting` 行就会让该租户**全部**已认证请求失败——把「一次保存写坏」放大成「整个租户锁死」。因此 `RULE-06`「设置源不可读即明确失败」只约束**业务操作**与**登录/续期这两个策略生效点**，**不适用于普通请求的会话解析**：解析用本会话签发时冻结的 TTL（`expires_at - issued_at`）判滑动阈值，**只在真要续期时**才读当前 `auth.session_ttl_hours`（`application/auth_service.py` 的 `resolve_session`）。这样既满足「之后签发/续期的会话按新值」，又不动已签发会话，还让普通请求零额外设置读取（同守 NFR-PERF-01）。
- **密码与失败锁定**：`argon2id`（`$argon2id$` 前缀）、最短长度、失败次数与锁定时长由 `AuthSettings` 定义；**锁定时把计数清零**，恢复后重新计数；未知用户与禁用账号都走 dummy hash 等化时序并统一回 `INVALID_CREDENTIALS`，不泄露账号是否存在（默认值见 `contracts.platform_settings.AuthSettings`；实现见 `application/auth_service.py` 的 `_DUMMY_HASH`、登录与失败计数路径）。
  - ✅ 未知用户先 `verify_password(_DUMMY_HASH, password)` 再报错；❌ 提前 `return` 造成响应时间差
  - 机检：`tests/console_auth/test_login.py`（argon2 与失败计数）；`tests/acceptance/console_auth_flow/test_auth_acceptance.py`
- **登录计数在账号行锁内处理**：按租户与账号主键 `SELECT FOR UPDATE` 并刷新已加载状态，再检查锁定、校验密码与更新计数/成功重置；错误密码的更新须提交后再返回错误，不能由请求回滚丢掉。
  - ✅ 五个并发错误登录累计五次并锁定；❌ 无锁读取同一旧计数后分别加一。
  - 机检：`tests/console_auth/test_review_regressions.py::test_parallel_failed_logins_lock_account`。
- **账号创建与登录成功必须写 `control.config_audit_log`**：审计与业务变更**共用同一 session（同一事务）**，actor 为创建者（创建）或账号本人（登录），载荷不含密码哈希（登录只记 username/role）；幂等重放没有产生新变更，**不写新审计**（`api/accounts.py`；`api/auth.py`；`application/audit_service.py`）。
- **CHAT 认证面与 Console 管理会话完全分离**：`/api/v1/webchat/auth/*` 挂在公开 router（`api/router.py` 在 `authenticated`/`admin` 两组之外），只认独立 CHAT 凭据：Cookie/CSRF 名独立（`muad_chat_session`/`muad_chat_csrf` vs `muad_session`/`muad_csrf`），跨面不能互相授权。交换只提交用户 Token（无 tenant/user 参数），服务按摘要定位 Token 行、从记录导出租户/用户，再按「用户→Token」锁序复核撤销/到期与用户状态；会话期限 = `min(交换时刻 + session_ttl_hours, 来源 Token 到期)`，时间取 **PG 服务端 now()**。库里只存会话摘要（原文只进 HttpOnly Cookie），普通请求**不滑动续期**、不读平台设置；登出只撤销本会话（幂等）；错误码固定（`CHAT_TOKEN_INVALID/REVOKED/EXPIRED`、`CHAT_SESSION_REVOKED/EXPIRED`；设置源损坏 `PLATFORM_SETTINGS_UNAVAILABLE` 503）。✅ Cookie `Max-Age` 与库内剩余期限同源（PG 时间向下取整）；❌ 复用 Console 的 Cookie/CSRF，或把用户 Token 原文写进 Cookie（`application/chat_auth_service.py`、`api/chat_security.py`、`api/webchat_auth.py`）。
- **内部解析端点统一服务身份门控**：响应含模型明文 `api_key` 的端点必须要求 `X-Internal-Service`（`require_service_identity`）。当前受控面是 `internal_runtime` 的五个端点（`resolve-definition`、`admission-materials`、`resolve-model`、`resolve-credentials`、`resolve-egress-access`）与 `internal_platform_settings`；Console 侧调用方（Worker `scheduler/client.py`、Runtime `infrastructure/console_client.py`）必须发该头。
  - ✅ 门控 + 调用方带头；❌ 裸端点（越权修复前状态：无头即可读到明文密钥）
  - 机检：`tests/console_internal/test_runtime_credentials.py::test_resolve_definition_requires_service_identity`
- **`POST /api/v1/accounts` 的 `Idempotency-Key` 复用既有共享幂等表**：落在 `control.skill_import_idempotency`（不建第二张表），指纹 = 规范化 JSON（`sort_keys` + 紧凑分隔符, `ensure_ascii=False`）的 `sha256:`，含 endpoint/tenant/username/display_name/role；同 key 异指纹 → `IDEMPOTENCY_MISMATCH`；并发由 `pg_advisory_xact_lock`（按 `(tenant, key, endpoint)` 摘要）串行化（`api/accounts.py`；`application/auth_service.py` 的 `account_fingerprint` 与 `_lock_account_idempotency`）。

## Avoid

- 违反上述任一规则的实现必须修复；与此 Spec 冲突的文档以本 Spec 与 `docs/` V1.4 为准。

## Applied Deltas

- {"source":"2026-11-13/mssw-external-im-channel/mssw-external-im-channel.md#TASK-002#DELTA-002","op":"add","rule":"RULE-004","payload_sha256":"27b1ddee04ac42e8b809895234e6aa61de7787e1b4645116c5aff0a77d8ab23e","at":"2026-11-24T03:55:12.836Z"}

- {"source":"2026-12-06/audit-remediation/audit-remediation.md#TASK-002#DELTA-001","op":"add","rule":"RULE-005","payload_sha256":"71bb047230a029866919e77ae07f522e0822557aa73a91afb223fd663c017865","at":"2026-12-09T15:44:42.146Z"}
