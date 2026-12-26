---
design_template: frontend
---

# Agent Run Effectiveness · 前端设计简报（A08 生效范围文案与 Agent 配置可见性、A13 模型凭据编辑回显）

> **文档编号**：FE-ARE-001
> **文档版本**：v0.3
> **创建日期**：2026-12-23
> **文档状态**：设计评审中
> **需求**：[PRD v0.14](agent-run-effectiveness.prd.md) · **后端设计**：[backend.design.md](agent-run-effectiveness.backend.design.md) · **复核**：[review](agent-run-effectiveness.review.md)

**评审边界**：前端承担 A08：① `settings.appliesTo.new_run` 中英文文案；② Agent 详情只读展示 `runtime_config`（后端详情响应已 `sanitize_payload`）与空态；以及 A13：模型凭据编辑弹窗按编辑读取回显当前 Key、仅修改时提交 `api_key`。不含设置编辑能力、任务中心、长 IO UI。Agent 详情不含模型物理 Key（物理 Key 在模型管理）。

---

## 1. 文档控制

### 1.1 责任人

| 角色 | 姓名 | 职责范围 |
|---|---|---|
| 开发负责人 | 待定 | 前端实现与测试 |
| 设计/交互 | 待定 | 无需新增交互稿 |

### 1.2 修订历史

| 版本 | 日期 | 作者 | 变更描述 |
|---|---|---|---|
| v0.1 | 2026-12-23 | — | 初始设计 |
| v0.2 | 2026-12-23 | — | 修正 A08 脱敏假设/空态文案，新增 A13 模型凭据编辑回显 |
| v0.3 | 2026-12-23 | — | 任务拆分复核：A13 编辑读取锁定既有 ADMIN `GET /api/v1/model-credentials/{credential_id}?include_secret=true`，不新增专用端点；FE-OQ-03 定案 |

---

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|---|---|
| 模块名称 | Console 设置文案与 Agent 详情展示 |
| 需求类型 | 文案修正 + 只读信息展示 |
| 业务背景 | `NEW_RUN` 中英文文案仍写“新会话/sessions”；Agent 详情不展示 `runtime_config` 且后端详情未脱敏；模型凭据编辑空白不回显，易被误覆盖重填 |
| 核心目标 | 文案与生效语义一致；Agent 详情只读展示脱敏后的 runtime_config；模型管理员编辑凭据时可见当前 Key 且只在修改时提交 |

### 2.2 功能方案

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源 |
|---|---|---|---|---|
| FEAT-04 | A08 生效范围文案与 Agent 详情配置可见性 | 修改 `settings.appliesTo.new_run` 中英文词条；Agent 详情基础 Tab 只读展示 `runtime_config`（空态“未配置运行参数”） | P1 | US-04 |
| FEAT-23 | A13 模型凭据编辑回显 | `ModelCredentialPanel` 编辑时按 ADMIN 受控编辑读取回显当前 `api_key`；保存仅当 Key 实际变化时提交 `api_key`，未改保持留空保留原值；列表仍只显示 configured | P1 | US-16 |

> 2026-12-25 补充（A14/A15）：Skill 创作门禁与模型单次调用总时长上限均为后端/系统 Skill 约束，不新增或修改前端页面、路由、组件、系统设置项、事件契约或文案；系统设置页面与聊天 UI 行为不变。生产场景 P-04/P-04b 的复跑证据记录在 scenarios 附录，正式场景编号为 S-28/E-19。

### 2.3 范围与边界

| 类别 | 内容 |
|---|---|
| **范围** | `locales/{zh-CN,en-US}.json` 的 `settings.appliesTo.new_run` 与新空态文案；`AgentDetailSideSheet` 基础 Tab 只读 runtime_config 区块；`ModelCredentialPanel` 编辑回显与 dirty 提交；`services/modelCredentials.ts` 类型/编辑读取调用 |
| **非范围** | 不做设置编辑/覆盖写入；不改 Agent API/DTO；A13 不改凭据表/审计结构（后端补受控编辑出口）；不新增路由；不改导出 UI/任务中心；Agent 详情不展示模型物理 Key |
| **前置假设** | `getAgent` 已返回 `runtime_config`（`services/agents.ts:AgentDetail.runtime_config`）；后端 `get_agent_detail` 需按设计补 `sanitize_payload`（A08 后端变更），前端按脱敏后值只读展示；模型物理 Key 只走 A13 编辑读取出口，Agent 详情不含 |
| **有意妥协** | 先以结构化只读列表/JSON 展示已配置字段，不提供“有效值推导来源”计算（平台设置默认值需另查设置页）；编辑能力单列评估 |

