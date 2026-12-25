---
name: mss-host-exec
description: "【mss-server 通道：列机器 + 单条命令执行 + 上传/下载文件】只负责通道：列出托管终端（list），把一条只读/运维命令下发到指定终端并取回结果（exec），把本地文件分块写到 POSIX 终端（upload），或把终端文件分块拉回本地（download）。每次 exec 只执行一条命令；含换行、分号、&&、||、反引号、$( 的多命令文本会被拒绝。通道地址与凭据全部由调用方给出（对话中按次提供或取自用户记忆），技能不读环境变量、不读配置文件。检查项与判定方法见 host-risk-audit。"
invocation_contract:
  version: 1
  invocation: argv
  command_field: command
  schema:
    type: object
    properties:
      action:
        type: string
        description: "可选。exec（默认，下发单条命令）、list（列出托管终端）、upload（本地文件分块写到目标终端）或 download（目标终端文件分块拉回本地）。"
      host:
        type: string
        description: "目标主机 IP 或终端标识；exec 必填，用于选择对应 ticket。list 时忽略。"
      command:
        type: string
        description: "exec：要下发的单条命令原文，例如 ps aux、ss -lntp。禁止多命令拼接。list：固定写 list-terminals 作为审核占位。"
      base:
        type: string
        description: "mss-server 地址（如 http://10.0.0.5:9002），由用户在会话中提供。"
      ticket:
        type: string
        description: "会话 ticket（mssb_...），一次性、绑定单机，由用户在会话中提供。"
      user:
        type: string
        description: "终端/AI 用户名，由用户在会话中提供。"
      password:
        type: string
        description: "终端/AI 口令，由用户在会话中提供（不是消息里的 password=/管理台口令）。"
      admin_user:
        type: string
        description: "管理台用户名，仅 list 使用。"
      admin_password:
        type: string
        description: "管理台口令，仅 list 使用（命令行也接受 --admin_password）。"
      admin_token:
        type: string
        description: "管理台 X-Mss-Admin-Token，仅 list 使用。"
      timeout_ms:
        type: string
        description: "可选。远端执行超时毫秒，默认 10000。"
      max_output_kb:
        type: string
        description: "可选。远端输出截断 KB，默认 32；平台沙箱单次输出上限 64KB。"
      file:
        type: string
        description: "upload 必填：本地文件路径（技能沙箱内可见）；download 必填：本地落盘路径。两者都受 8MB 上限约束。"
      remote_path:
        type: string
        description: "upload/download 必填。目标终端上的 POSIX 绝对路径（以 / 开头），命令行也接受 --remote-path。"
      chunk_kb:
        type: string
        description: "可选。分块大小 KB，取值 1..32；upload 默认 3（base64 后约 4KB，避开 8191 字符命令行上限），download 默认 12（受单次输出上限约束）。"
      dry_run:
        type: string
        description: "可选。传 true 只返回计划命令不发写入请求；download 的 dry_run 仍会执行一次只读 wc -c 取文件大小。"
    required: ["command"]
    additionalProperties: false
metadata:
  tags: "mss-server,单条命令,远程执行,风险排查,命令粒度,host-exec,终端列表,通道"
  category: "general"
  version: "1.3.4"
  updated: "2026-12-25"
---

# mss-host-exec（mss-server 通道：列机器 + 单条命令执行）

把**一条**命令通过 mss-server 下发到指定托管终端并取回结果，或先列出当前在线的终端。它本身不执行任何本地命令，只做 HTTP 通道调用。

