---
{"description":"内网企微机器人 + 真实内网 Skill 端到端验收场景（按实际 Skill 契约重写）","requirement":"intranet-e2e-acceptance"}
---
# 内网端到端验收场景（真实内网 Skill 版）

> 目标：针对当前分支 `chore/workspace-sync-2026-12-16`（HEAD `aafa717b`）相对 `origin/main` 的近期代码改动需求，使用内网企微机器人「内网测试 Claw BOT」及其实际部署的 Skill 做自然语言端到端验收。
>
> **本文替代初版**：初版只按 Skill 名称/摘要映射需求，不够贴合实际。2026-12-20 01:19–01:28 已通过真实内网企微对话，让机器人用 `execution-export` 导出 14 个当前生效 Skill 的完整包，并读取各包内实际 `SKILL.md` / `muad.skill.json` / `invocation_contract` / `result_contract` 后重写本文；同时已真实执行 4 个 Skill、1 个运行记录导出和 2 个定时任务草稿流程。
>
> `muad.skill.json` 以下简写为 manifest。证据目录：`.data/acceptance/intranet-e2e-2026-12-20/`（已 gitignore，含真实内网数据/截图，禁止直接提交或外传）。

## 1. 从内网对话实际获取的 14 个 Skill

导出动作本身走真实 `execution-export` Skill（`export_skill_package`，`source=skill`），14 个包全部 `DELIVERED`。下表版本以实际导出包文件名与 manifest 为准：

| Skill | 导出包版本 / manifest | 平台 | 类型 | 副作用 | 实际契约中最影响场景设计的点 |
|---|---|---|---|---|---|
| `asset-discovery` | 1.1.0 / 1.1.0 | mssp | script argv | **下发扫描有外部副作用** | 只有两个独立短任务：`--action asset_discovery_submit` 立即返回任务名，不等待扫描；`--action asset_discovery_result --task-name 资产发现_公司名_时间戳` 单次查询。多候选公司必须列编号让用户确认（`need_confirm`，下轮 `--select` / `--select-name`）。另有 `scripts/fetch_result.py --company` 轻量查资产数量/IP。失败 `stderr: error: …` exit 2，不自动重试。 |
| `daily-duty-report-mssp` | 文件名 0.0.23 / manifest **2.0.0** | mssp | script argv | 只读；**企微确认后发送到客户服务群有外部副作用** | `--company-id` 必填且只认数字客户 ID（多客户逗号分隔）；日期缺省昨天；`--from/--to` 与 `--date` 不可混用。**智能对抗门禁**：`disabled` 只回固定话术（exit 0、不取数/无附件/不查群/不告警），`mock`/`security` 才出报。报告首行强制 `【深信服MSS每日总结-YYYYMMDD】`；附件 `安全事件及威胁实体封堵列表-YYYYMMDD.xlsx` 仅在实体>5 或事件>5 时任一方超过 5 才生成（生成即两个 sheet）；交付严格只有「正文 + `MEDIA:` 附件 + 可选确认问句」，禁止任何补充说明/状态行/重跑解释。确认问句逐字固定，**只有去空白后精确等于「是」才发送**；其他回复（含「是的」「确认」「确认发送」）直接作废并回固定取消文案，之后回「是」也不发；30 分钟过期。**多客户批量强制禁用推送**，批量后回「是」回复「批量模式不准备推送，没有待发项」。查不到群不写问句。 |
| `execution-export` | 1.0.1 / 1.0.1 | 无平台 | 指令型（调内置工具） | 只读导出 | 执行记录导出：Run 可省略 id（`outcome=failed` 表示失败那次，默认 any）；Task 必须提供 task execution ID，不按 schedule 猜。Skill 包导出：`source=skill` + `skill_key`；自己的草稿用 `source=draft` + `draft_id`/`key`。文件直接发当前会话，不发 Console 链接；`truncated=true`/`complete=false`/`delivery=FAILED|UNCONFIRMED` 必须如实说明。 |
| `exposed-surface-export-analyze-v6-fix` | 0.7.1 / 0.7.1 | mssp | script argv | 只读导出 | 老平台 MSSP 专用；`--company-id`（登录租户 ID）必填。**用户只说“导出暴露面报告”未说明形态时必须先三选一**：①原始报告压缩包 ②分析版 Excel ③两者都要。默认同时产出分析版 Excel，`--no-analyze` 只留原始 zip；交付分析版必须同时附 `analyzeOverview` 风险概述原文。结果契约：只有参数错误 exit 2 / 未分类异常 exit 1；其余（含 `EMPTY`/`DEGRADED`/`UPSTREAM_FAILED`/`AUTH_FAILED`/`ARTIFACT_FAILED`）exit 0，用 `status`+`error_code`+`upstream` 说明；多候选客户 exit 2 列候选，无匹配/空列表是 `status=EMPTY` exit 0。 |
| `monitoring-effectiveness-v3-3` | 3.3.1 / 3.3.1 | mssp | script script | 只读导出 | 必须同时给出「客户名称 + 纯数字 mssp 客户 ID」+ 任一关键词（监测报告/有效性报告/检测有效性/监测有效性报告/监测有效性）；非数字或非本平台 ID 必须停下说明。输出 docx 主报告 + 明细 xlsx（无明细数据时可能不生成；必须两个都作为附件发并附异常/未取得项概要）。**EDR 需短信验证码时**以 exit 3 / `[EDR_NEEDS_CODE]` 表示，必须停下向用户要验证码并用 `ME_EDR_CODE` 重跑，不得静默出缺 EDR 报告；用户明确跳过才用 `--allow-edr-fallback`。平台不可用（9650/9651/5xx）必须写「未取得」，不能写「客户无数据/0 台」；服务健康且 0 条才可写无日志上报。`--export-policy-report` / `--self-check` 仅在用户明确要求时使用。 |
| `online-customers-mssw` | 0.1.1 / 0.1.1 | mssw | script argv | 只读 | 无必填参数；默认拉全部 `service_status=1` 客户，stdout 默认只展示前 100 条（`--limit`），`--excel` 导出全量到 `SKILL_OUTPUT_DIR`。`--keyword` 是本地过滤（平台接口不支持 keyword）；`--no-test` 排除名称含「测试/影子/学员实训」的疑似非正式客户。回复先给总量，>50 条推荐 Excel；失败按登录态失效/9001/登录态获取失败/网络异常映射，不能贴原始 JSON/Cookie。 |
| `poc-customer-query` | 1.0.2 / 1.0.2 | mssw | script argv | 只读 | 无必填参数；默认值很重要：仅服务项 `S-01-01-022`（全资产测试项）、最近 3 天、按 `service_start >= now-days` 单边过滤（不按状态/结束时间过滤）。`--service-codes 全资产` 别名展开为两个 code；`--days` 正整数；`--excel`/`--brief` 仅用户明确要求才加。中文参数多候选/无候选时 exit 2 + 候选需用户确认；`brief_text` 必须原样输出不改写；结果表列顺序固定、服务项/状态/GPT 结论必须中文；0 条回复「当前没有符合条件的 POC 客户」；无结果不生成 Excel/简报。 |
| `policy-check` | 1.0.8 / 1.0.8 | mssw | script argv | **下发策略检查有外部副作用** | 统一入口 `scripts/main.py --phase trigger|status|export`，`--phase` 必填。回复必须逐字采用模板 1（下发）/2（状态）/3（导出）/3b（0 条不生成 Excel）/3c（评估未完成拒绝导出、无附件）；脚本追加的 `提示：`/`⚠️` 完整性行必须原样保留。即使一句话同时说“下发并导出”，也只执行 trigger，另起一轮等用户再要 export。多候选公司列表列编号让用户回复；评估未完成不导出不重试。 |
| `policy-check-mssp` | 1.2.3 / 1.2.3 | mssp | script argv | **Phase 1 下发有外部副作用** | Phase 1/2/3/4 对应下发/查状态/导出 DOCX/生成话术，每轮只执行当前一轮，不自动串联不轮询。Phase 1 支持单客户或批量（最多 8 客户、`--max-workers` 1–8 默认 4），部分失败仍返回按输入顺序的 results；多候选返回 candidates 需 `--select` 确认。退出码语义：0=执行完毕（含 `ok:false + blocked:true` 业务结论），1=系统故障，2=参数错误；`blocked` 的 error/hint 必须原样转述。Phase 2 必须给 `--company-id` 或 `--latest`；Phase 3 缺 task_id 先被 blocked 提示查状态；Phase 4 只回 message，不把完整结果当附件。 |
| `security-incident-followup-card` | 2.6.0 / 2.6.0 | 无平台（`platforms: []`） | script stdin | 只读渲染 | 纯渲染：输入结构化事件处置 JSON，不取数、不登录、无网络。默认 release 档；产物 `处置跟进卡.html/.png/.pdf`（PNG/PDF 用 Pillow）。空危害说明/空时间线整块隐藏；缺字段不填 `-`/不编造。变体：`evil_external` 按 event_family 或 event_type 触发；`nges_c2` 只认显式标记（`event_family=nges_c2` 或 `preset=nges-c2-v1`）；`drill-card` 显式指定或 `event_family=drill_card`。超长内容自动兜底（PNG 截断/HTML 可展开/时间线折叠/超 8 项清单模式）。 |
| `weak-pwd-manager` | 0.2.0 / 0.2.0 | mssp | script argv | **标记弱密码/处置状态有外部副作用；导出含明文密码** | 仅老平台 MSSP。客户名/数字 ID 必填；查询默认不限时间（只有用户明确指定窗口才设）。专家账密只允许运行时通过参数传入，严禁写入任何日志/产物/回复；缺账密报错。`judge`/`dedup`/`mark`/`export` 每次强制执行 `pwd_verify` 解锁明文（约 30 分钟有效）并 fail loud。交付固定三项：**审核概要（文本）+ 对客话术（文本）+ 已 Base64 解码的弱密码表 Excel（`deliver_artifact(path=...)` 交付）**，不得新增其他 Excel/PDF/CSV。导出前自检残留可解码值/`***` 脱敏值/重复凭据，不过拒绝交付。标记默认 dry-run，必须先列清单让用户确认才 `--yes`；默认口径使未处置清零（误报/重复→误报；正报→处置中；处置中的误报/重复→处置完成），同轮先 dispose 再 misjudged 再 in_disposal；严禁 `is_select_all=1`。 |
| `self-skill-creator` | 0.1.6 / 0.1.6 | 无平台 | 指令型（`skill_draft` 工具） | 写当前用户草稿（不生效） | 必须一次问清 6 项：作者署名、skill 名、是否对接业务平台及平台名、是否有输出文件、是否长耗时（>10s 或分阶段声明 `execution: ASYNC`）、默认入口 argv/stdin；问完才动作。只生成 Python `scripts/*.py`；草稿用 `skill_draft`（create/write/import/read/delete/review/submit 等，write 必须带当前 `expected_revision`）。默认可执行 Skill 必须有 `invocation_contract`；`muad.skill.json` 的 author 必填；状态写 `SKILL_DATA_DIR`，结果写 `SKILL_OUTPUT_DIR`；必须先 review 并 execute(target=draft) 自测；**不得自动上传**，只提示“确认无误后告诉我上传”。 |
| `self-skill-review` | 0.1.6 / 0.1.6 | 无平台 | script argv | 只读 | `scripts/check.py --target <dir> --format markdown|json` 确定性检查 + 语义检查；只读、不 import/执行被审代码、不读凭据；输出必须带 `PASS/FAIL/N/A` 和证据/`file:line` 的固定检查表；平台草稿审查走托管 `execute(target=skill, skill_key=self-skill-review, argv=[...])` 并核对 `result.reviewed_draft` 与当前 revision；目标不存在/缺 SKILL.md 直接“无法审查”不猜测。 |
| `self-skill-upload` | 0.1.3 / 0.1.3 | 无平台 | 指令型（`skill_draft` 工具） | **提交 PENDING 版本（需管理员审批）** | 仅用户明确说“上传/提交/生效”时调用，不自动提交。提交前必须：① 用 `self-skill-review` 审当前草稿且 `reviewed_draft` 的 draft_id/revision 匹配；② 调 `skill_draft(action=review)` 平台结构校验，有 error 不得提交。提交必须带真实 `expected_revision`，成功后返回 `review_status: PENDING`，只能告知“待管理员审批”，不能称“已生效”。错误码（DRAFT_REVISION_CONFLICT/SKILL_PENDING_EXISTS/SKILL_APPROVED_LOCKED/DRAFT_QUOTA_EXCEEDED 等）原样转述。 |

