---
{"design_template":"full","requirement":"workspace-quota-simplify"}
---
# 工作区配额告警与对话式清理 · 后端设计

> **文档编号**: MOD-WS-20261209-02
> **文档版本**: v0.1
> **创建日期**: 2026-12-09
> **文档状态**: 设计评审中

**评审边界说明**:
- **需求评审**: PRD-20261209-02 v0.2 → 已按用户确认锁定
- **设计评审**: 第 3 章（技术设计 + 删除清单）→ 通过后拆 Task
- **交接契约**: 2.5 验收条件 — PRD 定义 What，本设计定义 How

**ID 体系**: US / FEAT / NFR 来自 PRD；本设计新增 DESIGN-RULE、RISK、SCEN 引用。

**填写约定**: 本文只描述本次“做减法”后的真实方案；删除项必须明确到文件/模块，不保留兼容层、双路径或旧页面。

---

## 1. 文档控制

### 1.1 责任人

| 角色 | 姓名 | 职责范围 |
|------|------|---------|
| 产品经理 | 待定 | 需求定义、业务验收 |
| 开发负责人 | 待定 | 技术方案、代码实现 |
| 测试负责人 | 待定 | 测试策略、质量保证 |

### 1.2 修订历史

| 版本 | 日期 | 作者 | 变更描述 |
|------|------|------|---------|
| v0.1 | 2026-12-09 | Agent | 初始设计：删除管理面/固定命令/清单表，保留 workspace shell + 维护 Run + 告警/语言修正 |

---

## 2. 需求分析

### 2.1 需求概述 [必填]

| 项目 | 内容 |
|------|------|
| **模块名称** | 工作区配额告警与对话式清理 |
| **模块ID** | MOD-WS-20261209-02 |
| **所属系统/产品线** | Agent Runtime / Agent Core / IM Gateway / WebChat / Console |
| **需求类型** | 功能优化 + 技术重构（删除过度设计） |
| **业务背景** | 已合入的 workspace-quota-recovery 为清理工作区新增了管理页、HTTP 接口、深链、固定命令解析、清单表和二次确认；用户确认只需要提前告警和对话式清理。 |
| **核心目标** | 保留工作区 shell 与租约，删掉重复管理面；超额时允许维护 Run 由模型直接查看/删除文件，释放时刷新用量。 |

### 2.2 痛点与价值 [必填]

| 维度 | 内容 |
|------|------|
| **目标用户** | WebChat / 企业微信普通用户；tenant + user + Agent 级工作区。 |
| **当前问题** | 超额后普通任务被拒；管理页入口隐蔽、首次不显示用量；企业微信需配置 URL 才有链接；固定命令/清单/API 维护成本高。 |
| **业务影响** | 用户仍可能需要管理员进 K8s；同一清理目标有两套执行路径，容易产生行为/语言不一致。 |
| **预期价值** | 用户一次对话即可自助清理；删除管理面后代码面、鉴权面、深链身份风险显著缩小。 |

**用户故事**

| 编号 | 用户故事 | 优先级 |
|------|---------|--------|
| US-01 | 接近上限时提前看到用量/上限/原因 | P0 |
| US-02 | 超额后回复“清理”/“清理工作区”，由模型直接清理 | P0 |
| US-03 | 清理后下一次任务自动按新用量准入 | P0 |
| US-04 | 平台消息和接口 `msg` 使用默认语言，页面 UI 使用页面语言 | P0 |
| US-05 | 删除管理页/接口/深链/固定命令/清单表 | P1 |

### 2.3 功能方案 [必填]

