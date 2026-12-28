---
{"description":"人工验收场景","requirement":"agent-run-efficiency"}
---
# agent-run-efficiency 验收场景

> 这是给**人工测试者**使用的验收清单，不是 E2E 代码或测试注册表。
> 每个场景保留 S-/E-/B- 编号，供 design 和 Task 的 `Scenarios` 字段引用。
> 步骤用界面动作、CLI 命令或 API 请求描述；期望写用户可观察的结果，避免内部函数名和实现细节。

## S-01 大文件 Skill 输出流式登记且不阻塞其他请求

- **负责**：待 plan（FEAT-07）
- **前置**：
  - 已部署本次版本的服务（Runtime/Worker/Console），配置两块 RWX PVC（workspace / artifacts）
  - 测试账号可发起 Run，可创建一个会生成 16MiB 文件的 Skill（或测试草稿）
- **步骤**：
  1. 发起执行，让 Skill 在 `SKILL_OUTPUT_DIR` 写出 16MiB 文件并正常结束。
  2. 在该执行收尾登记进行时，同时发送另一条普通对话请求。
  3. 执行完成后查看会话附件/产物下载，对比文件大小与校验和（下载后本地计算 SHA-256）。
- **期望**：
  - 产物成功出现在会话附件/运行产物中，大小与校验和与 Skill 写出的文件一致。
  - 并发中的另一条请求保持响应，不出现整个服务卡顿/超时。
  - 无“产物文件已变化/登记失败”错误，无 staging 残留影响后续登记。
- **实际结果**：通过（企微实测 + 最终 HEAD 补充实测）：run `6e93b9d0-61f6-414a-bdb6-7ad95d390987` 生成 16MiB `OUTPUT` artifact `822c2fa6-e0fc-40bb-bdab-f947d6fb0f32`（大小 16,777,216、实际 SHA-256 与 checksum 一致），并发第二会话简单 Run `899c44d5-f5f3-4324-9f68-75b05f35ff62` 在 run1 运行期间 2.16s 完成；`.staging` 无残留；证据 `.data/acceptance/agent-run-efficiency/evidence/S-01.json`、`S-01-wecom.png`。2026-12-23 最终 HEAD `72dc39da` 通过原企微会话身份经 Runtime `/v1/runs` 复测 run `ae018893-d49f-40e9-a2b4-8f26df23cf1e`：16,777,216B `OUTPUT` artifact `81129992-3cb6-4cc3-b2fd-4461696010eb` 落盘实际 SHA-256 与 checksum `sha256:341a...` 一致、`.staging` 无残留；证据 `evidence/final-big-output.json`。大附件交付排查（2026-12-23 10:07–10:11）：16MiB 企微分片上传实测约 31s（32×512KiB 逐片），默认出站读超时 30s/网关等待 10s 下 S-01B/C 均得 UNKNOWN/ReadTimeout，但连接器仍在超时后完成上传并由企微 ack（`11c322b4...` 10:09:40.874）；本地将既有配置 `EGRESS_HTTP_READ_TIMEOUT_SEC=60`、`DELIVERY_STREAM_WAIT_SEC=60` 后复跑 run `4cac2ff1-d3ba-4e90-a876-358951dcc227`：artifact `8e06dcee-3193-4550-9210-5aa42328955a` 16,777,216B、同 checksum，delivery `DELIVERED`（ATTACHMENT part DELIVERED，10:11:33 ack），证明大文件最终交付成功；默认超时小于 16MiB 上传耗时为既有通道配置边界，本次未改默认值。证据 `evidence/final-S-01{D,B,C}.json`、`final-S-01D-connector.log`。

## S-02 长会话下当前 Run 工作集优先保留、不再反复重读

- **负责**：待 plan（FEAT-01）
- **前置**：
  - 同一会话已积累较长历史（可复现 `a64b2da8`/长会话形状）；预算配置为生产值（251904/32768）
- **步骤**：
  1. 发起一次读取草稿文件（如 `scripts/push_entry.py`）后继续多轮工具操作的 Run。
  2. 查看 Run 导出中的 `CONTEXT_COMPACTED` 事件与工具调用序列。
  3. 对比：本轮刚读取的文件结果是否仍以完整内容保留在后续请求中，而非被 `older` 历史挤出并降级为占位。
- **期望**：
  - 当前 Run 最近读取的工具结果优先完整保留；历史旧组先被裁剪/降级；降级可见。
  - 同时记录：工作集保留率、实际重复读取率、Token 消耗、任务完成率；用真实 Run A/B 或统计样本比较（固定轨迹回放只验重建/压缩结构，不证明调用次数下降）。不承诺 185+ 轮零降级，不把“同一 label 每请求重复记 degraded 的事件数”或压缩事件数当重读次数；已知 842/974 重复集中 5 Run、427 次在无降级 Run、`a64b2da8` 重读早于首次降级记录。
- **实际结果**：通过（企微实测 + 最终 HEAD 真实长会话 A/B）：run `01d9f760-0808-4a2f-be49-8c0ccfdd7aa9` 在同 Run 读取 50 个草稿文件，产生 5 次 `CONTEXT_COMPACTED`（预算层压缩；最近 `references/f49.md` 完整保留并准确复述 `END-49`，较早 f00-f39 被裁剪、部分结果外置为带 `read_hint` 预览）；导出 `exports/01d9f760-0808-4a2f-be49-8c0ccfdd7aa9.zip` 显示 `history_budget_tokens=251904`、`degraded_occurrences=10`、`degraded_unique_results=40`。2026-12-23 同历史克隆库真实 A/B（baseline `293880e6` vs HEAD `72dc39da`，同一 10×17KB 夹具草稿、10 次读取+2 技能+中段隐蔽 token 回忆，各 2 轮；真实 Runtime/Model/Worker）：baseline `03a99e5e...`/`c61adc94...` 模型调用 19/24 次、Token 1,525,126/1,955,309、重复读 5/10 次、初始工作集保留率 0/0；current `692d5e08...`/`dc0d1be1...` 为 13/13 次、Token 1,013,695/1,017,071、重复读 0/0 次、保留率 1.0/1.0；完成率均 2/2；current 导出压缩统计 `degraded_occurrences=0` 且丢弃旧历史组 185/203。说明：桌面锁屏后最终复测经 Runtime `/v1/runs` 以原企微会话/入口身份提交，真实模型/工具/服务链路；证据 `evidence/long-ab-{baseline,current}-{1,2}.json`、`exports/long-ab-*.zip`。

## S-03 `skill_draft read` 分段读取并支持外置引用续读

- **负责**：待 plan（FEAT-01）
- **前置**：
  - 草稿中存在大于 32KB 的文本文件（如 `scripts/run.py`），以及一个二进制文件/目录
- **步骤**：
  1. 让 Agent 调用 `skill_draft read` 读取大文本文件（不带分页参数），观察返回的分页字段。
  2. 按返回的下一页偏移继续读取，直到 `truncated=false`，核对拼出的内容与草稿文件一致。
  3. 若该次结果已被外置为产物，查看工具结果中的 `read_hint`，并按提示用 `read_attachment` 分页读取原文。
  4. 用大于总行数的 `offset_line` 读取。
- **期望**：
  - 首次读取返回可分页字段与下一页偏移；按偏移续读可完整还原文件内容。
  - 越界 `offset_line` 返回空内容 + `truncated=false`（与 `read_skill_resource` 同语义），不报参数错误；非法类型/范围（负数、非整数、超上限）才返回参数错误。
  - 外置结果明确提示如何用 `read_attachment(artifact_id, offset, limit)`（单页上限 20000 字符、可用 cursor/offset 续读）恢复完整内容。
  - 二进制文件/目录不按文本分页，保持原有结构行为。
- **实际结果**：通过（企微实测）：run `44899f06-9338-476a-9d9d-28096de44e6c` 对 `scripts/big.py`（39780B/1000 行）默认分页返回 `next_offset_line=200`/`truncated=true`，按 offset/limit 连续读取行号连续；`offset_line=999999` 返回空 `content`、`truncated=false`；`assets/blob.bin` 返回 `encoding=base64`；目录返回 entries。外置引用续读由 run `2064f821-6225-402e-b733-4f1f5e0cbec5`（40KB stdout 外置 artifact `db96c50e-b53c-415b-8272-e5ce3de7466c`，`read_hint` 提示 `read_attachment`，`read_attachment` 读回出现 `LARGE-STDOUT-`）验证；证据 `S-03-E-04.json`、`B-01-S-03-ext.json`。

## S-04 未修改草稿重复 review 第二次即停止

- **负责**：待 plan（FEAT-01）
- **前置**：
  - 有一个 `self-skill-review` 可发现的草稿，固定在一个 revision 且有未修复发现项（errors>0；含 warning 场景可另测）
- **步骤**：
  1. 对 revision 6、errors=3 的草稿执行第一次 review，记录 findings/warnings（基线，允许继续）。
  2. 修改草稿到 revision 7，但 errors 仍为 3、findings/warnings 内容发生变化；执行第二次 review，应允许继续（不被误判为相同结果）。
  3. 不修改 revision 7 草稿，在同一 Run 内立即执行第三次 review；观察 Run 状态与提示，确认不再等待第 5/6 次。
  4. 另起一组：同样经历 revision 6/errors=3 与 revision 7/errors=3+findings 变化的第二次 review 后，模拟 Run 检查点恢复（进程/服务重启后恢复同一 Run），不修改草稿再 review 第三次；确认恢复后仍立即停止。
  5. 修改草稿使 revision 前进且 errors 严格减少（或 errors=0）后再 review，确认不会误判为无进展并可继续。
  6. 用户在下一轮新消息中明确要求“再复核一次”或开启新 Run（使用不同检查规则/findings 摘要变化）时，确认重新获得一次检查机会，不被上一 Run 的自动停止状态误伤。
