# mss-server 项目平台接入（已实现，开发交接）

> 状态：已实现并在 dev 验证打通　｜　更新：2026-12-26
> 涉及仓库：`fluxion-harness`（Console + Runtime + platform-sdk）；技能包 `mss-host-exec`（1.4.2）独立存放，不入本仓库

本文件描述当前代码里的真实实现。若与代码不一致，以代码为准并回头修这份文档。

## 0. 一句话

技能 `mss-host-exec` 不再持有 mss-server 的账号、口令、token：请求经**执行期平台桥**交给
runtime，由平台用 Console 下发的凭证补鉴权头并代发；只有人工在管理台生成的 ticket 作为参数传入。

## 1. 凭据模型

| 东西 | 谁提供 | 是否进对话/argv |
|---|---|---|
| mss-server 地址（origin） | 项目平台记录的 `base_url` | 否 |
| 业务凭据（AI 指令）：`token` 或 `username+password` | 项目平台凭证（存 control 库，仅管理员接口可读） | 否 |
| 管理台凭据：`admin_username+admin_password` / `admin_token` | 同一份凭证的可选字段 | 否 |
| 会话 ticket `mssb_...` | **人在管理台点击生成** | 是（允许，一次性、绑定单机） |

平台**不换票**：不会调用 `/api/admin/session/open`。`session_mode=NONE`，`authenticate()`
显式抛 `PLATFORM_UNAVAILABLE{reason:session_exchange_disabled}`——将来要开启换票，改回
`SessionMode.SESSION` 并实现 `authenticate` 即可。

凭证 schema（适配器 `credential_schema`，`additionalProperties: false`）：

```json
{
  "anyOf": [
    {"required": ["token"]},
    {"required": ["username", "password"]}
  ],
  "properties": {
    "token": {"type": "string", "x-secret": true},
    "username": {"type": "string", "x-secret": true},
    "password": {"type": "string", "x-secret": true},
    "admin_username": {"type": "string", "x-secret": true},
    "admin_password": {"type": "string", "x-secret": true},
    "admin_token": {"type": "string", "x-secret": true}
  }
}
```

- `/api/admin/*`（列机器）等管理路径只允许**只读方法**：`GET` 用 `admin_*` 凭据，未配则回落到 AI 凭据（若 mss-server 允许 AI 只读免 admin-token，就可直接用）。
- 管理路径的写操作（`POST/PUT/PATCH/DELETE`，如 `/api/admin/session/open|close`）一律拒绝（`PLATFORM_ACCESS_DENIED`，`reason=admin_api_read_only`）——绑定/关闭会话必须由人在管理台完成，管理凭据不进入技能侧。
- 代理路径受白名单约束：`request_path_allowlist`（默认 `/api/`），`admin_path_prefixes`（默认 `/api/admin/`）；越界请求在注入凭据前拒绝（`reason=path_not_allowed`）。
- `admin_username` 与 `admin_password` 必须成对出现：保存时由 `credential_schema` 的
  `dependentRequired` 直接拒绝（`COMMON_VALIDATION_ERROR`）；运行期对 `/api/admin/*` 还有一次
  校验（半套管理凭据报 `CREDENTIAL_INVALID`），`/api/v1/ai/*` 不受影响。

## 2. 涉及的代码

| 位置 | 作用 |
|---|---|
| `packages/platform-sdk/src/muad_platform_sdk/adapter/mss_server.py` | 适配器：`key=mss-server`、`session_mode=NONE`、`prepare_request` 按路径选凭据；`authenticate` 显式禁用 |
| `packages/platform-sdk/src/muad_platform_sdk/skill_access.py` | `SkillPlatformAccess.http_request()`：平台授权 → 适配器补头 → `PlatformHttpSender` 代发；白名单 `PASSTHROUGH_HEADERS` |
| `packages/platform-sdk/src/muad_platform_sdk/skill_bridge.py` | broker 新增 `{"http": true, ...}` 帧；单帧上限 2 MiB |
| `packages/platform-sdk/src/muad_platform_sdk/session_cli.py` | 沙箱内 CLI（`session-manager`）新增 `http` 子命令：stdin 收一帧、交给桥代发；技能不 import 平台 SDK |
| `apps/console-platform/backend/src/muad_console_platform/application/platform_adapter_service.py` | Console 注册表注册 `MSSServerAdapter` |
| `mss-host-exec` 技能包（1.4.2，**不在本仓库**） | 源码与测试在 `D:/Code/mss_tools/fluxion导入skill/`（`mss-host-exec/`、`tests/`）；`run.py` 去掉全部账密参数、经 `session-manager http` 走平台桥，`SKILL.md` 与 `invocation_contract` 同步 |

