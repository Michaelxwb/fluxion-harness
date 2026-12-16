# 企微端到端验证记录（2026-12-14）

- 入口：macOS 本地「企业微信」客户端，测试 Bot `fluxion测试 BOT` / `fluxion测试 02 BOT`
- 环境：真实构建、真实 Runtime/Worker/Gateway/Connector、真实 PostgreSQL/Redis、fake business platform `:18080`
- 时区：Asia/Shanghai
- 执行方式：AppleScript + System Events + 剪贴板 + `screencapture`，**未使用企业微信 API、密码或后台管理权限**
- 用例来源：[unified-message-delivery-completion.scenarios.md](unified-message-delivery-completion.scenarios.md)

## 本机自动化方式

1. `tell application "企业微信" to activate`
2. System Events 点击聊天窗口和输入框（当前窗口 `{0, 40, 1800, 1063}`，输入框约 `{700, 840}`）
3. 剪贴板放入 Prompt，`Cmd+V`，`Return` 发送
4. 等待后 `screencapture -x` 截图，按截图确认实际显示

权限：辅助功能 / Accessibility、屏幕录制 / Screen Recording。执行中曾出现一次 `osascript 不允许辅助访问 (-25211)`，重试后恢复；不是产品问题。

## 结果总览

| 场景 | 结果 | 观察 |
|---|---|---|
| 即时任务 + 文件 | 通过 | 一个结果气泡 + 一个 CSV（172K），进度气泡原位收尾，10 秒内无重复 |
| 后台任务 + 多文件 + 部分失败 | 通过（修复后复测） | 4 个文件（`report-华东.*`、`report-华北.*`）+ 汇总正文“共 3 项：成功 2，失败 1 / 失败项：2-华南”；华南无文件 |
| 失败通知 | 通过 | `FAILED`、`UAT_ALWAYS_FAIL`、`retryable=true`、stderr 原文可见 |
| 人工提问 | 通过 | 只问一次，给出 9001/1001/其他；回答 1001 后返回 4 条资产 |
| 定时任务 + 文件（PUSH） | 通过 | 00:35 到点，`fluxion测试 02 BOT` 收到 1 个 CSV；DB `DELIVERED` |
| 企微内草稿确认 | 通过（修复后复测） | 预览卡片出现，回复「确认」返回“已确认，任务已生效”；创建 10:30 一次性任务 |
| 自由文本取消（W1 复测） | 通过 | ASYNC 确认后用自由文本“先不提交了，谢谢”回复，直接结束；Run `e15282ea...` `COMPLETED`，无再次确认 |
| ASYNC 确认 + 文件（W1 复测） | 通过 | 再次发送同 Prompt，回复“确认提交”后直接执行；1 条汇总 + `report-区域1.csv` / `report-区域1.json`，无二次确认 |

## 详细记录

### 1. 即时任务 + 文件

Prompt：

```text
用 mssp-asset-query-local 查客户 9001 的全部资产并导出 CSV，把 CSV 发给我。
```

观察：

- 输入后先出现“准备中/执行中”进度气泡。
- 完成后原气泡位置变成结果正文，不再保留三个点。
- 结果包含“CSV 已发送到本会话”、1200 条资产、前 5 条预览。
- 同一轮出现 1 个文件卡片：`asset-query-9001-20261213T162321Z.csv`，172K。
- 等待 10 秒后再次截图，仍只有这一条结果和一个文件，没有重复。

截图：`evidence/wecom/01-immediate-file.png`

### 2. 后台任务 + 多文件 + 部分失败

Prompt：

```text
用 fake-platform-async-batch 后台生成华东、华南、华北三个区域的报表，每个区域生成 JSON 和 CSV；把华南设为失败目标，生成完把成功的文件发给我。
```

确认语：`确认，按此参数提交`

首次实测发现两个问题，修复后已复测：

- 附件名被夹具过滤成 `report-target.*`，丢失区域标识；已修 `_safe_name` 并重装 Skill 0.1.5。
- 部分失败只有文件、没有汇总正文；已补“完成 + 计数 + 失败项”文案。

复测观察：

- 先返回参数确认和“任务已受理，完成后会通知你”。
- 完成后收到一条汇总正文：

```text
后台任务已完成：后台任务
共 3 项：成功 2，失败 1，取消 0
失败项：2-华南
```

- 同时收到 4 个文件：`report-华东.csv`（100B）、`report-华东.json`（718B）、`report-华北.csv`（100B）、`report-华北.json`（718B）；华南按预期失败，没有文件。
- 数据库：任务 `3512ab9b-9d8e-4350-a6c4-6abc82a5c038`，`task.message_outbox` 2 行均为 `APPLIED`，`payload_json.text` 含完整汇总；`runtime.message_delivery` 2 行均为 `DELIVERED`，对应当前用户的两个 WECOM 目标。
- 结论：文件与失败汇总都真实到达；用户不需要再到任务中心才能知道哪个区域失败。

复测期间有一次提交刚落地就遇到 dev 服务热重载，任务被 `TASK_ATTEMPTS_EXHAUSTED` 回收；重跑后成功。该失败是本地开发环境重启导致的，不是投递链路问题。

截图：`evidence/wecom/07-background-summary-fixed.png`

### 3. 失败通知

Prompt：

```text
用 uat-fail-retryable 运行一次，我要看失败结果。
```

观察：

- 返回 `FAILED`、退出码 1、耗时 369ms。
- 正文包含 `UAT_ALWAYS_FAIL`、`uat fail retryable`、`retryable=true` 和 stderr JSON 原文。
- 没有文件，没有重复消息。

截图：`evidence/wecom/03-failure.png`

### 4. 人工提问

Prompt：`查一下客户的资产明细。`

