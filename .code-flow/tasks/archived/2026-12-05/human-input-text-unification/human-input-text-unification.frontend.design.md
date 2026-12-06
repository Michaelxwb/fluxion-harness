# 人工确认文本化与三端统一 · 前端设计

> v0.2 · 2026-12-05 · 设计评审中

> 口径：Console 不再有 Run 确认卡和 Draft 卡。题干/预览是普通 assistant 消息；等待输入时输入框直接发文本；完成消息通过 SSE `message.completed` 追加到消息列表，并与历史按 `(run_id, seq)` 去重。

## 1. 需求与范围

### 1.1 目标

- WebChat/MSSWWEB 用户在对话里直接看到 Agent 的问题，不需要卡片。
- 等待输入时输入框可发送：编号、选项内容、自己的答案、`确认`/`拒绝`。
- 题干实时出现（SSE），刷新后仍在历史里，不重复。
- 删除 `ConfirmationCard`、`DraftCard`、确认控制器、`run.confirmation` 相关 UI。
- BFF/Console 不实现 ask_user 专有协议，只处理普通消息与 `run.stage`。

### 1.2 非目标

- 任务中心待处理列表/详情 UI。
- 管理面确认弹窗、非聊天卡片。
- 定时任务 Draft 的生成/校验逻辑（由 Runtime/Worker 负责）。
- 旧卡片数据/旧 BFF 兼容。

## 2. 功能方案

| 功能ID | 功能名称 | 前端职责 | 来源 |
|--------|---------|---------|------|
| FEAT-01 | 完成消息 SSE | 解析 `message.completed`，追加到消息列表并按 seq 去重 | US-01/07 |
| FEAT-02 | 文本问答 | 等待输入时可发送；题干作为普通消息展示；错误按普通发送错误呈现 | US-03 |
| FEAT-03 | 记忆确认文本 | 无专用 UI；题干与 `确认/拒绝` 都是普通消息 | US-04 |
| FEAT-04 | Draft 文本确认 | 无专用 UI；预览是普通消息，用户回复 `确认` | US-05/06 |
| FEAT-05 | 删除卡片 | 删除 ConfirmationCard/DraftCard/确认控制器/相关类型与样式 | US-01/08 |
| FEAT-06 | 三端一致 | WebChat/MSSWWEB 同一套消息渲染与发送路径 | US-02 |

## 3. 组件设计

### 3.1 组件树（变化）

```
<ChatWorkspace>
├─ <ChatMessageArea>
│  ├─ <MessageThread>            # 合并 history.items + run.completedMessages
│  ├─ <ChatStreamingReply>       # 当前模型流式正文（不变）
│  └─ <RunActions>               # 连接/停止面（不再有确认卡）
└─ <ChatComposerSurface>
   └─ <ChatComposer>             # WAITING_INPUT 时发送为主操作
```

**删除的组件/模块**

| 对象 | 处理 |
|------|------|
| `components/ConfirmationCard.tsx` | 删除 |
| `components/DraftCard.tsx` | 删除 |
| `ChatPage` 的 `ChatConfirmation` / `useConfirmationBinding` / `useConfirmationMessageId` | 删除 |
| `ChatComposer` 的 `cardPending` / `ComposerCardNote` | 删除 |
| `api/stream.ts` 的 `confirmation.required` / `schedule.draft.ready` 分支 | 删除 |
| `types.ts` 的 `WebchatConfirmation` / `WebchatScheduleDraftReady` | 删除 |
| `webchatApi.resumeRun` | 删除 |

### 3.2 组件职责

| 组件 | 变化 |
|------|------|
| `MessageThread` | 接收合并后的消息数组；不感知“完成消息”来源 |
| `ChatStreamingReply` | 不变；只渲染当前流式正文 |
| `ChatComposer` | 去掉 `cardPending`；等待输入时发送按钮为主操作 |
| `ChatComposerSurface` | `stopPrimary = runActive && run.status !== 'WAITING_INPUT'` |
| `RunActions` | 不再接收确认卡；停止/连接状态不变 |

## 4. 状态与数据流

### 4.1 新增/变更状态

| 状态 | 作用域 | 形状 | 读写方 |
|------|--------|------|--------|
| `run.completedMessages` | `runEvents` 控制器 | `WebchatHistoryMessage[]`（按 seq 去重） | SSE `message.completed` 写入；消息区读取 |
| `run.text` / `run.replyGeneration` | 现有 | 当前流式正文 | 收到完成消息时重置，后续 delta 开新气泡 |
| `composer` | 现有 | 文本/附件/发送阶段 | WAITING_INPUT 时允许 submit |