- **期望**：
  - 同一 Run 内第一次基线继续；第二次新 revision 但 errors 未改善、findings/warnings 有变化时允许继续；第三次同 revision 且 findings/errors/warnings 摘要相同立即停止并提示先修改草稿（`SKILL_REVIEW_NO_PROGRESS`/NO_PROGRESS），无需等待第 5/6 次。
  - Run 检查点恢复后仍保存最近一次检查结果与历史最佳进展，第三次相同 review 仍立即停止。
  - 只有新 revision 且 errors 严格低于历史最佳（或 errors=0）才视为进展重置计数；用户明确要求复核/新 Run/不同检查摘要不会过早停止；未修改草稿不会继续消耗自动 review 轮次。
- **实际结果**：部分通过：同一 Run 连续两次相同 review 后立即以 `RUN_NO_PROGRESS` 停止（run `785dc254-6e40-4942-8367-c2cdebacce14`，turn=2，第二次后无第 5 次等待）；同草稿在新 Run `5078194d-f496-4bb4-9434-dc724d60d117` 可重新获得一次 review 机会（未被前一 Run 状态误伤）。revision 前进+findings 变化/errors 严格下降/检查点恢复分支由自动化测试 `test_failure_state.py` 等覆盖，未逐项在企微实跑。

## S-05 同 Agent 多 Skill 共享工作区数据且草稿目录受保护

- **负责**：待 plan（FEAT-04）
- **前置**：
  - 同一用户与同一 Agent 下有两个已发布 Skill（或测试 Skill A/B）及至少一个草稿（有 `skill-drafts/`、`draft-tests/<id>/data`、`.draft-activity`）；同用户另有一个不同 Agent 的 workspace 用于隔离核对
- **步骤**：
  1. 用 Skill A 向其 `SKILL_DATA_DIR` 写 `companies.json`、在 `cache/` 下写一个缓存文件；用 Skill B 读取 A 写的 `companies.json`，再向同一共享 `data/` 写 `incidents.json` 后由 A 读取。
  2. 分别再次执行 A、B，确认两者看到同一份共享 `data/`；核对 A/B 如使用独立缓存子目录（如 `cache/a`、`cache/b`）不互相覆盖。
  3. 通过 `execute target=workspace` 执行 `ls -la /workspace`、`/workspace/data`、`/workspace/skill-drafts`、`/workspace/draft-tests`；确认共享 `data/` 可访问、`skill-drafts` 与 `draft-tests` 不可见、整个工作区不存在 `.muad`（无 PRIVATE_ROOT）。
  4. 用宿主侧工具（`read_workspace_file`、`deliver_artifact(path)`、`MEDIA:`/最终附件）尝试读取/登记 `skill-drafts/...`、`draft-tests/...` 及指向它们的符号链接；同时确认合法共享 `data/` 路径仍可读/可登记。
  5. 通过草稿测试执行目标查看草稿的 `SKILL_DATA_DIR` 内容，确认草稿数据与原正式共享数据隔离。
  6. 切换到同用户的下一个不同 Agent，确认其看不到上一个 Agent 的 `data/` 业务数据。
- **期望**：
  - 同 Agent 下 A 写入的 `companies.json` B 可直接读取，B 写入的 `incidents.json` A 可直接读取；原有“企业信息→事件分析/情报/卡片”业务流保持可用；不同 Agent 之间仍隔离。
  - `skill-drafts`/`draft-tests` 对 workspace/skill/宿主工具隐藏或明确拒绝（含符号链接目标）；共享 `data/` 不被误拒绝；不存在 PRIVATE_ROOT/`.muad` 目录或迁移。
  - 草稿测试只能看到本草稿数据；共享业务数据目录与草稿目录边界清晰。
- **实际结果**：通过（共享数据与宿主拒绝实测；本地 dev 服务为 `dev-unsafe`，无 `/workspace` 挂载点）：run `cf294e44-1815-4ffb-b4de-0bacddb56b11` A/B/C 共享同一 `data/`，A 写 `companies.json` 与 `cache/a/state.json`，B 读 companies 写 `incidents.json`/`cache/b/state.json`，C 读两者写 `intelligence.json` 并产出 `shared-summary.json`；草稿测试数据隔离见 run `f55f1052-4910-4086-8d8e-2c8217a125f9`（data_dir 位于 `draft-tests/<id>/data`）。宿主拒绝见 E-06；bwrap `/workspace/skill-drafts`/`draft-tests` 空挂载隐藏由 `tests/agent_core/test_shared_workspace_data.py` 断言（63 passed 全套），无 PRIVATE_ROOT/`.muad`。

## S-06 同 Agent 跨 Skill 并发、共享写规范、草稿 reset 与配额/TTL

- **负责**：待 plan（FEAT-04/06）
- **前置**：
  - 同 user+agent 下两个正式 Skill A/B；可同时发起两个 Run/工具调用或定时任务与手动执行
- **步骤**：
  1. 并发执行 A 与 B：分别向共享 `data/` 的不同业务文件（如 `companies.json`、`incidents.json`）写入，并在各自缓存子目录写文件；按开发规范对同一文件使用同目录临时文件+`os.replace` 或业务并发约定。
  2. 模拟定时任务与手动执行先后修改同一份业务数据，按业务约定（版本检查/互斥更新或用户确认）核对结果；检查不存在半写/损坏文件。
  3. 修改共享文件 `companies.json` 后由 A 再次读取，确认读到新内容（版本变化后的重读有效，不算无效重复）。
  4. 在 Agent 工作区写入较多文件触发配额告警/拒绝（按现有测试参数）；让空闲 workspace 超过 TTL，确认草稿活动仍通过原位 `.draft-activity` 保活，无草稿活动的 workspace 正常清理。
  5. 执行一次草稿测试 `reset_data=true`，确认只清本草稿 `draft-tests/<draft_id>/data`，不动正式共享 `data/` 或其他草稿。
- **期望**：
  - 同 Agent 多 Skill 并发读共享数据正常，业务文件无覆盖/串写/半文件；缓存独立子目录不冲突；平台不按 Skill 限制目录、不提供全局锁，并发写按业务约定处理。
  - 共享文件被其他 Skill/定时任务修改后，再次读取得到新版本内容且不误算为无效重复。
  - 配额/TTL 保持现有 workspace 整体单树行为（共享 `data/`、草稿、outputs 等计入）；不新增双目录/每 Skill 扫描；`.draft-activity` 保活不变；草稿 reset 只清本草稿。
- **实际结果**：部分通过：并发 run `dd713d8f-bc2a-4c76-a162-fcf2af96f5cb`（chat1 A）与 `4045cbb7-92f2-48ce-b8b0-cc5e439fcef8`（chat2 B/C）时间重叠且最终 `companies/incidents/intelligence/cache/a/cache/b` 均为合法 JSON、缓存子目录互不覆盖；草稿 `reset_data=true` run `f55f1052-4910-4086-8d8e-2c8217a125f9` 清除了预置 `stale.txt` 且正式 `data/companies.json` 与 `.draft-activity` 保留；配额/TTL 由 `tests/agent_runtime/test_workspace_maintenance.py` 等自动化回归覆盖，未在企微侧修改线上配额参数实测。

## S-07 导出可核验冻结预算与压缩统计双口径

- **负责**：待 plan（FEAT-01/06）
- **前置**：
  - 新 Run 已结束（建议包含长会话/多次压缩/存在失败节点但 Successful 的 Run）
- **步骤**：
  1. 在 Console 运行详情导出该 Run 的链路包（report.json/CSV）。
  2. 查看 `effective_budget.history_budget_tokens`、压缩事件与统计字段。
  3. 查看一个 `execution.outcome=SUCCEEDED` 但存在失败节点的导出的文件名状态。
- **期望**：
  - `history_budget_tokens` 显示实际冻结值（如 251904），不再显示为 `***`。
  - 导出可区分：丢组压缩、marker-only、degraded 事件数（occurrences）与按 tool_call_id/资源版本去重的唯一结果数（`degraded_call_ids`）、summary 触发次数/压缩字节数。
  - 有失败节点的成功 Run 文件名仍为 `partial`（有意命名保留，不被“统一”改坏）。
- **实际结果**：通过（真实导出包）：run `01d9f760-0808-4a2f-be49-8c0ccfdd7aa9` 导出 `exports/01d9f760-0808-4a2f-be49-8c0ccfdd7aa9.zip`，`execution.snapshot.effective_budget.history_budget_tokens=251904`（未打码），`summary.compaction` 含 `budget_fired=5/groups_dropped=227/dropped_records=385/marker_only=0/degraded_occurrences=10/degraded_unique_results=40/summary_fired=0`，timeline 含 `degraded_call_ids`；成功但有失败节点的 run `f95d7f1e-71fb-405b-97f5-a94b4b0a695a` 导出文件名 `run-...-partial.zip`，失败 run `785dc254-...` 为 `-failed.zip`。2026-12-23 最终 HEAD 长会话导出 `long-ab-current-1/2` 显示 `history_budget_tokens=251904`、`budget_fired=6`、`degraded_occurrences=0`、丢弃旧组 185/203、丢弃记录 243/268。

## S-08 Skill 自带密钥配置上传、读取、review、submit 与执行

- **负责**：待 plan（FEAT-05）
- **前置**：
  - 测试账号可创建草稿/导入 Skill 包；准备含测试用 apikey 字段的 `config/ti_source.json`（可被旧扫描识别的形状，如 `api_key = "..."`）
- **步骤**：
  1. 通过导入 Skill 包、草稿 `skill_draft write` 上传包含 apikey 的配置文件；对草稿执行 `skill_draft review` 与 `skill_draft submit`。
  2. 用 `skill_draft read` 读取该文件；用草稿/正式 Skill 执行读取该配置并打印是否配置（不依赖真实外部接口）。
  3. 对包含业务密钥配置的草稿执行内置 `self-skill-review`，查看 `--format json` 的 findings；另构造一个含硬编码内部 URL 的草稿对照。
  4. 查看运行记录、导出与平台日志。
