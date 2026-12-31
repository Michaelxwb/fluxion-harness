---
{"design_template":"frontend","requirement":"restore-tool-dispatch"}
---
# restore-tool-dispatch Console 前端设计

> 文档版本：v0.1 · 2026-12-31 · 草稿，随 PRD v0.3 直接进入实现

## 1. 文档控制

| 角色 | 责任 |
|---|---|
| 开发负责人 | Skill 管理页面与组件测试 |
| 设计/交互 | 沿用现有 Skill 管理样式与词条 |

## 2. 需求分析

目标是在不影响普通 Skill 的前提下，让管理员在管理两个特殊导出 Skill 时不能选择无效的“所有用户”，并能看见存量 ALL 配置的不可用原因。

| 功能 | 方案 |
|---|---|
| FEAT-04 编辑范围 | `SkillScopeModal` 根据 skill key 对 `execution-export`、`usage-data-export` 仅展示 SELECTED。|
| FEAT-04 存量 ALL | 列表/详情保持真实值，但显示不可用提示；`SelectedUserTable` 保留查看与撤销能力。|
| 导入提示 | 普通 Skill 继续支持 ALL。特殊包的最终 key 由后端解析，前端不解压、不猜文件名，展示固定说明并显示后端错误。|

## 3. 前端技术设计

### 3.1 修复前的行为与边界

- `SkillPage.tsx` 打开 `SkillScopeModal` 并持有 `SkillListItem`。
- `SkillScopeModal.tsx` 当前对所有 key 提供 SELECTED/ALL。
- `SelectedUserTable.tsx` 对 ALL 只显示 `noSelectionNeeded`，无法说明特殊 Skill 实际不可用。
- `SkillImportModal.tsx` 只能在后端解析后得到包内 key，不能通过文件名可靠判断特殊 Skill。
- API 调用已集中在 `modules/skill-management/services/skills.ts`，本次不引入裸请求。

### 3.2 组件设计

| 组件 | 改动 |
|---|---|
| `SkillPage` | 将 skill key 传入范围编辑弹窗，保持普通 Skill 原行为。|
| `SkillScopeModal` | 特殊 key 仅提供 SELECTED，展示管理员来源与指定用户提示。|
| `SelectedUserTable` | 特殊 key + ALL 显示“当前配置不可用于导出，请改为指定用户”，仍允许管理员查看/撤销现有 grant。|
| `SkillImportModal` | 保留普通导入选项，增加特殊导出授权说明；后端返回新错误码时走现有错误提示。|

### 3.3 状态与数据流

用户编辑 → `SkillScopeModal` 校验可选范围 → `services/skills.ts` → 后端校验 → 成功刷新列表/详情。失败时保留原值并展示可操作错误。Semi 下拉框在关闭动画结束时触发 `onChange`。导入来源和用户范围在 `onSelect` 时写入表单，防止立即提交沿用上一次选择。

### 3.4 UI 状态

| 视图 | loading | empty | error | success |
|---|---|---|---|---|
| 范围编辑 | 保存按钮 loading | 无 | 后端错误提示，值不变 | 列表和详情刷新 |
| 特殊 Skill 用户表 | 读取中 | 无授权 | 读取/删除错误可重试 | 显示用户及撤销操作 |
| 特殊导入 | 上传中 | 未选文件 | `SKILL_EXPORT_SCOPE_INVALID` 本地化提示 | 普通 Skill 正常导入 |

### 3.5 可访问性与兼容性

沿用 Semi UI 表单、按钮、EmptyState 和现有 zh-CN/en-US 词条。特殊提示使用文本，不依赖颜色单独表达状态。普通 Skill 的 ALL 选项、现有授权管理和页面路由不变。

## 4. 风险与依赖

| 风险 | 应对 |
|---|---|
| 存量 ALL 恢复旧名单权限 | 切换前仍显示名单，管理员可先撤销；不自动切换。|
| 前端无法预判导入包 key | 后端最终校验为事实源，前端不解压或按文件名猜测。|

未决问题：无阻塞实现的问题。

## Spec Compliance Matrix

| Spec/Rule | 设计落点 | 场景 |
|---|---|---|
| `frontend/harness-frontend#RULE-front-001` | API 经 `services/skills.ts` | E-03 |
| `i18n/harness-i18n#RULE-i18n-001` | 新增提示与错误双语 | S-03、E-03 |
| `auth/harness-auth#RULE-auth-001` | 存量 ALL 允许核对和撤销，新增授权要求 SELECTED | B-02、B-03 |
| `rel/harness-rel#RULE-rel-001` | 保留逐用户添加/删除关系接口 | B-02 |
| `ui/harness-ui#RULE-ui-001` | 复用现有列表和范围控件 | S-03 |
