# 本地 JavaScript Skill 前端设计

## 1. 文档控制

2026-12-21 · v0.1 待评审 · Console 前端负责。对应 PRD-20261221-01 的 US-02、FEAT-01 和 FEAT-04。

## 2. 需求分析

管理员在真实 Console 中导入包时，应看到可修复的路径提示。现有中英文文案都限定 .py，会误导 JS 作者。验收用真实构建及两种语言环境运行 S-01、E-01。无新增页面、上传格式或默认入口选择器。

## 3. 前端技术设计

### 3.1 现状与选择

apps/console-platform/frontend/src/modules/skill-management/SkillPage.tsx 使用 SkillImportModal.tsx。后者根据 DEFAULT_SCRIPT_INVALID 和 detail.path 选择 skill.import.error.defaultScriptInvalid，MANIFEST_INVALID 另走 detail。services/skills.ts 仍负责请求。只更改 src/locales/zh-CN.json 和 en-US.json 的现有词条，避免客户端重复维护脚本清单。

| 语言 | 默认脚本错误建议文案 |
|---|---|
| zh-CN | 请指定包内存在且受支持的入口脚本，使用相对路径。当前路径为 {{path}} |
| en-US | Choose a supported script that exists in the package and use a relative path. Current path is {{path}} |

### 3.2 组件、状态与失败处理

服务端拥有入口判定权。沿用原表单、弹窗、保存中状态、错误区域及成功刷新逻辑。路径按文本插值，缺失使用既有占位，保留键盘重试和错误可读性。无新路由、样式、组件属性、HTTP 字段、本地存储或迁移。

| 操作 | 失败与恢复 | 验证 |
|---|---|---|
| 提交归档 | 校验失败显示路径，修正后重新选择。原 saving 防重复提交 | E-01 |
| 服务响应中断 | 结果未知，先刷新版本列表再决定是否重试，禁止新增自动重发 | B-02 |
| 成功刷新 | 刷新失败不再上传，重新打开列表核对 | S-01，刷新故障由组件测试覆盖 |

不新增并发写入、请求、轮询或大文件读取。复用既有组件测试设施验证两种语言、插值、缺路径与未知错误回退。表单没有显式默认脚本输入时用组件测试注入对应错误，不要求人工构造不可达 UI。

## 4. 风险与依赖

后端错误类型决定可见文案。前端负责核实真实返回分支，非阻塞。后端负责保持错误封套及安全路径展示。上线随 Console 构建，回退词条不改数据。无独立部署依赖。

## Spec Compliance Matrix

| 规则 | 设计与验证 |
|---|---|
| frontend/harness-frontend#RULE-front-001 | 请求仍走服务层，S-01 |
| frontend/harness-frontend#RULE-front-002 | 不硬编码上传格式，不改变选择器，组件回归 |
| i18n/harness-i18n#RULE-i18n-001 | 双语词条与相同插值，E-01、组件测试 |