## 3. 请求链路

```mermaid
sequenceDiagram
    participant M as 模型
    participant S as 技能进程 (run.py)
    participant B as broker (runtime)
    participant C as Console
    participant N as mss-server

    M->>S: --ticket mssb_xxx --command "ps aux"
    S->>B: {"http":true,"platform":"mss-server","method":"POST","path":"/api/v1/ai/exec",...}
    B->>C: 解析平台（当前用户凭证、credential_mode、吊销状态）
    C-->>B: adapter_config + credential(SecretValue)
    B->>B: prepare_request 补 Authorization（AI/管理凭据）
    B->>B: 透传白名单头 X-Mss-Session-Ticket
    B->>N: PlatformHttpSender → 共享出站通道（租户出站策略/配额，见 4.7）
    N-->>B: 200 {"code":0,"data":{"cmdId":...}}
    B-->>S: {"status":200,"body":"..."}
    S->>B: GET /api/v1/ai/result?cmdId=...
    B-->>S: {"status":200,"body":"...done..."}
    S-->>M: {"ok":true,"stdout":"..."}
```

约束：

- 路径必须以 `/` 开头，禁止 `.`/`..` 段、重复斜杠、反斜杠、query/fragment、空白、百分号编码与 scheme（否则 `PLATFORM_TARGET_INVALID`）；校验通过的路径原样拼接 URL，不交给 URL 库做归一化，保证「判定路径 == 实际发送路径」；
- 请求体 ≤ 1 MiB，响应体截断到 256 KiB（`truncated: true`）；
- 子进程只能透传 `X-Mss-Session-Ticket`，`Authorization`/`Cookie` 等一律丢弃、由平台生成；
- 非 2xx 不抛异常，原样交给技能判定（技能侧再归一为 `http_401` 等）；
- 每次请求都重新解析平台 → 授权/吊销即时生效；
- 请求出沙箱要过租户出站策略（4.7）：启用后未命中规则会在出站层被拒（`PLATFORM_EGRESS_DENIED`），
  这是与适配器白名单并列的第二道关卡。

## 4. Console 配置

### 4.1 新增项目平台

平台管理 → 新增，按下表填写：

| 字段 | 取值 | 说明 |
|---|---|---|
| 配置键 | `mss-server` | **必须**与技能 `SKILL.md` 的 `platforms` 和适配器 `key` 一致，写错会得到 `PLATFORM_ACCESS_DENIED` |
| 显示名 | 任意 | 仅展示 |
| 接入方式 | `BASE_URL` | 固定地址；`SERVICE_DISCOVERY` 不适用 |
| 服务地址 | `http://<mss-server 主机>:<端口>` | 只写到端口，**不要带路径**（如 `http://30.30.12.1:8899`） |
| 适配器 | `mss-server` | 决定鉴权头、路径白名单、凭据结构 |
| 凭证模式 | 见 4.3 | 只给一个人用时选 `USER_ONLY` |
| 启用 | 开 | 停用后该平台所有请求返回不可用 |

### 4.2 适配器配置（一般保持默认）

`adapter_config` 覆盖适配器默认值，常用键：

```json
{
  "auth_scheme": "bearer",
  "auth_header": "Authorization",
  "ticket_header": "X-Mss-Session-Ticket",
  "admin_token_header": "X-Mss-Admin-Token",
  "timeout_seconds": 20,
  "request_path_allowlist": ["/api/"],
  "admin_path_prefixes": ["/api/admin/"]
}
```

- 鉴权头由**凭据形态**决定，与 `auth_scheme` 无关：有 `token` 就 `Bearer <token>`，否则用
  `username`+`password` 做 `Basic`；`auth_scheme` 仅作为兼容键保留，当前不参与判定；
