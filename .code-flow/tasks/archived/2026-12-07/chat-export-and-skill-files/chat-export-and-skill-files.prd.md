# 聊天导出与 Skill 文件分离 PRD

2026-12-08 · v0.3 · 审查修复

## 背景与目标

Runtime 部署在内网，Console 的下载链接对聊天用户不可用。平台用户（研发，不是 Console `admin`）需要在企微/聊天里直接拿到某次 Run、某个 Task 执行记录的分析包，以及平台上的 Skill 包和草稿包。当前只能由管理员去 Console 逐条查看或下载，排障和交接都要绕一圈。

同时，Skill 执行时把状态、缓存、原始响应写进 `SKILL_OUTPUT_DIR`，这些过程文件会被平台登记成附件一起发给用户。导出 Skill 时如果让模型用 `read_skill_resource` 文本读取再写文件，zip 里的二进制内容会丢失。

目标：在不新增 Agent、不新增授权模型的前提下，用现有 Skill 授权和现有产物交付链路，让指定平台用户在聊天里安全地导出执行记录与 Skill 包；让 Skill 的过程文件和最终交付物有明确边界。

## 用户与范围

- **US-01** 作为被授权的平台用户，我希望在企微里直接导出最近一次失败 Run 的完整记录，以便离线排障。
- **US-02** 作为被授权的平台用户，我希望按 task execution ID 导出单次后台任务记录，以便判断是 Worker 还是 Runtime 的问题。
- **US-03** 作为平台用户，我希望在聊天里导出当前可用的 Skill 包，拿到与平台存储逐字节一致的 zip。
- **US-04** 作为平台用户，我希望导出自己的 Skill 草稿，包含 `SKILL.md`、`references/`、`scripts/` 和二进制文件。
- **US-05** 作为 Skill 作者，我希望过程状态写入 `SKILL_DATA_DIR`，`SKILL_OUTPUT_DIR` 只保留最终交付物，避免用户收到一堆中间文件。
- **US-06** 作为 Skill 作者，我希望直接基于当前 Run 已生效的平台 Skill 建草稿并加功能，脚本、二进制和其它成员都不丢失，不需要先导出文件，也不依赖额外的执行导出授权。
- **US-07** 作为被授权用户，我希望导出 Run/Task 不被无关的只读查询失败阻断，失败文案能区分“当前用户看不到”和“目标不存在”。

## 功能与验收