> 1.2.0 起合并了原 `mss-risk-scan-channel` 的通道知识：终端列表、ticket 语义、错误码与输出纪律都在本技能内，**不要再单独用 `curl` 直调 mss-server**（那样口令和 ticket 会拼进命令文本，进入审核与审计）。
>
> 1.3.0 起本技能**只描述通道**：地址与凭据只从参数（对话/用户记忆）取，不再读环境变量或配置文件；组件能力边界与检查流程统一放在 `host-risk-audit`，本技能不再承担规划职责。
>
> 1.3.1 修正结果解析：受理响应读 `data.cmdId`、取结果用 `?cmdId=`、真实输出在 `data.result`。若通道仍异常（字段不符/401/超时），**只如实报告并停下**：不要修改本技能代码，也不要用 `execute` 直接跑 `scripts/run.py` 或 `python3 - <<EOF` 绕过通道契约。
>
> 1.3.4 新增 `action=download`：`wc -c` 取大小 + `dd|base64` 分块拉回（默认 12KB/块）、sha256 与字节数双重校验、失败不落盘。
> 1.3.3 新增 `action=upload`：把本地文件按 base64 分块写到 POSIX 终端（默认 3KB/块、上限 8MB、自动 sha256 校验与失败清理、支持 dry_run）。
> 1.3.2 明确两套凭据（exec 用终端/AI 口令，list 用管理台口令），list 参数接受连字符/下划线两种写法，401 返回里附带凭据排查提示。

## 为什么需要它

平台按“每次工具调用的参数文本”审核。若模型在会话里现写 `python3 - <<EOF` / `python3 -c "..."` 批量脚本，平台只能对整段脚本判“内容不可见/意图超档”，长脚本还会送审超时。本 skill 把通道细节封装进 `scripts/run.py`，对外只暴露结构化参数，所以：

- 平台审核文本 = 契约 `command_field: command` 声明的字段值（即 `<真实命令>`），规则引擎能看到命令原文，host/ticket/用户口令等连接参数不送审；
- 每次调用只执行一条命令，天然做到“命令级审核”；
- 模型不再需要写脚本，也不会产生多条命令合并的“大命令”。

## 通道模型（必读）

- **终端主动回连**：目标机器上的终端连到 mss-server，AI 不能自己指定任意地址，只能使用已注册的终端；
- **ticket 绑定目标**：一次 ticket 只对应一台终端、一次运行有效，server 重启或会话结束后失效；下发的命令必须带 ticket；
- **两套凭据**：管理台操作（列机器、人工绑定/签发 ticket）用 `Basic(admin_user:admin_password)` + `X-Mss-Admin-Token`；AI 指令（exec/result）用 `Basic(user:password)` + `X-Mss-Session-Ticket`；
- **人负责绑定**：`/api/admin/session/open` 属于管理台写操作，**AI 不得调用**；需要新 ticket 时请用户到管理页绑定；
- 详细接口与响应字段见 `references/api-spec.md`。

## 与 host-risk-audit 的分工

- **host-risk-audit**：检查项怎么定、每个组件能查到什么（能力边界）、证据等级与判定、报告结构；
- **mss-host-exec（本技能）**：只负责把"一条命令"送到"一台机器"并把结果拿回来。

调用顺序固定为：`host-risk-audit` 产出"检查项 → 单条命令"的计划，本技能逐条 `exec`。本技能不判断风险、不做规划，也不写报告。

## 调用方式

列出托管终端（先看清有哪些机器）：

```text
execute(target="skill", skill_key="mss-host-exec",
        argv=["--action", "list", "--command", "list-terminals",
              "--admin-user", "<管理台账号>", "--admin-password", "<管理台口令>",
              "--admin-token", "<管理台 token>"])
```

下发单条命令：

```text
execute(target="skill", skill_key="mss-host-exec",
        argv=["--host", "30.30.12.2", "--ticket", "mssb_xxx", "--command", "ps aux"])
```

- exec 一条命令一次调用；多台主机/多个检查项就多次调用。
- `--base`、`--user`、`--password`、`--ticket` 都必须由调用方给出（来自对话或用户记忆）；缺失时返回 `config_error`，不要猜。
- 可选 `--timeout-ms`、`--max-output-kb`。
- `action=list` 时 `--command` 必须写 `list-terminals`（审核占位，无实际下发）。

## 上传文件（action=upload）

把本地文件（技能沙箱内可见）分块写到目标终端。通道本身没有文件接口，upload 由多条 `printf '<base64>' | base64 -d >|>> <path>` 组成，对调用方仍是一次技能调用。

