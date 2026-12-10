---
{"design_template":"frontend","requirement":"workspace-quota-simplify"}
---
# 工作区配额告警与对话式清理 · 前端设计

> **文档编号**: FE-WS-20261209-02
> **文档版本**: v0.1
> **创建日期**: 2026-12-09
> **文档状态**: 设计评审中

**评审边界说明**:
- **需求评审**: PRD-20261209-02 v0.2 → 已确认
- **设计评审**: 第 3 章（删除管理页 + API 默认语言）→ 通过后拆 Task

**ID 体系**: FEAT / NFR 来自 PRD；CMP 仅用于删除清单；场景 S-/E-/B-。

---

## 1. 文档控制

### 1.1 责任人

| 角色 | 姓名 | 职责范围 |
|------|------|---------|
| 开发负责人 | 待定 | 前端实现、类型与测试 |
| 设计/交互 | 待定 | 无新增页面/交互 |

### 1.2 修订历史

| 版本 | 日期 | 作者 | 变更描述 |
|------|------|------|---------|
| v0.1 | 2026-12-09 | Agent | 删除 WorkspaceRecovery 管理页；API `msg` 默认语言；页面 UI 保持页面语言 |

---

## 2. 需求分析

### 2.1 需求概述 [必填]

| 项目 | 内容 |
|------|------|
| **模块名称** | WebChat / Console 前端 |
| **需求类型** | 功能删除（管理页）+ 文案语言修正 |
| **业务背景** | 用户确认不做管理页面；清理完全通过 WebChat/企微对话完成。页面 UI 仍用右上角语言，接口 `msg` 使用租户默认语言。 |
| **核心目标** | 删除工作区管理页面；让所有接口 `msg` 使用会话/入口的默认语言，页面 i18n 不变。 |

### 2.2 功能方案 [必填]

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源 |
|--------|---------|---------|--------|------|
| FEAT-06 | API 默认语言 | 普通 Console 请求和 WebChat 请求的 `msg` 使用 `default_locale`；页面 UI 用页面语言 | P0 | US-04 |
| FEAT-07 | 删除管理页 | 删除 WorkspaceRecovery 按钮/弹窗/服务/locales/深链参数 | P1 | US-05 |

### 2.3 范围与边界 [必填]

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | 删除管理页/服务/入口；接口 `X-Locale` 改为默认语言；页面 i18n 保持不变；无新增页面/组件。 |
| **非范围（Out of Scope）** | 配额卡片/按钮、文件浏览 UI、深链、管理页、Agent 正文语言、页面 UI 语言切换逻辑。 |
| **有意妥协 / 技术债** | 页面 UI 与接口 `msg` 可能出现不同语言（确认的产品口径）；不做页面内自动翻译接口 `msg`。 |

### 2.4 验收条件 [必填]

| 场景ID | 前端设计影响 / 备注 |
|--------|--------------------|
| S-04 | 英文默认 + 中文页面：页面按钮中文，接口错误 `msg` 英文 |
| S-05 | 中文默认 + 英文页面：页面按钮英文，接口错误 `msg` 中文 |
| E-03 | 默认语言不可用/未加载：回落目录默认并留 warning |
| B-04 | 管理页按钮、`workspaceConversation` 参数、`chat.space.*` 不存在 |

#### 2.4.1 验证环境假设 [必填]

| 维度 | 假设 | 验证方式 | 不满足时 |
|------|------|----------|----------|
| 容量 | 不适用（无新增列表/页面） | — | — |
| 硬件 | 真实浏览器 / 构建产物 | 人工验收 | 记录缺失项与 owner |
| 依赖 | 真实后端、Console 登录、WebChat 入口 | 人工/本地构建 | 记录缺失项与 owner |
| 测试预算 | Component: API 头/页面渲染；人工: 双语言组合 | Task 声明 + CI | 记录未覆盖风险与 owner |

---

## 3. 前端技术设计

### 3.1 技术选型 [必填]

沿用 React 18 + TypeScript 5.7 + axios + i18next；无新增依赖。

### 3.2 页面与路由结构 [必填]

无新增/变更页面。删除：