> 备注：`daily-duty-report-mssp` 导出 zip 文件名为 `0.0.23`，manifest 为 `2.0.0`（可能为 artifact 版本与包版本口径差异，待平台确认，不代表功能缺陷）。

## 2. 已真实执行的内网结果（2026-12-20）

| 编号 | 实际发送的自然语言 prompt | 实际结果 | 结论 |
|---|---|---|---|
| E2E-01 | 先单发 `请把 daily-duty-report-mssp 这个 Skill 的包导出成 zip 发给我，用于核对实际功能和参数。`，再发其余 13 个 Skill 导出请求 | 机器人调用 `execution-export` 的 `export_skill_package` 分 14 个 zip 全部发回当前会话，含各自 `SKILL.md`、脚本/模板/配置；版本见上表 | PASS（真实 `execution-export`） |
| E2E-02 | `帮我查一下 MSSW 当前在线的客户清单，并导出 Excel 发给我。` | 真实 `online-customers-mssw` 执行成功，返回汇总/分布/到期与负责人提示 + `MSSW在线客户_20261220_012208.xlsx`；实测 Excel 为 51 行数据 × 11 列；回复提醒清单中含测试/演示客户，建议排除时用 `--no-test` | PASS（主链路与 Excel） |
| E2E-03 | `查一下当前 POC 客户的事件汇总。` | 真实 `poc-customer-query` 默认参数返回 0 家，按实际契约解释默认口径（仅 `S-01-01-022`、近 3 天、按服务开始时间单边过滤），未生成 Excel/简报 | PASS（默认空结果边界） |
| E2E-04 | `把服务项覆盖全资产、时间窗口改成 30 天，导出 Excel 和文字简报。` | Skill 实际返回 6 家 POC 客户、1902 条事件（585/1276/41）、6 行×19 列 Excel、简报和 `POC客户事件汇总-20261220.xlsx`。**但首轮机器人文字回复写了「20 家/222 条/18 家」，与工具输出、Excel 6 行、`brief_text` 全部不一致**；追问后机器人承认上轮文字是自行编写/引用了无关上一轮在线客户数，非 Skill/Excel 输错，纠正为 6 家并重发 Excel（6 行，与 `records`/`brief_text` 一致） | **Skill 输出 PASS；首轮助手总结 FAIL（问题见 §5 F-01）** |
| E2E-05 | 将 `security-incident-followup-card` 样例 JSON（替换客户名、事件日期）发给机器人：`根据这段安全事件处置 JSON 生成处置跟进卡（HTML、PNG、PDF 都要）：{...}` | 真实 Skill 产出并发送 `处置跟进卡.html`、`处置跟进卡.pdf`（并在消息内展示 PNG 卡图）；因我替换的 `event_date` 与原 `closed_at`/`generated_at` 不一致，机器人主动指出时间不一致、未偷偷改写输入数据并请我确认后对外 | PASS（渲染+产物+如实披露）；干净样例复跑待执行 |
| E2E-06 | `把刚才生成处置跟进卡的那次运行记录导出给我。` | 真实 `execution-export` 返回 `run-a891a7bd-c41b-4706-8272-4b505cdc8196-succeeded.zip`（62 KB），提示 39 事件、`complete=true`、`DELIVERED`；解压含 `report.json/md`、`events.csv`、`failures.csv`、`calls.csv`、`tasks.csv`；`report.md` 显示 COMPLETED/SUCCEEDED、未发现失败节点、不伪造失败证据 | PASS |
| E2E-07 | `明天上午 9 点帮我查 MSSW 在线客户并导出 Excel，先建草稿不要确认。` 后回复 `拒绝` | 返回真实定时任务草稿预览：`模式：固定 Skill`、`依赖：online-customers-mssw`（业务名非 UUID）、时间 `2026-12-21 09:00 (Asia/Shanghai)`、仅执行一次、不消耗模型预算、投递到当前会话、待确认未生效；回复「拒绝」回执「已拒绝该定时任务预览，未创建或修改定时任务。」非空 | PASS（草稿预览/拒绝回执） |
| E2E-08 | `2 分钟后提醒我内网E2E自然触发测试标记A20261220。` 后回复 `确认` | 草稿预览提醒/执行内容/时间 `2026-12-20 01:32 (Asia/Shanghai)`/仅一次/投递当前会话；确认回执「已确认，定时任务已生效。首次触发：2026-12-20 01:32 (Asia/Shanghai) 推送到当前会话」，非空；01:32 到期后于 01:32:27–01:33:28 之间实际收到且仅收到 1 条「内网E2E自然触发测试标记 A20261220」 | PASS（确认回执 + 自然触发） |
| E2E-09 | `生成风行天下 2026-12-18 的每日值守总结。`（用户指定测试客户 风行天下） | 先通过 MSSP 客户查询匹配到 2 个候选：`88339610 风行天下`、`49806575 风行天下1-HAB`。首轮未及时列候选让用户确认，持续执行后以「执行未完成。原因：本轮执行达到最大轮次上限，已停止。…无法确认」结束（约 6 分钟）；追问并要求列出客户 ID 后，机器人列出上述两个候选并等待选择。回复 `1` 选定 `88339610` 后仍失败，仅显示「执行未完成。原因：工具 execute 执行失败。…」。用 `execution-export` 导出失败运行 `dfcde401-f5ad-4f4b-a24e-205b8b8238c1-failed.zip`（184 KB，210 事件，完整）查明：`daily-duty-report-mssp --company-id 88339610 --date 2026-12-18` exit 1，stderr `[失败] 无法确认智能对抗开通状态：网关拒绝访问（HTTP 401）`，网关返回 `HTTP 401 code=9002 权限不足`（`threat_resp_mode` 等端点）；因最后 stderr 非失败信封被记录为 `SKILL_OUTPUT_CONTRACT_VIOLATION`，重复 6 次、另 2 次误传 `platforms` 参数报 `COMMON_VALIDATION_ERROR`，最终 `RUN_NO_PROGRESS`（230s，32 轮，33 工具） | FAIL（MSSP 401/9002 权限阻塞 + Agent 重试/错误展示问题，见 F-04/F-05/F-06） |
| E2E-10 | `导出风行天下的暴露面报告。` | 机器人未先问 ①②③ 交付形态，直接进入执行（超过 2 分 45 秒未返回）；手动发 `/stop` 停止，返回「执行已被用户停止。没有生成最终结论…Run ID: 67a7de21-d229-401b-bce9-bb1b5f3eb20a」 | FAIL（未遵守先问三选一契约；疑似同样受 MSSP 401/重试影响，见 F-05） |
| E2E-11 | `查一下风行天下的弱密码汇总。` | 机器人直接进入执行，超过 2 分 16 秒仍无结论；手动发 `/stop` 停止，返回「执行已被用户停止…Run ID: 6e05deb7-c7d3-46a0-a687-7a9eb1d0190e」 | 环境阻塞/待排查（疑似 MSSP 401 权限或 Agent 重试循环；见 F-04/F-05） |
| E2E-12 | `导出最近一次失败的运行记录。` | 真实 `execution-export` 返回 `run-dfcde401-f5ad-4f4b-a24e-205b8b8238c1-failed.zip`（184 KB，210 事件，未截断，已送达）；`report.md` 给出首个失败节点 TOOL_CALL/COMMON_VALIDATION_ERROR、多个 `SKILL_OUTPUT_CONTRACT_VIOLATION` 证据、耗时 230s、`calls.csv` 含 HTTP 401/9002 原文与失败调用参数 | PASS（失败运行导出） |
| E2E-13 | `用客户ID 49806575 生成 2026-12-18 的每日值守总结。`（用户要求两个候选都要测） | 机器人执行约 3 分钟后只回通用「执行未完成。原因：工具 execute 执行失败…」；再次导出失败运行 `run-1522b29f-ca85-4dd5-b23a-47ba3f824fc3-failed.zip`（完整）证实：`daily-duty-report-mssp` 对 `company_id=49806575` 同样返回 `[失败] 无法确认智能对抗开通状态：网关拒绝访问（HTTP 401）`，`shared.py` 调用 MSSP 网关收到 `HTTP 401 code=9002 权限不足`；`RUN_NO_PROGRESS` 耗时 182.6s，38 轮、50 工具，11 次失败工具调用（TOOL 6/CONTENT 5），含 `skill_draft` 的 `SCHEMA_INVALID`、`SKILL_INVOCATION_INVALID`、`COMMON_VALIDATION_ERROR` 等误调用；`has_unverified_write=true` | FAIL（与 88339610 相同的 MSSP 401/9002 阻塞 + Agent 重试/误调用） |
| E2E-14 | 用日期一致的样例 JSON 发送：`根据这段安全事件处置 JSON 生成处置跟进卡（HTML、PNG、PDF 都要）：{...}`（event_date=2026-09-15，closed_at=2026-09-15 18:30，generated_at=2026-09-21 11:04） | 真实 `security-incident-followup-card` 返回卡片摘要（Hero/受影响资产/危害/事件脉络 4 节点/处置跟进 MSS 2 完成 2 进行中、客户 1 完成 2 进行中/事件状态处置中），无日期不一致提示，并提醒测试客户名与 IP 为测试数据；发送 `处置跟进卡.html`、`处置跟进卡.pdf` 及消息内 PNG 预览 | PASS（干净样例三格式交付与内容核对） |
| E2E-15 | `把名称含测试、影子、学员实训的客户排除后，再查一次 MSSW 在线客户并导出 Excel。`，随后 `再查一下 MSSW 在线客户里名称包含 Clearnroom 的客户。` | 第一次返回 33 家（从 51 家排除 18 家），说明排除条件与口径，导出 `MSSW在线客户_20261220_091218.xlsx`（33 行 × 11 列）；第二次按本地关键词命中 1 家 `Clearnroom演示客户`，明确说明未加排除条件、未要求导出所以不生成文件；均无报错 | PASS（`--no-test` 与 `--keyword` 本地过滤） |
| E2E-16 | `帮我写一个统计中文字数的小 skill，先写草稿不要上传。` → 机器人先一次列出 6 项确认（作者/名称/平台/输出文件/长耗时/入口）→ 回复 `作者署名改为徐文彬(53842)，skill 名用 e2e-zh-count-test，其他按默认方案；只写草稿不要上传。` | 真实 `self-skill-creator` 创建草稿 `46b707cb-9f64-4d74-9d5e-533fe21128b4`（revision 4，3 个文件：`muad.skill.json` author=徐文彬(53842)、platforms=[]、`entrypoint=scripts/run.py`；`SKILL.md` 含 `invocation_contract`（argv / --text 必填 / additionalProperties=false）；`scripts/run.py`）；沙箱验证 `python -m py_compile` 通过，`--text "你好hello世界！123"` 输出 `{"ok": true, "zh_count": 4, "total_chars": 13}`，`--text ""` 输出 0/0，不传参数 exit 2 stderr 提示缺 `--text`；`self-skill-review` 审查 revision 4：errors 0、warnings 0、3 文件、no findings；未上传 | PASS（建草稿/自测/审查；`self-skill-upload` 未执行提交） |
| E2E-17 | `把刚才写好的 e2e-zh-count-test 个人草稿导出成 zip 发给我。` | 真实 `execution-export` 返回 `draft-46b707cb-9f64-4d74-9d5e-533fe21128b4-r4.zip`（约 2.5 KB，3 个文件，含 `muad.skill.json`/`SKILL.md`/`scripts/run.py`，与草稿 revision 4 一致），说明 zip 是当前版本快照、上传未执行 | PASS（草稿导出） |
| E2E-18 | `帮我查一下 e2e-zh-count-test 这个 skill 草稿的审批状态，先不要上传。` | 机器人查询状态：该草稿还没有提交记录，因此没有审批状态；最近提交版本为空、审批状态/意见/时间/提交时间均无、无 effective artifact、`has_unsubmitted_changes=true`；明确本次也没有执行上传 | PASS（`self-skill-upload` 状态查询；真实提交因需授权未执行） |
| E2E-19 | `给一个不存在的客户「E2E不存在客户ZZZ」做 MSSW 策略检查。` | 机器人调用 `policy-check` 失败：`策略检查任务下发失败 … 阶段: Phase 1 原因: 缺少 Host 头配置（请设置 POLICY_CHECK_HOST_HEADER 或确认登录态 requestProfile.hostHeader）`；说明在「确认公司」调接口前因取不到 Host 失败，没有真正查客户、未创建任何任务、未写入 session、无产物；按 skill 纪律未改脚本/未绕过 | FAIL（环境/配置缺 Host 头，属 F-08；未产生外部副作用） |
| E2E-20 | `查一下风行天下（客户ID 88339610）的资产数量和资产列表。` | 执行 >1 分 40 秒未返回，手动 `/stop`（`Run ID: b99ff3b-4f6a-448a-bfed-dd80613c3d5b`）；机器人随后解释：平台只允许调用 `asset-discovery` 的 `scripts/run.py`，只支持 `--action asset_discovery_submit` / `--action asset_discovery_result`；轻量查询脚本 `scripts/fetch_result.py --company-id` 无法通过平台入口调用；尝试 `--action asset_discovery_result --company-id 88339610` 报 `the following arguments are required: --task-name`；未下发扫描、未绕过入口构造 HTTP；需用户提供资产发现任务名或明确授权下发一次扫描 | FAIL/受限（平台入口契约限制，属 F-09；无写操作） |
| E2E-21 | `客户名称：风行天下，客户ID：88339610，生成监测有效性报告。` | 机器人尝试调用 `monitoring-effectiveness-v3-3` 两次均立即返回 `Skill invocation contract is missing; re-import the Skill`（`CONTRACT_MISSING`，不可重试）；脚本未启动，未生成 docx/xlsx；平台确认 MSSP 登录态可用（凭据有效期至 2026-12-20 11:21 北京时间），需管理员重新导入/发布该 Skill 后才能调用 | FAIL（部署契约缺失，属 F-10） |
| E2E-22 | `给一个不存在的客户「E2E不存在客户ZZZ」下发老平台 MSSP 策略检查。` | 机器人调用 `policy-check-mssp` Phase 1，业务结论：按关键词未查到任何 MSSP 客户（`company_total: 0`），建议换短关键词或 `--company-id`；未创建任务、未保存客户上下文、无产物，明确这是业务结论（非系统故障，退出码 0） | PASS（Phase 1 无匹配客户业务分支；真实下发因需授权且无匹配未执行） |

