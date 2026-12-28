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
| 业务凭据（AI 指令）：`token` 或 `username+password` | 项目平台凭证（Console 加密存储） | 否 |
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
- `admin_username` 与 `admin_password` 必须成对出现，否则 `CREDENTIAL_INVALID`。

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
    B->>N: PlatformHttpSender（平台预算/审计）
    N-->>B: 200 {"code":0,"data":{"cmdId":...}}
    B-->>S: {"status":200,"body":"..."}
    S->>B: GET /api/v1/ai/result?cmdId=...
    B-->>S: {"status":200,"body":"...done..."}
    S-->>M: {"ok":true,"stdout":"..."}
```

约束：

- 路径必须以 `/` 开头，禁止 `.`/`..` 段、重复斜杠、反斜杠、query/fragment、空白、百分号编码与 scheme（否则 `PLATFORM_HTTP_TARGET_REQUIRED`/`PLATFORM_TARGET_INVALID`）；校验与实际发送使用同一条未归一化路径，不交给 URL 库消解；
- 请求体 ≤ 1 MiB，响应体截断到 256 KiB（`truncated: true`）；
- 子进程只能透传 `X-Mss-Session-Ticket`，`Authorization`/`Cookie` 等一律丢弃、由平台生成；
- 非 2xx 不抛异常，原样交给技能判定（技能侧再归一为 `http_401` 等）；
- 每次请求都重新解析平台 → 授权/吊销即时生效。

## 4. Console 配置

1. **项目平台**：键 `mss-server`、名称任意、接入方式 `BASE_URL`、基础地址 `http://<mss-server>:<port>`、
   适配器 `mss-server`、凭证模式按需（限定用户用 `USER_ONLY`）、启用。
2. **适配器配置**（可选，默认值即可）：

```json
{
  "auth_header": "Authorization",
  "ticket_header": "X-Mss-Session-Ticket",
  "admin_token_header": "X-Mss-Admin-Token",
  "timeout_seconds": 20
}
```

   预留字段 `session_endpoint`/`ticket_field` 当前不生效（平台不换票），可留空。

3. **凭证**：平台详情 → 凭证，给获准用户填 `{"username":"...","password":"..."}` 或 `{"token":"..."}`；
   要列机器再加 `admin_username`/`admin_password`/`admin_token`。
4. **出站规则不需要配**：平台请求走平台桥，不经 egress 通道。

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