### 2.4 验收条件

#### 2.4.1 验证环境假设

| 维度 | 假设 | 验证方式 / 参数 | 不满足时 |
|---|---|---|---|
| 容量 | 单 Agent 详情，配置字段数量有限 | 组件测试/人工打开详情 | 记录缺失项 |
| 硬件 | 桌面/窄屏浏览器 | Playwright component | 记录缺失项 |
| 依赖 | Console 后端可用；测试账号可读 Agent | 隔离栈/测试夹具 | 记录缺失项 |
| 测试预算 | 前端单测/component 覆盖文案与展示；不新增 E2E | `npm test`/component | 留风险 |

| 场景ID | 前端设计影响 |
|---|---|
| S-04 | 设置页生效范围显示“新运行生效/Applies to new runs”；Agent 详情可见 runtime_config（敏感键按后端脱敏） |
| E-04 | 无 runtime_config 时显示空态“未配置运行参数”；接口失败仍由既有 ErrorState 处理 |
| S-26/E-18 | A13 模型凭据：列表只见 configured；编辑弹窗回显当前 Key；未改 Key 不提交、改动才提交；日志/审计/响应无明文泄漏 |

---

## 3. 前端技术设计

### 3.1 现状与边界

| 维度 | 内容（证据） |
|---|---|
| 受影响页面/组件与调用链 | 设置表格使用 `settings.appliesTo.new_run`（`locales/zh-CN.json:1396`、`en-US.json:1396`）；`AgentDetailSideSheet.tsx` 基础 Tab 目前只渲染 `DetailGrid`（model/instructions 等，行 168–190），`AgentDetail.runtime_config` 已存在于 `modules/agent-management/services/agents.ts:20-22` |
| 受影响的既有组件契约与测试 | `AgentDetailSideSheet` props 不变；现有 component 测试（agent 管理）需补展示断言；locale 改动需同步 i18n 检查 |
| 可复用的既有组件 / hook / 样式 token | `DetailSideSheet`、`DetailGrid`、`EmptyState`、`ErrorState`、`Spin`；`useTranslation`；既有 `.detail-section-title` 样式；复用 `DetailGrid` 的 `fullWidth` 项展示结构化内容 |
| 明确不改的部分 | 后端 Agent API/DTO、设置保存逻辑、路由/权限（Agent 详情）、任务中心/WebChat；模型凭据表与审计结构 |
| 约束与未知项 | ui/harness-ui、i18n/harness-i18n、frontend/harness-frontend、secret#RULE-secret-001/001；后端当前 `agent_service.py:86` 直接返回未脱敏 `runtime_config`（A08 修复），`api/model_resources.py::_item` 只返回 configured、`ModelCredentialPanel.tsx:113` 编辑置空（A13）；runtime_config 展示格式待实现确认（安全 JSON/标量）；A13 编辑读取契约为既有 ADMIN `GET /api/v1/model-credentials/{credential_id}?include_secret=true`（已定案，不新增专用端点） |

### 3.2 技术选型

| 类别 | 选型 | 版本 | 选型理由 |
|---|---|---|---|
| 框架 | React 18 + TypeScript | 现有 | 沿用现有前端栈 |
| 状态管理 | 组件内 `useState`/已加载 detail | 现有 | 只读展示，无需新状态库 |
| 路由 | 无新增路由 | 现有 | 复用 SideSheet |
| 样式方案 | 现有 CSS + Section/DetailGrid | 现有 | 复用视觉规范 |
| 数据请求 | 既有 `getAgent` | 现有 | 不新增请求 |

### 3.3 页面与路由结构

无新增页面/路由：Agent 管理列表 → 点击行 → `AgentDetailSideSheet`（基础 Tab）。

### 3.4 组件设计

```
AgentDetailSideSheet (容器，已有)
└─ Basic Tab (已有)
   ├─ DetailGrid (已有：基本信息)
   ├─ RuntimeConfigSection (展示，新建轻量内联组件)
   └─ RecentActivity (已有)
```

| 组件ID | 组件名 | 类型 | 复用来源/去向 | 职责 |
|---|---|---|---|---|
| CMP-01 | RuntimeConfigSection | 展示 | 新建（可先用 `DetailGrid`/`EmptyState` 组合，必要时提取到同模块） | 将 `runtime_config` 渲染为只读字段列表；空对象显示“未配置运行参数” |
| CMP-02 | AgentDetailSideSheet | 容器 | 既有 | 已有 detail 数据源，不需新增请求（A08） |
| CMP-03 | ModelCredentialPanel | 容器/表单 | 既有（`modules/model-management/ModelCredentialPanel.tsx`） | 编辑读取回显 Key、dirty 标记、保存仅提交变更的 api_key（A13） |