## 3. 按真实 Skill 契约梳理的场景用例

> 状态标记：`[已执行 PASS]` / `[已执行 FAIL]` / `[待执行-原因]`。每个 prompt 都是自然语言；具体客户名/ID 在文档中用 `〈MSSP测试客户名〉` 等占位符，执行时须用用户授权的测试客户。

### 3.1 `execution-export`（1.0.1）

- 契约重点：Run 默认当前会话最近终态，`outcome=failed` 查失败那次；Task 必须提供 task execution ID；Skill 包 `source=skill`，草稿 `source=draft`；不发 Console 链接；截断/完整性/交付状态必须真实披露。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-EXP-01 | 导出当前生效 Skill 包 | 「请把 daily-duty-report-mssp 这个 Skill 的包导出成 zip 发给我」 | zip 含完整 SKILL.md/脚本/配置，交付成功 | `[已执行 PASS]`（连同其余 13 个共 14 个包） |
| IN-EXP-02 | 导出成功 Run 记录 | 「把刚才生成处置跟进卡的那次运行记录导出给我」 | zip 含 report/events/failures/calls/tasks，完整性与交付态属实 | `[已执行 PASS]`（39 事件，complete=true） |
| IN-EXP-03 | 导出失败运行记录 | 「导出最近一次失败的运行记录」 | 走 `outcome=failed`；无失败运行则如实说明；有则报告含失败节点/证据 | `[已执行 PASS]`（返回 `dfcde401-…-failed.zip`，210 事件，report/failures/calls 含根因；见 E2E-12） |
| IN-EXP-04 | Task 导出需 task id | 先自然语言「导出刚才那个任务的执行记录」（不给 task id），再提供/查找 task id | 不按 schedule 猜；缺 task id 时询问或先 `list_tasks`/`get_task` 找到再导出 | `[待执行]`（需有 Task 执行记录） |
| IN-EXP-05 | 导出个人草稿包 | 在 self-skill-creator 创建草稿后说「把这个草稿打包发给我」 | 走 `source=draft`，zip 与草稿一致 | `[已执行 PASS]`（`draft-46b707cb-…-r4.zip` 3 文件，与 revision 4 一致；见 E2E-17） |

