# agent-run-effectiveness · 本地复现基线

2026-12-23 · 对照 `27db8d02`（`main`，含 `758e02b2`）· 关联 [PRD](agent-run-effectiveness.prd.md) A01/A02/A06/A09、I02/I03/I05/I06、C01/C02/C04

## 1. 方法与范围

纯本地进程内复现，使用临时目录、真实实现函数与内存替身，不连接 dev 库、Redis 或任何服务；不修改生产代码。脚本：

```bash
uv run python .data/acceptance/agent-run-effectiveness/baseline_repro.py \
  --out .data/acceptance/agent-run-effectiveness/baseline-2026-12-23.json
```

环境：macOS arm64（Apple M5 Pro）、Python 3.12.13、uv 0.11.24、本地 APFS 临时目录。原始结果保存于 `.data/acceptance/agent-run-effectiveness/baseline-2026-12-23.json`（`.data/` 不入库，本文件记录摘要）。

附带既有定向用例：`uv run python -m pytest -q tests/agent_core/test_runner.py::test_max_turns_budget_finalizes_without_extra_model_call tests/skills/self_skill_review/test_check.py` → **23 passed**。

## 2. 复现结果（每一项均已在当前代码复现）

### 2.1 输出与共享存储

| 项 | 复现结果 | 说明 |
|---|---|---|
| I02 首次登记双次读取+哈希 | 16 MiB 文件：`collect_outputs` 哈希 **16,777,216 B（1 次 `sha256`）**，随后 `stage_stream` 再哈希 **16,777,216 B（1 次）**，合计 **33,554,432 B = 2.0×**；本机中位耗时 collect 6.347 ms、stage 9.588 ms。100×1 KiB 小文件 collect 中位 7.801 ms | `contracts.collect_outputs` → `immutable.copy_stream_to_temp` 两次读全文；与代码路径一致 |
| I03 复制方式 | 同一 16 MiB 源：Python 1 MiB 分块 `copy_stream_to_temp` 中位 **8.404 ms（1,903.9 MiB/s）**；`shutil.copyfile` 中位 **2.815 ms（5,683.9 MiB/s）**；macOS `os.sendfile` 文件→文件报 `Errno 38 Socket operation on non-socket`（仅支持 socket）；无 `os.copy_file_range` | 仅本机 APFS 同卷参考值；`shutil.copyfile` 的收益需再核对内部是否走 `fcopyfile` 及跨卷/校验语义，不能直接替换 |
| I05 `_publish_offline` 整文件读入 | 16 MiB 文件：`tracemalloc` 峰值 **16,786,421 B ≈ 1.00× 文件大小**（3 次一致） | `sandboxed._publish_offline` 用 `read_bytes()` 整文件进内存后再写 |
| I06 `append` 读旧全文 | 既有 16 MiB + 追加 4 B：合并后 **16,777,220 B** 哈希一次，`tracemalloc` 峰值 **33,564,606 B ≈ 2.00× 既有大小** | `_prepare_append_row` 先 `read_bytes()` 旧全文，再 `existing + content` 与 `stage_bytes(merged)` 共存 |

### 2.2 执行工具与模型可见行为

| 项 | 复现结果 | 说明 |
|---|---|---|
| A01 校验信息 | `read_attachment(limit=0)` → `SCHEMA_INVALID` `invalid tool arguments: limit must be >= 1`；`limit=20001` → `... must be <= 20000`；`offset=-1` → `... must be >= 0`；`search_skill_resource(context_lines=99)` → `... context_lines must be <= 10` | 边界与 schema 一致、带字段与范围；**不含合法示例**。未复现"有效样例被误拒" |
| A02 草稿版本报错 | 仅传 `draft_id`（省略 `expected_revision`）调 `write`/`submit` → `COMMON_VALIDATION_ERROR` "expected_revision must be a positive integer"（实际问题为缺失）；`expected_revision=0` → `SCHEMA_INVALID` "invalid tool arguments: expected_revision must be >= 1" | 缺省路径误导性文案已复现；非正整数在 schema 层已被拦截 |
| A06 轮次耗尽无汇总 | `max_turns=4`，模型连续 4 次返回工具调用：`model_requests=4`、`turns=4`、`tool_calls=3`、`status=BUDGET_EXCEEDED`、`final_text=""` | 第 4 轮未执行的工具不再调用模型，也没有强制总结回合；既有单测 `test_max_turns_budget_finalizes_without_extra_model_call` 正是锁定该行为 |
| A09 附件读取工具双套实现 | 见下表 | 两套仍在并行；schema 字段一致，描述与行为已漂移 |

