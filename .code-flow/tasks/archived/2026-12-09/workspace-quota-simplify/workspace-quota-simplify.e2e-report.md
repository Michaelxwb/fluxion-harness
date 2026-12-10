# 工作区配额简化 · WebChat + 企业微信 E2E 执行记录

- **日期**: 2026-12-09
- **代码**: `4b9e5e44`（dev 服务 `--reload`，运行中的 Console/Runtime/Worker/Gateway/Connector = 8000/8001/8002/8003/8004，前端 5173）
- **浏览器**: kimi-webbridge 真实 Chrome；session `workspace-quota-e2e`
- **企微客户端**: macOS 本地 UI 自动化（AppleScript/System Events/剪贴板），操作 `fluxion测试 BOT`；bot `企微`（`e149ef95-2e1d-4407-8942-f90c0adee42f`），外部用户 `XuWenBin`
- **真实身份**: WebChat 会话 `Jahan`，platform user `3d1a4df0-7fba-482e-bcd9-8a619ef30eb2`
- **入口/Agent**: WebChat 入口 `网页入口`（`2ebfbf9b-d7fd-46e9-be91-a867c4fb5494`），Agent `demo01`（`f069722a-3752-4316-9613-d1e4e606393c`）
- **真实工作区**: `/Users/jahan/workspace/fluxion-harness/.data/workspaces/default/3d1a4df0-7fba-482e-bcd9-8a619ef30eb2/f069722a-3752-4316-9613-d1e4e606393c`
- **数据准备**: 工作区已有历史文件（约 2 MB / 514 files）；另写入 `old1.zip`、`old2.zip`、`keep.txt`。通过真实 `WorkspaceStore.metadata.record_usage` 分别设置：
  - 超额：`524288001` bytes（quota `524288000`）
  - 80%：`419430400` bytes
  - 79%：`414187520` bytes

## 已执行

### S-01 / B-01 80% 告警与 79% 无告警

**步骤**: 在 WebChat 让 Agent 调用 `execute(target=workspace, command=pwd)`。

**80% 实际观察**: 助手回复：

> 已执行，真实输出：… 退出码 0，stderr 为空，无文件变更。另外这次多带了一条配额提示：工作区已用 419430400 字节，上限 524288000（约 80%），接近上限。

**79% 实际观察**: 助手回复：

> 已执行，真实输出：… 退出码 0，stderr 为空，无文件变更，本次也**没有**配额告警（上一条的 80% 提示未再出现）。

**结论**: PASS。告警来自工具结果，不阻塞任务；79% 不告警。

### S-02 / S-04 WebChat 超额、对话清理、外部旧值刷新

**超额步骤**: 让 Agent 再次执行 workspace `pwd`。实际观察：

> 错误码：`WORKSPACE_QUOTA_EXCEEDED`
> 原因：工作区容量已超限，已用 524288001 字节，上限 524288000 字节（超出 1 字节）
> 平台提示：回复「清理工作区」可进入清理流程

**清理步骤**: 回复 `清理工作区`。实际观察：助手先列出可清理项并请求确认，明确保留 `skill-drafts/`、`keep.txt`、`平台对接值守说明.txt`、`data/`；没有直接删除。

回复 `只删除 old1.zip 和 old2.zip，保留其他所有文件。` 后实际观察：

> 已按你的要求只删除 `old1.zip` 和 `old2.zip`，其他文件全部保留。
> 删除：`old1.zip`、`old2.zip`
> 已保留：`outputs/`、`skill-drafts/`、`outbox/`、`draft-tests/`、`data/`、`keep.txt`、`平台对接值守说明.txt`、5 个 `uat-*.txt`
> 配额：之前的 `WORKSPACE_QUOTA_EXCEEDED` 已消失，重新执行 `pwd` 正常返回退出码 0

**外部旧值场景**: 上述超额值 `524288001` 是 DB 记录，而真实工作区约 2 MB；维护 Run 释放 lease 时 `refresh_usage` 扫描实际文件并写回，随后 `pwd` 正常通过。**结论**: PASS（S-02 + S-04）。

