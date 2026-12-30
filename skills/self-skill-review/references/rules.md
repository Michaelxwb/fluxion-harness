# self-skill-review 规则

确定性规则由 `scripts/check.py` 执行，只读文本与 Python AST，不执行目标代码。所有规则的建议都带 `file:line`；`error` 使审阅退出码为 1，`warning` 只提示。

| 规则 | 级别 | 检查内容 |
|------|------|----------|
| SS-R001 | error | 文件类型：允许 `.md/.json/.py/.txt/.yaml/.yml/.csv/.html/.css/.js/.mjs/.cjs` 与 `.png/.jpg/.svg`；禁止 symlink；平台不支持的 `.ts/.sh` 等脚本报错 |
| SS-R002 | error | `muad.skill.json` 存在、JSON 合法；`name` 非空；`runtime` 只能是 `script`；`version` 为 semver；`platforms` 为字符串数组 |
| SS-R003 | error | `SKILL.md` frontmatter 的 `name`、manifest `name`、目录名三者一致 |
| SS-R004 | error | `entrypoint` 声明时必须指向包内存在的 `.py/.js/.mjs/.cjs` 相对路径。声明入口或含 scripts/ 直属脚本须有 invocation_contract，完整格式由平台验证 |
| SS-R005 | error | 声明了 `platforms` 的 Skill 必须 import 并使用 `requests`，且通过 `session-manager get-state --skill-name <skill>` 获取登录态；Skill 脚本不得使用 `--platform`（那是 agent 工作区/排查工具的入口） |
| SS-R006 | error | 业务请求统一使用 `requests`；禁止 `httpx` / `aiohttp` / `urllib.request` / `http.client` |
| SS-R007 | warning | 禁止手工拼装 CSRF / `TraceId` 等敏感头（仅检查 headers/cookies 容器；普通响应字段如 `{"traceId": ...}` 不告警）；Runtime Guard 对业务主机统一构造 |
| SS-R008 | error | 禁止用 `subprocess` / `os.system` 调用 `curl`、`wget`、`http` 或 `requests` 发业务请求 |
| SS-R009 | error | 异常路径不得只写 stdout，也不得 `exit(0)`；必须 stderr + 非 0（错误信封格式由 SS-R015 检查） |
| SS-R010 | error | 交付物写 `SKILL_OUTPUT_DIR`；状态/缓存/原始响应/过程数据写 `SKILL_DATA_DIR`；`/tmp` 只允许临时文件；其他绝对路径禁止 |
| SS-R011 | error | `session-manager get-state --skill-name` 的值必须是硬编码字符串，且等于 manifest `name` |
| SS-R012 | error | 不得硬编码内部 URL/内部地址；Skill 自带业务配置/密钥允许随包或数据目录提供，不按凭据报错（同 Agent 共享 data 可见，建议独立子目录并明确共享范围） |
| SS-R013 | error | Python 文件必须能解析（语法错误无法审查） |
| SS-R014 | error | `muad.skill.json.author` 必须存在且为非空字符串（作者姓名/工号/用户名） |
| SS-R015 | error / warning | 可证明的真实失败分支必须让 stderr 最后一条 JSON 为 `{"ok":false,"error":{"code":非空,"message":... ,"retryable":布尔}}`；缺 `ok=false`、缺 `error` 对象/码或码非法报 error；委托未知函数或动态生成无法确定时给 warning 提示复核，不误报合法包装 |
| SS-R016 | error | 默认入口与声明的 `invocation_contract` 通道（argv/stdin）、长选项、必填参数或布尔类型确定矛盾时报 error；缺失契约沿用 SS-R004；合法包装入口或纯知识包不拦截 |
| SS-R017 | warning | 大结果同时写文件并完整打印 stdout；提示校验实际输出上限，保留必要的小型结果（只提示共享同一 payload 的写法） |
| SS-R018 | warning | 共享 `SKILL_DATA_DIR` 状态直接覆盖或读改写缺少并发保护迹象；区分普通 `SKILL_OUTPUT_DIR` 交付物、原子替换与有版本/锁保护的写法 |
| SS-R019 | warning | `SKILL.md` 指令体积达到平台告警线（64 KiB）；提示按需拆分到 `references/`，导入硬上限（1 MiB）保持不变 |
| SS-R020 | warning | 疑似将同一最终文件跨目录重复搬运（如复制/同名文件写到输出目录）；排除必要格式转换、缓存和防止过程件误交付的处理 |