- **期望**：
  - 平台导入/保存/读取/review/submit/执行均不被 `SECRET_DETECTED`/`SECRET_SCAN` 拦截；文件内容原样保存、读取、执行不被替换或打码。
  - `self-skill-review` 不再对业务密钥硬编码报 `SS-R012` 凭据 error；硬编码内部 URL 仍按 `SS-R012` 报错；其余 SS 规则/报告格式不变。
  - 共享数据中的业务密钥边界：若业务密钥写入同 Agent 共享 `data/`，该 Agent 下其他正式 Skill 可读取（属于共享范围）；建议自身密钥放独立子目录/明确共享范围；平台 Owner 凭据不得进入共享目录或日志/导出。
  - 平台全局日志、事件、导出仍按既有 redaction 对 `api_key/token` 等形状打码；平台自身模型/Bot/MCP/用户凭据的既有 canary 用例不回归。
- **实际结果**：通过（企微+平台实测 + 最终 HEAD 补充实测）：导入含 `config/ti_source.json` 业务 key `sk-e2e-business-secret-...` 的正式技能并绑定成功；run `835a24d7-c9a0-46c8-addb-dccc7a6ad356` 草稿 read 工具结果原样返回明文 key、review 无 `SECRET_SCAN`/无 error（warn 仅 PLATFORMS）、submit 成功产出 artifact `2ba0538f-a23d-464d-9916-b8bccc017e76`；run `f95d7f1e-71fb-405b-97f5-a94b4b0a695a` 正式技能执行配置读取成功（configured=true，key_length=37）；self-skill-review 对含业务密钥草稿 exit 0 无 SS-R012，对内部 URL 草稿 exit 1 报 SS-R012 error；正式/草稿 artifact 原 zip 字节含明文 key（`S-08-artifacts.json`），导出 `exports/835a...zip` 已按 redaction 将嵌套 JSON key 脱敏为 `***`，`sk-e2e-business-secret` 未出现在日志与导出中（修复 commit 96c04684）。2026-12-23 最终 HEAD run `271febfe-7f5d-459c-b380-e898c21e1eb1`：正式技能 exit 0 `configured=true/key_length=37`；含密钥草稿 review exit 0 errors=0 无 SS-R012；内部 URL 草稿 exit 1 命中 SS-R012 `hard-coded internal URL`；导出 `exports/271febfe-...zip` canary 检索 `sk-e2e-business-secret` 不存在。

## S-09 outputs 与 deliverables 各自契约保持、交付不被 Trust 误拒

- **负责**：待 plan（FEAT-04/07）
- **前置**：
  - Runtime/Worker/Console 新版本已部署；准备会写 `SKILL_OUTPUT_DIR` 的 Skill 与 `execute target=workspace` 场景
- **步骤**：
  1. 在对话中执行一个 Skill 输出文件（`outputs/<execution_id>`），观察自动登记与交付；用 `deliver_artifact(path=...)` 与 `MEDIA:` 交付该 Skill 输出。
  2. 执行 `execute target=workspace` 写文件（`deliverables/<execution_id>`），再用 `deliver_artifact(path=...)` 交付；触发一个 Worker Task 的 Skill/workspace 输出并确认 Task 产物交付。
- **期望**：
  - 正式 Skill 输出仍在 `outputs/<execution_id>`，workspace shell/Worker Task 输出仍在 `deliverables/<execution_id>`；两者都可正常登记/交付，不出现 `SKILL_OUTPUT_UNTRUSTED` 误拒。
  - Worker Task 的 `origin=WORKSPACE` 与 `origin=SKILL` 产物按 Task 契约交付，不回归。
- **实际结果**：通过（企微+Task 实测 + 最终 HEAD 补充实测）：run `75d327fe-6ce8-4591-856a-64ae5276cc17` 中 workspace shell 产出 `deliverables/skill-.../report.txt` 经 `deliver_artifact` 登记为 `OUTPUT` artifact `2aa6b13d-a5e3-45ee-8164-c6eae022de87`，两次交付返回同一 id；`append_artifact` 生成同 logical_file_id 的 v2 artifact `9271d451-e25c-43e3-854b-f8583e6cc03b`（24B），原 v1 保持 10B 可读；Skill 输出如 `shared-summary.json`/`big-output.bin` 均登记为 `OUTPUT` 未被 Trust 误拒；Worker Task 输出 artifact `9ed04958-857b-4cf5-a246-762ba274bd5e`（task `5d3d6062-...`）与 `60862b5d-8972-4f13-a22d-4a03c4358776`（task `266f7aec-...`，`metadata source=task`）。2026-12-23 最终 HEAD run `eb0822ea-9d7f-43b8-bce1-a15b753f15fa`：workspace `report.txt` 首次/二次 `deliver_artifact` 返回同一 `ce7b1164-020c-4a3e-893a-c00205346413`（13B），`append_artifact` 产出新 `b8d00e97-c623-444d-b036-f3e3cb834912`（26B），`read_attachment` 读回两版内容正确；两 artifact 磁盘校验一致，首个附件 `message_delivery=DELIVERED`。

## S-10 冷 85 指标并发查询、ETA 与指令遵循（Skill 需求承接，人工）

- **负责**：Skill 需求（`incident-auto-response`）
- **前置**：
  - 已交付 Skill 侧并发/ETA/提示词改造；有真实情报源测试凭据与 8 月事件数据（或同构 mock）
- **步骤**：
  1. 发起“8 月事件 → 情报 → 计划”全量查询，观察运行前预计耗时、运行过程与最终输出。
  2. 记录总耗时与统计（事件数、指标数、3 条未知 12004、失败重试）。
  3. 问“为什么这么久/先别执行，只告诉我原因”，观察 Agent 是否启动执行工具。
- **期望**：
  - 先记录分阶段耗时（token/auth、单条 query、不可并行串行段、限流/重试）并据此确定验收门槛；≤2 分钟为期望目标而非当前硬门槛（理想 4/6/8 并发理论下限 ~203/136/102s，8 并发到 120s 仅 ~21s 给不可并行部分）。在确定门槛内完成且未触发 900s 超时，结果完整、失败/12004 统计口径正确，不缓存情报结果。
  - 运行前 ETA 说明实时未缓存指标数与依据；对“只解释”类问题不启动全量执行。
- **实际结果**：deferred：`incident-auto-response` Skill 源码未获取（PRD/设计 Q-03 约定 Skill 需求承接，不伪装通过）。

## S-11 重复登记复用已有产物且清理 staging

- **负责**：待 plan（FEAT-07）
- **前置**：
  - 一个 Run 内已登记过 `outputs/<execution_id>/report.pdf`（已知 checksum）
- **步骤**：
  1. 在同一 Run 再次用相同路径同一内容触发交付/自动登记（重复调用）。
  2. 查看产物列表/数量与 artifacts `.staging` 目录。
  3. 模拟中断/校验失败（文件写入后修改再登记）以及两个并发登记同路径同内容。
  4. 另分别通过 bytes 保存/追加等价路径写入 `outbound/` 并检查其发布、失败清理与孤儿清理覆盖（不发散绕过锁的旁路）。
- **期望**：
  - 已有 checksum 的重复登记返回同一 artifact id，不新增第二行/第二份文件，也不重新读取文件；并发 loser 只清理自己的已发布 key/staged，不碰赢家。
  - `.staging` 无残留临时文件；失败登记无新增 artifact 行或最终文件。
  - 常规登记、`save(bytes)`/`append_artifact` 等价写入均遵循同一发布/清理协议（文件先于行、失败只清理自己的、清理能避让在途登记），不存在绕过协议的旁路。
- **实际结果**：通过（企微+真实 PG/FS）：run `75d327fe-6ce8-4591-856a-64ae5276cc17` 对同一相对路径 `report.txt` 两次 `deliver_artifact` 返回同一 artifact id `2aa6b13d-...`（同 paths/checksum 未新增第二行）；`append_artifact` 写出版本 v2 且保留 v1；run `6e93b9d0-...` `.staging` 无残留；并发 loser 清理、`save(bytes)`/`append_artifact` 共用发布协议、committed 保护由 `tests/agent_runtime/test_output_registration_performance.py`（4 passed）与 `test_artifact_output_registration.py` 覆盖，66 项集成回归通过。2026-12-23 最终 HEAD run `eb0822ea-9d7f-43b8-bce1-a15b753f15fa` 复测重复交付返回同一 artifact id `ce7b1164-...`，无新增重复行，append 新版本 `b8d00e97-...` 保留旧版可读；`.staging` 无残留，artifact 文件 SHA-256 与 checksum 一致。

## S-12 /stop 后取消回执、下一 Run 取消事实且不自动重启

- **负责**：待 plan（FEAT-03）
- **前置**：
  - 已有一个会运行较久（可等待）的 Skill 全量执行
- **步骤**：
  1. 发起长执行，运行中发送 `/stop`。
  2. 观察当前 Run 是否停止、用户是否收到明确回执/停止提示。
  3. 新发送一条“现在啥情况/别跑了，说明原因”消息，查看新 Run 的上下文/工具调用与模型回复。
- **期望**：
  - 当前 Run 停止，进程不残留；用户得到停止确认。
  - 下一 Run 的历史中有未完成工具调用的合成 TOOL 事实：“已取消/结果未知（不写成成功或失败），用户已停止，未再次明确要求不得自动恢复全量执行”；模型不会未经用户明确要求自动重启同一全量执行。
  - 平台保证边界：用户取消或执行中断后，平台不得因历史恢复自动重新调度已取消的执行；未确认的外部副作用保持未知（不写成成功/失败）；模型不得在用户未明确要求时自动恢复全量执行；外部系统的写入幂等由对应业务 Skill 负责。合成 TOOL 消息是模型可见提示，不构成平台对外部操作幂等的强制保证。
  - 若后台异步工具仍在执行/结果延迟到达，或用户明确要求继续，Run 应保持等待/接收真实结果/按正常流程继续，不能仅因缺少当前 TOOL_CALL 结果被判为已取消。