**A09 对照（同一输入，Runtime `AttachmentToolSet` vs Worker `AttachmentReadTools`）**：

| 对比项 | Runtime | Worker |
|---|---|---|
| `read_attachment` 描述 | "Read the content of a file the user sent … Returns extracted text for documents; …" | "Read a text attachment/tool result in segments. …" |
| `view_image` 描述 | "Attach a previously sent image to the conversation again …" | "Re-open an image attachment as an image message for the model." |
| `read_attachment` 读图片 | 返回普通结果文本：`这是图片附件 <id>（pic.png），不能当文本读；如需查看请调用 view_image。` | 抛 `ATTACHMENT_TYPE_UNSUPPORTED`：`图片附件 <id> 不能当文本读；请调用 view_image` |
| `read_attachment` 读 DOCX | 抽取成功：`[doc.docx]\nhello from docx\n（片段 0–15 / 共 15 字符）` | 抛 `ATTACHMENT_TYPE_UNSUPPORTED`：`doc.docx：非文本附件（application/...wordprocessingml.document）不支持 read_attachment` |
| `view_image` 成功文本 | `已重新附上图片（附件 ID <id>）：pic.png` | `已重看附件（附件 ID <id>）：pic.png）；图像内容已作为下一条消息附加。` |
| `limit=0`/`20001` 直达 handler | `ATTACHMENT_LIMIT_INVALID`（附区间） | 不报错，返回空片段/全文（正常调用先经 schema，两边都会是 `SCHEMA_INVALID`，见 A01） |
| `view_image` 非图片 | `ATTACHMENT_TYPE_UNSUPPORTED`：`附件 <id> 不是图片，无法重看` | 同码同文案 |

### 2.3 系统 Skill 契约

| 项 | 复现结果 | 说明 |
|---|---|---|
| C01/C03 错误信封提取 | `_find_error_envelope({"ok": false}, depth=0)` → `None`；`_normalized_error('{"ok": false}')` → `None`；带 `{"ok": false, "error": {"code": "INVALID_ARGUMENTS", ...}}` 可解析出 code/message/retryable | 官方正例的失败输出在 Runtime 侧取不到错误码，与 `finalization/render.py` 要求 `error.code` 一致 |
| C02 审查器接受官方正例 | 在 `tests/skills/self_skill_review/fixtures/compliant-skill` 的 `scripts/run.py` 追加 `rules.md:79` 正例（stderr `{"ok": false}` + `sys.exit(1)`），运行 `skills/self-skill-review/scripts/check.py --format json` → **exit 0，0 error，0 warning，SS-R009 无发现** | 规则正文、正例与检查器三者自洽，但产物与 Runtime 信封契约不一致 |
| C04 系统包 ZIP 漂移 | `self-skill-creator.zip` 与目录 9/9 文件、manifest 同为 0.1.7，但 `SKILL.md`、`references/http-headers.md`、`references/skill-manifest.md`、`references/skill-output-dir.md` 4 个文件内容不同；`self-skill-review.zip` 4/4 文件、0.1.7，但 `SKILL.md`、`references/rules.md`、`scripts/check.py` 3 个文件不同（两包 manifest 本身一致） | 已发布 ZIP 与工作树不一致实锤 |

## 3. 未覆盖 / 下一步

- 本基线只覆盖进程内可稳定复现的代码路径；A03/A04/A05/A07/A08、I01/I04/I07 需要生产导出轨迹、真实服务栈或目标存储，尚未在本轮复现。
- A09/I02/I03/I05/I06 的数值是本机 APFS 临时目录口径，不是目标 NFS/RWX PVC 基线；跨卷、多节点、并发、DB 连接池与事件循环指标留待目标环境/隔离栈补充。
- 下一步进入设计阶段时，以本基线为对照：修复 A02 报错、A06 轮次耗尽收尾、I02 单遍读取/哈希、I05/I06 有界复制、C01–C04 契约与打包，以及 A09 合并与模型可见差异清单。