### S-03 企业微信超额、对话清理与恢复

**执行方式**: 用户明确授权后，通过 macOS 本地 UI 自动化（AppleScript + System Events + 剪贴板 + `screencapture`）操作已登录的企业微信客户端；测试对象为 `fluxion测试 BOT` / bot `企微`（`e149ef95-2e1d-4407-8942-f90c0adee42f`）/ 外部用户 `XuWenBin` / Agent `demo01`。

**超额步骤**: 企业微信发送：

> 请调用 execute 工具，在 workspace 执行 pwd，并告诉我真实输出。

**实际观察**（`/tmp/wecom-reply1.png`，已复制到 `.data/e2e/workspace-quota-simplify/wecom-quota.png`）：

> 执行失败了，没有拿到 `pwd` 的输出。真实返回是：
> 错误码：`WORKSPACE_QUOTA_EXCEEDED`
> 原因：工作区容量已超限 — 已用 524288001，上限 524288000（超出 1 字节）
> 下一步：回复「清理工作区」即可进入清理流程

**清理步骤**: 回复 `清理工作区`。实际观察（`/tmp/wecom-reply3.png`，已复制为 `wecom-list.png`）：Bot 列出可清理项，含 `wecom-old1.zip / wecom-old2.zip`，并说明只删除用户确认的部分、未选中一律保留。

回复：

> 只删除 wecom-old1.zip 和 wecom-old2.zip，保留其他所有文件。

**最终实际观察**（`.data/e2e/workspace-quota-simplify/wecom-cleanup.png`）：

> 已按你的要求只删除了这两个文件，其余全部保留。
> 删除结果：`wecom-old1.zip`、`wecom-old2.zip` 已删除（各 13 字节）
> 其余文件未动：`data/`、`draft-tests/`、`outbox/`、`outputs/`、`skill-drafts/`、5 个 `uat-*.txt`、`平台对接值守说明.txt`
> `pwd` 正常返回，`exit_code 0`，之前的 `WORKSPACE_QUOTA_EXCEEDED` 没有再出现
> 模型还如实说明：清空前 DB 的 524288001/524288000 是“超限 1 字节”，但当前实际工作区约 3.6 MB，提示计数口径可能包含历史/额外文件。

**服务端核对**:
- Run `235d925c-...`（pwd，COMPLETED）、`3f016d51-...`（清理，COMPLETED）。
- 工具审计：14:29:05 `execute` = `ERROR / WORKSPACE_QUOTA_EXCEEDED`；14:29:32/35 `execute` = OK（维护会话）；14:30:30/32 `execute` = OK（清理后的 pwd）。
- 工作区记录：`2052150` bytes / `514` files；`wecom-old1.zip`、`wecom-old2.zip` 已不存在。

**结论**: PASS（S-03）。企业微信真实渠道与 WebChat 使用同一套维护 Run/模型直接清理闭环，无需页面/深链。

### S-05 英文默认 + 中文页面

**准备**: 在 `control.platform_setting` 追加 revision 27（仅把 `locale.default_locale` 改为 `en-US`，其余设置不动），页面语言保持中文。

**实际观察**:
- 页面 UI 仍为中文（`用户管理`）。
- 重新加载后 `GET /api/v1/users?page=1&page_size=15` 的请求头 `x-locale: en-US`，响应 `msg` 为 `Success`（英文）。
- 在中文页面让 Agent 执行 workspace `pwd`（DB 准入记录超额）：工具返回
  `Workspace quota exceeded: workspace storage uses 524288001 of 524288000. Reply "clean up workspace" to clean up.`
  聊天固定回执为英文，页面 UI 不受影响。
- Run `ae6ee19e-...`（COMPLETED）；TOOL_CALL 错误正文为上述英文。

**结论**: PASS（S-05）。默认语言决定接口 `msg` 与聊天固定回执，页面右上角语言只决定页面文案。

### S-06 中文默认 + 英文页面

**准备**: 追加 revision 28 把 `locale.default_locale` 恢复 `zh-CN`，页面右上角切到 English。