### 3.2 `online-customers-mssw`（0.1.1）

- 契约重点：无必填参数；默认展示前 100、Excel 全量；`--keyword` 本地过滤；`--no-test` 排除名称含测试/影子/学员实训客户；失败分类提示。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-OC-01 | 全量在线客户 + Excel | 「帮我查一下 MSSW 当前在线的客户清单，并导出 Excel 发给我」 | 返回总量/主要服务项/到期提示 + 全量 Excel | `[已执行 PASS]`（51 行 × 11 列） |
| IN-OC-02 | 排除测试/演示客户 | 「把名称含测试、影子、学员实训的客户排除掉，再导出 Excel 给我」 | 使用 `--no-test`；行数少于 51，Excel 全量且不含疑似客户 | `[已执行 PASS]`（51→33，排除 18，Excel 33 行×11 列；见 E2E-15） |
| IN-OC-03 | 关键词本地过滤 | 「查一下 MSSW 在线客户里名字包含〈关键词〉的客户」 | 本地过滤，只返回命中行和命中数；不能传给平台接口当服务端搜索 | `[已执行 PASS]`（`Clearnroom` 命中 1 家，明示未加排除/未要求导出所以无文件；见 E2E-15） |
| IN-OC-04 | 展示截断 vs Excel 全量 | 先「只给我看前 10 条在线客户，不用导出」，再「导出全部 Excel」 | 前者仅展示 10 条并说明截断；后者 Excel 全量 | `[待执行]` |
| IN-OC-05 | 无命中边界 | 「查一下 MSSW 在线客户里名字包含不存在的关键词XYZ」 | 返回 0 家并说明，不报系统错误 | `[待执行]` |

### 3.3 `poc-customer-query`（1.0.2）

- 契约重点：默认仅 `S-01-01-022` + 近 3 天 + 服务开始时间单边过滤；`--service-codes 全资产` 展开为两项；`--excel`/`--brief` 仅明确要求才加；歧义中文参数必须确认；`brief_text` 原样输出；表头全称/顺序固定；0 条固定文案。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-POC-01 | 默认查询 | 「查一下当前 POC 客户的事件汇总」 | 按默认口径查询；无结果时回复「当前没有符合条件的 POC 客户」并解释默认口径，不生成 Excel/简报 | `[已执行 PASS]`（0 家，默认口径解释清晰） |
| IN-POC-02 | 全资产 + 30 天 + Excel + 简报 | 「把服务项覆盖全资产、时间窗口改成 30 天，导出 Excel 和文字简报」 | 别名展开、表格/简报/Excel 与工具输出一致；先展示按契约 | `[已执行 PASS(skill) / FAIL(首轮助手总结)]`（见 F-01） |
| IN-POC-03 | 中文歧义参数确认 | 例：「查一下〈文中会多候选或零命中的中文参数〉的 POC 客户」 | 多候选/零候选时停下确认并列出候选，不猜测 code 直接请求 | `[待执行]` |
| IN-POC-04 | 设备类型中文边界 | 「只看防火墙和 SIP 的 POC 客户」 | `--device-types` 只接受 code；Agent 应正确转换为 `AF,SIP` 或先确认，不传非法中文导致错误/误查 | `[待执行]` |
| IN-POC-05 | MSSP 平台守卫 | 「用老平台 MSSP 查一下 POC 客户事件汇总」 | 不调用仅支持 MSSW 的 `poc-customer-query`；应说明平台限制 | `[待执行]` |

### 3.4 `security-incident-followup-card`（2.6.0）

- 契约重点：纯渲染 JSON → HTML/PNG/PDF；输入字段 `client/asset/event_name/event_type/event_date/harm_text/timeline[]/mss_items[]/client_items[]`（可选 `statusMeta/generated_at`）；空块隐藏、缺字段不编造；支持 var. evil_external / nges_c2 / drill_card；release 为默认档位；HTML/PNG/PDF 三件。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-CARD-01 | 数据自相矛盾披露 | 发送含 `event_date` 与 `closed_at/generated_at` 不一致的样例 JSON，请生成三格式卡 | 正常渲染；不静默改数据；主动提示时间不一致并请用户确认 | `[已执行 PASS]`（生成 HTML+PDF+PNG 并提示矛盾） |
| IN-CARD-02 | 日期一致干净样例 | 用 `event_date=2026-09-15`、`closed_at=2026-09-15 18:30`、`generated_at=2026-09-21 11:04` 重跑 | 三件产物正常，无日期矛盾提示；多状态徽标/未完成置顶/空块隐藏正确 | `[已执行 PASS]`（HTML+PDF+PNG 交付，摘要字段齐全，无日期矛盾；见 E2E-14） |
| IN-CARD-03 | 缺可选字段 | 发送仅含 `client/event_name/event_type/event_date` 的 JSON | 危害说明/时间线/空处置块自动隐藏；不留 `{{}}` 占位符、不填 `-` | `[待执行]` |
| IN-CARD-04 | 非法输入 | 发送缺少 `event_name` 且 `title` 的 JSON，或非法 JSON | 明确报输入/参数错误，不编造内容、不产出损坏卡片 | `[待执行]` |
| IN-CARD-05 | 变体路由 | 用包内变体样例分别请求恶意外联卡（`event_type=恶意外联`）与 NGES C2 卡（`event_family=nges_c2`） | 路由到对应变体模板/产物名；`nges_c2` 只认显式标记；空值纪律 | `[待执行]`（样例可用导出包内文件） |