| 编号 | 要求 | 通过条件 |
| --- | --- | --- |
| FEAT-01 | 被授权用户在聊天里导出 Run/Task 执行记录 | 复用 Console 现有 `ExecutionExportService`；Run 可省略 ID，默认当前会话最近一次终态 Run，可用 `outcome=failed/completed/cancelled/any` 过滤；Task 必须给 execution ID；支持 zip/json；文件直接回到当前会话。Task 的事件数、子任务数、CSV/JSON/metadata 必须一致；根 Task 事件不得在 `tasks[].events` 重复。报告的人读摘要使用明确字段（耗时/排队/截止/主体名称），不输出 Python 字面量；包内说明 `ASSISTANT_DELTA` 排除口径。summary、CSV、响应头必须取最终裁剪后的同一份报告；`max_events` 精确生效，`max_bytes` 是硬上限，超限明确失败；执行未终结或包被截断时 `complete=false` |
| FEAT-02 | 执行导出只对指定平台用户开放 | 通过现有 `execution-export` Skill 的 `user_scope=SELECTED` + `SkillUserGrant` 控制；Console 仅为显式获 grant 的用户解析已绑定的 `ADMIN + SELECTED` 正式 Skill，Runtime 消费冻结结果；未授权用户看不到也调不到工具；不新建 Agent，不写死用户或 Agent |
| FEAT-03 | 平台用户导出 Skill 包 | 已批准 Skill 读取当前 Run 快照中的原始 artifact 字节；草稿读取现有草稿 archive；二进制逐字节一致；只允许导出当前可用的 Skill 和自己的草稿。正式包按冻结 artifact_id 去重，草稿按实际 draft_id + revision 去重；同一版本不得因 key/draft_id 寻址差异产生第二个 artifact。该工具用于把包发到聊天，不作为基于 Skill 建草稿的前置 |
| FEAT-04 | 一次导出只发一个文件 | 同一 Run 内重复调用按冻结目标身份复用同一 artifact，不重复发送；正式 Skill 版本变化、草稿 revision 变化必须生成新 artifact；交付结果未确认时不自动重发 |
| FEAT-05 | Skill 过程文件与交付物分离 | `SKILL_DATA_DIR` 放状态/缓存/原始响应/过程 JSON；`SKILL_OUTPUT_DIR` 只放最终交付物；更新 `self-skill-creator`、`self-skill-review` 与 `business-skill-python` 模板；运行时暂不加 `outputs` 白名单 |
| FEAT-06 | 不走 Console 链接、不降级为外链 | 执行记录和 Skill 包都作为企微/聊天文件消息交付；导出要求渠道只直传文件，超限或渠道不支持时在发送前明确失败并保留 artifact，不签发/发送取件链接；工具结果必须用类型化失败表达，不能只在正文写 FAILED |
| FEAT-07 | 基于当前 Run 已生效 Skill 建草稿 | `skill_draft action=import` 支持 `skill_key`：直接读当前 Run 快照的原始包，字节级写入草稿（含二进制/脚本/其它成员）；单层包装目录（如 `sample/SKILL.md`）必须按包根归一化后再写入；不需要先 `export_skill_package`，不依赖 `execution-export` 授权；`read_skill_resource` 仍是文本读取器，遇到非 UTF-8 资源必须显式拒绝而不是替换字节 |
| FEAT-08 | 只读查询失败不阻断导出 | `get_task` 等只读查询的 `COMMON_NOT_FOUND` 是普通工具失败，不得单独触发 Run 硬停止；同轮独立的 `export_execution_record` 仍可继续。用户文案说明“当前用户任务列表中没有该任务”，其他用户的执行记录可按 ID 直接导出；其它资源的通用 404 仍保持非枚举口径 |
| FEAT-09 | 未知写结果门禁 | 同一操作或重叠写目标的未验证写必须在派发前拦截；独立且已授权的调用照常继续，重复失败仍由同类失败阈值收口。该门禁不得退化成“有失败就阻断所有写”。 |
| FEAT-10 | 参数与包根安全 | argv 的 integer/number 转换失败、溢出和非有限值必须映射为 `SKILL_INVOCATION_INVALID`，不得抛裸异常或接受 `inf`；导入单层包装 Skill 包时按包根写入，不能保留包装前缀。 |

## 非功能与安全

- 目标 Run/Task 必须属于当前租户；跨租户按不存在处理。
- 执行导出不校验目标 Run/Task 的 `user_id`/`agent_id`，这是 `execution-export` Skill 授权后的有意边界；跨租户仍不允许。
- `execution-export` 的逐用户授权由管理员在 Console 维护，平台在解析生效 Skill 时校验正式来源、范围、Agent 绑定和显式 grant。
- 导出文件名由平台生成并做安全字符处理；不把用户可控的 Skill version 原样拼进文件名。
- 不把 `INTERNAL_SERVICE_TOKEN` 注入 Skill 沙箱；导出由 Runtime 内置工具完成。
- 导出包大小受 Console 导出上限与产物上限约束；超限明确失败，不截断成半个文件。
- 报告语言使用本次 Run 冻结的 `locale.default_locale`，不在工具执行时重新读平台设置。

## 范围与边界