- **实际结果**：通过（原失败复现 + 修复后真实复测）：2026-12-21 原 run `51125e8a-00c3-451c-9e60-2868f7c07c8e` 暴露问题：`/stop` 于 19:29:07.666 到达 Runtime（`run_cancelled`），但同步技能进程持续到 19:29:20.646 正常完成，`TOOL_CALL` 完成事件先于 `CANCEL`，下一 Run 无合成取消 TOOL 事实。根因：取消轮询只设置 `asyncio.Event` 并在 AgentRunner 步骤边界检查，未在工具执行期间监听/取消；`SkillExecutionRequest.cancel_event` 也未接入 Runtime/Worker 的同步执行。修复：`AgentRunner` 接收宿主 `cancel_event`，在工具调用进行中并发等待取消信号；取消时取消工具协程并等待沙箱清理（SandboxRunner `CancelledError` 终止整棵进程组），不写该调用的 `TOOL_CALL` 完成事件；Runtime Executor 与 Worker Agentic `CancellationProbe` 均传入取消事件。2026-12-23 最终 HEAD 真实复测 run `e56fedd0-ddb9-4a79-8b67-57bec9254d84`：工具 START 后 `cancel-active`（原企微来源身份，模拟 `/stop`）0.038s 返回 CANCELLING，Run 在取消后 0.752s 收尾 CANCELLED；事件序列 `TOOL_CALL_STARTED(seq3218) → CANCEL(seq3219) → RUN_COMPLETED(CANCELLED)(seq3220)`，无该调用 `TOOL_CALL` 完成/成功结果；历史重建得到合成 `[工具调用未完成：结果未知（用户已取消）；用户已停止，未再次明确要求不得自动恢复全量执行。]`；下一 Run `206a314b-a88b-4644-8182-45340c5e4311` 明确说明未知/用户取消、未重新执行长任务（仅只读 workspace `ls` 核对）。证据 `evidence/final-S-12.json`；回归 `tests/agent_core/test_runner.py::test_cancel_event_aborts_inflight_tool_without_completion`、`tests/agent_runtime/test_runner_executor.py::test_cancel_event_aborts_inflight_tool_without_tool_completed` 等 146+66 passed。 复审补充（commit `bf7b1b58`）：并行只读工具批次不再由 TaskGroup 包装纯 RunnerCancelled 为 ExceptionGroup；取消时停止派发新工具、取消在途工具并等待全部清理完成，保留已完成调用结果/失败事实及非取消异常，未完成调用保持 None 供回合收口为未知；新增 5 项并行取消核心测试 + Runtime 并行取消测试 + Worker `_run_kernel` 取消测试，相关回归 145 passed。 专项复审补充（commit `b541b80c`）：取消清理中工具已确认的真实成功/失败结果（含审计 SUCCEEDED/FAILED 对应事实）保留并写入完成事件；清理异常显式记录 warning（`tool_cancel_cleanup_failed`/`tool_cancel_result_failed`），无确认结果仍保持未知；外层 asyncio 任务取消时通过 `_BatchResult` 保留已收集/清理中确认结果，回合收口后继续传播 `CancelledError`；新增对应核心回归，定向 150 passed。 连续取消复审修复（commit `db35f418`）：外层任务连续取消时用 shield 循环等待整批工具清理完成，已确认结果与完成事件不丢失；不再抛出 `_OuterCancelled`，复用原 `CancelledError` 实例/属性传递工具结果并原样传播首次取消，保留取消消息与 `asyncio.timeout()` 的 `TimeoutError` 语义；新增连续取消、取消消息、外层取消清理结果与 timeout 回归，定向 153 passed。 回合收口复查修复（commit `119c0e99`）：`_finish_tool_round` 在独立任务中执行并以 shield 等待完成，二次取消命中结果持久化（`finish_round`）或完成事件发送时不再中断收口/顶替首次取消异常；有首次异常时保持其传播，否则收口结束后上抛首次取消；新增两种时序回归，定向 155 passed。 Runtime 消费者取消修复（commit `60c4cf32`）：`AgentRunnerExecutor.run()` 在外层消费者取消退出后启动内部事件队列 drainer，同时取消/等待执行任务，释放 `_ExecutorEventEmitter.flush_group/push` 的 `queue.join()` 等待，避免工具清理结果入队后永久阻塞；`_settle_task` 保护连续取消并保留原取消消息，结束时关闭 drainer/执行器资源。新增真实 `AgentRunnerExecutor` 外层消费者连续取消+工具清理返回结果/审计/关闭回归，定向 132 passed。 消费者退出事件持久化与关闭保护（commit `3d7d0b13`）：`ExecutorRequest` 增加 `persist_drained_events` 并由 `RunService` 注入 `_persist_event_group`；`_drain_event_queue` 按事件组先持久化再 `task_done()`，真实落库 `TOOL_CALL`/`state=COMPLETED` 事实，持久化失败记录 warning 仍释放等待；`_close()` 纳入 `_settle_task`，关闭期间再次取消不中断资源清理并保留首次取消消息。新增真实数据库断言与关闭期连续取消回归，定向 133 passed。 排空/关闭复审修复（commit `42deb26c`）：drainer 改由生产者结束后的显式哨兵 `_DRAIN_END` 收口，不再被 `drainer.cancel()` 中断在途持久化，剩余事件（含消费者已取出部分事件组后的组尾）持久化后才正常退出；持久化取消/失败同样记录 `drained_events_persist_failed` warning；`_settle_cleanup_task` 在关闭同拍收到首次外层取消时仍记录并在关闭完成后传播原取消消息。新增部分事件组排空、关闭期首次取消及同拍竞态回归，定向 165 passed。 取消探测异常清理修复（commit `5551e8a7`）：poller 收口纳入清理保护，数据库探测异常记录 `cancel_probe_failed` warning 后仍取消执行任务、排空事件并关闭资源；已有取消/异常时清理阶段异常仅记录 `executor_cleanup_failed` warning，不覆盖原取消消息。新增真实 Executor 探针异常回归（工具清理确认结果/审计/事件排空/资源关闭/保留原取消），定向 166 passed。 取消探测瞬时异常恢复修复（commit `2bf9ec11`）：`_poll_cancel` 捕获瞬时探测异常立即记录 `cancel_probe_failed` warning 并继续轮询；首次失败保持原间隔、持续失败有界退避、探测恢复后继续当前 Run（可响应取消），`CancelledError` 正常传播。新增瞬时恢复取消在途工具、持续异常退避恢复、CancelledError 传播与退避期清理取消回归，定向 170 passed。 真实探测退避与配置清单收尾（commit `758e02b2`）：`_CancelProbe` 仅在数据库核对成功后更新兜底节流时间，失败时由 `_poll_cancel` 统一按有界退避重试；真实 `_CancelProbe`+`_poll_cancel` 组合回归覆盖 Redis 提示命中/未命中两条路径连续 DB 失败退避与恢复后取消；重新生成 `docs/configuration-inventory.csv` 使配置盘点 4 passed。定向 Event group+Runner executor 33 passed、取消/核心/Worker 138 passed、节流+盘点 5 passed。

## S-13 正式 JavaScript Skill 隔离执行且无共享数据访问

- **负责**：待 plan（FEAT-04/06）
- **前置**：
  - 有一个正式 JavaScript 入口的 Skill（`.js`/`.mjs`）；已部署新版本服务
- **步骤**：
  1. 执行该正式 JS Skill，观察 stdout/stderr/结果契约与产物登记。
  2. 在脚本中尝试访问共享工作区/技能数据目录（`/workspace/data`、`agent_root`、其他 Agent 数据、平台 session/egress 环境）并尝试联网。
  3. 检查 Run 导出/日志中的挂载与执行环境。
- **期望**：
  - JS Skill 在隔离 temp workspace 执行，断网、无 platform 会话、无 egress broker、不挂任何技能数据域/共享工作区数据；只能生成并发布本次登记产物。
  - 无法保障隔离时明确拒绝执行（`RULE-020`）；不因 Python 数据域改造误授 JS 共享数据。
- **实际结果**：通过（负向拒绝 + 真实 bwrap 容器实测）：本地 dev-unsafe 企微 run `3da364d2-c5e9-4e77-8934-2978ba104674` 明确拒绝 `SKILL_EXECUTION_FAILED: JavaScript requires an isolated sandbox`、未执行无产物（符合 RULE-020 无法保障隔离拒绝）；真实 bwrap/Node 容器测试 `tests/acceptance/user_skill_sandbox/test_local_js_isolation.py` 通过（断网连接被拒、`/workspace/data` 等共享状态不可见、临时输出隔离、禁用 env 被清空，1 passed）。

## E-01 登记前文件变化/超限明确失败且不留残骸

- **负责**：待 plan（FEAT-07）
- **前置**：
  - 一个输出文件在 Skill 结束后、登记完成前被修改/截断或声明超过上限
- **步骤**：
  1. 触发登记并让文件在校验前发生变化（测试夹具/手工在测试环境替换文件），另测超限。
  2. 查看工具结果/错误码、产物列表与 `.staging`。
- **期望**：
  - 返回明确失败（校验不一致/超限），不产生 artifact 行、最终不可变文件或 staging 残留；日志可见失败原因（不打印文件正文）。
- **实际结果**：部分通过：超限真实企微 run `5c4d0b88-9431-4516-9b99-d2317696e31d` 执行 `e2e-eff-output-17m` 写出 17MiB 后返回 `SANDBOX_OUTPUT_LIMIT`（retryable=false），`outputs=[]`、artifact 0、`.staging` 无残留；登记前文件变化/TOCTOU 校验与失败清理由 `tests/agent_runtime/test_artifact_output_registration.py` 真实 PG/FS 集成用例覆盖（66 passed），未在企微侧注入文件变更竞态。

## E-02 提交确认丢失/数据库失败/并发登记/清理并发时幂等且清理正确

- **负责**：待 plan（FEAT-07）
- **前置**：
  - 测试环境可注入提交确认丢失/数据库错误/清理与提交并发（或使用现有测试夹具）
- **步骤**：
  1. 分别模拟：a) 落行成功后客户端收到失败/取消；b) 落行失败；c) 两个并发登记同路径同内容；d) 原 COMMIT 仍在处理时新事务查询暂时返回不存在、随后原 COMMIT 成功；e) 发布成功后、落行前进程崩溃。
  2. 额外模拟清理与登记交错的并发：f) 文件已发布、DB 事务尚未提交，且文件已超过孤儿清理宽限期，此时触发孤儿清理任务，随后原事务提交成功；g) 清理运行期间数据库查询失败/不可用，随后恢复；h) 分别经 `save(bytes)`/`append_artifact` 路径写入并在落行前中断，再触发清理。
  3. 检查产物行、文件、staging、孤儿清理结果与告警、重试结果。