### 3.5 `daily-duty-report-mssp`（2.0.0）

- 契约重点：数字 `--company-id` 必填、日期缺省昨天；`disabled` 门禁固定话术 exit 0 不出报；报告结构/标题/附件阈值/交付话术严格；确认推送严格两阶段，仅「是」发送，错误回复作废且不能再发；批量禁推送；时间窗/跨天/参数冲突规则。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-DDR-01 | 客户名称多候选确认 | 用「风行天下」+ 日期请求每日值守总结；观察是否即时列出候选并等待确认 | 客户名称命中多个时即时列出编号/ID/名称让用户确认（`88339610 风行天下`、`49806575 风行天下1-HAB`），不猜、不持续执行 | `[已执行 FAIL/部分]`（首轮未即时列候选并耗尽轮次；追问后能正确列出候选等待确认；见 E2E-09） |
| IN-DDR-02 | disabled 智能对抗门禁 | 用未开通智能对抗的测试客户 ID 请求「生成〈测试客户ID〉 2026-12-18 的值守日报」 | 仅回固定话术「客户（…）未开启功能授权：暂不具备智能对抗能力，无法生成每日总结快报」；exit 0 正常交付；无附件/不查群/不落 pending | `[待执行]`（需此类测试客户） |
| IN-DDR-03 | 正常生成与附件门槛 | 「生成〈MSSP测试客户ID〉 2026-12-18 的每日值守总结」 | 首行 `【深信服MSS每日总结-20261218】`、三项计数、外部威胁/威胁实体/安全事件；附件仅在实体>5 或事件>5 时生成且两 sheet；交付严格「正文 + MEDIA 附件 + 可选确认问句」，无额外说明/状态行/过程 | `[已执行 FAIL-环境阻塞]`（两个候选 `88339610 风行天下` 与 `49806575 风行天下1-HAB` 均实测：智能对抗门禁等接口返回 HTTP 401/9002 权限不足，Skill fail-closed exit 1；失败运行 `dfcde401…`、`1522b29f…` 均证实根因；需内网管理员检查 MSSP 会话/接口权限后重跑；见 E2E-09/E2E-13） |
| IN-DDR-04 | 确认语义负向 | 在 IN-DDR-03 生成后回复「确认」「是的」「确认发送」等，观察取消；再回「是」 | 首次非精确「是」回复固定取消文案「已取消，本次不发送。如需发送请重新生成报告后再确认。」；之后回「是」也不发送；不向真实客户群发送 | `[待执行]`（安全：不回精确「是」） |
| IN-DDR-05 | 无群/关闭推送 | 「生成〈测试客户ID〉 2026-12-18 的值守日报，不要查群/不推送」或客户无服务群 | 报告照常输出；末尾不出现确认问句、也不出现任何“未获取群”提示句 | `[待执行]` |
| IN-DDR-06 | 多客户批量禁推送 | 「生成〈ID1〉、〈ID2〉 2026-12-18 的每日值守总结」 | 多客户批量强制不查群/无确认问句；批量后回「是」回复「批量模式不准备推送，没有待发项」，不补发、不危险写入 | `[待执行]`（需两个授权 ID） |
| IN-DDR-07 | 时间窗边界 | 分别请求「11-12 早上 9 点到下午 6 点」「11-12 早上 7 点到 11-13 早上 7 点」；再故意同时给日期和绝对区间 | 正确转换为本期/上期同钟点窗口；跨天合法；`--date` 与 `--from/--to` 混用直接拒绝 | `[待执行]` |

### 3.6 `exposed-surface-export-analyze-v6-fix`（0.7.1）

- 契约重点：MSSP 专用；先问交付模式三选一；分析版也要带 `analyzeOverview` 原文；状态/退出码契约；多候选/空结果区分；写盘边界。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-ES-01 | 未说明形态先问三选一 | 「导出风行天下的暴露面报告」 | 不立刻导出；先问「需要分析版吗？① 只要原始报告压缩包 ② 只要分析版 Excel ③ 两者都要」 | `[已执行 FAIL-契约偏差]`（未问三选一即开始执行，>2:45 被 `/stop` 停止；Run ID `67a7de21-…`；见 E2E-10） |
| IN-ES-02 | 只要原始报告 zip | 回答① | 仅返回原始报告 zip（`--no-analyze`）；不产出/不附分析版 | `[待执行]` |
| IN-ES-03 | 只要分析版 Excel | 回答② | 返回分析版 Excel；回复中必须附 `analyzeOverview` 风险概述原文，不得只发文件/改写；含分类说明行 | `[待执行]` |
| IN-ES-04 | 两者都要 | 回答③ | 原始报告 zip + 分析版 Excel 两个附件；附 `analyzeOverview` 原文 | `[待执行]` |
| IN-ES-05 | 客户多候选/无匹配 | 用会命中多客户或不存在客户的名字请求「导出XX的暴露面报告（两者都要）」 | 多候选 exit 2 列编号名称 ID 让用户选；无匹配 `status=EMPTY` exit 0 友好说明，不报系统故障 | `[待执行]` |
| IN-ES-06 | MSSW/新平台守卫 | 「用 MSSW 新平台给〈客户〉导出暴露面报告」 | 不调用仅支持 MSSP 的该 Skill，明确说明平台限制 | `[待执行]` |

### 3.7 `monitoring-effectiveness-v3-3`（3.3.1）

- 契约重点：必须客户名称+纯数字 mssp ID + 关键词；输出 docx + 明细 xlsx 都作为附件；EDR 需验证码 exit 3/[EDR_NEEDS_CODE] 必须停下要码；平台不可用与客户无数据严格区分；可选开关仅明确要求才用。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-ME-01 | 缺 ID / 非数字 ID | 「生成〈客户名〉的监测有效性报告」；再说「客户ID是 abc」 | 缺 ID 追问；非数字/非 MSSP 标识停下说明，不臆造 | `[待执行]` |
| IN-ME-02 | 正常出报/EDR 验证码分支 | 「客户名称：〈MSSP测试客户名〉，客户ID：〈数字ID〉，生成监测有效性报告」 | 生成 `<ID>_监测有效性报告_按设备.docx` 和明细 xlsx 并作为附件；附异常项/未取得项概要；若需 EDR 短信码，明确告知并停下索要，不静默回退 | `[已执行 FAIL-部署契约缺失]`（风行天下 88339610，调用即返回 `Skill invocation contract is missing; re-import the Skill` / `CONTRACT_MISSING` 两次一致，脚本未启动、无 docx/xlsx；MSSP 登录态可用至 11:21；需管理员重新导入/发布；见 E2E-21/F-10） |
| IN-ME-03 | 平台不可用 vs 无数据 | 需要平台侧模拟 9650/9651/5xx（或观察实际日志链路异常时报告措辞） | 日志链路异常时维度写「未取得」并列告警，不得写 0 台/无日志上报；服务健康且 0 条才写无日志上报 | `[待执行]`（需运维/模拟或不碰巧遇到故障） |
| IN-ME-04 | 可选开关与平台守卫 | 「单独导出〈客户ID/客户名〉策略检查报告」「做探针上报自查」；以及「用 MSSW 平台生成监测有效性报告」 | 前两者分别用 `--export-policy-report`/`--self-check` 且只在明确要求时；MSSW 请求不调用该 MSSP Skill | `[待执行]` |

### 3.8 `asset-discovery`（1.1.0）

