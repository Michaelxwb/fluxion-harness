# 工作区配额简化 · WebChat E2E 执行记录

- **日期**: 2026-12-09
- **代码**: `4b9e5e44`（dev 服务 `--reload`，运行中的 Console/Runtime/Worker/Gateway/Connector = 8000/8001/8002/8003/8004，前端 5173）
- **浏览器**: kimi-webbridge 真实 Chrome；session `workspace-quota-e2e`
- **真实身份**: WebChat 会话 `Jahan`，platform user `3d1a4df0-7fba-482e-bcd9-8a619ef30eb2`
- **入口/Agent**: 入口 `网页入口`（`2ebfbf9b-d7fd-46e9-be91-a867c4fb5494`），Agent `demo01`（`f069722a-3752-4316-9613-d1e4e606393c`）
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

### S-05 页面语言与接口 `msg` 语言分离（部分）

**步骤**: Console 页面右上角切到 English，打开 `/users`，用 Network 捕获真实请求。

**实际观察**:
- 页面 UI 显示 `User Management`（页面语言 = English）。
- 请求 `GET /api/v1/users?page=1&page_size=15` 的请求头为 `x-locale: zh-CN`（租户默认语言 = 中文）。
- 说明：页面 i18n 与接口 `msg` 语言已解耦，符合“页面语言跟右上角，接口 `msg` 跟默认语言”。

**未覆盖**: 未切换租户默认语言为 en-US 做反组合；未对聊天固定回执做 en 默认语言组合。合同/前端测试已覆盖默认语言来源，真实浏览器只验证了 zh 默认 + en 页面。

### B-04 旧管理页/入口

浏览器聊天页只有对话/任务两个视图；没有“管理工作区”按钮、文件浏览弹窗或 `workspaceConversation` 入口。老管理页删除由 `tests/contracts/test_workspace_simplification_contract.py` 守卫。

## 未执行（需人工/其他环境）

- **S-03 企业微信**: 当前浏览器没有可操作的真实企微会话；Connector 在跑，但不能替代真实渠道验收。
- **S-06 中文页面 + en 默认语言**: 为避免改租户默认语言影响其他验证，未在真实浏览器执行。
- **E-01/E-02 取消/中断**: 未执行（自动化覆盖了维护 lease/超限路径，未覆盖真实浏览器取消）。
- **B-02 四维度**: 未在浏览器逐一制造用户总量/文件数超额；策略单测覆盖。
- **B-03 非交互触发**: 未用定时任务重复；代码用 `input_message_id` 限制交互消息，单测覆盖触发词，未做真实定时 Run。

## 证据

- 截图: `.data/e2e/workspace-quota-simplify/chat-cleanup.png`
- 真实工作区: 上述路径
- 网络请求头: `x-locale: zh-CN`（页面 English）
- 清理后工作区实际用量（外部脚本）: `WorkspaceUsage(size_bytes=2052150, file_count=514)`；`pwd` 退出码 0。

## 备注

- 真实浏览器首次进入 `/chat` 时，页面可能沿用已有的 Chat 会话；本次使用已登录的 `Jahan` 会话，未使用 Console admin 的 `E2E User 0001` token 重新交换。
- 80%/79%/超额 DB 值由验收脚本写入；验证结束后已删除测试文件 `keep.txt` 并再次 `refresh_usage`，DB 用量回到真实扫描值。
- 本次未改代码；E2E 发现的行为与设计一致，没有发现需要追加修复的阻塞问题。