### 4.2 流事件处理

`api/stream.ts`：

- 新增 `kind: 'completed-message'`，`data` 为与历史消息同形的 `WebchatHistoryMessage`。
- 解析 `message.completed`：校验 `seq/run_id/role=ASSISTANT/text`；推进 `applied` 水位；**不改写**当前流式正文。
- 返回时带 `resetReply: true`：调用方清空当前流式正文与 `reply_generation`，让回答从新气泡开始。

`runState.ts`：

- `applyApplied` 收到 `completed-message`：
  - 按 `(run_id, seq)` 去重后加入 `run.completedMessages`；
  - `run.text = ''`、`run.replyGeneration = null`、`run.replySeq = null`；
  - `noteApplied` 推进会话游标。
- 终态/历史刷新：历史里出现同一 `(run_id, seq)` 时，合并函数优先保留历史条目，丢弃 live 副本。

### 4.3 消息合并

```ts
function mergeMessages(
  history: readonly WebchatHistoryMessage[],
  live: readonly WebchatHistoryMessage[]
): WebchatHistoryMessage[] {
  const bySeq = new Map<string, WebchatHistoryMessage>();
  for (const item of history) bySeq.set(`${item.run_id}:${item.seq}`, item);
  for (const item of live) bySeq.set(`${item.run_id}:${item.seq}`, item);
  return [...bySeq.values()].sort((a, b) => a.seq - b.seq);
}
```

- 合并放在 `useMemo` 中（依赖历史 items 与 `completedMessages` 身份）；两段已按 seq 有序时用双指针，避免每次渲染重新排序。
- 历史分页加载更早消息时，合并结果稳定；live 消息不会被“加载更早”覆盖。
- 历史刷新后 live 副本被同一 `(run_id, seq)` 去重，不重复显示。

### 4.4 发送路径

- 等待输入时 `ChatComposer` 的 `canSubmit` 为真；发送仍走现有 `pendingSend.send()` → 普通消息接口。
- 记忆确认的 `确认/拒绝`、Draft 的 `确认/拒绝` 都是普通文本；前端不做特殊判断。
- “先去开会、等会儿再选”等暂缓回答同样走普通发送，前端不拦截、不提示 `/stop`；是否关闭问题由 Runtime 消费中断、模型确认。
- 发送失败按现有 `ComposerSendError` 展示；记忆/Draft 的业务失败由 Runtime/模型以普通消息或工具结果呈现。

## 5. UI 状态

| 视图/交互 | loading | empty | error | success |
|----------|---------|-------|-------|---------|
| 等待人工输入 | 题干到达前显示现有思考占位 | 无题干时保持普通空白 | 题干投递失败用现有连接错误面 | 题干作为普通消息显示；输入框可发送 |
| 用户暂缓回答 | — | — | — | 该消息按普通回答发送；Agent 简短确认后结束本轮，问题不再重复出现；稍后补答从历史继续 |
| 流式回答 | 现有思考/流式正文 | — | 现有发送/流错误 | 新气泡追加；题干在上一条 |
| 历史刷新 | 现有加载态 | 无消息 | 现有历史错误+重试 | 题干/回答只出现一次 |
| 记忆确认 | — | — | `MEMORY_CONFIRMATION_INVALID/EXPIRED` 以普通错误消息/发送错误呈现 | “已保存/已拒绝”作为普通 assistant 消息 |
| Draft 确认 | — | — | 过期/已确认/无待确认由模型说明 | 创建/更新回执作为普通 assistant 消息 |
| Draft 拒绝 | — | — | 已拒绝/无待确认由模型说明 | 拒绝回执作为普通 assistant 消息；旧预览不再可确认；再次“确认”时模型重新生成预览 |

- 题干到达即滚到底部（沿用现有 `useStickToBottom` 的消息数/流式正文触发，不再使用 `confirmationKey`）。
- 思考占位判据 `hasVisibleContent` 计入 `run.completedMessages`：题干一到达就卸载占位，不再显示“正在思考”。
- 删除 `ConfirmationCard` 的样式与 i18n 词条；若词条仍被其他组件使用则保留。

## 6. 可访问性与交互

