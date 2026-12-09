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

### S-06 中文默认 + 英文页面（部分）

**步骤**: Console 页面右上角切到 English，打开 `/users`，用 Network 捕获真实请求。

**实际观察**:
- 页面 UI 显示 `User Management`（页面语言 = English）。
- 请求 `GET /api/v1/users?page=1&page_size=15` 的请求头为 `x-locale: zh-CN`（租户默认语言 = 中文）。
- 说明：页面 i18n 与接口 `msg` 语言已解耦，符合“页面语言跟右上角，接口 `msg` 跟默认语言”。

**未覆盖**: 只验证了页面 UI 与接口请求头；未在英文页面触发并核对聊天固定回执正文，未做英文默认 + 中文页面的 S-05 组合。合同/前端测试已覆盖默认语言来源。

### B-04 旧管理页/入口

浏览器聊天页只有对话/任务两个视图；没有“管理工作区”按钮、文件浏览弹窗或 `workspaceConversation` 入口。老管理页删除由 `tests/contracts/test_workspace_simplification_contract.py` 守卫。

## 未执行 / 仅自动化覆盖

- **S-05 英文默认 + 中文页面**: 为避免改租户默认语言影响其他验证，未在真实浏览器执行。
- **S-06 聊天固定回执**: 只验证了页面 UI 和接口请求头；未在英文页面触发并核对聊天固定回执正文。
- **E-01/E-02 取消/中断**: 未执行（自动化覆盖了维护 lease/超限路径，未覆盖真实浏览器取消）。
- **E-03 默认语言不可读**: 未做真实浏览器/服务故障注入；合同测试覆盖回落路径，未做 E2E。
- **E-04 清理后扫描失败**: 未做浏览器注入；`tests/acceptance/user_skill_sandbox/test_workspace_cleanup_dialogue.py` 已覆盖扫描失败保留原记录。
- **B-02 四维度**: 未在浏览器逐一制造用户总量/文件数超额；策略单测覆盖。
- **B-03 非交互触发**: 未用定时任务重复；代码用 `input_message_id` 限制交互消息，单测覆盖触发词，未做真实定时 Run。

## 证据

- WebChat 截图: `.data/e2e/workspace-quota-simplify/chat-cleanup.png`
- 企微截图: `.data/e2e/workspace-quota-simplify/wecom-quota.png`、`wecom-list.png`、`wecom-cleanup.png`
- 真实工作区: 上述路径
- 网络请求头: `x-locale: zh-CN`（页面 English）
- 清理后工作区实际用量（外部脚本）: `WorkspaceUsage(size_bytes=2052150, file_count=514)`；`pwd` 退出码 0。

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
- 80%/79%/超额 DB 值由验收脚本写入；验证结束后已删除测试文件 `keep.txt` 并再次 `refresh_usage`，DB 用量回到真实扫描值。
- 本次未改代码；E2E 发现的行为与设计一致，没有发现需要追加修复的阻塞问题。