- `request_path_allowlist`：**只允许**这些前缀的路径出站，其余直接 `PLATFORM_ACCESS_DENIED/path_not_allowed`；
- `admin_path_prefixes`：命中这些前缀的路径使用管理凭据，且**只允许 GET**，写方法一律拒绝
  （`admin_api_read_only`）；
- `session_endpoint` / `ticket_field` 是换票预留字段，当前不生效（平台不换票），可留空。

### 4.3 凭证模式

- `USER_ONLY`：只用**当前用户**的凭据，没有就报 `CREDENTIAL_MISSING`。限定单用户就用这个。
- `SHARED_ONLY`：只用平台级共享凭据，所有获准用户共用一套。
- `USER_THEN_SHARED`：优先用户凭据，缺省回退共享凭据。

### 4.4 给用户配凭据

Console：平台详情 → 用户凭证 → 选择用户 → 填 JSON。也可以是接口调用（管理员令牌）：

```bash
# 用户凭据（含管理只读，用于列出受管终端）
PUT /api/v1/project-platforms/{platform_id}/users/{user_id}/credential
{"token": "<AI 通道口令>",
 "admin_username": "<管理页 Basic 用户名>",
 "admin_password": "<管理台口令>",
 "admin_token": "<X-Mss-Admin-Token>"}

# 或基于用户名口令的 AI 通道（无 token 时自动用 Basic）
{"username": "msadmin-260c39", "password": "<终端/AI 口令>"}

# 平台级共享凭据（USER_ONLY 时不需要）
PUT /api/v1/project-platforms/{platform_id}/shared-credential
```

规则：

- 凭据 JSON 按适配器 `credential_schema` 校验，未知键会被拒绝；`admin_username` 与 `admin_password`
  必须成对出现，半套管理凭据在**保存时**就返回 `COMMON_VALIDATION_ERROR`（运行期对管理路径还有
  `CREDENTIAL_INVALID` 兜底，`/api/v1/ai/*` 不受影响）；
- 凭据里的账号/口令/token 字段（`x-secret`）在列表与详情接口默认不回显「是否已配置」以外的内容；
  只有管理员在凭据编辑弹窗里显式带 `?include_secret=true` 才回明文（响应 `no-store`）；
- 凭据以 JSONB 明文存于 control 库（表 `user_credential_ref`/`shared_credential_ref`），
  读取仅管理员接口开放且默认不回显；`SecretValue` 只在进程内包裹、避免 repr 泄露，
  **不是落库加密**。模型与技能进程不接触明文，执行时由 Console 解析后交给 broker 注入请求头；
  如需落库加密需另行建设（当前未实现）；
- 删除凭据用 `DELETE .../users/{user_id}/credential`，删除后立即生效（每次请求都重新解析）。

### 4.5 限定只有一个用户能用

1. 平台凭证模式设为 `USER_ONLY`；
2. 只给该用户配凭据，其他用户不配；
3. 技能 `SKILL.md` 的 `platforms` 只写 `mss-server`（技能发布后不可改，改要发新版本）。

效果：其他用户执行技能时在 Console 解析阶段就失败（`CREDENTIAL_MISSING`），请求不会到达 mss-server。

### 4.6 配置自检

1. 平台列表能看到适配器 `mss-server`，记录键为 `mss-server`；
2. 用获准用户跑一次 `--action list --command list-terminals`：返回终端列表；
3. 用未配凭据的用户跑：聊天里出现“缺少平台凭据”，日志/审计里没有账号、口令、token；
4. 把技能参数里的 ticket 换成非法值：mss-server 返回 401，技能归一为 `http_401`。

### 4.7 出站规则（启用出站策略时必配）

平台请求不是沙箱直连：技能沙箱把请求交给共享出站通道（`SharedHostTransport`），由 Console 的
「出站管理 → 出站规则」（Console 左侧导航 `nav.egress`）按 平台键 + method + 路径模板 匹配、计量与放行。**租户启用出站策略
（`egress.enabled=true`）后，必须为目标平台添加每个被调用路径的规则，否则请求命中 `__unmatched__`
兜底、在出站层被拒**（技能侧错误码 `PLATFORM_EGRESS_DENIED`，审计里 `failure_layer=TOOL`、
`error_code=PLATFORM_EGRESS_DENIED`；配额耗尽则是 `LOCAL_RATE_LIMITED` / `LOCAL_BUDGET_EXHAUSTED`）。
策略未启用时请求按"不受控"通过、不计配额。