- 输入框在 `WAITING_INPUT` 不再被卡片拦住；Enter 发送、Shift+Enter 换行保持不变。
- 题干文本本身包含编号与回复提示，读屏可读；不需要按钮焦点管理。
- `/stop` 仍是退出等待的文本方式；停止按钮是否保留按现有 `RunActions` 状态，不影响发送。

## 7. 代码落点

| 文件 | 改动 |
|------|------|
| `src/api/stream.ts` | 新增 `message.completed` 解析与 `completed-message` update；删除 confirmation/draft 分支 |
| `src/modules/webchat/runState.ts` | `completedMessages`、重置流式正文、合并/去重；删除 confirmation/drafts 字段 |
| `src/modules/webchat/ChatPage.tsx` | 合并消息列表；删除确认卡/控制器/`cardPending`；`WAITING_INPUT` 发送为主 |
| `src/modules/webchat/components/ChatComposer.tsx` | 删除 `cardPending`/提示；等待输入可发送 |
| `src/modules/webchat/components/MessageThread.tsx` | 接收合并消息；无 draft 卡片渲染 |
| `src/modules/webchat/components/ConfirmationCard.tsx` | 删除 |
| `src/modules/webchat/components/DraftCard.tsx` | 删除 |
| `src/modules/webchat/services/webchatApi.ts` | 删除 `resumeRun` |
| `src/modules/webchat/types.ts` | 删除 confirmation/draft 类型；保留普通消息类型 |
| 样式文件 | 删除确认卡/Draft 卡样式 |

## 8. 测试设计

- `api/stream`：`message.completed` 解析、`resetReply`、非法载荷显式失败。
- `runState`：完成消息追加/去重；回答 delta 开新气泡；历史刷新后不重复。
- `ChatPage`：`WAITING_INPUT` 时输入框可发送；无确认卡/Draft 卡；题干出现在消息列表。
- `ChatComposer`：无 `cardPending`；等待输入时发送为主操作；附件按现有规则。
- 契约：`message.completed` payload 与历史消息同形；不再有 `confirmation.required`/`schedule.draft.ready`。
- 人工浏览器验收见 `human-input-text-unification.scenarios.md`。

## 9. 风险

| 风险 | 影响 | 应对 |
|------|------|------|
| 完成消息与历史重复 | 两条题干 | `(run_id, seq)` 去重；刷新/重连测试 |
| 重置流式正文丢失问题前正文 | 极少数模型先说话再提问 | 题干是独立完成消息；问题前正文不属于历史，按可接受取舍 |
| 等待输入时误发新问题 | 问题被消费 | 题干提示 `/stop`；模型可再问 |
| 删除卡片后错误反馈变弱 | 用户不知道怎么答 | 题干包含编号/回复提示；发送错误/模型说明可见 |
| `useStickToBottom` 触发条件变化 | 题干不在视口 | 用消息数变化触发滚动；删除 confirmationKey |

## 10. 需求追溯

| 用户故事 | 功能 | 设计落点 | 场景 |
|---------|------|---------|------|
| US-01/07 | FEAT-01 | §4.2/4.3 | S-01、S-13 |
| US-03 | FEAT-02 | §4.4、§5 | S-01、S-02 |
| US-04 | FEAT-03 | §4.4、§5 | S-07 |
| US-05/06 | FEAT-04 | §4.4、§5 | S-09、S-12 |
| US-08 | FEAT-05 | §3.1、§7 | S-14 |
| US-02 | FEAT-06 | §3、§4 | S-03、S-04 |

## 11. Spec Compliance Matrix

| Spec/Rule | 设计影响 | 设计落点 | 验收场景 | 状态 |
|-----------|---------|---------|---------|------|
| `frontend/harness-frontend#RULE-front-001` | 完成消息/发送仍走服务层 | §4.4、§7 | S-01、S-09 | applied |
| `frontend/harness-frontend#RULE-front-003` | 等待占位在题干到达前保留 | §5 | S-01 | applied |
| `frontend/harness-frontend#RULE-004` | 任务中心切换保留会话控制器；Draft 不再复用 Run interrupt | §3、§7 | S-09 | applied |
| `im/harness-im#RULE-012` | 文案走 i18n，不硬编码 | §5 | S-01..S-12 | applied |
| `test/harness-test#RULE-test-001` | 纯逻辑/状态机单测 + 人工浏览器场景 | §8 | 全部 | applied |

---

*文档结束*