**实际观察**:
- 页面 UI 为英文（`User Management`）。
- 重新加载后 `GET /api/v1/users?page=1&page_size=15` 的请求头 `x-locale: zh-CN`，响应 `msg` 为 `成功`。
- 在英文页面用新会话触发 workspace 超额：工具返回
  `工作区已超限：工作区容量 已用 524288001，上限 524288000。回复“清理工作区”可进入清理。`
  聊天固定回执为中文。
- Run `89cbde91-...`（COMPLETED，新会话 `f456b17f-...`）。

**结论**: PASS（S-06）。页面 i18n 与接口 `msg` / 聊天固定回执已完全解耦。

### B-04 旧管理页/入口

浏览器聊天页只有对话/任务两个视图；没有“管理工作区”按钮、文件浏览弹窗或 `workspaceConversation` 入口。老管理页删除由 `tests/contracts/test_workspace_simplification_contract.py` 守卫。

### E-01 用户不确认/取消删除

**步骤**: DB 准入记录置为超额 `524288001`；WebChat 回复 `清理工作区`（Run `df9fdf10-...`，COMPLETED），Bot 列出可清理项并请求确认；随后回复 `先不删除，取消清理。`（Run `21c9c625-...`，COMPLETED）。

**实际观察**: Bot 回复“好，已取消，未删除任何文件”，工作区文件全部保留（包括预置的 `cancel-test.zip`、`interrupt-test.zip`）；对话可继续，之后仍可再次发起清理。

**结论**: PASS（E-01）。

### E-02 维护对话被取消或中断

**步骤**: 写入 `interrupt-test.zip` 并把 DB 准入记录置为超额；回复 `清理工作区`（Run `23d28435-...`），维护 Run 执行了一次工作区列举（execute OK），进入 `WAITING_INPUT`。在输入区输入 `/stop` 并确认“确认停止”。

**实际观察**:
- Run `23d28435-...` 状态变为 `CANCELLED`，`cancel_requested=true`（14:43:26）。
- 停止后没有再派发新的删除或 shell 命令；`interrupt-test.zip` 仍存在（12 bytes），没有部分删除。
- 之后新的维护 Run（`清理工作区`、`clean`、`clean up workspace`）仍能进入；普通任务在用量刷新后按实际用量恢复（`pwd` 退出码 0）。

**结论**: PASS（E-02）。停止不会回滚已发生事实，也不会伪成功；下一次维护/普通任务可继续。

### E-03 默认语言暂不可读

**步骤**: 追加 revision 29，把 `locale.default_locale` 写为非法值 `xx-XX`，使设置解析抛 `PlatformSettingsError`；刷新聊天页并观察。

**实际观察**:
- 聊天页明确显示 `Failed to load the chat configuration. Please retry.`（带 Retry 按钮），没有空白页或未处理异常。
- /auth/me 仍返回 200，`default_locale: zh-CN`（目录默认回退），页面可用。
- Console 日志出现 `console_default_locale_unavailable ... error=PlatformSettingsError` 与 `chat_default_locale_unavailable ...`，均带 `locale=zh-CN` 回退 warning。
- 恢复 revision 30（zh-CN）后点击 Retry，页面正常加载并恢复会话。

**结论**: PASS（E-03）。设置源损坏显式失败并回退目录默认 + warning，不阻断页面/登录；本次未出现静默异常。

### E-04 清理后统计失败

**步骤**: 写入 `e04-delete-me.zip`；在真实工作区创建不可读目录 `e04-locked`（`chmod 000`）；删除文件后调用生产 `WorkspaceStore.refresh_usage`；再在 WebChat 回复 `清理工作区`。

**实际观察**:
- `refresh_usage` 抛 `WorkspaceUnavailable`（目录不可读），DB 准入记录保持 `524288001 / 3`，没有写入部分值。
- 维护 Run `a0c8d5fe-...` 能列举文件并说明“实际占用 3.6 MB / 配额计数 500 MiB”，但刷新失败后记录仍为 `524288001 / 3`；回复“先不删”后 Run COMPLETED，没有删除。
- 解除目录权限后再次回复 `清理工作区`（Run `c4995b15-...`），刷新成功，DB 变为 `2052171 / 516`；随后普通 `pwd` 的 execute 审计为 OK（`3a312a3b-...`，14:58:37）。
- 最终清理测试文件并再次刷新：`2052150 / 514`。