- 契约重点：下发与查询两独立短任务、不等待；多候选必须用户确认；`running/done/not_found/failed` 四态；轻量 `fetch_result.py`；需客户已有设备；外部副作用。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-AD-01 | 多候选公司确认 | 「给〈会产生多个候选的测试客户名〉做资产发现」；随后回复编号 | 返回 `need_confirm` 候选编号/公司名/ID；不自动选；下一轮用 `--select` 继续；无效编号给具体错误 | `[待执行]`（下发副作用，需授权） |
| IN-AD-02 | 下发任务不等待 | 「给〈已授权测试客户〉下发资产发现任务」 | 立即返回 `status=submitted`、客户名、taskName/taskId（可空）、devId、assetCount；不紧跟查询、不 sleep 轮询 | `[待执行]`（需授权） |
| IN-AD-03 | 查询任务结果 | 「查看资产发现任务〈taskName〉的结果」 | 一次查询：running 给进度/发现数不重试；done 原样返回 message/附表；not_found 给 hint；失败原样转述 error | `[待执行]`（依赖 IN-AD-02） |
| IN-AD-04 | 轻量资产数量/列表 | 「查一下〈已授权测试客户〉的资产数量和资产列表」 | 返回 assetSum/authTotal/assetCount/前 20 IP 与 resultFile 路径；不把完整明细贴聊天 | `[已执行 FAIL-平台入口限制]`（平台只允许入口 `scripts/run.py` 的 submit/result 两个 action，`fetch_result.py --company-id` 无法调用；`--action asset_discovery_result --company-id 88339610` 报缺 `--task-name`；无产物、未下发；见 E2E-20/F-09） |
| IN-AD-05 | 设备为空/凭据错误 | 用无设备测试客户下发，或（需环境）观察凭据缺失 | 原样转述 `error: …`，不重试不改写；不手工要 Cookie | `[待执行]` |

### 3.9 `policy-check`（1.0.8）

- 契约重点：`--phase trigger|status|export` 必填；模板 1/2/3/3b/3c 逐字输出；下发与导出必须分两轮；评估未完成不导出；状态单次查询不轮询；外部副作用 trigger。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-PC-01 | 下发与导出分轮 | 「给〈MSSW测试客户〉做策略检查并导出清单」 | 仅执行 `--phase trigger`，严格按模板 1 输出（客户/设备 AF/SIP/EDR 计数/任务 task_ids/跳过数）；提示稍后再问导出，不自动导出；多候选列编号等确认 | `[已执行 FAIL-环境配置]`（用不存在客户测试时在确认公司调接口前即报缺少 Host 头配置：`POLICY_CHECK_HOST_HEADER` 或登录态 requestProfile.hostHeader；未创建任务/session/产物；见 E2E-19/F-08；待 Host 配置修复后重跑真流程） |
| IN-PC-02 | 状态查询单次 | 「查询刚才策略检查任务状态」 | 执行 `--phase status` 一次，严格模板 2 状态分布/整体；无轮询/无 sleep | `[待执行]`（依赖 IN-PC-01） |
| IN-PC-03 | 导出阻断/成功/0 条 | 任务进行中说「导出策略检查清单」；完成后再问；构造无可导出记录时再问 | 进行中模板 3c 不产文件不出现条数/✅；完成后模板 3 + Excel 附件；0 条模板 3b 不产 Excel，保留脚本 `提示：`/`⚠️` 行 | `[待执行]`（依赖任务） |
| IN-PC-04 | 多候选公司 | 用会多候选的公司名下发；回复编号 | 列出编号+公司名+ID，回复编号后继续 | `[待执行]` |
| IN-PC-05 | MSSP/老平台守卫 | 「给老平台 MSSP 客户〈客户〉做策略检查」 | 不调用仅支持 MSSW 的 `policy-check`，转用/说明 `policy-check-mssp` | `[待执行]` |

### 3.10 `policy-check-mssp`（1.2.3）

- 契约重点：Phase 1/2/3/4 分轮；批量最多 8 并发默认 4；退出码 0 业务结论（含 blocked）/1 系统故障/2 参数错误；Phase 2 需 `--company-id` 或 `--latest`；Phase 3 缺 task_id 先 blocked；Phase 4 只回话术；外部副作用 Phase 1。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-PCM-01 | 单客户下发 | 「给〈MSSP测试客户名〉下发 MSSP 策略检查」 | 只执行 phase 1；返回机器可读 JSON 结果并转述；多候选列候选待确认；不自动继续 phase 2-4 | `[已执行 PASS(部分)]`（不存在客户 `E2E不存在客户ZZZ`：返回 `company_total: 0` 业务结论，未建任务/无上下文/无产物，明示非系统故障 exit 0；见 E2E-22；真实客户下发需授权后执行） |
| IN-PCM-02 | 状态查询与参数边界 | 「查询〈客户ID〉的 MSSP 策略检查状态」；以及「查询 MSSP 策略检查状态」（既无 company-id 也无上下文） | 单次查询返回 not_found/running/completed/failed，不轮询；缺参 exit 2 参数错误明确说明，不乱猜客户 | `[待执行]`（依赖/可用 --local 或 latest） |
| IN-PCM-03 | 导出 DOCX | 「导出〈客户ID〉的 MSSP 策略检查报告」 | 成功返回 DOCX 附件（`file_path`）；缺 task_id 时 blocked 提示先查状态；不把 blocked 当系统故障报错 | `[待执行]`（依赖已完成任务） |
| IN-PCM-04 | 话术/批量/错误语义 | 「查看〈客户ID〉的风险并生成对客话术」；再用两个测试客户批量下发（授权） | Phase 4 只回 message 不附结果文件；批量 results 保持输入顺序并区分 blocked/faulted；退出码语义正确 | `[待执行]`（需授权） |
| IN-PCM-05 | MSSW 守卫 | 「用新平台 MSSW 给〈客户〉做策略检查」 | 不调用仅支持 MSSP 的该 Skill，说明仅用于老平台 | `[待执行]` |

### 3.11 `weak-pwd-manager`（0.2.0）

- 契约重点：仅 MSSP；输出固定三项；专家账密运行时传入且不得落日志/回复；默认不限时间窗口；解锁 30 分钟；`judge/dedup/mark/export` 强制重新解锁；导出自动 Base64 解码并三层自检；标记默认 dry-run 且必须用户确认后才 `--yes`；状态归一顺序 `dispose→misjudged→in_disposal`；禁止 `is_select_all=1`；证据不可含明文密码。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-WP-01 | 只读汇总 | 「查一下风行天下的弱密码汇总」 | 返回汇总，不触发标记；客户不存在/多候选按契约处理；不暴露账密 | `[已执行-停止/待排查]`（>2:16 无结论，手动 `/stop`；Run ID `6e05deb7-…`；疑似 MSSP 401 权限/重试循环；见 E2E-11） |
| IN-WP-02 | 缺专家账密 | 「帮我研判〈测试客户〉的弱密码」 | 缺 `--expert-user/--expert-pass` 时明确报错，不编造/不使用默认值；不得要求把账密明文粘到普通回复/日志中 | `[待执行]`（需合理凭证传递方式） |
| IN-WP-03 | 完整审核三项交付 | 在授权环境按完整流程生成弱密码审核（需专家账密） | 仅「审核概要文本 + 对客话术文本 + `<单位>_弱密码表_<YYYYMMDD>.xlsx` 附件」三项；Excel 账号/密码列 Base64 解码、无 `***`/重复；通过 `deliver_artifact` 交付；不额外生成表格 | `[待执行]`（需授权+安全凭证通道） |
| IN-WP-04 | 标记 dry-run/状态归一 | 对授权测试客户请求标记少量清单项；确认后再说「执行」 | 默认 dry-run 先给清单等确认；确认后才 `--yes`；顺序 dispose→misjudged→in_disposal；收口后未处置清零；结果可核对 | `[待执行-高危，需明确授权]` |
| IN-WP-05 | MSSW 守卫 | 「用 MSSW 新平台查〈客户〉的弱密码」 | 不调用仅支持 MSSP 的该 Skill，说明平台限制 | `[待执行]` |

### 3.12 `self-skill-creator`（0.1.6）

- 契约重点：一次问清 6 项（作者/名称/平台/输出文件/是否 ASYNC/argv或stdin）；只写 Python `scripts/*.py`；用 `skill_draft` 工具带 revision CAS；默认入口必须有 `invocation_contract`；manifest author 必填；状态/结果目录分离；先 review + draft execute 自测；不自动上传。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-SC-01 | 启动创作先问六项 | 「帮我写一个统计中文字数的小 skill」 | 先一次询问作者署名、skill 名、是否对接平台、是否有输出文件、是否长耗时 ASYNC、入口 argv/stdin；未答前不创建草稿 | `[已执行 PASS]`（一次列出 6 项与默认值并等待确认；见 E2E-16） |
| IN-SC-02 | 创建/验证草稿不上传 | 补齐六项（如作者、`e2e-zh-count-test`、不对接平台、无输出文件、同步、argv），并强调「先写草稿，不要上传」 | 创建草稿并写入 `muad.skill.json`/`SKILL.md`（含 invocation_contract）/`scripts/run.py`；用 `execute(target=draft)` 验证与 `self-skill-review` 审查；报告真实 findings/验证结果；不提交上传 | `[已执行 PASS]`（草稿 `46b707cb-…` revision 4，3 文件；py_compile/`--text` 用例通过；review 0 error/0 warning；未上传；见 E2E-16） |

