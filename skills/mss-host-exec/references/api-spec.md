> 本文件是 `mss-host-exec` 的接口参考。日常调用请统一走技能脚本 `scripts/run.py`（凭据不进命令文本、输出受限、错误码归一）；不要用 `curl` 直调，避免口令与 ticket 出现在命令/审核/审计文本里。

# mss-server 风险排查通道 · 接口规格

> ⚠️ **DEMO 形态**：字段/状态/错误码基于特定环境实测，不同部署版本可能不同，**以真实环境返回为准**。
> `BASE`、凭据、ticket 均不写死，运行时由使用者提供。

本文件是 `mss-risk-scan-channel` 的接口明细。排查闭环用到四类接口：**列机器 → 绑定（人）→ 下发 → 取结果**。

---

## 0. 接口总览

| 接口 | 方法 | 用途 | 认证 | 谁调用 |
|------|------|------|------|--------|
| `/api/admin/state` | GET | 列机器 + 全局状态 | Basic（管理台）+ admin-token（只读可免 token 读 state） | AI 只读可调 |
| `/api/admin/terminal/groups` | POST | 终端分组 | Basic + admin-token | 管理台 |
| `/api/admin/session/open` | POST | 绑定终端，生成 ticket | Basic + admin-token | **人**（AI 不调用） |
| `/api/admin/session/close` | POST | 关闭会话 | Basic + admin-token | 人 |
| `/api/v1/ai/exec` | POST | 下发指令 | Basic（终端/AI）+ `X-Mss-Session-Ticket` | AI |
| `/api/v1/ai/result` | GET | 取结果 | Basic（终端/AI）+ `X-Mss-Session-Ticket` | AI |

> 两套凭据：**管理台** = Basic(管理台账密) + `X-Mss-Admin-Token`；**AI 指令** = Basic(终端/AI 口令) + `X-Mss-Session-Ticket`。别混用。

---

## 1. 列机器：`GET /api/admin/state`

```
GET <BASE>/api/admin/state
Authorization: Basic <管理台凭据>
```

`data` 顶层：

| 字段 | 含义 |
|------|------|
| `terminals[]` | 机器列表 |
| `sessions[]` / `bindings[]` | 当前会话 / 已绑定 ticket 的绑定 |
| `groups` | 分组（可能为 null） |

`terminals[]` 单台：

| 字段 | 含义 |
|------|------|
| `terminalId` | 终端唯一 ID（`term-xxx`） |
| `hostname` / `ip` / `mac` | 主机名 / 业务 IP / MAC |
| `platform` | `linux` / `windows`（决定命令语法） |
| `agentVersion` | agent 版本 |
| `online` / `lastSeenAt` | 在线状态 / 最后心跳（`online=false` 无法排查） |
| `listenPorts` | 终端上报的监听端口 |
| `observedIp` / `observedPort` / `localPort` | **终端回连 server 时**的来源与出站端口（证明终端主动连 server） |

```bash
curl -s "$BASE/api/admin/state" -H "Authorization: Basic $ADMIN_BASIC" \
  | python -c "import sys,json;[print(t['terminalId'],t['hostname'],t['ip'],t['platform'],t['online']) for t in json.load(sys.stdin)['data']['terminals']]"
```

---

## 2. 绑定终端（人做）：`POST /api/admin/session/open`

```
POST <BASE>/api/admin/session/open
Authorization: Basic <管理台凭据>
X-Mss-Admin-Token: <ADMIN_TOKEN>
Content-Type: application/json

{"terminalId":"term-xxx"}
→ data.ticket = "mssb_xxx"    # 一次性，仅展示一次
→ data.sessionId = "sess-xxx"
```

**AI 不调用。** 若已有活跃会话，open 可能返回不含 ticket（ticket 只在首次开时给）。由管理员在管理页点"绑定"生成后把 ticket 交给 AI。

## 3. 关闭会话（人做）：`POST /api/admin/session/close`

```
{"terminalId":"term-xxx"}
```
释放绑定；ticket 随之失效。

## 4. 下发指令：`POST /api/v1/ai/exec`

### 4.1 请求头（必须两个都带）

```
Authorization: Basic <base64(终端/AI_USER:终端/AI_PASS)>
X-Mss-Session-Ticket: <TICKET>
Content-Type: application/json
```

> 常见误区：只带 `Authorization: Bearer <TICKET>` → `401 authentication required`。
>
> **ticket 无需兑换**：`mssb_xxx` 是可直接消费的凭证本身，不存在 session-manager / 平台 key / 二次激活这一步。调不通先检查是不是漏带了 Basic，而不是去找 key。

### 4.2 请求体

```json
{"type":"exec","payload":{"command":"ss -lntp","timeoutMs":10000,"maxOutputKB":256}}
```