#### 2.3.1 功能清单

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源 |
|--------|---------|---------|--------|------|
| FEAT-01 | 接近上限告警 | 80% 时在现有配额读取上产生告警，不阻塞、不新增查询/扫描 | P0 | US-01 |
| FEAT-02 | 超额提示 | 普通任务拒绝时返回用量/上限/原因 + 回复“清理”提示 | P0 | US-02 |
| FEAT-03 | 维护 Run | “清理”/“清理工作区”触发交互 Run；仅该 Run 跳过配额准入 | P0 | US-02 |
| FEAT-04 | 模型直接清理 | 维护 Run 用现有 workspace shell 列出、确认、删除 | P0 | US-02 |
| FEAT-05 | 自动刷新 | 释放 lease 时既有 `refresh_usage` 扫描并回写 | P0 | US-03 |
| FEAT-06 | 平台消息语言 | 平台消息/API `msg` 使用默认语言；页面 UI 页面语言；Agent 正文不约束 | P0 | US-04 |
| FEAT-07 | 删除旧管理面 | 删除页面、HTTP 接口、深链、固定命令、清单表/migration | P1 | US-05 |

### 2.4 范围与边界 [必填]

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | 告警、超额提示、维护 Run、模型直接清理、释放刷新、平台消息/API 默认语言、删除旧管理面。 |
| **非范围（Out of Scope）** | 管理页面、文件浏览 UI、按钮、深链、短期 opaque 上下文、固定命令语法、清单 ID/二次确认表、磁盘配额预留、独立“重新统计”、Agent 正文语言强制。 |
| **前置假设** | workspace shell 与 `refresh_usage` 可复用；租户默认语言可从平台设置/会话/入口快照获得；`0067` migration 未在任何环境执行。 |
| **有意妥协 / 技术债** | 不做确定性清单确认；依赖模型先列出/向用户确认。误删风险由模型提示 + 用户确认 + 工具审计承担，后续如需硬保证再引入清单。 |

### 2.5 验收条件 [必填]

#### 2.5.1 业务规则与约束

| ID | 类型 | 描述 | 验证场景 |
|----|------|------|---------|
| DESIGN-RULE-01 | 业务规则 | 触发只接受“清理”/“清理工作区”及默认英文等价词；只对交互用户消息生效。 | S-01、B-03 |
| DESIGN-RULE-02 | 业务规则 | 维护 Run 只跳过配额准入，不跳过租约、ACTIVE、路径边界、符号链接和工具权限。 | S-02、E-02 |
| DESIGN-RULE-03 | 业务规则 | 告警/超额提示使用现有 `workspace_usage`/`user_usage` 读取，不新增查询/扫描/轮询。 | S-01、B-01 |
| DESIGN-RULE-04 | 业务规则 | 平台组装消息/API `msg` 默认语言；页面 UI 页面语言；Agent 正文不约束。 | S-04、S-05、E-03 |
| DESIGN-RULE-05 | 业务规则 | 旧管理页/接口/深链/固定命令/清单表必须删除，不做兼容层。 | B-04 |

#### 2.5.2 功能验收场景

| 场景ID | 设计影响 / 备注 |
|--------|----------------|
| S-01 | 79% 不告警、80% 告警；只在真正使用 workspace 时检查 |
| S-02 | 超额回复“清理”/“清理工作区”，模型列目录/确认/删除，释放刷新，下一次任务通过 |
| S-03 | 管理员已外部删除、准入记录旧值；维护 Run 释放刷新校正 |
| S-04 | 英文默认 + 中文页面：页面 UI 中文，接口 `msg`/固定回执英文 |
| S-05 | 中文默认 + 英文页面：页面 UI 英文，接口 `msg`/固定回执中文 |
| E-01 | 用户取消/不确认，不删除 |
| E-02 | 维护 Run 取消/租约丢失，不越界删除，已删除事实可见 |
| E-03 | 设置/默认语言不可用，回落目录默认并留 warning |
| B-01 | 80% 边界与四个配额维度 |
| B-02 | 清理扫描失败：保留原用量，用户可重试 |
| B-03 | 非交互/定时消息即使文本匹配也不能进入维护模式 |
| B-04 | 旧管理页/深链/命令不存在 |

#### 2.5.3 非功能指标