| 页面/入口 | 变更 |
|-----------|------|
| WebChat ChatPage | 删除 `WorkspaceRecovery` 渲染、`workspaceConversation` query 处理、“管理工作区”按钮 |
| Console 其他页面 | 无页面变更；仅 API `X-Locale` 来源改变 |

### 3.3 组件设计 [必填]

无新增组件。删除：

| 组件ID | 组件名 | 处理 |
|--------|--------|------|
| CMP-DEL-01 | `WorkspaceRecovery.tsx` | 删除 |
| CMP-DEL-02 | `workspaceRecovery.ts` service | 删除 |
| CMP-DEL-03 | `chat.space.*` locale keys | 删除 |

### 3.4 组件接口契约 [必填]

不适用：没有新增/保留的 workspace 管理组件。ChatPage 现有 props 不变；`replyLocale` 仍用于聊天/上传回执语言。

### 3.5 状态与数据流 [必填]

**API 默认语言状态**

| 状态 | 作用域 | 形状 | 读写方 |
|------|--------|------|--------|
| `apiLocale` | 共享（模块级/会话 store） | `'zh-CN' \| 'en-US'` | 登录/会话恢复/入口选择写入；`api` 拦截器读取 |

**数据流**

```
Console 登录/me（default_locale）
        ↘
         共享 apiLocale ──> api 拦截器 ──> X-Locale ──> 后端 AppError msg
        ↗
WebChat 会话/入口（default_locale/reply_locale）

页面 i18n ──> 页面 UI 文案（不受 apiLocale 影响）
```

- `api/client.ts`：`X-Locale` 从 `currentLocale()`（页面语言）改为 `apiLocale`；聊天 `submit/upload` 仍可显式覆盖为 `replyLocale`（值相同）。
- Console auth/session 响应增加 `default_locale`；前端 auth store 写入。
- WebChat session/entry 提供 `default_locale`/`reply_locale`；入口解析后写入共享 `apiLocale`。
- 未获取到默认语言（未登录/首次加载）时回落 `zh-CN`（目录默认），并保持现有 warning 路径。

| Service 方法 | 对应后端 | 调用方 |
|--------------|----------|--------|
| `api` 拦截器 | 所有 Console/WebChat API | `api/client.ts` |
| 聊天 submit/upload | `X-Locale: reply_locale` | 现有 `webchatApi.ts` |

### 3.6 UI 状态 [必填]

无新增异步视图；现有 ChatPage/Composer 四态不变。删除管理弹窗的 loading/empty/error/success 状态。

### 3.7 样式方案 [必填]

无新增样式。删除 `WorkspaceRecovery` 的 Modal/列表样式引用；不影响现有 ChatPage。

### 3.8 可访问性与兼容性 [按需]

删除按钮/弹窗后，键盘/焦点路径减少；页面其余部分保持现有可达性。

---

## 4. 风险与依赖 [按需]

| 风险ID | 描述 | 影响 | 应对 | 验证场景 |
|--------|------|------|------|---------|
| RISK-FE-01 | 默认语言未加载时 API 仍用页面语言 | 早期错误 `msg` 语言不一致 | 回落 `zh-CN` 并保持 warning；登录后立即设置 | E-03 |
| RISK-FE-02 | 删除 `workspaceConversation` 后旧深链打开无效 | 旧书签无管理页 | 用户确认不做兼容；深链不再生成 | B-04 |
| RISK-FE-03 | 页面 UI 与接口 `msg` 语言不同 | 混排 | 产品确认口径；页面 i18n 独立 | S-04、S-05 |

---

## Spec Compliance Matrix

| Spec/Rule | 设计影响 | 设计落点 | 验收场景 | 状态 |
|-----------|---------|---------|---------|------|
| `i18n/harness-i18n#RULE-i18n-001` | 页面语言与接口默认语言分离 | §3.5 | S-04、S-05 | applied |
| `api/harness-api#RULE-001` | API `msg` 走目录/语言协商 | §3.5 | S-04、S-05 | applied |
| `frontend/harness-frontend#RULE-004` | 删除管理页后仍以服务端状态为准 | §3.3、§3.6 | S-02 | applied |
| `im/harness-im#RULE-012` | 页面固定文案/回执语言边界 | §3.5 | S-04、S-05 | applied |

---

*文档结束*