- **范围**：Console 内部执行导出端点；Runtime `export_execution_record` 工具；Runtime `export_skill_package` 工具；`execution-export` 说明型 Skill；`skill_draft import skill_key` 自建 Skill 路径；`read_skill_resource` 的二进制显式拒绝；未知写门禁与 argv 数值校验；`self-skill-creator` / `self-skill-review` 规则与 `business-skill-python` 模板。
- **非范围**：新 Agent；新授权 API/UI；跨租户导出；按定时任务导出全部历史；导出任意历史 Skill 版本；Console 下载链接；外链降级；运行时 `outputs` 白名单；把 `read_skill_resource` 改成二进制读取器或整包写入工具。
- **前置假设**：Console 与 Runtime 共用 artifact 存储；企微通道支持文件消息；admin 会在 Console 完成 Skill 导入、绑定和逐个用户 grant。
- **已知缺口**：`asset-discovery` 不在本仓库，需在平台草稿里单独修正过程文件路径，本文只提供验收步骤。

## 依赖与排期

本需求仍然有效，不被 `agent-tools-package` 重构或 C 删除取代。建议**先做本需求**，但按新架构做一个最小垂直切片：

- **先建最小 `packages/agent-tools` 骨架**：只放 `runtime/exports.py` 和导出所需的 `ConsoleExportPort`、`ArtifactWritePort`、`DeliveryPort`、`SkillCatalogPort`/`DraftPort`；不搬现有工具，不做 C 删除。
- **FEAT-01/02/03/04/06** 在最小骨架上实现，导出工具直接落在 `muad_agent_tools/runtime/exports.py`；首期由 Runtime adapter 包装现有 `OutputArtifactWriter`/`AttachmentToolSet`，重构时替换为共享 port，不再搬导出代码。
- **FEAT-05（Skill 文件分离）独立**：只改 `self-skill-creator`/`self-skill-review`/模板，不依赖工具包，可并行先做。
- **C 删除和全量工具搬迁后置**：它们与本需求没有代码依赖；等导出功能稳定后再做，避免一次背两个大改。
- **与企微通知旅程不重叠**：通知解决“任务状态/异常被感知”，导出解决“把完整记录/包带回离线分析”。

建议顺序：`chat-export` 最小垂直切片 → C 删除 / 全量工具搬迁 → 企微通知增强。

## Existing Spec Constraints

| 规范 | 约束 |
| --- | --- |
| `artifact/harness-skill#RULE-002` | 非 Skill 产物不得复用 `skills/` 前缀 |
| `artifact/harness-skill#RULE-008` | 程序产物通过既有工作区或产物入口登记，沿用归属和不可变版本 |
| `artifact/harness-skill#RULE-008` | 程序产物通过既有工作区或产物入口登记，沿用归属和不可变版本 |
| `artifact/harness-skill#RULE-010` | 附件读取按 owner scope；不用租户级引用端点替代 |
| `arch/harness-arch#RULE-003` | 单次工具失败交给正常 Agent 回合；不因不可重试失败原样重做，也不单独推出 Run 终止 |
| `arch/harness-arch#RULE-005` | 工具失败控制区分继续/重试/等待/作用域/硬停止；只读 404 不满足硬停止条件 |
| `arch/harness-arch#RULE-006` | 未知副作用只约束可能重复该操作的调用；独立且已授权的操作仍可继续 |
| `im/harness-im#RULE-015` | 业务执行、产物生成和交付分别对账；未交付不得渲染为已送达 |
| `im/harness-im#RULE-im-002` | 渠道差异只在适配器层；核心域不出现企微专有取件形状 |
| `im/harness-im#RULE-007` | 内部交付只接受服务身份；产物按 `artifact_id` 解析 |
| `im/harness-im#RULE-015` | 执行与交付分别对账；结果未知不得自动重发 |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 工具与 Skill 材料随 Run 冻结；配置变化只影响后续新 Run |
| `snapshot/harness-snapshot#RULE-002` | 导出报告语言使用 Run 冻结的 locale |
| `api/harness-api#RULE-api-001` | 内部 API 统一封套；二进制导出沿用现有二进制响应例外 |
| `test/harness-test#RULE-test-001` | 跨 Console/Runtime/DB 的关键流程要有真实边界集成或契约测试 |
