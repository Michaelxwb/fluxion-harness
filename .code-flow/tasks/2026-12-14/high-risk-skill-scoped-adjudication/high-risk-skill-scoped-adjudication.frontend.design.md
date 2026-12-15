---
{"description":"高危 skill 定向审核（命令审核范围收敛）前端设计 - Console skill 风险标记","design_template":"frontend","requirement":"high-risk-skill-scoped-adjudication"}
---
# 高危 skill 定向审核 前端设计（Console skill 风险标记）

> 需求来源：`high-risk-skill-scoped-adjudication.prd.md`（FEAT-08 / US-01、US-06）。后端契约见 `high-risk-skill-scoped-adjudication.backend.design.md` §3.4.1、§3.4.5。
> 验收场景唯一源：`high-risk-skill-scoped-adjudication.scenarios.md`（S-08 为主）。
> 文档版本：v1.0（设计评审中）｜创建日期：2026-12-14

**评审边界**：本文只覆盖 Console（`apps/console-platform/frontend`）的 skill 风险标记交互；命令审核运行时逻辑不在本文。

---

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|------|------|
| **模块名称** | skill 管理（风险标记） |
| **需求类型** | 功能增强（在既有 skill 管理上新增字段与展示） |
| **业务背景** | 高危 skill 必审、普通 skill 免审的前提是管理员能给 skill 打 `risk_level`；存量上线统一刷新 `normal` 后，管理员需能识别并改回 `high`。 |
| **核心目标** | 在导入/编辑/列表/详情中可设置与查看 skill 风险等级（high/normal），改标有明确反馈与审计。 |

### 2.2 功能方案

| 功能ID | 名称 | 描述 | 优先级 | 来源 |
|--------|------|------|--------|------|
| FEAT-08a | 导入时选择风险 | `SkillImportModal` 新增"风险等级"选择，默认 `normal`，可选 `high` | P1 | US-01 |
| FEAT-08b | 列表/详情展示风险 | `SkillPage` 列表新增风险列（徽章）；详情只读展示 | P1 | US-01 |
| FEAT-08c | 编辑风险标记 | 详情/操作区可改 `high`/`normal`，提交后提示"改标已审计、下次执行生效" | P1 | US-06 |
| FEAT-08d | 文案国际化 | 中/英文案补齐 | P1 | — |

### 2.3 范围与边界

| 类别 | 内容 |
|------|------|
| **范围** | 导入弹窗、列表列、详情只读、改标入口、i18n、改标成功/失败反馈。 |
| **非范围** | 批量改标、风险分级超过二值、按风险筛选的高级查询、审核运行时配置页（本期 env）。 |
| **有意妥协 / 技术债** | 编辑能力复用现有"仅 description/enabled"的窄更新入口，扩展为可带 `risk_level`；暂不做独立编辑页。 |

---

## 3. 前端技术设计

### 3.1 技术选型

| 类别 | 选型 | 说明 |
|------|------|------|
| 框架 | React 18 + TypeScript 5.7 | 沿用 |
| 状态管理 | 组件局部 state + 现有 service | 无新增全局 store |
| UI 组件 | Semi UI（`Form.Select`、`Table`、`Tag`、`SideSheet`、`Toast`） | 沿用现有 skill 页面组件 |
| 数据请求 | `services/skills.ts` 封装 | 组件不出现裸 fetch |
| i18n | `src/locales/{zh-CN,en-US}.json` + `i18n/index.ts` | 沿用 |

### 3.2 页面与路由结构

无新增路由。均在既有 skill 管理页：

| 页面 | 路由 | 布局 | 说明 |
|------|------|------|------|
| skill 管理 | 现有 skill 路由 | 列表 + 导入弹窗 + 详情侧栏 | `SkillPage.tsx` |

### 3.3 组件设计

**组件树**

```
<SkillPage>                        # 容器：列表数据 + 操作
├─ <SkillImportModal>              # 容器+表单：导入
│    └─ <Form.Select risk_level>   # 展示：normal/high
├─ <Table skills>                  # 展示：列表
│    └─ <RiskBadge>                # 展示：风险徽章（新增）
├─ <SkillDetailSideSheet>          # 展示：只读详情（含 risk_level）
└─ <RiskEditAction>                # 容器：改标（可复用详情内交互）
```

| 组件ID | 组件名 | 类型 | 复用来源/去向 | 职责 |
|--------|--------|------|--------------|------|
| CMP-01 | `SkillImportModal` | 容器 | 改造现有（`SkillImportModal.tsx`） | 新增 risk 选择并提交 |
| CMP-02 | `SkillPage` 列表列 | 展示 | 改造现有（`SkillPage.tsx` 列定义） | 新增风险列 |
| CMP-03 | `RiskBadge` | 展示（新增） | 新建 | 风险等级徽章（high 红 / normal 中性） |
| CMP-04 | `SkillDetailSideSheet` | 展示 | 改造现有 | 详情展示 risk_level |
| CMP-05 | `RiskEditAction` | 容器（新增或内嵌） | 复用 `updateSkill` | 改标提交 + 反馈 |

### 3.4 组件接口契约

**CMP-01 `SkillImportModal`**