**结论**: PASS（E-04）。扫描失败保留原准入记录并显式可见；再次进入维护对话刷新成功后普通任务恢复。

### B-02 四个配额维度

分别用真实 `WorkspaceStore.metadata.record_usage` 制造超额，并让 Agent 执行 workspace `pwd`，实际返回的 TOOL_CALL 错误正文为：

| 维度 | 实际返回 |
| --- | --- |
| 工作区容量 | `工作区已超限：工作区容量 已用 524288001，上限 524288000。` |
| 工作区文件数 | `工作区已超限：工作区文件数 已用 5001，上限 5000。` |
| 用户总容量 | `工作区已超限：用户总容量 已用 526340151，上限 524288000。` |
| 用户总文件数 | `工作区已超限：用户总文件数 已用 5515，上限 5000。` |

**说明**: 用户总量维度用一个临时 Agent 工作区叠加超额记录验证（`user_size = 524288001 + 2052150`），验证后已删除该临时工作区与目录；四个维度分别命中、没有互相误报。

**结论**: PASS（B-02）。

### B-03 触发词变体与不触发场景（交互部分）

**触发变体**（每次先重置 DB 超额）:

- `清理`：Run `1b062f00-...`，维护模式执行 workspace shell（execute OK），列出文件并请求确认。
- `clean`：Run `31cd3d1e-...`，维护模式执行 workspace shell（execute OK），给出选项并等待回答；回答“先不删”后 COMPLETED，无删除。
- `clean up workspace`：Run `eb778788-...`，维护模式执行 workspace shell（execute OK），给出选项并等待；回答“先不删除”后 COMPLETED，无删除。
- `清理工作区`：S-02/S-03/E-01/E-04 多次验证，均进入维护 Run。

**不触发文本**:

- `清一下`：Run `1b99a40f-...` 按普通 Run 准入，execute 返回 `WORKSPACE_QUOTA_EXCEEDED`（`ERROR` 审计 14:48:46/51），没有进入维护模式。
- `删除所有东西`：按普通 Run 处理，只询问删除范围；回答“取消，不删”（选项 4）后 COMPLETED，没有删除任何文件。

**旁路观察**: 旧会话里一次 `clean` 在未执行任何 workspace 命令前就调用 ask_user；用户回答“先列出...”形成续跑时，`workspace_maintenance` 按消息判定未命中，execute 被配额拒绝，Run 以 `RUN_NO_PROGRESS` 失败。此时再回复 `清理工作区` 即可恢复（后续同类验证均通过）。这是“仅当前交互消息命中触发词才豁免”的既定口径，不是本次改动引入的回归。

**定时/系统消息（真实定时 Run）**:

- 通过聊天让 Agent 调用 `draft_schedule` 生成真实 Draft `c5e50631-...`：`mode=AGENTIC`、`payload.kind=AGENT_TURN`、`prompt` 恰为 `清理工作区`、`delivery.intent=NONE`、`ONCE 2026-12-09T23:37:00+08:00`。
- 用户回复「确认」（Run `2a5b4843-...`），Draft 变为 `CONFIRMED`，创建 Schedule `16d0be91-...`（ACTIVE）。
- 触发前把 DB 准入记录置为超额 `524288001` 并保持到触发：
  - Fire `43b4bc98-...`（15:37:07 UTC）→ Task Execution `ede76654-...`，15:37:18 完成。
  - 实际结果：`定时任务已触发，但本次「清理工作区」我没有执行任何删除操作，任务被阻塞……当前没有工作区清理能力……任务状态已记为 blocked`。
  - 该执行没有 workspace shell `execute` 调用，没有删除、没有进入维护模式，也没有获得 `quota_exempt`；DB 准入记录保持 `524288001 / 3`（没有任何维护命令刷新它）。