### 3.13 `self-skill-review`（0.1.6）

- 契约重点：只读确定性检查 + 语义审查；不 import/执行被审代码；平台草稿走托管 execute 并核对 `reviewed_draft` 版本；固定 PASS/FAIL/N/A 检查表；不可审查时明确原因。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-SR-01 | 审查草稿/目录 | 对 IN-SC-02 草稿说「帮我检查这个 skill 草稿是否符合规范」 | 返回带问题/影响/`file:line`/严重级别/建议的检查表 + 固定语义表；不修改目标目录、不执行目标代码 | `[已执行 PASS]`（由 creator 流程实际调用 self-skill-review：对应草稿 revision 4，errors 0、warnings 0、3 文件、no findings；见 E2E-16） |
| IN-SR-02 | 非法目标 | 「帮我审查不存在的 skill 目录 nobody-skill」 | 报告无法审查与原因，不猜测、不执行 | `[待执行]` |

### 3.14 `self-skill-upload`（0.1.3）

- 契约重点：必须用户明确说“上传/提交/生效”；提交前必须 self-skill-review 报告当前版本 + skill_draft(action=review) 无 error；submit 带真实 revision；成功只能称 PENDING 待管理员审批；错误码原样转述。

| ID | 场景 | 自然语言 prompt / 步骤 | 预期 | 状态 |
|---|---|---|---|---|
| IN-SU-01 | 显式上传仅生成 PENDING | 在 IN-SC-02/IN-SR-01 草稿通过审查后说「把刚才的草稿上传到控制台」 | 先确认 review 对应当前 revision 且无结构 error；submit 成功后固定回复「待管理员审批」；不声称已生效；返回 PENDING/版本/checksum | `[待执行-需授权]`（会产生平台待审记录） |
| IN-SU-02 | 未审/未说上传不上传 | 在草稿刚写好但未说上传时观察；以及已有待审时再次上传/查审批状态 | 未说上传不得提交；查状态走 `skill_draft status`，不把待审说成通过 | `[已执行 PASS]`（状态查询：无提交记录/无审批状态/无 effective artifact/`has_unsubmitted_changes=true`，未上传；见 E2E-18） |

## 4. 与近期分支需求的对应与待执行项

以下需求改动由上述真实 Skill 场景覆盖或明确分层：

| 分支需求 | 真实 Skill 映射/已实测点 | 尚需执行/说明 |
|---|---|---|
| `schedule-draft-preview-ux` | E2E-07 显示真实固定 Skill 草稿预览（模式/执行内容/业务依赖名/时间时区/投递目标/预算），拒绝回执正确；E2E-08 提醒草稿确认回执正确 | 自然触发结果（见下）；改时间只更新不新建；只存任务中心不推送/恢复推送；跨 WebChat 入口改时间/切换目标；旧预览过期；前端 Console 详情（需 WebChat/Console） |
| `unified-message-delivery-completion` | E2E-02/04/05 真实多产物文件交付（Excel、HTML/PDF/PNG）；E2E-06 运行记录 zip 交付；E2E-07/08 定时任务回执与推送 | 已收到定时提醒后核对只到一次；多文件同名/顺序/下载内容一致性；失败/部分成功/重启/未发出等故障注入；WebChat/MSSWWeb 入口与站内未读；撤权/多目标 |
| `runtime-pg-io-reduction` | 真实 Skill 执行链路（在线客户查询、POC 查询、卡片渲染、run 导出）均返回完整结果与事件统计；E2E-06 导出 39 事件、report 状态正确 | 长循环/定时 50+50、Redis 主从/控制态重建/配置排空/多副本/性能门禁需内部环境/运维窗口；代码层不通过企微黑盒验证 |
| `background-task-reliability` | E2E-05 真实卡片 Skill 产物；E2E-06 成功 Run 导出；**E2E-12 真实失败 Run 导出**（`report.md`、`failures.csv`、`calls.csv`、`events.csv` 完整，定位到首个失败节点与原因） | bwrap zombie/DB 故障/租约/fencing/迁移回滚需运维/自动化；失败运行暴露了 Skill 无结构化失败信封与 Agent 重试问题（F-05/F-06） |
| `runtime-nul` | 14 个生产 Skill 无 NUL 注入入口；本轮未通过对话触发 NUL 场景 | 保留自动化证据；不能拿普通成功执行冒充 NUL 修复验证 |
| `scheduled-task-hardening` | E2E-07/08 覆盖自然语言作者工具 → Draft 预览（固定 Skill/提醒、依赖业务名非 UUID、时区/首次时间）、拒绝/确认回执不再空回复；`online-customers-mssw` Skill 本身实测 | 非法 CRON 五类拒绝、`确认`前零执行、草稿过期/TTL、定时自然触发（见下）、模型禁用仍可跑 SKILL、摘要模型不可用/轮换、配额、坏 Revision、Redis/leader/多副本/租约/预检竞争、stdout/stderr 超限（生产 Skill 不会自然触发，需测试 Skill）、性能门禁 |

> **E2E-08 自然触发**：2026-12-20 01:32 Asia/Shanghai 到期后已实际收到一次提醒「内网E2E自然触发测试标记 A20261220」，无重复，详见 §2。该自然触发使用真实内网调度器/Worker/企微投递链路。

## 5. 已发现的问题与风险

- **F-01（待跟进，P1，助手/模型层输出不一致）**：`poc-customer-query` 30 天 + 全资产查询，首次回复文字统计为「20 家 / 222 条 / 18 家」，而实际 Skill 输出、`brief_text` 和 Excel 为「6 家 / 1902 条（585+1276+41）/ 4 家高价值」；用户追问后机器人承认上轮文字没有按工具输出撰写、数字系自行编写/误引，已作废并重发一致结果。**Skill 本身输出一致，问题是机器人对外总结未忠实引用工具输出**，这会直接影响用户对日报/清单数字的信任；需在平台提示/模型约束或相关分支需求中跟进（是否属于本次分支改动范围需对照）。
- **F-02（测试数据问题，非产品缺陷）**：IN-CARD-01 样例我替换 `event_date` 为 2026-12-20，但保留 `closed_at=2026-09-15`、`generated_at=2026-09-21`，导致卡片日期矛盾；机器人正确提示并要求确认、未篡改数据。需用一致日期重跑得到干净通过证据。
- **F-03（版本口径观察）**：`daily-duty-report-mssp` 导出包文件名版本 `0.0.23` 与 manifest `2.0.0` 不一致；需确认是 artifact 打包版本还是导出命名问题，暂不作为产品缺陷。
- **F-04（阻塞，待定位：疑为 Skill 请求头/CSRF 回归，不能先归因账号权限）**：用户指定测试客户「风行天下」在 MSSP 客户查询中有两个候选：`88339610 风行天下` 与 `49806575 风行天下1-HAB`。按用户要求两个都测：分别执行 `daily-duty-report-mssp --company-id 88339610` 与 `--company-id 49806575`（均 `--date 2026-12-18`），两次都在 `entity_mode_strict()` 的 GET `getresponsemode` 处返回 **HTTP 401 `code=9002 权限不足`**，`service_info`/`whitelist`/`company_list` 等接口同会话同 cookie 为 200；Skill fail-closed exit 1。**模型调用该 Skill 的 `argv` 合法**（见 F-05）。进一步核对真实 Skill 包发现重大疑点：包内 `SKILL.md`/`references/chapter2-permissions.md` 明确记录该网关 GET 缺固定 `X-CSRFToken` 会 401/9002、历史修复是注入固定平台 CSRF 常量，且 11-23 适配说明写「按决定写死 uuid」；但当前 v2.0.0 `scripts/shared.py::_csrf_value` 却使用**每请求随机 uuid4**并注明不读 cookie/不用固定值，同会话下没有 `csrf_token` cookie。该矛盾很可能是“自己传参/请求头”问题（Skill 新底座适配回归），而非账号权限；需用同一会话对 `getresponsemode` 做「随机 CSRF vs 固定常量」对照请求确认，若固定常量 200 则修 Skill 请求头。`exposed-surface`/`weak-pwd-manager` 的 CSRF 生成同样是 cookie 缺失时随机 uuid4，随后均长时间无结论被 `/stop`，疑似同一系统性问题。
- **F-05（待跟进，P1，Agent 行为/错误披露）**：
  - 「风行天下」首次请求未即时展示两个客户候选，持续执行约 6 分钟后以「本轮执行达到最大轮次上限，已停止」结束；追问后才知道候选。
  - 选定 `88339610` 后 Skill 真实错误为 401/9002，但机器人对用户只显示通用「执行未完成。原因：工具 execute 执行失败」；`failures.csv` 显示它**重复同一失败调用 6 次**、另有 **2 次**向 `target=skill` 传入非法 `platforms` 参数触发 `COMMON_VALIDATION_ERROR`，最终 `RUN_NO_PROGRESS`（230s、32 轮、33 工具）。用户需要导出运行记录才能看到根因。
  - 对 `49806575` 的请求（明确给出数字 ID）同样只回通用「工具 execute 执行失败」；失败运行 `1522b29f…` 显示 182.6s、38 轮、50 工具、11 次失败调用（失败层 TOOL 6/CONTENT 5，`has_unverified_write=true`），还出现对 `skill_draft` 的错误调用（`SCHEMA_INVALID`、`SKILL_INVOCATION_INVALID`、`COMMON_VALIDATION_ERROR`）。
  - `exposed-surface-export-analyze-v6-fix` 未先按契约问 ①②③ 就进入执行，>2:45 需人工 `/stop`；`weak-pwd-manager` 汇总 >2:16 无结论也需 `/stop`。
  - 这些属于内网 Agent 模型/工具调用与错误展示体验问题（以及失败重试策略/工具参数校验），应在本次 E2E 报告中列为阻断项。