| Props | 类型 | 必填 | 说明 |
|-------|------|------|------|
| `visible` | `boolean` | 是 | 弹窗显隐 |
| `onCancel` | `() => void` | 是 | 取消 |
| `onSuccess` | `() => void` | 是 | 导入成功后刷新列表 |

| 表单字段 | 类型 | 默认 | 说明 |
|----------|------|------|------|
| `file` | `File` | — | ZIP（沿用） |
| `source` | `"ADMIN" \| "SYSTEM"` | — | 沿用 |
| `user_scope` | `"ALL" \| "SELECTED"` | — | 沿用 |
| `risk_level` | `"normal" \| "high"` | `"normal"` | **新增（Q4）** |

| Events | 载荷 | 时机 |
|--------|------|------|
| `onSuccess` | — | 导入成功 |

**CMP-05 `RiskEditAction`**

| Props | 类型 | 必填 | 说明 |
|-------|------|------|------|
| `skill` | `Skill` | 是 | 含当前 `risk_level` |
| `onUpdated` | `(next: "high" \| "normal") => void` | 是 | 改标成功回调 |

| Events | 载荷 | 时机 |
|--------|------|------|
| `onUpdated` | `"high" \| "normal"` | 提交成功 |

> 禁止直接修改 props；改值经 `onUpdated` 上抛由容器刷新。

### 3.5 状态与数据流

**状态划分**

| 状态 | 作用域 | 形状 | 读写方 |
|------|--------|------|--------|
| 列表数据 | 局部 | `Skill[]`（含 `risk_level`） | `SkillPage` 读，导入/改标后刷新 |
| 导入表单 | 局部 | `{file, source, user_scope, risk_level}` | `SkillImportModal` |
| 改标提交态 | 局部 | `loading \| error` | `RiskEditAction` |

**数据流**

```
用户操作 → 事件处理 → services/skills.ts → 后端 (POST /skills/import | PUT /skills/{id}) → Toast 反馈 → 刷新列表
```

**数据获取层**

| Service 方法 | 对应后端接口 | 调用方 |
|-------------|-------------|--------|
| `importSkill({file, user_scope?, source?, risk_level?})` | `POST /skills/import`（multipart，新增 `risk_level`） | `SkillImportModal` |
| `updateSkill(id, {description?, enabled?, risk_level?})` | `PUT /skills/{id}`（body 新增 `risk_level`） | `RiskEditAction` |
| `listSkills()` / `getSkill(id)` | 现有列表/详情（响应新增 `risk_level`） | `SkillPage` / `SkillDetailSideSheet` |

> `services/skills.ts` 现有 `ImportSkillInput`、`updateSkill` 输入类型需扩展 `risk_level`；组件层不直连 HTTP。

### 3.6 UI 状态（四态）

| 视图/交互 | loading | empty | error | success |
|----------|---------|-------|-------|---------|
| 列表风险列 | 表格骨架 | 无数据时列头仍显示，空态沿用 | 列表加载失败沿用现有错误提示+重试 | 显示 `RiskBadge` |
| 导入提交 | 提交按钮转圈、禁用 | — | Toast 显示后端错误（如非法值 400） | 关闭弹窗 + Toast 成功 + 刷新列表 |
| 改标提交 | 操作项 loading | — | Toast："改标失败，请重试"；保持原值 | Toast："已改为 high/normal，下次执行生效"；徽章即时更新 |

### 3.7 样式方案

| 维度 | 约定 |
|------|------|
| 样式与逻辑分离 | 徽章样式用现有 Semi `Tag` 变体（high=红/danger，normal=中性），不引入自定义魔法值 |
| 设计 tokens | 颜色/间距引用现有主题 token |
| 响应式 | 沿用列表现有断点；新增列不破坏列宽布局 |

### 3.8 可访问性与兼容性

| 维度 | 要求 |
|------|------|
| 可访问性 | `Form.Select` 有 label；徽章有文本（不只靠颜色区分）；改标按钮键盘可达 |
| 兼容性 | 沿用 Console 目标浏览器矩阵 |

---

## 4. 风险与依赖

| 风险ID | 描述 | 影响 | 应对 | 验证场景 |
|--------|------|------|------|---------|
| FE-R1 | 改标语义误解（以为立即影响在跑任务） | 用户预期偏差 | 成功提示明确"下次执行生效" | S-08 |
| FE-R2 | 旧后端无 `risk_level` 字段 | 列表/详情渲染空 | 前端对缺失默认 `normal` 展示（与后端默认一致） | E-05 |
| FE-R3 | 非法风险值 | 写入失败 | 选择项限 high/normal；后端 400 时 Toast 提示 | B-05 |

---

## Spec Compliance Matrix

| Spec/Rule | 设计影响 | 设计落点 | 验收场景 | 状态 |
|-----------|---------|---------|---------|------|
| `rel/harness-rel#RULE-002` | 改标属平台设置类变更，需审计与可见反馈 | §3.5、§3.6 | S-08 | applied |
| `persistence/harness-data#RULE-008` | 前端不直接落审计；展示层只读 risk | §3.3、§3.4 | S-08 | confirmed N/A（审计在后端） |

---

## 附录：术语表

| 术语 | 定义 |
|------|------|
| `risk_level` | skill 风险二值：`high` / `normal` |
| `RiskBadge` | 风险等级徽章组件 |
| 改标 | 管理员修改 skill 的 `risk_level` |

---

*文档结束*