### 3.5 组件接口契约

**CMP-01 `RuntimeConfigSection`**

| Props | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `value` | `Record<string, unknown>` | 是 | `{}` | 从 `detail.runtime_config` 传入，只读，不修改 |

| Events / 回调 | 载荷类型 | 触发时机 |
|---|---|---|
| 无 | — | 纯展示 |

**CMP-03 `ModelCredentialPanel`（既有组件修改）**

| Props | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| 既有 props | 不变 | — | — | 不新增路由/页面 |

| 状态/事件 | 说明 |
|---|---|
| 编辑打开 | 调用 ADMIN 编辑读取 `GET /api/v1/model-credentials/{credential_id}?include_secret=true` 获取当前 `api_key`，回显到表单（不写入 localStorage/日志） |
| 保存 | 仅当用户实际修改 Key（dirty）时提交 `api_key`；未修改时保持现有“留空保留原值”不提交 Key |
| 列表/新建 | 列表仍仅显示 `configured`；新建仍从空值开始 |

契约兼容与演进：仅新增内部展示组件与既有 `ModelCredentialPanel` 内部逻辑；`AgentDetailSideSheetProps` 不变；A13 编辑读取契约变化需与后端同步并更新旧测试（原“读取不得包含 api_key/编辑从空值开始”拆分为列表与编辑不同断言）。

### 3.6 状态与数据流

- 数据流（A08）：`getAgent(agentId)` → `detail.runtime_config`（后端 sanitize 后）→ `RuntimeConfigSection` 只读；无新增请求；空对象/缺失显示“未配置运行参数”。
- 数据流（A13）：编辑打开 → 后端 ADMIN 编辑读取返回当前 Key → 表单回显/dirty 标记 → 保存按 dirty 提交；列表仍 `configured`；无日志输出。
- 状态：`runtime_config` 缺省/空对象 → 空态“未配置运行参数”；值存在 → 逐键展示（嵌套值以安全 JSON/缩进文本展示，不执行/不解析 HTML）；接口失败沿用 SideSheet 现有 `ErrorState`。
- i18n：修改 `settings.appliesTo.new_run` 两条词条；新增 `agent.detail.runtimeConfig`、`agent.detail.runtimeConfigEmpty` 词条（zh/en）。

### 3.7 UI 状态

| 状态 | 展示 |
|---|---|
| loading | 既有 `Spin`（详情加载中） |
| empty | `runtime_config` 为空对象/缺失：统一空态文案“未配置运行参数”，不报错 |
| normal | 只读字段列表；显示后端 `sanitize_payload` 后的值，不渲染明文密钥；A13 编辑表单仅 ADMIN 编辑可见当前 Key |
| error | 既有 `ErrorState`（详情请求失败），不新增独立错误态 |
| disabled/readonly | 全程只读，无编辑控件/表单 |

### 3.8 样式方案

复用现有 `.detail-section-title`、`DetailGrid` 与全局 CSS token；新增区块间距沿用现有 class 约定，不新增设计体系。

### 3.9 可访问性与兼容性 [按需]

沿用现有组件可访问性行为；无新增交互控件；窄屏下沿用 DetailGrid 换行规则。

---

## 4. 风险与依赖

### 4.1 风险

- 若 `runtime_config` 含嵌套大对象，直接 JSON 展示可能过长 → 限制缩进/可折叠或只显示结构化摘要（实现时遵循现有组件约束，不新增第三方组件）。
- 文案变更需同步 i18n 检查/配置盘点（若有）。

### 4.1.1 风险补充（A13）

- 编辑读取响应必须 `no-store`，前端不得缓存/打印到控制台/日志；仅 dirty 提交 Key，避免把空值写回清空原 Key；列表/默认读取不得带 Key；接口鉴权仅 ADMIN。

### 4.2 未决问题

| 编号 | 问题 | 阻塞 | Owner |
|---|---|---|---|
| FE-OQ-01 | `runtime_config` 字段是否需要中文化标签（campaction/budget 等）还是直接键名展示？ | 否（先用键名+只读 JSON） | 产品/前端 |
| FE-OQ-02 | 是否展示平台默认值/覆盖来源（需后端提供有效值接口）？ | 否（当前仅展示 Agent 显式覆盖配置） | 产品 |
| FE-OQ-03 | 已定案：A13 编辑读取复用既有 ADMIN `GET /api/v1/model-credentials/{credential_id}?include_secret=true`，不新增专用编辑端点 | 否（已定案，前端按此接线） | 后端 |

---

*文档结束*