观察：

- 只出现一次提问：“查资产明细需要先确定客户…”，列出 9001、1001、其他三个选项。
- 回复 `1001` 后继续执行，返回华东制造集团 4 条资产明细。
- 没有再次弹出同一问题；最终结果只有一条。

截图：`evidence/wecom/04-question.png`

### 5. 定时任务 + 文件（PUSH）

首次验证时因企微内确认失败，改用 WebChat 创建并确认（修复后第 6 节已复测企微确认）：

```text
创建一个一次性定时任务，在 2026-12-14 00:35（Asia/Shanghai）执行。任务内容：用 mssp-asset-query-local 导出客户 9001 的全部资产 CSV，并推送到企微。
```

观察：

- 00:35 到点后，`fluxion测试 02 BOT` 聊天收到 1 个 CSV：`asset-query-9001-20261213T163510Z.csv`，172K。
- 没有重复；没有第二条结果。
- 数据库：Schedule `74db9fb6-...`，执行 `c0eca8b5-...` 为 `COMPLETED`；outbox `APPLIED`；`runtime.message_delivery` 为 `DELIVERED`，目标为 WECOM。

截图：`evidence/wecom/05-scheduled-push.png`

### 6. 企微内草稿确认（修复后复测）

首次实测失败：预览卡片正常出现，但回复「确认」后提示“无法确认你回复时看到的是哪条定时任务预览…”，数据库草稿 `dd8e4800-...` 仍为 `PENDING`、`confirmation_surface=None`。

根因：`draft_authorization._preview_was_delivered()` 依赖旧发送结果里的 `result_json["delivered"]`；统一投递链写入的是 `{"parts": [], "deduplicated": false}`，导致预览永远被判成“未送达”。修复为只按 attempt 状态 `DELIVERED/DEGRADED` + 目标/时间/竞争预览判定。

复测 Prompt：

```text
创建一个一次性定时任务，在 2026-12-14 10:30（Asia/Shanghai）执行。任务内容：用 mssp-asset-query-local 导出客户 9001 的全部资产 CSV，并推送到当前企微。
```

观察：

- 草稿预览卡片正常出现：`客户 9001 资产 CSV 导出（2026-12-14 10:30）`，一次，推送到当前会话。
- 回复「确认」后，助手返回：“已确认，任务已生效。”并列出 10:30 首次触发。
- 数据库草稿状态从 `PENDING` 转为确认，创建对应一次性 Schedule。
- 结论：企微纯文本「确认」已能关联当前会话最近一条已送达预览。

截图：`evidence/wecom/08-draft-confirm-fixed.png`

### 7. 自由文本取消 / 确认（W1 复测）

Prompt（发送两次）：

```text
用 fake-platform-async-batch 后台生成一个区域1的报表，offline=true，max_concurrency=1；生成完把文件发给我。
```

第一次确认后回复自由文本：

```text
先不提交了，谢谢
```

观察：

- bot 返回“好的，那就不提交了，这次没有创建任何后台任务。”，没有再次弹出确认。
- Run `e15282ea-abde-4432-b30c-d4ddf6237573` 为 `COMPLETED`；`HUMAN_INPUT_RESOLVED` 为 `free_text=true`。
- 终态 `message_delivery` 为 `TERMINAL` / `DELIVERED` / attempt=1，只发一次。
- 截图：`evidence/wecom/11-async-cancel-free-text.png`。

第二次确认后回复自由文本：

```text
确认提交
```

观察：

- bot 直接执行，先回“任务已受理，完成后会通知你”，随后回“后台任务已完成：共 1 项：成功 1，失败 0，取消 0”。
- 收到 `report-区域1.csv`（96B）和 `report-区域1.json`（167B），没有二次确认。
- Run `3e8b8528-6a78-4d01-8ade-5fb5f02a9689` 为 `COMPLETED`。
- 截图：`evidence/wecom/10-async-confirm-question.png`、`evidence/wecom/12-async-confirm-result.png`。
- 已知多目标扇出仍存在：同一任务结果对 `WECOM:da4b...` 与 `WECOM:df51...` 各投递一次（各 attempt=1、`DELIVERED`），与 W1 无关。

## 未验证 / 待补

- 企微文件实际打开/下载（本次只确认文件卡片和字节大小；未双击打开文件）。
- 定时任务 PUSH 在 09:00 的正式日报（本次用一次性 00:35 任务验证）。
- 失败/取消通知的定时任务分支。
- 企微多目标扇出：已按“只投创建时原目标”修复，立即任务不再向两个 WECOM Bot 扇出；回归 `test_immediate_attachment_uses_only_the_original_target`。
- 外部宿主 MSSWWEB 仍不在本次人工范围（BFF 协议未改，以 49 条共享面契约测试为准）。
- 导出 zip 文件名仍带运行级 `succeeded`，即使其中 Skill 调用失败；属文案优化，未纳入本次修复。

## 结论

企微主链路通过：即时文件、后台多文件 + 部分失败汇总、失败提示、人工提问、定时 PUSH 文件、纯文本草稿确认都能真实到达；进度气泡能原位收尾；定时任务 PUSH 数据库状态为 `DELIVERED`。

本轮发现并修复：

1. 后台批量部分失败时只有文件、没有汇总正文；已补“完成 + 计数 + 失败项”，复测通过。
2. 企微内草稿确认依赖旧 `delivered` 字段而失败；已改为按 attempt 状态判定，复测通过。
3. 批量附件名被夹具过滤成 `report-target.*`；已保留中文区域名，复测得到 `report-华东.*` / `report-华北.*`。
4. 自由文本取消后重复确认：根因是上下文规划把技能清单排到回答之后；修复 `_pinned_order` 后企微复测取消/确认均通过。