规则字段（`egress.rules_json` 数组，UI 在「出站规则」页维护）：

| 字段 | 说明 |
|---|---|
| `target_instance_id` | 平台**配置键**，即 `mss-server` |
| `method` | `GET`/`POST`/`PUT`/`PATCH`/`DELETE`/`HEAD`/`OPTIONS` |
| `path_template` | **相对平台服务地址的路径**（含地址里已有的路径前缀），`{name}` 匹配整段；不含 query |
| 限额 | `max_requests`（总次数）、`window_requests`+`window_seconds`（时间窗，必须成对）、`max_inflight`（并发）。**至少填一项**，否则规则不生效（被当作无限额丢弃） |
| `route_id` | 自动生成为 `"METHOD path_template"`，不必填 |

当前 `mss-host-exec` 实际会调用三条路径，规则至少覆盖这三条（限额按现场并发调整）：

```json
[
  {"target_instance_id": "mss-server", "method": "GET",  "path_template": "/api/admin/state",
   "window_requests": 60, "window_seconds": 60, "max_requests": 600},
  {"target_instance_id": "mss-server", "method": "POST", "path_template": "/api/v1/ai/exec",
   "window_requests": 120, "window_seconds": 60, "max_inflight": 4},
  {"target_instance_id": "mss-server", "method": "GET",  "path_template": "/api/v1/ai/result",
   "window_requests": 600, "window_seconds": 60, "max_requests": 6000}
]
```

注意：这是**出站通道**的规则，和 4.2 的 `request_path_allowlist`（适配器内部白名单）是两道独立关卡，
两边都要覆盖实际路径。规则保存后从**下一次技能执行**起生效（无需重启服务）；用 4.6 的方式复跑一次 `list` 即可确认。

## 5. 错误码

| 码 | 场景 | 技能侧表现 |
|---|---|---|
| `CREDENTIAL_MISSING` | 当前用户在该平台没有可用凭证 | `status=platform_error`，提示去平台配凭证 |
| `PLATFORM_ACCESS_DENIED` | 技能未声明该平台或用户无权限 | 同上，提示检查技能 `platforms` 与平台权限 |
| `PLATFORM_HTTP_TARGET_REQUIRED` | 路径/方法非法 | 参数错误 |
| `CREDENTIAL_INVALID` | 凭证 JSON 不合法（半套 admin_*） | 平台请求失败 |
| `PLATFORM_NETWORK_ERROR` | 连接失败/超时 | 可重试提示 |

mss-server 自身返回 401/403 时原样回传，技能归一为 `http_401`/`http_403` 并提示“凭证或 ticket”。

## 6. 验收

1. `pytest tests/platform_sdk/test_platform_http_bridge.py tests/sdk/test_mss_server.py tests/skills/test_mss_host_exec_run.py tests/test_configuration_inventory.py`
2. Console 平台列表能看到适配器 `mss-server`，已建平台记录键为 `mss-server`
3. 技能导入后 `manifest.platforms == ["mss-server"]`，契约里**没有** base/host/user/password/admin_*
4. 授权用户执行 `--action list --command list-terminals`：返回终端列表，run 时间线能看到平台请求
5. 未授权用户执行：`CREDENTIAL_MISSING`，聊天里没有出现任何账号/口令/token
6. 执行 `--ticket ... --command "ps aux"`：模型参数里只有 ticket 与命令

## 7. 限制与后续

- 上传/下载走 exec 分块（`base64`），仅支持 POSIX shell 终端；
- 单次响应 256 KiB 上限，大文件下载需调小 `--chunk-kb` 或调大 `--max-output-kb`；
- ticket 失效/不匹配只会在 mss-server 侧表现为 401，需要人重新生成；
- 若要平台代签 ticket：把 `session_mode` 改回 `SESSION`，实现 `authenticate()` 并配置
  `session_endpoint`，同时限制只有管理员会话可调用。