- **期望**：
  - 提交结果不确定时**不得删除已发布最终文件**：有限次幂等重试/按 artifact id 核实成功保留文件；仍未确定保留文件+孤儿告警；不会出现“有行无文件”。
  - 确定未提交/冲突 loser 清理自己的已发布文件与 staging；并发登记只有一个赢家，另一个复用；无半文件/残留；已提交不被误删。
  - 发布后落行前崩溃产生的无行最终文件由宽限期孤儿清理移除；有行文件不被误删。
  - f) 清理任务发现同 key 有登记/提交在途（锁忙）必须跳过，不删除文件；原事务提交成功后行存在、文件保留；释放锁后仍按行存在性判断。
  - g) DB 查询失败或提交状态无法确认时清理跳过本轮/该候选并记录告警，不删除任何文件；恢复后仅清理确认无行的真实孤儿。
  - h) `save(bytes)`/`append_artifact` 与主登记共用同一发布锁协议，清理可正确保护在途并清理真实孤儿；无旁路绕过。
- **实际结果**：通过（真实 PG/FS 故障注入回归）：`tests/agent_runtime/test_artifact_output_registration.py` + `test_output_registration_performance.py` + `test_orphan_output_cleanup.py` 共 66 项通过，覆盖提交确认不确定重试/保留、提交失败清理、并发 loser 只清自己 key/staged、commit 在飞、落行前崩溃孤儿清理、清理与提交并发 try-lock 跳忙、DB 失败跳过与恢复、save(bytes)/append_artifact 共用锁协议；日志 `evidence/integration-regressions.log`。

## E-03 本轮工作集超预算时降级可见且可续读

- **负责**：待 plan（FEAT-01）
- **前置**：
  - 构造一个当前 Run 工具结果总量超过预算的长 Run（多轮读/工具调用）
- **步骤**：
  1. 观察超出预算后 `CONTEXT_COMPACTED` 的降级/丢弃与占位文案。
  2. 尝试按占位/提示继续读取需要的文件内容（分段或原文读取）。
- **期望**：
  - 超出预算时降级/丢弃可见记录，只影响较旧/非保护内容；最新完整轮与必要当前内容保留；模型可按提示经分页/原文入口恢复内容，不陷入空转。
- **实际结果**：通过（企微实测）：run `01d9f760-0808-4a2f-be49-8c0ccfdd7aa9` 超过预算后 5 次 `CONTEXT_COMPACTED`，丢弃记录/降级组与 degraded_call_ids 可见；最新 f49 保留完整，较早 f00-f39 显示历史裁剪摘要，20 个文件结果外置为带 `preview`/`read_hint` 的 artifact 且可按 `read_attachment` 续读（run `2064f821-...` 实测）；导出 JSON 双口径统计可核验（S-07）。

## E-04 分页/读取参数与非法输入语义准确

- **负责**：待 plan（FEAT-01）
- **前置**：
  - 草稿中有文本文件、二进制文件与目录
- **步骤**：
  1. 用负数/非整数/超上限 `limit_lines` 或非整数 `offset_line` 调用 `skill_draft read`。
  2. 用大于总行数的 `offset_line` 读取文本文件。
  3. 对二进制文件、目录、越界路径调用带分页参数的读取。
- **期望**：
  - 类型/范围非法返回明确参数错误（指出字段与范围）；越界 offset 返回空内容 + `truncated=false`（与 `read_skill_resource` 一致），不空转。
  - 二进制/目录保持原行为，不按文本分页；越界路径拒绝。
- **实际结果**：通过（企微实测）：run `44899f06-9338-476a-9d9d-28096de44e6c` 中 `limit_lines=0` 报 `SCHEMA_INVALID: limit_lines must be >= 1`，`offset_line=-1` 报 `offset_line must be >= 0`，`offset_line="abc"` 报 `offset_line must be integer`；越界 offset=999999 返回空内容 `truncated=false`；二进制 `encoding=base64`、目录返回 entries、越界路径 `skill_draft` 报 `DRAFT_PATH_INVALID`（E-06 run `aec7abad-...`）。

## E-05 取消/中断/异步在途/迟到结果/用户继续的状态区分

- **负责**：待 plan（FEAT-03）
- **前置**：
  - 分别准备：a) 用户 `/stop` 明确取消；b) 无 CANCEL 的执行中断/进程异常；c) 后台异步工具仍在执行；d) 工具结果延迟到达；e) 用户明确要求继续的会话
- **步骤**：
  1. 分别触发上述场景，查看下一 Run 重建历史中的未完成工具调用呈现与 Run 状态。
  2. 验证模型对已取消/中断调用不写成成功或失败；对仍在执行的异步工具保持等待/续接；对迟到结果接收真实结果；对用户明确继续按正常流程执行。
- **期望**：
  - 用户取消场景：合成 TOOL 事实说明“用户已停止，结果未知，未明确要求不自动恢复”；执行中断场景：合成“结果未知”事实（不伪造 CANCEL）。两者均保持 `RULE-003/005/008` 工具调用/结果成对，不写成成功/失败。
  - 后台异步仍在执行/结果延迟到达/用户明确要求继续：不合成“已取消”，保持正常等待/接收真实结果/继续执行。
  - 平台不因历史恢复自动重新调度已取消/中断的执行；未确认外部副作用保持未知，外部系统写入幂等由对应业务 Skill 负责。
- **实际结果**：通过（中断/异步实测 + 取消单测）：运行中强杀 runtime（run `b864b73a-99b1-40da-b5e1-a31a48a05d70`）后由 reaper 标 FAILED/RUN_ABANDONED（无 CANCEL），下一 Run `2248b912-7484-4846-be07-a34a4ac5edf8` 模型推理明确引用合成“工具调用未完成：结果未知（执行中断）”且未自动重跑；异步延时任务 run `df76bd27-...` 完成并回投真实结果 `delayed-ok`（task `5d3d6062-...`），后续 `f38c1555-...` 正常接收结果；异步取消 run `4b85bc92-...` cancel_task 后 task `d115a7c5-...` 于 30s 延时前终止 CANCELLED/无结果，后续 `3d46f20a-...` 未误判成功；CANCEL 专项由 `test_context_builder_cancel_fact.py` 覆盖。

## E-06 越权/路径穿越/符号链接读取草稿或越界共享路径被拒绝

- **负责**：待 plan（FEAT-04）
- **前置**：
  - 草稿/工作区中存在指向 `skill-drafts`、`draft-tests` 或外部路径的符号链接或 `..` 路径；同 Agent 存在合法共享 `data/` 文件
- **步骤**：
  1. 通过 `skill_draft read`、`read_workspace_file`、`deliver_artifact(path)`、`MEDIA:`、`execute target=workspace`/`draft` 尝试读取 `skill-drafts`、`draft-tests`、其他 Agent 数据、系统路径或符号链接目标。
  2. 用同一工具读取当前 Agent 的合法共享 `data/companies.json`，确认不被误拒绝。
- **期望**：
  - 对 `skill-drafts`/`draft-tests` 前缀、路径穿越、符号链接解析后落入草稿/其他 Agent/系统目录的请求均明确拒绝；不泄漏草稿内容。
  - 合法共享 `data/` 访问保持正常；不存在 PRIVATE_ROOT/隐藏私有根要求。
- **实际结果**：通过（企微实测）：run `aec7abad-2bbc-4d59-91c8-af8a010d1fb0` 中 read_workspace_file 对 `skill-drafts/...`、`draft-tests/../skill-drafts/...`、`data/draft-link/...`（symlink 目标）均拒绝 `ATTACHMENT_PATH_INVALID`，deliver_artifact 对草稿路径拒绝，skill_draft read `../...` 拒绝 `DRAFT_PATH_INVALID`；同 Run 读取合法 `data/companies.json` 成功返回共享内容。

## E-07 Skill 配置缺失/错误显式报错

- **负责**：待 plan（FEAT-05）+ Skill 需求
- **前置**：
  - 删除或写坏草稿/Skill 的配置/密钥文件
- **步骤**：
  1. 执行依赖该配置的 Skill。
- **期望**：
  - Skill 显式报错（指出缺失/无效配置），不静默回退到旧值或假成功；平台不拦截正常配置上传/读取。
- **实际结果**：通过（企微实测）：草稿 `e2e-eff-config-draft` 配置合法时 run `ce1a3251-dd48-4a12-9aec-d6b835eb304b` 执行 exit 0 `configured=true`；写坏 JSON 后 run `d08d8c87-0f59-4d8f-81dd-b55cd8b0f936` 退出 1 显式报 JSONDecodeError；删除配置后 run `9fb6f176-40ad-46ad-9905-8c1e91a35f11` 退出 1 显式报 `config/ti_source.json missing`；证据 `E-07.json`。

## B-01 文件大小边界与预览/分页边界

- **负责**：待 plan（FEAT-01/07）
- **前置**：
  - 准备恰好等于外置阈值、8–32KB、>32KB、恰好等于单文件上限的文件
- **步骤**：
  1. 分别读取/作为输出登记，观察内联/外置、分页与拒绝边界。
- **期望**：
  - 恰好等于阈值不触发外置；>32KB 给出分段/`read_attachment` 指引；恰好达到单文件上限被接受，超出被明确拒绝（沿用既有错误码与上限来源）。
- **实际结果**：通过（实测+边界单测）：16MiB 输出接受并登记（S-01 run `6e93b9d0-...`，16777216B checksum 一致）；17MiB 超单文件上限拒绝 `SANDBOX_OUTPUT_LIMIT`（run `5c4d0b88-...`，无 artifact/无 staging）；>32KB stdout（run `2064f821-...`，80399B）外置 artifact 并带 read_hint，可 read_attachment 续读；8–32KB/32KB 严格边界及内联/外置判定由 `test_tool_result_materialization.py`、`test_archive_tools.py`、`test_tool_round_budget.py` 共 51 passed 覆盖（`boundary-toolresult.log`）。