| 指标ID | 目标 | 实现/测量 |
|--------|------|----------|
| NFR-PERF-01 | 告警不新增查询/扫描 | 在 `_ensure_quota` 已有读取上比较；DB 调用计数与改造前一致 |
| NFR-SEC-01 | 维护模式不可被普通任务借用 | 仅触发词 + 交互消息设置 `quota_exempt`；租约/路径/工具权限照旧 |
| NFR-I18N-01 | 平台消息/API `msg` 默认语言 | 前端会话/入口快照默认语言；页面 i18n 独立 |
| NFR-COMPAT-01 | 无旧管理面兼容层 | 删除检查 + 代码搜索 |

#### 2.5.4 验证环境假设 [必填]

| 维度 | 假设 | 验证方式 | 不满足时 |
|------|------|----------|----------|
| 容量 | 一个真实 workspace 约 500 MiB / 数千文件；允许人工制造超额 | 真实临时工作区 + 隔离库 | 记录缺失项与 owner |
| 硬件 | Runtime 有 workspace PVC 挂载与真实沙箱/宿主路径 | 人工检查 | 记录缺失项与 owner |
| 依赖 | PostgreSQL、Redis（语言缓存）、WebChat/企微真实入口 | 真实服务验收 | 记录缺失项与 owner |
| 测试预算 | Unit: 配额/告警/维护/触发；Integration: 真实工作区 + lease + refresh；浏览器/企微人工 | Task 声明 + CI | 记录未覆盖风险与 owner |

---

## 3. 技术设计

### 3.1 方案选型 [必填]

#### 关键决策记录

| 决策点 | 选择 | 被否决项 | 理由 | 可逆性 |
|--------|------|---------|------|--------|
| 管理面 | 全部删除 | 保留管理页 + 简化命令 | 用户明确不需要页面；固定命令/清单/API 是重复实现 | 易（代码删除） |
| 超额清理准入 | 维护 Run 跳过配额准入 | 加 `workspace_reserve_mib` 磁盘预留 | 配额卡的是 lease 准入，不是磁盘写入；维护跳过只影响该 Run，普通任务不受影响 | 易（加回 reserve 即可） |
| 清理执行 | 模型 + 现有 workspace shell | 固定命令 parser / 清单表 / 二次确认 | 用户要求模型直接理解并删除；现有 shell 已具备能力 | 中（误删风险由提示/确认/审计承担） |
| 触发 | 一句“清理”/“清理工作区”+ 默认英文等价词 | 按钮 / 复杂命令语法 / 任意自然语言自动维护 | 运行需在模型看到消息前准入；一个触发词是最小确定性入口 | 易（可加更多同义词） |
| 告警 | 80% 纯内存比较 | 新增后台扫描/轮询 | 复用 `_ensure_quota` 已有两次读取，无额外 IO | 易（改阈值） |

#### 技术栈

沿用 Python 3.12 / FastAPI / SQLAlchemy / React / Fastify，无新增依赖。

### 3.2 架构设计 [必填]

```mermaid
flowchart LR
    U["WebChat / 企微用户"] --> G["IM Gateway"]
    G --> R["Runtime Run / Executor"]
    R -->|"输入: 清理 / 清理工作区"| M["维护标记 (仅该 Run)"]
    M --> S["workspace shell 工具"]
    S --> W["WorkspaceStore"]
    W -->|"quota_exempt=true"| L["租约/目录校验"]
    W -->|"普通 Run"| Q["_ensure_quota: 告警/拒绝"]
    L --> FS["真实工作区"]
    S -->|"释放 lease"| RU["refresh_usage 扫描回写"]
    RU --> DB["Workspace.size/file_count"]
    Q --> DB
```