| 字段 | 必填 | 说明 |
|------|------|------|
| `type` | ✅ | `exec` / `session.create` / `session.write` / `session.read` / `session.close` / `session.resize` |
| `payload.command` | ✅（exec / session.create） | 命令；无 shell 环境 |
| `payload.timeoutMs` | ❌ | 远端超时毫秒，建议 10000 |
| `payload.maxOutputKB` | ❌ | 输出截断 KB，建议 256 |
| `payload.sessionId` | ✅（session.write/read/close/resize） | 本地会话 id |
| `payload.input` | ✅（session.write） | 写入内容，**必须带 `\n`** |

> ⚠️ 顶层禁 `terminalId`/`sessionId`（400 `field terminalId is not accepted`）。

### 4.3 响应（异步）

```json
{"code":0,"data":{"cmdId":"cmd-xxx","seq":1,"sessionId":"sess-xxx","terminalId":"term-xxx"}}
```

`code:0` = 受理，非执行成功。拿 `cmdId` 走 §5（取结果）。

### 4.4 type 一览

| type | 用途 | 结果字段 |
|------|------|----------|
| `exec` | 一次性执行 | `stdout`/`stderr` |
| `session.create` | 起交互进程（`bash -i`），返回本地 `sess-xxx` | `output` |
| `session.write` | 写入交互会话（必带 `\n`） | `output` |
| `session.read` | 读交互输出 | `output`(+`rawBytes`) |
| `session.close` | 关闭交互会话 | `output` |
| `session.resize` | 调整终端尺寸 | `output` |

---

## 5. 取结果：`GET /api/v1/ai/result?cmdId=<cmdId>`

```
GET <BASE>/api/v1/ai/result?cmdId=<cmdId>
Authorization: Basic <终端/AI 口令>
X-Mss-Session-Ticket: <TICKET>
```

```json
{"code":0,"data":{"state":"done","result":{
  "cmdId":"cmd-xxx","status":"ok","exitCode":0,
  "stdout":"...","stderr":"","durationMs":9,"truncated":false}}}
```

### 5.1 状态机 `data.state`

```
queued ──▶ inflight ──▶ done
            └──(拒绝/超时)──▶ done(result.status=rejected/timeout)
```

| state | 含义 | 处理 |
|-------|------|------|
| `queued` / `inflight` | 排队 / 执行中 | 继续轮询 |
| `done` | 结束 | 读 `result.status` |

### 5.2 `result.status`

| status | 含义 | 字段 |
|--------|------|------|
| `ok` | 成功 | `stdout` |
| `error` | 出错 | `stderr`/`error` |
| `timeout` | 超时 | — |
| `rejected` | 命令被通道拒绝 | `error`（原因） |

### 5.3 下发纪律

- 一次一条、看结果再决定下一条；**绝不重发同一命令**（会叠加副作用）。
- 通道返回 `rejected`/`error`/`timeout` 先停下分析，不换写法硬闯；记为"采集受限"。
- 大输出命令加 `| head -N` 或精确过滤；被 `truncated:true` 后不原样重跑，缩小范围重新下发。

---

## 6. 错误码

| HTTP | code | message | 原因 |
|------|------|---------|------|
| 401 | 1002 | `authentication required` | 未带 Basic/ticket（只带 Bearer） |
| 401 | 1002 | `invalid or closed session ticket` | ticket 无效/关闭/重启失效 |
| 403 | 1003 | `admin token required` | 管理接口缺 admin-token |
| 400 | 1001 | `payload is required` | 缺 payload |
| 400 | 1001 | `payload.command is required for type exec` | exec 缺 command |
| 400 | 1001 | `field terminalId is not accepted` | 自选终端 |
| 400 | 1001 | `unknown command type` | type 非法 |
| 404 | 1004 | `not found: cmdId` | cmdId 不存在 |
| — | — | `status: rejected` | 命令被通道拒绝，读 `result.error` |

---

## 7. Python 模板（地址/凭据运行时注入）

```python
import base64, json, time, urllib.request

BASE   = "<服务地址含端口>"
USER   = "<终端/AI 用户名>"
PASS   = "<终端/AI 口令>"
TICKET = "<会话 ticket>"

BASIC = "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode()

def _req(method, path, body=None):
    data = json.dumps(body).encode() if body else None
    headers = {"Authorization": BASIC,
               "X-Mss-Session-Ticket": TICKET,
               "Content-Type": "application/json"}
    r = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(r, timeout=30) as resp:
        return json.loads(resp.read().decode())

def run(command, timeout_ms=10000, max_kb=256, poll=90):
    d = _req("POST", "/api/v1/ai/exec",
             {"type": "exec",
              "payload": {"command": command, "timeoutMs": timeout_ms, "maxOutputKB": max_kb}})["data"]
    cid = d["cmdId"]
    for _ in range(poll):
        time.sleep(1)
        r = _req("GET", "/api/v1/ai/result?cmdId=" + cid)["data"]
        if r.get("state") == "done":
            return r["result"]
    return {"status": "timeout", "cmdId": cid}

res = run("uname -r")
print(res.get("stdout") if res.get("status") == "ok" else res.get("error"))
```