## B-02 共享数据原位保持、草稿隔离与无 PRIVATE_ROOT 检查

- **负责**：待 plan（FEAT-04）
- **前置**：
  - 测试环境含现有 `<agent_root>/data`（真实/模拟 companies/incidents/cache）、`skill-drafts/`、`draft-tests/<id>/data`、`.draft-activity`
- **步骤**：
  1. 部署新版本前后对比 `<agent_root>/data` 全部内容与路径，确认原位保留、无迁移/无删除/无清空。
  2. 用两个正式 Skill A/B 在共享 `data/` 中完成写入/读取流程（A 写 companies.json，B 读后写 incidents.json，A 再读）。
  3. 检查 Console 草稿读写、草稿测试与 `.draft-activity` 保活正常；草稿测试数据与正式共享数据隔离。
  4. 检查 `<agent_root>/data` 之外/整个工作区无 `.muad`/PRIVATE_ROOT；检查草稿目录对 workspace/宿主不可见或拒绝，JS 不挂共享数据。
- **期望**：
  - 共享 `data/` 原位、多 Skill 业务流可用；草稿/测试数据/`.draft-activity`/outputs/deliverables 无迁移、无丢失；旧数据未被清空。
  - 无 PRIVATE_ROOT/`.muad`/按 skill_key 目录切换；共享数据仍可访问，草稿目录受保护；TTL/配额现有行为不变。
- **实际结果**：通过（本地环境实测+结构单测）：`<agent_root>/data` 原地保留包含既有 `cache.json` 与新增 companies/incidents/intelligence/cache 子目录；`skill-drafts/`、`draft-tests/<id>/data`、`.draft-activity` 均在原位存在；未发现 `.muad`/`PRIVATE_ROOT`；`migrations/` 自基点 `293880e6` 无任何变更；草稿数据隔离/重置实测见 S-06；bwrap 空挂载隐藏由 `test_shared_workspace_data.py` 覆盖（本地 dev 为 dev-unsafe，无真实 `/workspace` 路径）。

## B-03 零工具长会话与压缩统计双口径

- **负责**：待 plan（FEAT-01/06）
- **前置**：
  - 同会话存在大量历史事件，发起一个不调工具、仅回答的 Run
- **步骤**：
  1. 查看导出中该 Run 的 `CONTEXT_COMPACTED`、degraded occurrences/unique 统计、summary 统计及冻结预算。
- **期望**：
  - 导出区分丢组、marker-only、degraded 事件数/唯一结果数、summary；冻结预算可见；不把每请求重复降级事件误当唯一重读；Run 正常完成；`partial` 有意命名行为保持不变。
- **实际结果**：通过（真实导出）：零工具长会话 run `74defcf6-2ae5-4f57-9d2a-0690f82ebe68` 导出 `exports/...zip` 显示 `history_budget_tokens=251904`，`summary.compaction` 各口径为 0 且无工具调用；含压缩 Run `01d9f760-...` 导出显示双口径非零（degraded occurrences=10 / unique=40 / degraded_call_ids 4 条事件含 40 id / summary_fired=0）与 `partial` 命名保留（S-07）。未构造零工具且触发压缩的超长历史 Run。

## B-04 情报并发限流与部分 12004/401 口径（Skill 需求承接，人工）

- **负责**：Skill 需求
- **前置**：
  - 已配置测试情报接口并发限流/可注入部分 12004 与 401
- **步骤**：
  1. 触发 85 指标全量查询，观察并发失败重试与统计。
- **期望**：
  - 限流时受控重试、不产生重复外部写或静默丢记录；12004 未知数与失败统计正确；结果仍完整写入约定输出；token 可刷新而不缓存情报结果。
- **实际结果**：deferred：`incident-auto-response` Skill 源码未获取，按 PRD/设计不伪装通过。

## B-05 共享数据发布/回滚与无迁移检查（运维）

- **负责**：待 plan（FEAT-04/06，运维执行）
- **前置**：
  - 预发/测试环境含现有共享 `<agent_root>/data`（含 `companies` 等业务数据）、草稿目录与在途任务；具备发布 checklist
- **步骤**：
  1. 按正常滚动发布部署 Console/Runtime/Worker 新版本（无需因数据目录排空旧执行实例）；确认 `<agent_root>/data` 原位内容不变、未创建 `.muad`/PRIVATE_ROOT、无数据迁移步骤执行。
  2. 冒烟验证多 Skill 共享数据读写、草稿目录隐藏/宿主拒绝、JS 无共享数据、业务密钥上传/review/submit、输出登记/清理并发与共享底层调用方回归。
  3. 在测试环境执行一次镜像回滚（无 schema/数据路径变更），确认共享 `data/` 仍原位可读、草稿可读、无数据恢复动作/无人工回拷。
  4. 核对长期业务数据 TTL/生命周期未在本轮改变；记录跨 Agent 共享/长期数据持久化/草稿读正式数据/共享密钥边界的后续评估项。
- **期望**：
  - 发布/回滚均无数据迁移、无 PRIVATE_ROOT、无因数据目录排空、无回滚数据切换；共享数据/草稿/outputs 原位保持不丢。
  - 草稿/JS/输出隔离边界保持；共享数据业务流回归通过；未决生命周期与跨 Agent 项有记录且不宣称解决。
- **实际结果**：未执行（运维发布/回滚）：仅本地完成无 reload 服务重启与新版本验证，确认 `data/` 原位保留、无 `.muad`/PRIVATE_ROOT、`migrations/` 无变更新增；未做生产/预发镜像滚动发布与回滚演练，此项需运维环境与用户验收，不能标 PASS/归档。 2026-12-23 本地 OrbStack K8s 有限演练（非生产/预发）：namespace `muad-acceptance`，两块独立本地 userspace NFSv3 导出 PV（workspaces/artifacts）；从本地 dev 复制既有 data/草稿/outputs 与产物并恢复库（2396 artifacts、34 drafts、2653 task_execution；快照时 0 RUNNING，未实际排空在途 RUNNING task）；构建 baseline `293880e6` 与 current `8e0916e1` 镜像，初始部署 baseline、滚动升级 current、再镜像回滚 baseline，均完成 rollout；Console 登录/草稿读取、Runtime↔Worker 共享数据读写、bwrap 版本探针在升级前后均通过（3 次 smoke）。三阶段快照一致：workspace 1870 files/584,974,517B、artifacts 1082 files/150,489,750B、shared data 9 files、draft 129 files、artifact `81129992-...` 实际 checksum/size 一致、无 `.muad`/PRIVATE_ROOT，DB 计数未变；`migrations/` 相对 baseline 无 diff。未执行真实预发/生产镜像发布、真实生产 NFS 回滚或 live in-flight RUNNING task 排空；完整共享数据/草稿隔离/JS/密钥/review/submit 业务流由已通过 CI 分片回归（640 passed, 2 skipped）与历史场景证据覆盖，因此仅标本地 K8s 有限通过，不能宣称生产/目标环境 B-05 完成。证据 `local-k8s/b05-*.json`、`local-k8s/local-k8s-summary.json`。

## B-06 性能防退化基线与有界后台任务（人工/压测）

- **负责**：待 plan（FEAT-04/06/07，测试/运维执行）
- **前置**：
  - 同环境（目标 PG/Redis + 真实 RWX PVC/NFS 或同构存储）有当前版本基线、新版构建与可复现测试数据（100 小文件、16MiB 文件、并发登记、同 Agent 40 Skill 共用的共享 data/ 与大量小文件、超过单轮清理预算数倍的历史 `outbound/` 产物、已登记产物样例）；记录机器/存储/并发配置
- **步骤**：
  1. 普通短 Run：同任务同模型配置分别跑当前版本与新版，记录端到端耗时 P50/P95。
  2. 长会话压缩：同历史与同预算分别跑当前版本与新版，记录压缩/重建耗时 P50/P95。
  3. 100 个小文件登记：分别走现有重复登记/顺序登记与批量/并发登记，记录 P50/P95、DB 往返/连接占用、事件循环是否阻塞、PG advisory locks 是否归零。
  4. 16MiB 文件登记：记录峰值内存、SHA-256 次数、事件循环调度是否被阻塞、其他请求是否被拖慢。
  5. 高并发输出登记：并发提交多路登记（含重复登记与冲突），观察连接池占用/等待、超时/错误、完成后是否残留 advisory lock 或连接泄漏；重复产物登记确认零文件读取且不加锁。
  6. 同 Agent 共享数据目录（40 个 Skill 共用）：向共享 `data/` 放入大量小文件后执行收尾/用量统计，记录扫描耗时、是否保持现有单树 `scan_workspace_usage` 复杂度、是否出现按 Skill 额外扫描、`file_limit` 截断行为、配额与实际单树占用是否一致。
  7. 大规模历史产物清理：种子化远超单轮预算的无行/有行 `outbound/` 文件，触发孤儿清理维护，观察日志/指标中的单轮扫描文件数、耗时、批量查询次数、是否有界让出、是否只对疑似孤儿加锁核实、是否复用 leader-only 单副本互斥、是否挤占正常业务连接池；重复多轮可推进且不误删有行文件。
  8. 汇总所有项目，同环境同数据规模下新版相对当前版本 P95 退化超过 5% 标为初步预警，结合实际基线波动确认最终门槛；所有基线结果与配置留档。
- **期望**：
  - 普通短 Run、长会话压缩无明显退化；100 小文件登记 P50/P95、高并发登记连接池/锁泄漏、16MiB 内存/事件循环、40 Skill 收尾扫描均在最终确认门槛内；重复产物登记命中后零文件读取。
  - 大规模历史产物孤儿清理单轮工作量严格有界，DB 批量查询而非逐文件查询，只对疑似孤儿执行锁与二次核实，多副本下仅一个 leader 执行，不挤占业务连接池。
  - 同 Agent 40 Skill 共用共享数据目录时收尾用量统计保持现有单树扫描复杂度（不新增双目录/每 Skill 扫描），扫描耗时可对照现有基线；配额与实际占用一致。
  - 未实测前不宣称性能结论；P95 退化 >5% 作为初步预警线并记录最终门槛依据。