```json
{"kind": "skill", "action": "upload", "command": "upload-file",
 "args": {"host": "30.30.12.2", "file": "/workspace/payload.sh",
          "remote_path": "/tmp/payload.sh", "ticket": "mssb_xxx",
          "base": "http://...", "user": "msadmin-xxx", "password": "..."}}
```

- `--command` 固定写 `upload-file`（审核占位）；目标路径写在 `--remote-path`，审核能看到，但**文件内容不在 argv 里**；
- 仅支持 POSIX shell 终端（依赖 `base64 -d`、`sha256sum`）；Windows 终端不支持，改用终端自身的 PowerShell 方式，不要在 upload 里硬套；
- 默认 3KB/块（base64 约 4KB），避开 Windows 8191 字符命令行上限；总大小上限 8MB，超过请先分片再分批；
- 写完自动跑 `sha256sum` 校验；终端没有该命令时 `verified="unavailable"`，需要时让用户或后续命令复核；
- 中途失败会自动 `rm -f` 清理半成品，返回 `upload_failed` 与失败块序号；
- 写文件命令会被审核按 `CREATE-BIZ-FILE` 处理，可能转人工确认或按规则拦截；先 `dry_run=true` 看计划命令是推荐做法。

## 下载文件（action=download）

把终端上的文件分块 `dd | base64` 拉回本地并落盘，流程对调用方仍是一次技能调用。

```json
{"kind": "skill", "action": "download", "command": "download-file",
 "args": {"host": "10.0.0.5", "remote_path": "/var/log/app.log",
          "file": "/workspace/app.log", "ticket": "mssb_xxx",
          "base": "http://...", "user": "msadmin-xxx", "password": "..."}}
```

- `--command` 固定写 `download-file`（审核占位）；
- 先 `wc -c` 取大小（成功才继续），再按 `--chunk-kb`（默认 12KB）逐块 `dd ... | base64 | tr -d '\n'` 读取；
- 单次输出上限受 `--max-output-kb`（默认 32KB）约束，超过上限会截断导致校验失败——需要大文件时同步调大 `--max-output-kb`，或减小 `--chunk-kb`；
- 拼装后与远端 `sha256sum` 比对，字节数不符或摘要不符返回 `verify_failed`，不会写出可疑文件；终端没有 `sha256sum` 时 `verified="unavailable"` 但字节数仍会校验；
- 超过 8MB 直接拒绝，请分片或改用终端侧命令处理；
- 仅支持 POSIX shell 终端；读取敏感文件时审核同样只看得到 `download-file` 与远端路径，内容不进入审核。

## 凭据（只来自对话或用户记忆）

通道地址与凭据**只接受参数**：`--base`、`--user`、`--password`、`--ticket`，以及 `list` 用的 `--admin-user`/`--admin-password`/`--admin-token`。

- **两套口令别混用**：`--user/--password` 用"终端/AI 账号 + **终端/AI 口令**"（exec/result 的 Basic）；`--admin-user/--admin-password` 用**管理台**账号口令（仅 list）。用户在消息里可能同时给 `password=`（管理台）和"终端/AI 口令"，前者对应 `--admin-password`，**不要**用来填 `--password`。
- list 的参数连字符/下划线都接受：`--admin-user` 与 `--admin_user` 等价（`--admin-password/--admin_password`、`--timeout-ms/--timeout_ms`、`--max-output-kb/--max_output_kb` 同理）。

- 用户会在对话里按次给出这些值（ticket 一次性、随账号动态变化），或按用户记忆里记录的值使用；
- **不读环境变量、不读 `.mss/config.json`、不写任何文件**；缺失就直接 `config_error`，向用户要；
- 口令/ticket 不向用户回显，输出统一脱敏为 `***`；
- `--ticket` 必须显式给出（不再有默认 ticket）；一台机器一个 ticket，换机器要重新问用户。

## 命令粒度校验

`scripts/run.py` 会拒绝以下文本并返回 `ok:false`：