- 交互 Run 的 `input_text` 命中触发词时，`default_executor_factory` 设置 `ExecutorRequest.workspace_maintenance=True`；
- 该标记只传到 `WorkspaceShellContext.quota_exempt`，`WorkspaceStore.acquire` 跳过 `_ensure_quota`；
- 普通 Run 保持现有配额检查；告警/拒绝在 `_ensure_quota` 内产生；
- 清理 Run 仍使用 `WorkspaceShellRunner`，释放时 `refresh_usage` 已有逻辑扫描回写；
- 不再有管理页/HTTP 接口/深链/清单表。

### 3.3 数据设计 [必填]

**删除表/迁移**

| 对象 | 处理 |
|------|------|
| `runtime.workspace_cleanup_plan` | 删除模型 `CleanupPlan` 与 `0067_workspace_cleanup_plan.py`；用户确认未在任何环境执行，不补 drop migration。 |
| `Workspace` / `WorkspaceLease` | 不改 schema；已有 `size_bytes/file_count/lease_until/state` 足够。 |

**不新增表**：维护标记、告警、触发都是内存/运行期事实；不落新表。

**语言数据**：Console 登录/`me` 响应增加 `default_locale`；WebChat 入口已有 `reply_locale`；不做新的语言表。

### 3.4 接口设计 [必填]

本次**不新增 HTTP 接口**，并删除：

| 接口/入口 | 处理 |
|-----------|------|
| `POST /internal/webchat/conversations/{id}/workspace` | 删除 |
| Gateway `POST /api/v1/webchat/conversations/{id}/workspace` | 删除 |
| `RuntimeClient.workspace_action` / `WebchatResourceService.workspace_action` | 删除 |
| `RecoveryAction` 契约、`workspace_actions.py`、`workspace_cleanup.py`、`workspace_conversation.py`、`workspace_files.py`、`workspace_recovery.py` | 删除 |
| `WORKSPACE_MANAGEMENT_URL` 设置、`.env.example` 项、配置盘点行 | 删除 |

**内部函数/契约变更**

| 位置 | 变更 |
|------|------|
| `ExecutorRequest` | 增加 `workspace_maintenance: bool = False`；由 `default_executor_factory` 按触发词设置 |
| `WorkspaceShellContext` / `WorkspaceShellRequest` | 增加 `quota_exempt: bool = False`、`locale: str` |
| `WorkspaceShellResult` | 增加 `quota_warning: dict \| None` |
| `WorkspaceLease` | 增加 `quota_warning: WorkspaceQuotaWarning \| None` |
| `WorkspaceStore.acquire` | 增加 `quota_exempt: bool = False`；仅跳过 `_ensure_quota`，保留租约/ACTIVE/目录/符号链接校验 |
| `WorkspaceStore._ensure_quota` | 返回 `WorkspaceQuotaWarning \| None`；80% 比较复用已有读取；仍 `ensure_allowed` 拒绝超额 |
| `WorkspaceShellRunner.run` | 把 `quota_exempt` 传给 store；把 lease 的 warning 放进 result |
| `SkillToolSet` workspace 执行 | 将 `quota_exempt`/`locale` 从 context 传入 request；超额错误用默认语言渲染并附结构化 detail |
| `default_executor_factory` | 删除 `parse_recovery`/`WorkspaceRecoveryExecutor`；仅做触发词判断并 `replace(request, workspace_maintenance=True)` |
| 维护 Run prompt | 增加平台系统提示：只允许工作区查看/删除，先列目录、向用户确认，再执行；不执行普通任务 |

**触发词**（核心内 `TEXT` 归一化后精确匹配）：

- `清理`
- `清理工作区`
- 默认语言为英文时：`clean`、`clean up workspace`

不解析文件路径、确认/取消、清单编号；具体删除范围由模型在维护 Run 中与用户对话确定。

**语言**

| 内容 | 来源 |
|------|------|
| Console/WebChat 页面 UI | 页面右上角语言 |
| Console 普通接口 `msg` | 登录/`me` 返回的 `default_locale` → 前端 `X-Locale` |
| WebChat 聊天接口 `msg` | 入口 `reply_locale` → `X-Locale`（已有） |
| 平台固定回执/配额提示/企微通知 | `locale.default_locale` |
| Agent 正文 | 既有“当前轮→历史偏好→默认”，不额外约束 |

