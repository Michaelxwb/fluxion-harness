# Run 崩溃：证据含 NUL 字节导致审计表写库失败（COMMON_INTERNAL_ERROR）

- 日期：2026-11-27
- 状态：**待人工验收**（修复已完成并通过本地回归，等待人工在真实环境验证）
- 影响 Run：
  - `f875cdfb-b7c4-4393-b332-acc100605a35`
  - `053aae47-f8ba-4943-91ca-619eddc12df6`
- 终止码：`COMMON_INTERNAL_ERROR`
- 关联 Run（同类空转，单独记录）：`71eab774-3633-4e39-9064-d217bc90185f`

## 现象

用户在 MSS 风险排查通道的会话中，模型采集到含 `/proc/*/cmdline` 的命令输出后，Run 以
`COMMON_INTERNAL_ERROR` 结束，用户侧提示「未观察到业务执行结果」。表现为一次正常运行中途
「突然失败」，与模型、MCP 审核均无关。

两个 Run 的最终答复完全相同：

```
执行未完成。
原因：执行过程中发生错误，已停止。
终止码：COMMON_INTERNAL_ERROR
证据状态：未观察到业务执行结果
```

## 根因（已确证）

工具执行证据（`evidence_preview`）在落库 `runtime.tool_call_audit` 时，携带了 **NUL 字节（`0x00`）**，
PostgreSQL 的 `text`/`jsonb` 列不接受 `\x00`，`INSERT` 抛出编码异常，事务失败，进而把整个 Run 拖垮。

runtime 容器日志实锤（两个 Run 同一异常）：

```
asyncpg.exceptions.CharacterNotInRepertoireError:
  invalid byte sequence for encoding "UTF8": 0x00
[SQL: INSERT INTO runtime.tool_call_audit (... evidence_preview) VALUES (...)]
```

触发命令（两次均为同一 procfs 命令）：

- `f875cdfb`：`cat /proc/3193/cmdline`（tool_call_id `chatcmpl-tool-85d142954f85f0de`）
- `053aae47`：`cd mss && python3 ... 'cat /proc/3193/cmdline' ...`（tool_call_id `chatcmpl-tool-9f4a7d36a065f829`）

### 失败链路

1. 模型执行 `cat /proc/<pid>/cmdline`，procfs 以 `\x00` 分隔参数，stdout 含 NUL 字节；
2. `evidence.preview` 原样带入 NUL → `INSERT INTO runtime.tool_call_audit` 抛
   `CharacterNotInRepertoireError: invalid byte sequence ... 0x00`；
3. `tool_round_results_failed`（`muad_agent_core.agent.runner`）；
4. `run_segment_failed exception_type=DBAPIError`（`run_service`）；
5. `finalization_failure_hint_missing code=COMMON_INTERNAL_ERROR`（`finalization.render`）；
6. Run 以 `COMMON_INTERNAL_ERROR` 终止。

### 为什么是确定性 bug

`/proc/*/cmdline`、`/proc/*/environ`、二进制文件、部分 `/etc/shadow` 内容的输出天然含 NUL。
只要模型读到这类内容，审计写入必炸，Run 必崩——与具体模型、具体任务无关，**必然复现**。

## 修复方案

在「证据/入参预览落库前」统一清洗 NUL 及 PostgreSQL 不接受的非法控制字符，与现有脱敏
（`redact_text`）在同一处完成，避免两处漂移。

- `packages/agent-core/src/muad_agent_core/tools/outcome.py` → `bounded_preview()`：
  在 `redact_text` 之后增加 `_strip_nul`（去除 `\x00`）。
- `apps/agent-runtime/src/muad_agent_runtime/application/executor.py` → `_preview_args()`：
  入参预览同样清洗 NUL，避免命令参数里的 NUL 漏进 `args_preview_json`。

> 说明：只清 `\x00` 而非全量剔除控制字符，是因为换行/制表等控制字符在预览里是合法且有信息量的；
> PostgreSQL 文本列唯一硬性拒绝的就是 `\x00`。如需更严格的清洗可另行评估。

## 验证

新增单元测试：

- `tests/agent_core/test_outcome_parser.py::test_shell_outcome_evidence_strips_nul_bytes`
  —— 含 `\x00` 的 stdout 经 `shell_outcome` 后 `evidence.preview` 不含 NUL，非 NUL 内容（`app.py`）保留。
- `tests/agent_runtime/test_execution_audit.py::test_tool_args_preview_strips_nul_before_it_reaches_the_audit_table`
  —— `_preview_args` 对含 `\x00` 的参数值清洗后不含 NUL，非 NUL 内容与其它键保留。

已执行的回归：

- `pytest tests/agent_core/test_outcome_parser.py -q` → **12 passed**（含新增用例）。
- `ruff check` 改动 4 文件 → All checks passed。
- `mypy` 改动 2 个源文件 → Success: no issues found。
- 容器（Linux 真实运行时，`muad-runtime`）内直接调用：
  - `strip_nul('a\x00b')` → `'ab'`
  - `_preview_args({'command': 'cat /proc/3193/cmdline\x00\x00python'})` → `'cat /proc/3193/cmdlinepython'`，无 NUL
  - `shell_outcome(stdout='\x00python\x00-u\x00app.py\x00')` → evidence `'python-uapp.py'`，无 NUL

> 说明：`tests/agent_runtime/test_execution_audit.py` 依赖 PostgreSQL 且导入 Unix-only 的 `resource`
> 模块，无法在 Windows 本地直跑；其逻辑已在 Linux 容器内等价验证，完整 fixture 运行交由 CI 回归。

## 状态变更记录

- 2026-11-27：记录问题，定位根因（Postgres 拒绝 `\x00`）。
- 2026-11-27：完成修复与本地/容器回归，状态置为**待人工验收**。