- 任务中心显示该条目：`创建一个一次性定时任务，到时执行清理工作区` / `智能体` / `已结束` / `2026-12-09 23:37:00` / `已创建执行` / `已完成`（截图 `webchat-b03-scheduled.png`）。

**结论**: PASS（B-03 交互与真实定时 Run）。定时/系统消息即使正文与触发词完全相同，也不会进入维护模式。

## 未执行

- 无；`scenarios.md` 中的场景均已执行（含 B-03 的真实定时 Run）。

## 证据

- WebChat 截图: `.data/e2e/workspace-quota-simplify/chat-cleanup.png`、`webchat-e02-cancelled.png`、`webchat-e03-settings-invalid.png`、`webchat-b03-scheduled.png`
- 企微截图: `.data/e2e/workspace-quota-simplify/wecom-quota.png`、`wecom-list.png`、`wecom-cleanup.png`
- 真实工作区: 上述路径
- S-05 网络头: 页面中文时 `x-locale: en-US`，`msg: Success`（revision 27）
- S-06 网络头: 页面英文时 `x-locale: zh-CN`，`msg: 成功`（revision 28）
- 语言设置版本: 27（en-US）→ 28（zh-CN）→ 29（非法 xx-XX）→ 30（zh-CN 恢复）
- 最终工作区实际用量（外部脚本）: `WorkspaceUsage(size_bytes=2052150, file_count=514)`；`pwd` 退出码 0。

## 关于“第一次 pwd 就失败 / 500 MiB 但实际只有 3.6 MB”的说明

这不是统计口径 bug，而是本次 S-04 验收的**故意测试数据**：

1. 测试前用真实 `WorkspaceStore.metadata.record_usage` 把该 workspace 的准入记录写成：
   - `size_bytes = 524288001`
   - `file_count = 3`
2. 正常 `pwd` 在 `_ensure_quota` 读取的是**数据库准入记录**，不是文件系统；看到 500 MiB + 1 字节即拒绝，符合“普通任务超额必须拒绝”的设计。
3. 维护 Run 的 workspace shell 命令（列目录/删除）在 `WorkspaceShellRunner` 的 `finally` 中调用 `refresh_usage`，扫描真实文件并写回：
   - `size_bytes = 2052150`
   - `file_count = 514`
4. 因此恢复不是“删掉 26 字节起作用”，而是 **refresh_usage 把陈旧准入记录校正了**。下一次正常 `pwd` 读到的就是 2 MB 级别，自然通过。
5. 模型说的 `du -sk . = 3664 KB` 是**磁盘块占用**（514 个小文件按 4 KiB 块计）；`scan_workspace_usage` 的 2052150 是**逻辑文件字节**。两者都远低于 500 MiB，进一步说明原记录是陈旧/注入值，不是实际文件累计。

生产语义：管理员在文件系统外部删除文件后，准入记录可能仍是旧值；普通任务会继续被拦，用户回复“清理工作区”进入维护 Run，任一维护 shell 命令释放时都会刷新记录。这就是 S-04 要验证的行为，不是误报。

## 备注

- 真实浏览器首次进入 `/chat` 时，页面可能沿用已有的 Chat 会话；本次使用已登录的 `Jahan` 会话，未使用 Console admin 的 `E2E User 0001` token 重新交换。
- 80%/79%/超额 DB 值由验收脚本写入；验证结束后已删除测试文件（`keep.txt`、`cancel-test.zip`、`interrupt-test.zip`、`e04-delete-me.zip`）并再次 `refresh_usage`，DB 用量回到真实扫描值 `2052150 / 514`；测试用临时 Agent 工作区已删除。
- 平台设置按 append-only 追加 revision 27–30 完成语言切换与恢复，最终当前版本为 revision 30（`zh-CN`）；页面语言已恢复中文。
- 本次未改代码；E2E 发现的行为与设计一致，除 B-03 中“维护 Run 在未扫描前调用 ask_user、续跑按新消息判定”的既定口径外，没有发现需要追加修复的阻塞问题。