### 3.5 质量实现方案 [必填]

#### 性能设计

| 指标ID | 热点路径 | 目标 | 实现方案 |
|--------|---------|------|----------|
| NFR-PERF-01 | 每次 workspace lease 准入 | 不新增 DB 读取/扫描 | 复用 `_ensure_quota` 已有的 `workspace_usage` + `user_usage`；80% 为内存比较 |
| NFR-PERF-02 | 清理 Run 释放 | 不新增额外扫描 | 复用 `WorkspaceShellRunner.finally` 的 `refresh_usage` |

#### 可靠性/安全设计

| 风险 | 应对 |
|------|------|
| 维护模式被普通任务使用 | 只有交互消息 + 触发词置 `quota_exempt`；普通任务/定时任务不设置 |
| 维护 Run 越界/符号链接 | 仍走 `WorkspaceStore` 的 ACTIVE/lease/目录/符号链接校验 |
| 模型误删 | 平台系统提示先列目录/向用户确认；工具调用进既有审计；不做静默删除 |
| 清理后统计失败 | 沿用 `refresh_usage` 失败 warning，保留原记录，下一次维护 Run 可重试 |
| 语言混排 | 平台消息/API `msg` 默认语言；页面 i18n 独立；Agent 正文不约束 |

#### 可观测性

- 复用 `workspace_quota_exceeded` warning/指标；
- 新增 80% 告警的 metric/log（只记 tenant/user/agent/reason/用量，不记文件内容）；
- 维护 Run 的 `quota_exempt` 只在工具调用事实中体现，不对外暴露。

### 3.6 删除清单（对照已合入 PR 做减法）

**Runtime / Core**

- `apps/agent-runtime/src/muad_agent_runtime/application/workspace_actions.py`
- `workspace_cleanup.py`
- `workspace_conversation.py`
- `infrastructure/workspace_files.py`
- `infrastructure/workspace_recovery.py`
- `infrastructure/models/workspace_cleanup.py`
- `migrations/versions/0067_workspace_cleanup_plan.py`
- `packages/contracts/src/muad_contracts/workspace_recovery.py`
- `api/webchat_history.py` 的 `workspace_action` 端点与相关 import
- `application/executor.py` 的 `WorkspaceRecoveryExecutor`、`parse_recovery` import/分支
- `application/skill_tools.py` 中仅服务于该功能的 `WorkspaceRecovery` 引用（保留 shell 本身）
- `packages/agent-core/src/muad_agent_core/sandbox/workspace.py` 的 `WorkspaceQuotaExceeded` 中文提示部分（保留结构化字段）
- `workspace_management_url`（`packages/common/settings.py`、`.env.example`、`docs/configuration-inventory.csv`）

**Gateway / Connector**

- `apps/im-gateway/src/muad_im_gateway/api/webchat.py` 的 workspace 路由
- `application/webchat_service.py` 的 `workspace_action` 协议/方法
- `application/runtime_client.py` 的 `workspace_action`
- 企业微信硬编码“单个附件过大”通知：不作为本次 workspace 简化范围；由附件回执单独任务处理（见风险）

**Frontend**

- `apps/console-platform/frontend/src/modules/webchat/components/WorkspaceRecovery.tsx`
- `services/workspaceRecovery.ts`
- `ChatPage.tsx` 的 `WorkspaceRecovery`/`workspaceConversation` 集成
- `chat.space.*` locales 与 `tests/frontend/test_workspace_recovery_ui.py`

**测试**