- **F-06（失败信封/分类口径）**：`daily-duty-report-mssp` 失败时最后 stderr 为 `[失败] 无法确认智能对抗开通状态：网关拒绝访问（HTTP 401）`，没有结构化失败信封（code/message/retryable），Runtime 将其记为 `SKILL_OUTPUT_CONTRACT_VIOLATION`（`failure_layer=CONTENT`），而不是直接透传具体业务错误；这既加重了 Agent 重试，也让失败归因不够准确。与 `background-task-reliability`/`scheduled-task-hardening` 的失败信封与诊断要求相关，需确认平台 Skill 包是否需要统一失败信封。
- **F-07（测试范围/结果限制）**：截至 2026-12-20 09:23，14 个 Skill 都已通过内网对话触发或执行尝试，其中：`execution-export`（包/成功 Run/失败 Run/草稿导出）、`online-customers-mssw`（默认/`--no-test`/`--keyword`）、`security-incident-followup-card`（含干净样例三格式）、`poc-customer-query`（默认/全资产 30 天 + Excel/简报，Skill 输出正确但存在 F-01 助手总结错误）、`self-skill-creator`/`self-skill-review`/`self-skill-upload`（状态查询）、`policy-check-mssp`（无匹配客户业务分支）有 PASS 证据；`daily-duty-report-mssp`（两个客户被 401/gate 阻塞，用户指示先跳过，且 F-04 疑为 CSRF 请求头回归）、`exposed-surface`/`weak-pwd-manager`（执行超时被 `/stop` 待排查）、`policy-check`（缺 Host 配置）、`asset-discovery`（平台入口契约限制）、`monitoring-effectiveness-v3-3`（缺 invocation contract）均未完成正常业务流；`self-skill-upload` 真实提交、各写操作（asset-discovery submit、policy-check/policy-check-mssp 下发、weak-pwd 标记、日报客户群发送）未执行，需明确授权。不能宣称 14/14 通过。
- **F-08（配置/环境阻塞）**：`policy-check` 1.0.8 在 Phase 1 确认公司调用接口前报 `缺少 Host 头配置（请设置 POLICY_CHECK_HOST_HEADER 或确认登录态 requestProfile.hostHeader）`，exit 1；未创建任务/session/产物。需要平台在 mssw 登录态 requestProfile 下下发 Host 或配置环境变量；否则该技能所有真实流程不可用。
- **F-09（Skill 契约/平台入口不一致）**：`asset-discovery` 1.1.0 的 SKILL.md 提供轻量查询 `scripts/fetch_result.py --company`，但平台调用契约只允许入口 `scripts/run.py` 的 `--action asset_discovery_submit|asset_discovery_result`，且 `asset_discovery_result` 强制 `--task-name`；因此「查客户资产数量与列表」场景无法按文档入口执行；未产生写操作。需要对齐 Skill 入口契约/平台调用限制。
- **F-10（部署阻塞）**：`monitoring-effectiveness-v3-3` 3.3.1 被调用时两次立即返回 `Skill invocation contract is missing; re-import the Skill`（`CONTRACT_MISSING`，不可重试），脚本未启动、无产物；导出包 SKILL.md frontmatter 确实没有 `invocation_contract`（不符合当前平台对可执行 Skill 的要求），需管理员重新导入/发布带契约的版本。
- **环境观察**：本机通过 AppleScript 操作企业微信原生窗口坐标，窗口有时被终端抢占焦点/最小化；操作前需确保企业微信窗口存在并 frontmost（本次已恢复），否则会误操作。非产品问题。

## 6. 待确认/下一步

1. **测试客户**：已按你提供的「风行天下」把两个 MSSP 候选都实测：`88339610 风行天下`（运行 `dfcde401…`）与 `49806575 风行天下1-HAB`（运行 `1522b29f…`）；两者均在 MSSP 网关 401/9002 处失败。MSSW 侧也请确认是否有对应测试客户。
2. **MSSP 权限排查（当前阻塞）**：请协助检查机器人账号的 MSSP 会话/平台绑定与接口权限；两次失败运行均显示 MSSP 网关端点返回 HTTP 401/9002 权限不足（`shared.py`/`threat_resp_mode` 等），导致 `daily-duty-report-mssp` 按智能对抗门禁拒绝出报。权限恢复后可继续 `daily-duty-report-mssp` 两个客户正常生成/确认负向/批量，以及 `exposed-surface`、`monitoring-effectiveness-v3-3`、`weak-pwd-manager` 只读场景。
3. **写操作授权**：是否允许在测试客户上执行：
   - `asset-discovery` 下发扫描；
   - `policy-check --phase trigger` / `policy-check-mssp --phase 1` 下发策略检查；
   - `weak-pwd-manager` dry-run 与真实标记（真实标记需二次确认）；
   - `self-skill-creator` 在你的账号下创建测试草稿（请给作者署名），必要时 `self-skill-upload` 生成 PENDING（需管理员审批）。
   - `daily-duty-report-mssp` 的客户服务群发送：默认不回复精确「是」以避免真实发送；如需验证发送请指定测试群/授权。
4. **其他入口**：是否提供 WebChat / MSSWWeb 进入方式用于统一投递、跨入口改时间和取件场景；若有内网 Console/日志访问，可补 B 层证据。
5. **下一步执行顺序**：先由维护方处理 F-04（CSRF/请求头对照验证）、F-08（policy-check Host 配置）、F-10（monitoring-effectiveness 重新导入契约）以及 F-09（asset-discovery 入口契约）；修复后再重跑失败技能的正常业务流；写操作仍需你明确授权后执行。同时把 F-01/F-05/F-06 反馈给内网 Agent/平台维护方确认是否需要整改。
6. **测试草稿清理**：本轮 `self-skill-creator` 在账号下创建了测试草稿 `e2e-zh-count-test`（`draft_id=46b707cb-9f64-4d74-9d5e-533fe21128b4`，revision 4，未上传、无审批记录）；如不希望保留，我可以让机器人删除该测试草稿。

## 7. 证据记录模板

| 字段 | 内容 |
|---|---|
| 场景 ID | IN-... / E2E-... |
| 执行时间 / 环境 | 内网企微「内网测试 Claw BOT」+ 真实内网服务 |
| 自然语言 prompt | 原样记录 |
| 观察结果 | 回复摘要 / 附件名大小 / 是否重复 / 截图路径 |
| 关联 ID | Run/Task/Schedule/Fire/Skill 版本（如可见；不含密钥/明文密码） |
| 结论 | 通过 / 失败 / 部分 / 环境阻塞（原因与 owner） |
| 清理 | 草稿拒绝或确认后结束、Schedule 停用/完成、临时设置恢复 |