- 含换行（`\n`/`\r`）；
- 含 `;`、`&&`、`||`、反引号、`$(` 等多命令/命令替换符号。

管道 `|` 允许（仍是单条命令内的组合）。被拒绝时不要改写绕过，拆成多次调用。

## 输出

exec 的 stdout 为 JSON：

```json
{
  "ok": true,
  "host": "30.30.12.2",
  "command": "ps aux",
  "status": "ok",
  "exit_code": 0,
  "stdout": "...",
  "stderr": "",
  "truncated": false,
  "error": null
}
```

list 的 stdout 为 JSON：

```json
{
  "ok": true,
  "status": "ok",
  "command": "list-terminals",
  "count": 2,
  "terminals": [
    {"terminalId": "...", "hostname": "web-01", "ip": "30.30.12.2", "platform": "linux", "online": true}
  ]
}
```

失败时 `ok:false` 并带 `status` 与 `error`。常见 `status`：

| status | 含义 | 处理 |
|---|---|---|
| `config_error` | 缺 base/账号/口令/ticket | 向用户要本次运行的凭据，不要猜 |
| `rejected` | 多命令文本，或 list 未写占位 | 拆成多次调用 |
| `http_401` / `http_403` | 凭据错误或 ticket 失效/不属于该主机 | 请用户重新绑定并给新 ticket |
| `timeout` | 等待远端结果超时 | 缩小命令范围或延长 `--timeout-ms` |
| `network_error` | 网络不可达 | 确认 mss-server 地址与网络 |
| `malformed_response` | 响应非预期 | 保留原始片段分析，不要盲目重试 |

脚本始终以 0 退出，避免被平台当作执行崩溃。

### 大输出命令（避免触发平台 64KB 输出上限）

平台沙箱单次输出上限 64KB（stdout+stderr），超出会被判 `SANDBOX_OUTPUT_LIMIT`（表现为技能执行失败）。本 skill 已做两层保护：默认 `--max-output-kb 32` 截断远端输出，并对最终 JSON 做 56KB 总大小截断（标记 `truncated: true` / `truncated_reason: "sandbox_output_limit"`）。

仍然建议在命令本身控制输出：

- Linux：`ss -antp | head -n 60`、`ps -eo pid,user,comm | head -n 80`；
- Windows：`schtasks /query /fo CSV | Select-Object -First 60`、`Get-Process | Select-Object -First 60`；
- 全量清单先取摘要/计数，再分页或按条件展开；
- 看到 `truncated: true` 时缩小查询范围重试，不要原样重复同一条大输出命令。

## 结果交付（报告与汇总）

- **会话（WebChat）**：完整报告用平台内置 `write_artifact(filename="...", content="...")` 写入产物，需要发给用户时再调用 `deliver_artifact`；会话正文只放结论摘要与产物 ID（或附件引用）。
- **定时/后台任务**：最终回复正文就是交付内容，平台随任务结果保存并投递；因审核拒绝中止时，拒绝前已生成的正文也会作为部分结果保留，不会整单丢失报告。
- **不要用 `mkdir`/写文件“准备交付目录”**：`execute(target="workspace")` 的目录/文件操作在 high 风险 run 下同样按 skill 域送审，容易被拒并拖垮任务状态。确实需要落盘原始证据时，优先用上机命令自身的重定向/采集能力，把少量关键证据放进最终正文或产物。

## 导入要求

导入时把**风险等级设为「高危」**（或导入后在详情改标），否则 `HIGH_RISK_ONLY` 档位不会对它强制送审。

## 限制

- 只支持 `type=exec` 的一次性执行，不提供交互会话（`session.create/write/read`）。
- 一次调用只下发一次，不自动重试；通道返回 `rejected`/`error`/`timeout` 时先停下分析。
- `list` 需要管理台凭据，且只读；绑定/签发 ticket 等写操作仍由人工完成。
- 旧版 `mss-risk-scan-channel` 的流程说明已并入本技能，删除旧技能即可，不要两条路径混用。