- `tests/agent_runtime/test_workspace_cleanup_confirmation.py`
- `tests/acceptance/user_skill_sandbox/test_workspace_recovery_execution.py`
- `tests/gateway/test_workspace_recovery_conversation.py`
- `tests/im_connector/test_workspace_recovery_wecom.py`（仅 wrapper，删除）
- 如 `test_workspace_recount.py` 仅依赖删除的 `workspace_recovery.recount_workspace`，删除/改写为 `refresh_usage` 验证。

---

## 4. 部署与运维

### 4.1 部署架构

无新增服务/接口；Runtime 仍需 workspace PVC 与真实沙箱；Gateway/Console 只减少路由/页面。

### 4.2 发布与回滚

- **0067 未执行**：直接删除 migration/model，不补 drop；
- 旧页面/API 直接删，不做兼容层；
- 回滚：恢复代码版本即可；无数据迁移。

### 4.3 监控告警

- 复用 `workspace_quota_exceeded`、`workspace_usage_refresh_failed`；
- 新增 80% 告警日志/指标，便于确认告警路径没有额外扫描。

### 4.4 数据迁移

不涉及；`0067` 未执行，直接删。

---

## 5. 风险与依赖

| 风险ID | 类型 | 描述 | 影响 | 应对 | 验证场景 |
|--------|------|------|------|------|---------|
| RISK-01 | 数据 | 模型直接删除误删 | 用户文件丢失 | 系统提示先列后确认；工具审计；工作区边界 | S-02、E-01 |
| RISK-02 | 安全 | 维护模式被普通任务借用 | 配额失效 | 仅触发词 + 交互消息设置 `quota_exempt`；普通/定时不设置 | B-03、E-02 |
| RISK-03 | 兼容 | 旧管理页/API 删除影响已用客户端 | 旧书签 404 | 用户确认不做兼容；前端同步删除 | B-04 |
| RISK-04 | 语言 | API `msg` 默认语言与页面语言不同 | 混排 | 产品确认口径；页面 i18n 独立 | S-04、S-05 |
| RISK-05 | 附件 | 企业微信附件超限通知仍硬编码中文 | 英文用户看到中文 | 记录为附件回执后续任务，不混入本次 workspace 减法 | 风险记录 |

---

## 6. 需求追溯矩阵

| 用户故事 | 功能ID | 设计落点 | 场景ID | 测试层级 | 负责 TASK |
|---------|--------|---------|--------|---------|----------|
| US-01 | FEAT-01 | §3.4 `_ensure_quota` 告警 | S-01、B-01 | unit/integration | TASK-TBD |
| US-02 | FEAT-02/03/04 | §3.4 维护 Run + shell | S-02、E-01、E-02、B-03 | integration/人工 | TASK-TBD |
| US-03 | FEAT-05 | §3.4 `refresh_usage` | S-03、B-02 | integration | TASK-TBD |
| US-04 | FEAT-06 | §3.4 语言来源 | S-04、S-05、E-03 | contract/component | TASK-TBD |
| US-05 | FEAT-07 | §3.6 删除清单 | B-04 | contract/静态 | TASK-TBD |

---

## Spec Compliance Matrix

| Spec/Rule | 设计影响 | 设计落点 | 验收场景 | 状态 |
|-----------|---------|---------|---------|------|
| `im/harness-im#RULE-012` | 平台固定文案走目录/默认语言，不硬编码 | §3.4 语言、删除 workspace 回复 | S-04、S-05 | applied |
| `api/harness-api#RULE-001` | API `msg` 来自目录；语言协商 | §3.4 语言 | S-04、S-05 | applied |
| `i18n/harness-i18n#RULE-i18n-001` | 页面语言与接口默认语言边界 | §3.4 语言 | S-04、S-05 | applied |
| `worker/harness-worker#RULE-worker-001` | 维护 Run 仍用 lease/刷新语义 | §3.4 `WorkspaceStore`/`refresh_usage` | S-02、S-03、E-02 | applied |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 维护标记只属于当前 Run，不改变普通 Run 契约 | §3.4 `ExecutorRequest` | B-03 | applied |

---

*文档结束*