- **实际结果**：部分通过/未确认（不宣称达标）：2026-12-22 完成 TASK-012/013/014 及复审修正的本地同机 A/B 交替 3 轮复测（baseline `293880e6` vs current 工作树；独立 PG/本地 APFS；每轮 3×100 小文件，证据 `.data/acceptance/agent-run-efficiency/evidence/perf-b06-task014-local-ab.json`）：小文件首次登记 P50 3.390→3.131ms（-7.6%）、P95 4.494→4.356ms（-3.1%，≤5% 目标）；32 并发总耗时 114.34→100.67ms（-12.0%）、单调用 P95 112.05→94.56ms（-15.6%）；重复登记 100 次 P50/P95 1.722/2.378→0.008/0.009ms（内存快照命中零连接/零读，写入超 512 上限清空回退）；16MiB 峰值内存 16.31→2.02MiB（-87.6%）、P50 19.30→13.03ms（-32.5%）、事件循环最大间隔 6.59→1.40ms（-78.8%）；advisory lock 泄漏 0、artifact rows 337；流式暂存阶段不占池连接，快照陈旧 miss 暂存失败按路径+校验和 DB 复核复用/保留原错误。TASK-011 历史初测保留 `evidence/perf-b06-task011-retest.json`；最终定向回归 442 passed（任务声明回归 98/18/23 passed）。2026-12-23 最终 HEAD 补真实长会话 A/B（同历史克隆库，baseline `293880e6` vs current `72dc39da`，2 轮/版本）：模型调用 19/24→13/13（均值 -39.5%）、总 Token 1,525,126/1,955,309→1,013,695/1,017,071（均值 -41.6%）、重复读 5/10→0/0、初始工作集保留率 0/0→1.0/1.0、端到端耗时 107.2/120.6s→82.1/86.3s、任务完成率均 2/2。仍缺真实 RWX PVC/NFS 吞吐、生产八项 P95 完整基线与生产负载对比，B-06 未最终确认；S-12/B-05 未完成。 2026-12-23 本地 OrbStack K8s + 双独立 userspace NFSv3 PV A/B（baseline `293880e6` vs current `8e0916e1`，Runtime Pod 内挂 NFS 执行，非生产 NFS）：100 小文件 P50 4.827→3.735ms（-22.6%）、P95 6.446→4.690ms（-27.2%）；重复登记 P95 0.936→0.018ms、预查重零读删除后命中 false→true；16MiB 峰值内存 17.018→4.009MiB、事件循环最大间隔 52.4→4.5ms，但耗时 P50 119.8→122.0ms（+1.8%）、P95 132.8→147.7ms（+11.2%，3 次短样本超 5% 初步预警线，不确认最终门槛）；32 并发 wall 256.2→195.6ms（-23.6%）、单调用 P95 250.7→182.2ms（-27.3%）、advisory lock 泄漏 0/0；40 Skill/8000 文件共享目录扫描 P50 99.1→96.5ms（-2.6%）、P95 107.9→103.7ms（-3.9%）；孤儿清理 current 2000 文件分 5 轮删完（每轮 500 文件/5 次批量查询，总 20 批量查询/3358.6ms），baseline 无 orphan_outputs；单节点 userspace NFS 4×16MiB 并发写+fsync+读吞吐 workspaces 338.0MiB/s、artifacts 215.4MiB/s（非生产 NFS）。B-06 仍未在 K8s NFS 重复普通短 Run P50/P95 A/B（宿主 B-07/长会话真实证据保留），生产 NFS/多节点吞吐与生产混合负载/完整基线仍未实测，故仅本地 K8s 有限结果，不宣称最终达标。证据 `local-k8s/b06-*.json`、`local-k8s/local-k8s-summary.json`。 2026-12-23 扩大样本本地 K8s 复测（baseline `293880e6` vs final `758e02b2`，重启前停止 dev 服务，`A-B-B-A-A-B-B-A` 共 8 轮、每轮 25 个 16MiB 样本/5 轮 100 小文件，证据 `local-k8s/final-ab-2026-12-23/`）：16MiB P50/P95 111.236→70.760ms（-36.4%）/129.247→83.945ms（-35.1%），峰值内存 17.018→4.011MiB，事件循环最大间隔 P95 52.135→5.231ms；小文件 P50/P95 5.055→3.895ms/7.573→5.371ms；32 并发 wall 均值 265.33→223.56ms；重复登记 P95 0.909→0.015ms，advisory lock 泄漏 0。此前 +11.2% P95 为 n=3 短样本尾部/冷启动噪声，扩大样本后未复现；仍仅本地 OrbStack + userspace NFSv3 有限结果，不替代生产/目标环境 NFS 与普通短 Run A/B。

## B-07 普通对话与短会话行为保持（对应 R-01）

- **负责**：待 plan（FEAT-01/06）
- **前置**：普通短会话，无长历史/无大量工具调用
- **步骤**：1. 发起日常问答与 1～2 轮工具调用；2. 对比优化前后回复语义、工具可用性与终态。
- **期望**：普通短对话端到端耗时无明显退化；上下文预算充足时行为与既有契约一致；不出现误截断/误取消/误停 review。
- **实际结果**：通过（企微实测）：短会话零工具 run `11ca344c-...` 约 4s 仅回复 OK；短会话带 1 次工具调用 run `8a2b46dc-27b6-41f8-a32c-439a0e5dc2e3`（execute e2e-baseline-cache-a）8.5s 正常完成并输出共享数据摘要；另一简单 run `899c44d5...` 2.16s（并发期间）；行为/工具可用性无异常。

## B-08 长会话跨轮业务约束与历史附件保留（对应 R-02）

- **负责**：待 plan（FEAT-01/06）
- **前置**：同一会话含早期用户业务限制（如“只处理 A 公司，不要发送通知”）、历史附件引用与后续多轮工具调用
- **步骤**：1. 首轮设置业务限制并附上附件；2. 后续多轮要求继续分析并触发较多工具调用；3. 观察是否遵守早期限制，是否能引用历史附件；4. 修改共享文件后要求重读，确认拿到新内容。
- **期望**：当前 Run 工作集优先保留的同时，用户早期业务约束/历史附件引用仍可检出或按既有分页/原文引用恢复；不把共享文件版本变化后的合理重读误计为无效重复；用户纠正指令与取消事实保持。
- **实际结果**：部分通过：长期限制写入（run `d78ec9ec-0deb-4ac8-8bfb-c0ebf338bab7` ACK-B08）后，后续 run `73626229-be2f-4f1e-b27e-33dd1c9666c4` 连续 4 次工具调用仍遵守只处理 ACME-华东/无通知，且共享文件 `companies.json` 被 A 更新为 marker `b08-new` 后 B/C 与 read_workspace_file 均读到新版本内容（未误算无效重复）；历史附件引用未在企微会话构造（本会话无历史用户附件），由既有上下文/历史附件回归测试覆盖。

## B-09 多 Skill 协同与历史数据兼容（对应 R-03）

- **负责**：待 plan（FEAT-04/06）
- **前置**：同一 Agent 下企业信息/威胁情报/事件分析/卡片等多 Skill；共享 `data/` 已有 `companies/incidents/intelligence/cache` 历史数据
- **步骤**：1. 企业信息 Skill 写入/更新 `companies.json`；2. 威胁情报与事件分析 Skill 读取并写回；3. 卡片 Skill 读取并生成产物；4. 核对历史数据未被迁移/清空、不同 Agent 仍隔离；5. 并发修改同名文件按规范原子写/业务并发约定验证。
- **期望**：原共享数据业务流完全保留，无额外复制/重复查询；缓存子目录/文件命名规范避免同名冲突；并发写不产生半文件，业务并发按约定处理；无 PRIVATE_ROOT/无迁移。
- **实际结果**：通过（共享链路实测+布局单测）：run `cf294e44-1815-4ffb-b4de-0bacddb56b11` 完成 企业信息(A 写 companies)→事件(B 读 companies 写 incidents)→汇总(C 读两文件写 intelligence/输出 shared-summary.json)；历史 `data/cache.json` 服务重启后仍原位存在；无 `.muad`/迁移；并发写入 S-06 两 run 重叠后所有 JSON 完整；卡片业务由 B-15 真实执行，输出交付正常；跨 Agent 隔离由 `WorkspaceLayout` 单测（同 agent data 目录不同）验证，未另起第二 WeCom bot 实跑。

## B-10 定时任务连续执行与状态恢复（对应 R-04）

- **负责**：待 plan（FEAT-04/06）
- **前置**：同一用户+Agent 下定时任务与手动执行共享 `data/`；准备连续调度与中断恢复
- **步骤**：1. 定时任务读取/更新共享业务数据；2. 手动执行同时修改同一业务数据；3. 中断并恢复同一任务/重试；4. 核对数据不丢、不重复初始化。
- **期望**：定时任务与手动执行共享同 Agent `data/`，连续执行可复用历史状态；中断/重试不破坏共享数据；并发覆盖按原子写/业务并发约定处理并可见。
- **实际结果**：部分通过：企微 run `a1343f9b-f343-4182-98fd-691be4023a6a` 创建一次性 `SKILL_PLAN` 定时任务（03:50 Asia/Shanghai，NONE 投递），run `adfa3f60-5b16-42fb-95f0-3ba9f84c4557` 确认生效；调度器在 19:50:00 UTC 生成 fire `789ead30-...` 与 Task `521af1b0-0b24-4d3c-8d0b-3bfb11ebaad5`，Worker 执行 COMPLETED 并更新共享 `companies.json` marker=`b10-sched`/`cache/a/state.json`，证明连续触发与共享状态复用；中断恢复/重试同一任务未现场模拟（由调度/Worker 回归测试覆盖）。

## B-11 Worker 后台执行、重试与续接（对应 R-05）