## 正反例

✅ 业务请求走 requests，登录态由 session-manager 提供

```python
import json
import subprocess

import requests

state_file = ...  # session-manager get-state --skill-name <skill>
response = requests.get(base_url + "/api/v1/items", headers={"Cookie": cookie})
```

Runtime Guard 会对业务 host 自动覆盖 `TraceId`/`X-Csrftoken` 并计数；Skill 不要手工拼装这两个头。

❌ 手工拼 Cookie/CSRF、直连 requests

```python
headers = {"Cookie": cookie_str, "X-CSRFToken": csrf}
requests.get(url, headers=headers)
```

✅ 交付物写 `SKILL_OUTPUT_DIR`，状态/缓存写 `SKILL_DATA_DIR`

```python
out_dir = os.environ.get("SKILL_OUTPUT_DIR")
if out_dir:
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as handle:
        handle.write(report)

data_dir = os.environ.get("SKILL_DATA_DIR")
if data_dir:
    state_dir = os.path.join(data_dir, "my-skill")
    os.makedirs(state_dir, exist_ok=True)
    with open(os.path.join(state_dir, "state.json"), "w", encoding="utf-8") as handle:
        handle.write(state)
```

❌ 把状态写进输出目录、写 Skill 根目录或其他绝对路径

```python
with open(os.path.join(out_dir, "last_session.json"), "w", encoding="utf-8") as handle:
    handle.write(state)
with open("/var/app/state.json", "w", encoding="utf-8") as handle:
    handle.write(state)
```

`/tmp` 只允许临时文件，不作为持久状态；静态检查对 `/tmp` 给 warning。

✅ 失败 fail loud 且带可解析错误信封（stderr 最后一条 JSON）

```python
if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "code": "SKILL_EXECUTION_FAILED",
                        "message": str(error) or "处理失败，请稍后重试",
                        "retryable": False,
                    },
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        sys.exit(1)
```

❌ 只有 `{"ok": false}` 没有 `error.code`，或失败写 stdout 并正常退出

```python
try:
    main()
except Exception:
    print(json.dumps({"ok": False}), file=sys.stderr)
    sys.exit(1)
```

```python
try:
    main()
except Exception:
    print("failed")
```

其他确定性/启发式规则要点：

- **SS-R016 调用契约**：`argparse` 的 `--long-option` 名称、`required=True` 与 `action="store_true"` 必须与 `SKILL.md` 的 `invocation_contract` 一致；`argv` 契约不接受位置参数，`stdin` 契约不接受 CLI 解析；契约里没有 `error.code` 时先查 SS-R013/SS-R004 所指问题。YAML 必填列表的短横线可与 required 同级，也可缩进。纯知识包/合法包装（入口只代理到别处）不拦截。
- **SS-R015 普通条件分支** 中，`if` 或 `else` 直接向 stderr 写出可识别的失败信封时，也要检查最后一条 JSON 对象是否完整。写出后重新给变量赋值不会改变此前的输出。
- **SS-R015 委托/动态**：如果失败分支调用项目内定义且能看出 json 错误信封的辅助函数，不报 error；调用未知函数、动态拼 JSON 或递归调用使最后写入无法静态确定时，给 warning 提示人工复核，不把不确定项当 error。
- **SS-R015/SS-R009 业务降级**：未以非零退出或抛错终止的 `except`/状态失败分支里，普通 stderr 文本或非错误字典诊断日志属于业务降级，不强制失败信封；只有可证明的失败信封（含 `ok`/`error` 字段）或终止失败的路径才严格检查，动态 stderr 无法判定时只给 warning 提示复核。
- **SS-R017 大结果**：只提示同一 payload 同时写文件和完整 print 的写法；大结果应把完整内容写入 `SKILL_OUTPUT_DIR` 附件，stdout 只打印有界摘要，小型状态结果仍可正常 print。
- **SS-R018 共享状态**：只针对 `SKILL_DATA_DIR` 共享状态写；普通 `SKILL_OUTPUT_DIR` 交付物不算。同目录临时文件 + `os.replace` 原子替换，或带 `revision`/版本 CAS/文件锁的读改写不报。
- **SS-R019 指令体积**：提示线 64 KiB，导入硬上限 1 MiB 不变；把大段规范拆到 `references/`。
- **SS-R020 重复搬运**：把已生成在别处的最终文件再复制到 `SKILL_OUTPUT_DIR` 给 warning；直接在输出目录生成最终文件即可，格式转换/缓存/防过程件误交付按语义审查豁免。

## 语义审查清单（模型执行）

以下问题无法由确定性规则可靠判断，跑完 `check.py` 后必须逐项核对：

- **文档与断言一致**：文档声称验证的 Cookie/CSRF/Host/静态头/Traceid，脚本是否真的断言了？GET 冒烟不能默认证明 CSRF；要么补状态变更请求，要么收窄文档。
- **Traceid 唯一性**：平台 Skill 是否连续请求并比较 `Traceid`？单请求只能证明有值，不能证明每请求独立。
- **stdout/stderr 契约**：stdout 是否只有一条机器可读 JSON？进度、诊断是否写 stderr？
- **退出码完整**：是否说明成功、参数错误、运行时失败、Traceid 重复、SDK 限额 `86` 的区别？
- **探测边界**：`--path` 是否有 allowlist，`--count` 是否有上限，避免测试 Skill 变成任意接口探测器。
- **限额 hard-exit**：SDK 触发限额会 `os._exit(86)`，脚本若要在终止前输出汇总，必须在最后一次请求前打印，不能依赖 `finally`/末尾代码。
- **产物 best-effort**：写 `SKILL_OUTPUT_DIR` 失败不得吞掉已经成功的 stdout 结果。
- **常量收敛**：平台名、接口路径不要在多处重复；从共享常量或 manifest 读取。
- **接口语义**：不要把 `healthEndpoint` 当作业务冒烟接口；健康检查不保证返回用户/Traceid。内部 endpoint 路径在文档中用占位符。
- **非 Python 脚本边界**：`.html/.css/.js/.mjs/.cjs` 可以用于本地渲染、模板和浏览器交互；若其中出现平台登录态、凭据、业务请求或网络访问，必须要求迁到 Python（`requests` + `session-manager`）。

## 稳定性与停止条件

- 报告中的 `Fingerprint` 标识被审代码快照；相同 fingerprint 的重复语义审查应可比较，结论差异视为审查员判断差异，不是代码变化。
- 高：让“通过”结论不可信，或破坏 stdout/stderr、退出码、限额告警、安全边界；必须修。
- 中：文档/实现不一致、边界不足或明显维护性问题；建议修，但不单独阻塞上传，除非影响正确性。
- 低：风格、示例、命名；记录到 backlog，可延后。
- 停止条件：确定性检查 PASS，且语义审查无“高”级问题 → 可上传。同一 fingerprint 下新增的“中/低”问题不要求无限重跑追平。

## 说明

- 规则 ID（`SS-Rxxx`）是内部追踪与抑制标识，不要求 Skill 作者理解；面向用户的报告必须先描述**问题是什么、影响是什么**，规则 ID 只做括号备注。

- `SS-R007` 与 `SS-R017`–`SS-R020` 是 warning（`SS-R015` 对委托/动态生成的不确定项也降为 warning），不阻断提交；其余确定性规则为 error。
- 规则只覆盖可确定判断的模式。语义问题（触发描述、节点粒度、业务正确性）由模型按 `SKILL.md` 流程审查。
- 兼容性：存量 Skill 不做上传拦截，审阅结果用于管理员审批与逐步迁移。