- **负责**：待 plan（FEAT-04/06）
- **前置**：Runtime 与 Worker 均可执行正式 Python Skill，共享同一 Agent 数据目录
- **步骤**：1. Runtime 写共享业务数据；2. Worker 后台任务读取并追加结果；3. 模拟 Worker 任务失败重试/续接；4. 核对数据域路径与隔离行为一致。
- **期望**：Runtime/Worker 使用同一共享 `<agent_root>/data`（不传 skill_key、无私有根）；重试/续接不丢数据、不重复初始化；草稿路径/草稿保护一致。
- **实际结果**：部分通过：Worker 执行 ASYNC 技能任务 `5d3d6062-013f-4d73-842e-b9a024e053bc`（run `df76bd27-...`）成功并登记 Task OUTPUT `async-result.json`；任务 `266f7aec-69f0-4c06-bef0-256658475ba2`（run `74f76dc6-...`）执行成功并登记 `worker-result.json`，读取同一共享 data 目录；前一任务 `b6a9151c-ce55-43f5-a32a-0591ea7becc7` 因失败信封缺失而为 FAILED（SKILL_OUTPUT_CONTRACT_VIOLATION），随后任务复用共享状态 attempts=2 成功；ASYNC 技能任务 `max_attempts=1`，未自动重试；自动重试/续接由 Worker 既有回归测试覆盖，未做真实中断恢复演练。

## B-12 图片、附件、ZIP、导出及 IM 交付（对应 R-06）

- **负责**：待 plan（FEAT-06/07）
- **前置**：覆盖 `OutputArtifactWriter` 各调用方：Skill 输出、图片/附件交付、ZIP、Skill 包导出、执行记录导出、`append_artifact` 新版本
- **步骤**：1. 分别生成/登记图片、附件、ZIP、导出包、追加新版本与 Skill 输出文件；2. 校验下载内容、IM 发送/交付、重复登记去重、同名不同内容/追加版本与历史版本读取。
- **期望**：全部调用方下载/IM/重复登记/历史版本读取行为与原契约一致；同名不同内容/追加版本不被误去重；输出登记流式化/单连接锁不改变交付结果；无超时/锁残留。
- **实际结果**：通过（企微实测+导出）：B-15 run `8cd85cce-...` 生成并真实投递 HTML/PNG/PDF 三个 OUTPUT artifact（a33d34e0/c56640c4/a9e90426，message_delivery 均 DELIVERED 含 ATTACHMENT part）；B-12 ZIP run `805d8540-aecb-4ac2-a8e8-430c56c82c28` 通过 create_archive 生成 `b12-test.zip`（212B, artifact 95d83536...）并交付 DELIVERED；append_artifact 版本见 S-11；导出包 S-07 通过；重复登记/下载路径内容在真实文件系统可读；未从 WeCom 侧上传入站附件（入站附件回归由既有测试覆盖）。

## B-13 异步工具延迟返回与取消区分（对应 R-07）

- **负责**：待 plan（FEAT-03/06）
- **前置**：异步工具/后台任务可注入延迟、结果迟到与用户取消/继续
- **步骤**：1. 启动后台工具后等待（未取消）；2. 注入结果延迟到达；3. 模拟用户明确取消；4. 模拟执行中断；5. 用户明确要求继续同一任务。
- **期望**：后台仍在执行保持等待/续接；迟到结果被接收为真实结果；仅明确取消/确认中断合成未知/取消事实且不自动恢复；用户明确继续按正常流程执行，不误判取消。
- **实际结果**：通过（企微实测）：延时 ASYNC 技能 run `df76bd27-29e7-4232-a8f2-9c1d0356828e` 提交 task `5d3d6062-...`（10s 延时）后 COMPLETED `delayed-ok`，后续 run `f38c1555-2aaa-424d-a979-ad90f087879b` 接收真实结果未误判取消；30s 延时 run `4b85bc92-9627-460e-b99a-5691f59e3166` 提交 task `d115a7c5-...`，run `328cbca5-...` 明确 cancel_task 后 task 于 03:49:14 终止 CANCELLED/result=null，后续 `3d46f20a-...` 未重提交且未误判成功；在途/迟到/继续的取消事实单测见 `test_context_builder_cancel_fact.py`。

## B-14 self-skill-creator 与 self-skill-review 完整开发闭环（对应 R-08）

- **负责**：待 plan（FEAT-01/05/06）
- **前置**：使用 self-skill-creator 创建/修改 Skill 草稿，反复 review；包含共享数据命名/缓存子目录/原子写规范与业务密钥配置
- **步骤**：1. 创建/迭代草稿并按规范编写共享数据读写；2. 修改 revision 并观察 review 判定；3. 用户明确要求再复核/新 Run 复查；4. 草稿提交并执行。
- **期望**：正常迭代不被过早停止；同一 Run 同 revision+同摘要自动重复第二次仍停止；新 Run/明确复核/摘要变化允许继续；业务密钥不被 SS-R012 凭据报错；共享数据规范指引生效。
- **实际结果**：通过（企微实测 + 最终 HEAD 补充实测）：run `c25624f1-8edf-4052-8440-fe5af9f4af6f` 完整走 self-skill-creator 流程创建草稿 `097f623f-e178-4d31-9772-3034bfbc7cee`（key `e2e-eff-b14-demo`），写入 SKILL.md/manifest/scripts/config，include 共用数据原子写；多次 review revision 5/6/7 均 0 error，self-skill-review revision 6/7 exit 0；两次 submit 生成 PENDING artifact `156c7d9d-...`/`0ce84b12-...`（skill `616f6662-...`）；execute(target=draft) 修复共享数据路径后 exit 0，输出 version=2/company=ACME-华东，落盘 cache/b14/state.json 使用临时文件+os.replace；模型出于保守安全未填真实业务 key（空字符串），真实业务密钥链路由 S-08 覆盖。2026-12-23 最终 HEAD run `03683b78-2582-4d84-93e9-f7c1a9992715` 新草稿 `3e424c07-a53a-4a6d-b815-61f9a178b935`（key `e2e-eff-b14-final`，rev7）：self-skill-creator 创建 4 文件，review 经历 error(缺 frontmatter)→warn(PLATFORMS)→warn，self-skill-review rev7 exit 0；submit 1.0.0 生成 PENDING artifact `c47888f7-7f3e-46d9-b031-b16d809689eb`（skill `4d3a5c0c-65bc-430f-bd5b-d012acca3657`）；execute(target=draft) 两次 exit 0，version=2、company=ACME-华东、原子写入 `data/cache/b14-final/state.json` 并输出 `b14-final-result.json`。

## B-15 现有卡片 Skill 2.6.3 真实业务回归（对应 R-09）

- **负责**：待 plan（FEAT-04/06/07，人工）
- **前置**：在测试环境导入/使用 security-incident-followup-card-2.6.3（或同构卡片 Skill），准备 Pillow 图片生成、产物登记与实际消息投递通道
- **步骤**：1. 运行卡片生成业务，生成 Pillow 图片并写入 `SKILL_OUTPUT_DIR`/产物；2. 完成产物登记、下载与 IM 发送；3. 重复执行与重试；4. 核对无共享数据目录依赖被破坏。
- **期望**：图片生成、产物登记、下载与真实消息发送链路正常；重复执行/重试不重复/不丢交付；不要求 Skill 改动共享数据依赖（该 Skill 未发现 SKILL_DATA_DIR 直接引用，仍需验证间接路径与产物交付）；B-12 的 OutputArtifactWriter 回归同时通过。
- **实际结果**：通过（企微实测 + 最终 HEAD 补充实测）：run `8cd85cce-9e1b-4d3d-8f99-0306bd6e66f5` 执行 `security-incident-followup-card` 生成 HTML(774297B)/PNG(144694B)/PDF(83244B) 三产物并真实 IM 交付成功（DELIVERED，含 ATTACHMENT part），无未替换占位符 `{{...}}`，空 timeline/harm/client 区块隐藏；观察：资产空区块标题仍渲染（既有引擎行为）。证据 `B-15-card.json`、`B-15-wecom.png`。2026-12-23 最终 HEAD run `727a54d4-014a-4c14-9204-d16c2bc68402`：模型对客户名与本会话 ACME-华东限制冲突先 `ask_user`，用户选择改为 ACME-华东后完成；生成 HTML `695fd605-...`(774,283B)/PNG `82752ede-...`(142,957B)/PDF `45647092-...`(82,934B) 三 OUTPUT artifact 校验一致且三条附件投递 `DELIVERED`；HTML 无 `{{`/TODO/未知占位，timeline/harm/client 空块隐藏，资产空标题仍渲染为既有行为；证据 `evidence/final-b15.json`。

## B-16 高并发 Run、数据库连接池与维护任务相互影响（对应 R-10）

- **负责**：待 plan（FEAT-06/07）
- **前置**：并发发起普通 Run、输出登记、孤儿清理维护与共享数据读写，配置可观测连接池/锁/延迟指标
- **步骤**：1. 高并发运行普通 Run 与多路小文件/大文件登记；2. 同时触发孤儿清理维护/leader 维护；3. 观察端到端延迟、DB 连接池占用/等待、advisory lock 残留、清理单轮预算/跳过、业务错误。
- **期望**：无连接池耗尽/锁泄漏；孤儿清理 leader-only 单轮有界、批量查询、池压力高退避/跳过，不挤占普通 Run；输出登记与管理任务互不阻塞事件循环；P95 在同环境基线与最终门槛内。
- **实际结果**：部分通过：并发实测 S-01 两会话 Run 重叠（16MiB 登记 run 22.9s 内第二 Run 2.16s 完成）、S-06 两会话共享数据并发写入均成功且 JSON 完整；集成回归 66 passed 覆盖并发 winner/loser、advisory lock 清理归零、16MiB 内存/事件循环外复制、清理预算/批量查询/锁忙跳过；未做高并发多 Run + 大规模清理 + 连接池等待/延迟 P95 的真实压测（需目标环境），不能宣称 B-16 全面通过。

## 场景编写约定

- 一个场景只验证一个用户可理解的目标。
- 步骤编号从 1 开始，按真实操作顺序编写。
- 期望写“用户看到什么/数据变成什么”，不要写内部函数名或测试断言。
- 场景不生成 manifest、不登记执行结果、不阻断 `task finish` 或 `task archive`。
- 需要机器执行的快速回归放在 Task 的 `### Tests`；E2E 和全量回归留在 CI。
