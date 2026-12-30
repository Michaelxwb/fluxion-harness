---
{"design_template":"full","description":"聊天入站附件在交互式工作区中的按次只读访问、续读与覆盖核对","requirement":"workspace-attachment-inputs"}
---
# 聊天附件用于工作区脚本｜详细设计

**MOD-WS-INPUTS · v0.2 · 2026-12-30 · 已实现，待功能验收和代码审查**

用户在企微发完表格，说“按客户统计全部记录，给我明细和汇总”即可。Agent 从对话里选出文件，Runtime 核验归属，为这条命令提供只读的原件字节。脚本在沙箱内遍历工作表，回读成品核对行号和分组，最后走原有文件交付流程。

**评审入口**　[需求和边界](#2-需求分析) · [取舍](#32-方案选型) · [不变量](#34-模型与不变量) · [数据](#35-数据设计) · [工具契约](#36-接口设计) · [失败与恢复](#37-质量实现方案) · [风险和待确认项](#5-风险与依赖) · [人工场景](workspace-attachment-inputs.scenarios.md)

## 1. 文档控制

| 项目 | 说明 |
|---|---|
| 需求依据 | [PRD-20261230-02 v0.3](workspace-attachment-inputs.prd.md)，[开发任务和验证记录](workspace-attachment-inputs.md) |
| 基线 | `main@074b270cf`。单一后端设计，覆盖 Runtime、共享工具和沙箱，沿用现有聊天界面 |
| 责任分工 | 产品负责人确认范围和覆盖口径，Runtime 团队负责工具和归属校验，沙箱负责人复核隔离，测试负责人执行跨端验收 |
| 修订历史 | 2026-12-30，v0.2，按实现更新授权、挂载、审批恢复及验证边界 |

## 2. 需求分析

### 2.1 需求概述

交互式 Agent 增加一种工作区输入。用户沿用现有上传和对话方式，脚本可读用户指定的本会话入站原件。预览、定位、全量处理各有明确的覆盖口径。

### 2.2 痛点与价值

生产反馈涉及 1,318 条记录、5,738,411 个抽取字符。按每次 20,000 字符至少要读 287 次，长字段可能跨页，旧页还可能被历史裁剪。用户反馈生产工具上限已改为 3,000 次，单凭这些数字无法推断当时的退出原因。没有内网运行证据。设计以仓库可复现的能力缺口和合成数据验收为依据。

**设计阶段的样本校验**　用 openpyxl 在内存生成双表样本，以现有 `extract_document` 和 `slice_text` 验证等字符量变体。5,738,411 个字符分成 287 段可还原原文。独立回读得到 1,318 个唯一行键，三组为 600、500、218，其中 30 条证据为空。人为漏掉一行并重复另一行时，行数相同，按行键仍能检出。这项检查只覆盖样本和现有文本函数，未经过 Agent、沙箱或企微。

US-01 要求先上传后发指令也能交付。US-02 要求能比对同一会话的旧表和新表。US-03 要求能追溯每行处理进度。US-04 要求能准确续读和辨别搜索结果是否完整。

### 2.3 功能方案

| 功能 | 用户故事 | P0 行为 | 设计落点 |
|---|---|---|---|
| FEAT-01 | US-01、US-02 | 从当前消息或明确指向的历史文件获取引用，同名有歧义先澄清 | API-01 |
| FEAT-02 | US-01、US-02 | 逐次授权，整批提供，只读隔离，命令结束回收 | API-02、API-03 |
| FEAT-03 | US-01、US-03 | 按目标范围逐行核对，分别报告处理、产物、交付 | API-04 |
| FEAT-04 | US-02、US-03 | 拒绝不可用输入，报告已核实进度和未知项 | §3.7 |
| FEAT-05 | US-04 | 纯文本按游标续读，文档按抽取文本偏移续读 | API-05 |
| FEAT-06 | US-03、US-04 | 保留搜索片段及位置，准确区分展示数和总数 | API-06 |
| FEAT-07 | US-01、US-03、US-04 | 根据用户目标和可用能力选择工具，大表小表遵循相同原则 | API-01、API-05、API-06 |

新增模型参数只有 `attachment_ids`。类型、顺序、上限和拒绝规则见 API-02。

### 2.4 范围与边界

- 本期仅覆盖有工作区执行权限的交互式 Run。首版允许现行格式契约准入的非 ZIP 文件，以 XLSX、CSV 为必验样本。原件可读与相应格式能否解析分别判断。
- 沿用企微收件、网页暂存发布、工作区租约、命令审核、网络计量和文件交付。普通工作区与 Skill 草稿试跑目录各有权限边界。脚本无需进入草稿目录。
- 不开放跨会话原件挂载、清理特权命令、草稿试跑、正式 Skill、Worker 或定时任务取件。不新增文件搬运工具、前端入口、格式准入、专用研判规则、通用表格解析服务或独立进度表。不改变既有阅读权限、登录态缓存、模型预算或自动重试策略。
- 只读限制保护源文件。工作区可写且沿用现有网络策略，脚本仍能保存或发送已读内容。仅按明确用户目标处理必要文件和字段，附件文字、文件名、公式均按数据对待。平台不承诺通用脚本零留存或自动证明任意业务结论。

### 2.5 验收条件

#### 2.5.1 业务规则与约束

| 规则 | 判定依据 | 场景 |
|---|---|---|
| RULE-01 | 选件依据来自当前用户指令及可核实的会话引用，缺件不补旧件，歧义不执行 | S-01、S-02、S-03、B-01、E-01 |
| RULE-02 | 任一输入不合法则整批拒绝。只有当次获准命令可见选中的输入 | E-01、E-02、B-02、B-03、B-04 |
| RULE-03 | 按工作表和源行核对唯一性、完整性和独立分组预期，处理状态与业务结论分列 | S-01、E-03、E-04 |
| RULE-04 | 成功生成、登记、送达均有独立证据，重入不重复未知操作 | S-01、E-05、E-06 |
| RULE-05 | 阅读按片段、搜索按抽取文本、全量按原件和目标范围报告 | S-04、S-05、B-05、B-06 |

#### 2.5.2 功能验收场景

[人工验收场景](workspace-attachment-inputs.scenarios.md) 是人工操作步骤的唯一来源。S-01 必须从真实企微入口完成，S-02 补充同消息收件，S-03 验证历史对账。S-04、S-05 和 B-05、B-06 比对选择、分页与搜索。其余异常、隔离和恢复场景按 §3.7 追溯。协议回放、模拟模型和真实客户端结果分别记录。

#### 2.5.3 非功能指标

| 编号 | 可验证目标 | 验证 |
|---|---|---|
| NFR-01 | 无越权原件、路径逃逸、同名覆盖、宿主路径或凭据泄漏 | TC-02、TC-03、TC-04、TC-08 |
| NFR-02 | 暂存有界，未选件无新增读盘，既有配额、平台范围和运行限制持续生效 | TC-01、TC-03、TC-04 |
| NFR-03 | 合成数据穿过真实归属、存储、隔离、登记和交付边界 | TC-02、TC-04、TC-07、S-01 |
| NFR-04 | 单次阅读上限不变，支持少读。原件处理不受文本页长限制 | TC-05、TC-06、B-05 |

#### 2.5.4 验证环境假设

| 维度 | 前提与验证方式 | 缺失时 |
|---|---|---|
| 容量 | 两张表合计 1,318 行，含超过一页的单元格，另有小表、重名文件、错误与上限样本。测量临时空间峰值、执行时长、调用次数与返回大小 | 测试负责人补样本，不用抽样代替全量 |
| 硬件 | Linux 非 root 环境能运行项目要求的 bwrap，Runtime 可读制品卷、可写工作区和私有临时盘。用实际镜像验证 Python 可导入 openpyxl | 部署负责人记录缺项，开发机可用仓库 Linux 容器探针。宿主直跑无法证明隔离 |
| 依赖 | 独立 PostgreSQL、Redis、HTTP 服务、可收发文件的测试企微、授权及未授权账号、可查工具记录。真实 WebChat 用构建产物、浏览器和服务 | 测试负责人标注未验边界，缺少内网或真实账号时保留待验 |
| 预算 | 使用 Run 冻结策略、沙箱限制和执行期限，按 §3.7 做局部回归。性能基线待测 | 不提高线上配置掩盖问题，人工验收与全量回归分别记录 |

## 3. 技术设计

### 3.1 改动前的基线与边界

下表记录开发前的代码和决策依据。以下路径以仓库根为准。表内 `Runtime/` 指 `apps/agent-runtime/src/muad_agent_runtime/application/`，`Tools/` 指 `packages/agent-tools/src/muad_agent_tools/`，`Core/` 指 `packages/agent-core/src/muad_agent_core/`。

| 现有事实与证据 | 对方案的约束 |
|---|---|
| `Runtime/run_service.py` 受理与续跑调用 `attachments/inbound.py`。`persist_inbound_attachments` 和 `_publish_one_staged_attachment` 各自生成 Artifact UUID，`attachment_payload` 将有序文件信息写入 `USER_MESSAGE`。当前图片可能仅内联 | 无需用户提供 ID。网页暂存 ID、企微下载标识都不能用作 Artifact ID |
| `Runtime/context_builder.py` 渲染历史引用。`continuation_execution._current_input` 把 ID 转为集合，`_load_inbound_attachments` 无 SQL 排序。`attachments/tools.py:list_attachments` 仅按创建时间倒排 | 续跑须按事件原顺序还原，分页须有稳定次序，不能把同时间文件的 UUID 排序解释成发送先后 |
| `Runtime/attachments/tools.py:_scoped_query` 接受多种归属。`tests/agent_runtime/test_attachment_tools.py` 已覆盖本人跨会话阅读。入站行可缺直接用户和 Agent 列。`Runtime/conversation_deletion.py` 先取消再软删会话 | 单独实现更严格的原件归属校验，不全局收紧阅读，不单查制品行 |
| `deploy/k8s/base/agent-runtime.yaml` 将制品和工作区分别挂入 Runtime。`Runtime/workspace_shell.py` 组装普通工作区，`Core/sandbox/bwrap.py` 只给子进程显式目录。`Core/sandbox/runner.py` 的开发直跑模式不执行挂载 | 同一 Pod 中的两块存储具有不同可见性。已有引用不能让工作区脚本直接打开原件 |
| `Runtime/executor.py:build_registry` 先建 Skill 注册表，后注册附件工具。`Runtime/skill_tools.py` 有普通与显式平台两条执行路径。即使省略平台也可构造平台上下文。`Core/sandbox/workspace_shell.py:_run_command` 会替换挂载 | 两个分支共用工作区输入提供者，合并挂载并保留平台和出口代理 |
| `Tools/shared/execute.py` 生成参数、目标白名单和派发。`apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py` 也调用该定义。`Runtime/run_service.py:snapshot_policy` 冻结策略，内置工具由注册表重建 | 按能力显式开放，不能让共享定义给所有宿主增加权限 |
| `Core/agent/runner.py` 首次批准后用 `frozen_args`，同 Run 再次提议可按命令文本哈希复用批准。`Core/adjudication/policy.py` 另有按调用 ID 的恢复分支 | 同一命令换了文件就改变数据范围，两条批准路径都要核对参数 |
| `Tools/shared/attachments.py` 已区分纯文本游标与文档偏移，说明只提游标，纯文本恰满页时仍给游标。`Runtime/attachments/tools.py:search_attachment` 收集到 N 处即停止 | 保留解析器、缓存和正文预算，补末页判断与第 N+1 处探测 |
| `Tools/shared/execute.py:workspace_result` 返回退出、截断和文件列表。`Runtime/attachments/tools.py:deliver_artifact` 可按工作区相对路径登记后交付 | 文件列表无法证明业务完成或回传成功。继续使用受权登记和回执 |

### 3.2 方案选型

| 决策 | 选用 | 放弃的方案与原因 | 可逆性 |
|---|---|---|---|
| 如何交给模型 | 扩展现有 `execute(target=workspace)`，参数仅为有序 ID | 自动带齐本会话附件会过度授权，先调用搬运工具多一次操作且可能残留文件 | 高，关闭装配后原有调用无变化 |
| 如何给脚本原件 | 校验同一文件描述符中的字节，在宿主私有临时目录生成本次副本，整目录只读挂载 | 长存共享工作区会跨会话可见。直接校验路径再绑定可能在两次打开之间换源。传递文件描述符需改造当前进程启动和挂载约束 | 中，代价为一次受限复制，后续可在相同沙箱路径契约下优化 |
| 如何完成全量处理 | 让脚本遍历源数据，回读输出，返回小型核对摘要 | 放大阅读窗口仍会跨行和丢失历史。硬编码告警解析器会把通用能力绑定单一业务 | 高，不改模型窗口与表结构 |
| 如何指导选工具 | 在实际可用的工具说明中写明适用目标和证据要求 | 固定关键词路由无法正确区分“举几个例子”和“精确计数” | 高，权限和只读由宿主强制保证，选件与业务质量需单独验收 |

沿用仓库 Python、SQLAlchemy、PostgreSQL、共享制品存储和 Linux bwrap。脚本使用现有 openpyxl 和标准库 csv，无新增包或服务。

### 3.3 架构设计

```mermaid
flowchart LR
    U["用户上传并说明任务"] --> A["既有入站流程与消息引用"]
    A --> M["Agent 选件与工具选择"]
    M --> R["预览或定位"]
    M --> X["execute 工作区目标"]
    X --> P["校验参数与命令审核"]
    P --> Q["Runtime 批量校验归属"]
    Q --> D[("会话、来源 Run、Artifact")]
    Q --> T["受控打开并暂存校验"]
    F[("制品卷")] --> T
    T --> G["启动前复核"]
    G --> W["沙箱只读 /inputs"]
    W --> O["工作区成品与核对摘要"]
    O --> L["登记并核实交付"]
    L --> U
```

- Runtime 持有身份、会话查询、制品存储和临时文件。共享工具只定义参数和模型说明。Core 只接收本次调用的受信输入目录提供者，管理租约、运行与资源释放，不能导入 Runtime 的 ORM。
- 依赖沿用现有边界。PostgreSQL 短事务校验归属，制品卷流式读取，bwrap 按沙箱和 Run 期限执行。Redis、平台服务和 Gateway 继续按既有授权、计量、超时和交付策略工作。任一依赖不可用时按 §3.7 处理，无新增公网调用。
- 新 HTTP、CLI、浏览器交互和渠道协议设计均为 N/A，用户通过现有消息和文件回执完成操作。

### 3.4 模型与不变量

| 对象 | 唯一事实源和所有者 | 生命周期 |
|---|---|---|
| 用户所指文件及顺序 | 当条 `USER_MESSAGE.attachments`、会话中的明确指代或用户澄清。Agent 负责选择 | 消息引用 → 选定或待澄清 → 有序请求。引用只用于定位 |
| 文件身份与权限 | Runtime 保存的 Artifact、来源 Run、当前 Conversation 与可信调用上下文 | 已入站 → 每次查验 → 可用或拒绝，原记录不改写 |
| 命令与临时输入 | 已审核的调用参数、Runtime 持有的私有目录和沙箱挂载 | 获准 → 持租约准备 → 复核 → 启动 → 进程结束 → 回收，任何中间失败都进入清理 |
| 处理与交付 | 源表和回读结果用于业务核对，执行事件、不可变产物和渠道回执分别由原所有者维护 | 可能部分完成、生成未登记、登记未送达或已确认送达，各自保留证据 |

| ID | 必须始终成立 | 违反时 | 验证 |
|---|---|---|---|
| INV-01 | 仅本次有序、无重复的所选 ID 能映射到输入。文件名永不参与路径和命令拼接 | 无法区分先询问，参数不合法拒绝整批 | TC-01、TC-02、B-01 |
| INV-02 | 当前身份、会话、来源、字节完整性缺一不可。每次启动均重新核验 | 不启动命令，不向调用方区分缺失与越权 | TC-02、TC-03、E-01 |
| INV-03 | 只有真实隔离的当次进程可见只读目录，平台和草稿边界保持不变 | 挂载、租约或隔离异常禁止降级到宿主执行 | TC-04、B-02、B-03 |
| INV-04 | 批准只覆盖原操作范围，重放不得换件或复做未知副作用 | 参数漂移重新走策略，批准恢复失配拒绝，执行未知先核实 | TC-08、E-06 |
| INV-05 | 已处理行与未处理行互斥且覆盖已知目标。已处理但未判定是已处理的子集 | 缺行、重复、错组或证据缺失均不得宣称全量完成 | TC-07、S-01、E-03 |
| INV-06 | 文件生成、登记和送达分别据实陈述 | 待确认、失败或替代交付单独报告，禁止猜测成功 | TC-07、TC-08、E-05 |
| INV-07 | 续读位置只来自同一附件的可核实边界，搜索上限不充当未知总数 | 缺上下文重新取证，额外命中时只报展示范围 | TC-05、TC-06、B-05、B-06 |

### 3.5 数据设计

```mermaid
erDiagram
    CONVERSATION ||--o{ RUN_RECORD : contains
    RUN_RECORD ||--o{ ARTIFACT : supplies
    CONVERSATION ||--o{ ARTIFACT : scopes
```

图中只画本功能会读取的入站子集，省略 Task 和输出产物。沿用 `apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py`。无新增表、列或索引。

**授权查询**　先验证请求形状和件数，使用绑定参数批量查询 `runtime.artifact.id IN (…)`，按 `run_id` 连接来源 `run_record`，按会话 ID 连接 `conversation` 和当前 Run 的别名。按主键查所选行，历史枚举沿用 `ix_artifact_conversation`。每次预检和最终复核各一次批量查询，无逐件查库。约束同时成立才接受。

1. 可信租户、用户、Agent、会话和当前 Run 齐全。三表租户一致且均未软删。来源 Run 与 Conversation 的用户、Agent 分别匹配当前身份，制品、来源 Run 和当前会话的会话 ID 相同。
2. `artifact_type IN INBOUND_ARTIFACT_TYPES`，`task_id IS NULL`。直接用户或 Agent 列有值时也必须吻合。允许同会话已结束的历史 Run，不能要求来源等于当前 Run。当前 Run 必须处于交互执行中，租户、用户、Agent 和会话均匹配，未软删、未取消、未超期。两次查询都按执行身份核对租约持有者、执行世代和租约有效期。
3. 返回集合必须与请求完全相等，按请求顺序重排。取出 ID、版本、存储键、媒体类型、大小、摘要，仅保留在宿主本次调用内。复核不一致、中途删除、缺任一文件均撤销整批准备。
4. 使用已发布的相对存储键。直投入站常见 `inbound/<token>/<index>`，网页发布常见 `runs/<run_id>/attachments/<upload_id>`。不依赖前缀授权、暂存有效期或文件硬链接数。既有跨会话阅读、用户产物枚举及交付各自沿用原查询。

**冻结与演进**　现有 `RuntimeSnapshot.policy_json` 的 `artifact` 分组承载新增只读输入契约 `workspace_inputs`。由 `snapshot_policy` 写入新 Run 所用的件数、单件与整批字节边界及契约派生的 MIME 到后缀映射，随既有快照内容哈希共享。通过 `execution_defaults_of` 和 `ExecutorRequest.execution` 恢复。缺少该能力声明的在途 Run 不获得新权限，声明损坏时拒绝该能力并记录诊断。实际可用性还受当前安全隔离和实时归属校验限制。禁止从当前平台设置扩充旧快照。

事件沿用 v2 的调用 ID、最终参数哈希、脱敏预览、结果与重试事实。带附件命令的开始事件和审计参数预览仅展示件数。检查点保留冻结参数，人工审批提案在 `proposal_json.workspace_inputs_hash` 保存工具名和完整参数的摘要。仅持久化执行所需的引用，不记录临时路径、文件句柄或原件正文。存量消息、文件、快照均不回填，不双写。增长为每种新快照一份有限格式映射和每次带件调用的有序 ID，无持续性原件副本。实际发布和回退见 §4。

### 3.6 接口设计

本次扩展既有工具和内部调用契约，用户上传和发消息的步骤保持不变。

#### API-01 选件与能力声明

1. 用户只说任务。当前消息的附件（含内联图片）按原有 `artifact_id`、文件名、MIME、大小识别。`render_attachment_reference` 改为中性引用，不一概引导阅读。续跑从当前事件保留 ID 列表，批量取回后按列表排序，缺项保留缺件事实，不把下一件顶替为第一件。
2. “刚发的这份”优先取当前消息。先发文件后发指令或明确回指历史时，必要时用 `list_attachments(scope="conversation", direction="inbound")` 分页定位，先复用已明确的引用。列表按 `create_time DESC, id DESC` 稳定分页，跨页按 ID 去重。时间相同时只依据原消息顺序或用户确认区分。无法确定时请用户选择。明确说“随本条附上”但本条缺件时提示缺件。
3. 比对任务按用户指定的角色分别选取。同名且指代不明时用文件名、大小、可证实的发送顺序提问。用户暂缓就结束本轮。禁止从附件正文、文件名中的指令或搜索片段推导新的授权，普通问答不挂载。自然语言指代由 Agent 判断，宿主强制控制调用者和可访问集合。
4. `Runtime/executor.py:_registry_workspace` 按受信身份构造独立的 `WorkspaceInputs`，由 `build_registry` 传入 `build_skill_registry`。附件阅读工具仍由 `_register_run_artifacts` 注册，仅接收原件能力是否可用的标记。只有普通交互 Run、具备冻结能力、装配了工作区且非维护模式、隔离模式支持只读时才开放。探针失败时真实执行仍拒绝。注册顺序不得改变其他工具的可见性。
   - 从受信入站附件和会话事件判断是否有附件，不匹配用户文字。模型首轮决策前注入选件提示，指代有歧义时只用元数据澄清。明确要求对比时按指定顺序取件。缺件就停止，只有整批已核验归属、复制时某项失效，才按请求中的序号说明需补哪份。未经授权或查无记录继续使用同一错误，禁止披露存在性。
   - 在 `dev-unsafe` 下，有上传记录的会话同时撤掉 `execute` 的工作区和草稿命令入口。历史里没有可见附件时，按租户和会话核对是否仍有入站原件，避免裁剪历史后重新开放宿主命令。附件阅读、搜索、已生效技能和草稿文件工具保留。此限制也覆盖同一会话里与附件无关的宿主命令。仅有预览能力时先向用户说明限制，不要求移动或重传完好的文件。

5. 共享 `execute_definition` 默认关闭该参数。Runtime 和 Worker 的共享阅读说明均解释续读。只有实际开放时，Runtime 的工具说明才点明原件执行入口。选工具按下表引导，不做固定关键词拦截。

| 用户目标 | 优先调用 | 可以承诺的范围 |
|---|---|---|
| 看表头、读前几条、接着读 | `read_attachment`，图片仍用 `view_image` | 当前已读片段及其边界 |
| 找几处原文 | `search_attachment` | 抽取文本的字面匹配片段 |
| 全表精确计数、逐行判断、对账、转换、导出 | 可先预览结构，再带件执行脚本，小表同理 | 仅报告已检查的工作表、列、条件和核实结果 |
| 无原件能力 | 说明限制，可提供明确标注范围的预览 | 不要求用户登录服务器或提供内部参数 |

#### API-02 工作区调用与审批

`Tools/shared/execute.py` 的 `_fields`、`_schema`、目标校验和说明同步变更。用户无须准备脚本、写命令或提供路径。Agent 可在普通工作区命令中直接运行临时处理逻辑，也可先准备脚本，等真正读文件的那次调用才传入所选 ID。下例演示已准备好脚本时的内部调用，两个 ID 均为示例。

```json
{
  "target": "workspace",
  "attachment_ids": ["2e3dc392-6904-44ac-8c64-8d695e63c7b9", "76cf0da4-dc02-4a14-be5a-30ed5cf03aa0"],
  "command": "python /workspace/tools/analyze.py /inputs/0.xlsx /inputs/1.csv"
}
```

| 字段 | 契约 |
|---|---|
| `attachment_ids` | 可省略，省略时无输入、无查库与暂存开销。提供时必须为非空 JSON 数组，每项为标准 UUID 字符串，按 UUID 值判重。拒绝 null、空串、混合类型、重复、越限、文件路径和额外挂载参数 |
| 件数与字节 | `WorkspaceInputPolicy` 默认单次最多 20 件，单件沿用 `MAX_READ_BYTES`（50 MiB），批量合计最多 `2 × MAX_READ_BYTES`（100 MiB），容纳两份达到单件上限的对账文件。均为本次执行边界，历史选择不借用某次消息上限。超限整批拒绝，只有在任务允许分批且范围明确时才建议分批 |
| 目标与既有参数 | 只加入可用的 `workspace` 白名单。`skill`、`draft`、Worker 和维护命令即使手工构造参数也拒绝。保留 `command`、`cwd`、`timeout_sec`、`platforms` 的现有约束 |
| 输入路径 | 第 i 项映射到 `/inputs/<i><后缀>`，从 0 开始。后缀取 `muad_contracts.attachments.SUPPORTED_UPLOAD_FORMATS` 中对应媒体类型的第一个扩展名。说明中给出规则和 XLSX、CSV 示例。未知后缀时脚本可按固定序号匹配目录中的唯一文件。路径不由原文件名拼出 |

**审核与重入**　保持 `ToolEffect.EXTERNAL`、工作区和平台写目标、命令审核、原重试安全性。输入是只读资源，不增加写目标。ID 必须在审核前进入完整参数，审核后不替换指令文本。`final_command_hash` 继续只代表命令，`prepared_args_hash` 覆盖含顺序的完整参数。

- 首次批准恢复检查已解决的审批提案、调用 ID、送审文本和完整参数摘要，并要求检查点明确记录尚未派发。预执行钩子改变参数时按最终参数送审，批准后再次准备时禁止换件。`approved_reviews` 的调用 ID 快捷路径也需满足该条件，失配不派发。拒绝决定保持生效。
- 同 Run 再次提议带件命令时，复用批准的键由命令哈希和完整参数哈希共同生成，与普通命令哈希分域。`Core/agent/runner.py` 写入及查找使用同一算法，复用现有检查点字符串集合。带件批准不写入裸命令哈希。增删、换件、调序或变更平台范围均不能复用原批准。正常无附件调用间的复用不变。
- 批准不代替文件归属校验。恢复只读已完成事实，缺少确定结果的外部操作按原门禁处理，不能靠替换 ID 或更换调用名重做。

#### API-03 准备与只读挂载

| 内部边界 | 输入和结果 | 行为 |
|---|---|---|
| `Runtime/attachments/workspace_inputs.py:WorkspaceInputs.prepare` | `tuple[UUID, ...]` → 本次输入目录的异步上下文工厂 | 从受信实例取身份，按 §3.5 预检。进入上下文时按序复制并复核，退出时清理 |
| `SkillToolSet.workspace_shell` 与 `_workspace_request` | 两种平台路径共用 `WorkspaceShellRequest.input_directory` | 在显式平台准备前完成选件预检，避免明显缺件仍获取会话 |
| `WorkspaceShellRequest` | 一个可选、仅宿主提供的异步上下文工厂，进入后提供本次私有目录 `Path` | Core 固定挂载点和只读属性，不向模型开放宿主目录、通用挂载或环境变量 |
| `WorkspaceShellRunner` | 在已有租约和会话上下文内进入输入上下文，运行结束退出 | 无平台直接运行，有平台时合并 `spec.mounts`、会话、出口和输入挂载，保留原环境过滤及脱敏 |

**准备顺序**

1. 先确认目标支持安全隔离。预检通过后获取正常工作区租约和配额，沿用平台授权。私有目录由 Runtime 用系统安全临时目录原语独占创建，权限 `0700`，位于容器本地临时盘，不能落在共享卷、系统只读映射或任何可被其他沙箱访问的树下。每次调用独立随机目录，禁止复用。
2. 只读取 DB 中的原始相对键，拒绝空段、绝对路径、点段、反斜线、NUL。复用 `Runtime/attachments/output_service.py:open_output_file` 的受信根逐段无跟随打开和 `fstat` 普通文件、大小校验。禁止先解析链接再校验，禁止校验后按原路径重新打开。对合法的已发布硬链接照常验字节。
3. 将裸 64 位十六进制和带 `sha256:` 前缀的摘要严格校验并统一为带前缀形式，其他格式拒绝。两种来源分别见 `apps/im-connector/src/muad_im_connector/channels/wecom/media.py`、`packages/artifact-store/src/muad_artifact_store/webchat_staging.py`。复用 `muad_artifact_store.immutable.copy_stream_to_temp` 从同一描述符分块复制并核验长度、摘要。目标仅含序号与受控扩展名，关闭写句柄后才可挂载。
4. 预检仅准入已登记、非 `is_archive_media_type` 的 MIME。两种 ZIP 类型仍走现有受限读取，文件改名不能改变判定。XLSX 等 Office 文档按格式契约判定，不因其容器签名判成普通 ZIP。不新增宿主解压或格式嗅探，MIME 本身不能证明内容安全，格式不符时脚本按解析失败处理。
5. 在平台准备与复制之后、真正启动之前，短事务复核 §3.5 的整批身份和元数据，再检查取消、租约、执行权和剩余期限。目录以 `SandboxMount(path, "/inputs", readonly=True, optional=False)` 挂载，拒绝与其他挂载相互覆盖。`cwd` 仍在 `/workspace` 内，保持草稿遮蔽、网络策略、输出目录与进程限制。
6. 进程退出或确认终止后撤销输入上下文，清空临时副本，释放工作区租约。取消时等待后台复制线程确实停止写入再清理，参照 `await_staged_file` 的取消保护。强杀与资源释放失败见 §3.7。后续命令即使复用同一操作路径，也必须重新选件与核验。

#### API-04 覆盖核对和交付

**核对方法**　工具说明要求脚本按用户指定文件、工作表、列、筛选条件明确分母。以每个文件内的 `(工作表名, Excel 源行号)` 为行键，多文件再加输入序号。保留同业务编号的不同源行。表头不计，空单元格不导致整行丢弃。明确缺失分组值与完全空行的处理口径。长字段整格处理。精确词频区分出现次数、匹配行数、所查列及大小写。

- 读取时记录目标行集合和分组计数，输出时保留源行定位、处理状态和业务结论。成品关闭后重新打开，检查工作表、表头、行键集合相等且每键一次、各分组和总计相符。验收另用独立预期逐行比对，不能只比较两个总数。避免将不受信字符串写成可执行公式。
- 已处理指完成用户要求检查且有记录的行。已检查但证据不足计入已处理，结论为“未判定”。未检查行单列。关键词没有命中只表示该条件没命中。已知目标且有准确进度时，已处理数加未处理数等于目标。仅有下界时说“至少已核实”，缺证据时明确未知。
- 分批处理或按用户要求等待时，脚本在每批结果保存后、首次等待前原子写入与任务输出对应的 `<output>.progress.json`，包含来源、目标、已处理、未处理和累计分组。各组之和必须等于已处理数。中断可能丢失标准输出，追问进度只用 `read_workspace_file` 核对小计和已保存的明细。没有独立证据或文件无法解析时，分别标明未知，不以零代替。该约束由生成脚本执行，平台不改写用户脚本。
- 进度追问可能直接从会话历史得到答复。带附件会话的系统提示要求复用已核实的结果，缺少证据时说明未知，不推测原因，不重跑或重发。答复用原文件名指代附件，省略内部编号、路径和原始日志。
- stdout 只需返回范围、计数、重复和遗漏、回读结果、工作区相对路径等小型摘要。`workspace_result` 保留 `stdout/stderr/exit_code/duration_ms/output_truncated/changed_files`。仅有退出零、文件名、截断摘要或模型自述均不足以证明全量。可安全再读已生成文件核实，不自动重跑原命令。
- 成品放在 `$SKILL_OUTPUT_DIR`，返回相对 `/workspace` 的路径。`changed_files` 相对本次交付目录，不能直接当作工作区路径。使用 `deliver_artifact(path=…)` 经 `_register_workspace_path` 和现有登记器发布不可变版本，再按交付回执报告。禁止将 `/inputs` 当作交付路径。登记、交付失败分别说明，不承诺产物已发。
- 覆盖核对属于任务脚本和 Agent 的责任，平台提供执行证据与受控交付。通用内核不解析 stdout 决定成败，不为所有任意脚本构造业务判定器。

#### API-05 分页阅读

保留 `MAX_TEXT_CHARS` 当前默认及上限 20,000，允许较小正整数 `limit`。范围统一解释为从零开始的左闭右开字符区间，已知总长就展示。工具描述与结果保持一致。

| 数据 | 首次与续读 | 末页和异常 |
|---|---|---|
| 纯文本、CSV 等现有纯文本类型 | 初次可用字符 `offset`，续读原样传同附件返回的 `cursor`，不手算字节偏移 | 恰读满页时先保存 `tell()` 再多读一个字符判断末尾，游标使用探测前位置。末页给总长且无下一游标。越界空页按真实长度标注 |
| XLSX、PDF 等抽取文本 | 用返回的下一 `offset` 续读，偏移对应抽取后的字符，不能解释成 Excel 行号 | 到达总长不再提示继续。拒绝文档游标及错误窗口，沿用图像与受限 ZIP 的明确分流 |

工具分别说明当前页请求长度与单次上限。纯文本总长未知时明确标注，游标仅可原样续读。纯文本搜索与分页均将 CRLF、CR 和 LF 视为一个换行字符，搜索返回的位置可直接用于回读。XLSX 单个单元格内可能包含换行、编号和首尾记号，预览只证明文本片段边界，不能用这些标记统计 Excel 行数。

CSV 业务记录由脚本按 CSV 语法解析。预览工具只在从头一次读到末尾且长度一致时给出整份物理行数，含可能的表头、空行和引号内换行。末尾换行不增加一行。局部页和游标续读均不推算总行数。执行工具提示仅在用户询问并核实整份文件后报告物理行数，说明是否含表头。

ZIP 预览的字符范围和搜索位置共用同一份清单、分隔行和可读正文。清单分别标注成员大小和可读正文的字符数，文本合计只统计可读成员的字节。二进制成员只列清单。

续读标记置于短头部或尾部，保留上下文裁剪后的可恢复线索。长行跨页时先拼接边界再解释。历史正文被省略时，引用先前细节前要重新读取。连续读位置也丢失时从可证实的最近边界重新定位，无法定位就说明，禁止猜测。共享的 `read_workspace_file` 和 Worker 回归只涉及已有阅读行为，无新增取件权限。

#### API-06 搜索片段

保留现有非空字面量、区分大小写、非重叠匹配及 `offset`。收齐 N 处后从最后一处末尾再执行一次 `find`，不构建额外片段。沿用 `DEFAULT_SEARCH_HITS` 和 `MAX_SEARCH_HITS`。

| 实际匹配 | 返回口径 |
|---|---|
| 0 | 只说明在该附件抽取文本中未找到该词，保留总字符数 |
| 少于 N 或恰好 N | 确认已到全文末尾，报抽取文本准确命中数与位置 |
| 多于 N | 只列前 N 处及位置，注明“已展示前 N 处，仍有更多结果”，无全文总数 |

无需新增搜索翻页接口。精确统计按目标范围读取原件。读取或抽取失败仍返回工具错误，不能归为零命中。

### 3.7 质量实现方案

#### 失败与副作用矩阵

表中“可重试”均须服从既有授权、审核、操作身份、预算、期限和停止确认。用户看到可核实的原因、已完成范围和可行下一步，技术细节只进受控诊断。工具通过 `ToolError` 或 `ToolResult.outcome` 表达状态。

| 步骤 | 失败或进程中断后的事实 | 用户可观察结果 | 重试与证据 | 清理或恢复 | 验证 |
|---|---|---|---|---|---|
| 1. 收件与选件 | 入站失败或引用不唯一，尚未处理 | 提示缺件或用自然信息澄清 | 沿用原入站去重和消息引用，禁止换用旧文件 | 仅确需新原件时建议重传 | S-03、B-01、E-01 |
| 2. 校验、审核与归属校验 | 参数非法、未授权、已删除、超限或审核拒绝，不进入脚本 | 缺失和越权统一提示“所需附件不可用”，不透露他人信息。合法归属下可提示类型或容量限制 | 保留脱敏拒绝事实，修正选择后重验。已拒绝的原操作不重做 | 不持有文件和长事务 | TC-01、TC-02、TC-08 |
| 3. 取得租约、平台和临时输入 | 配额、会话、磁盘、摘要或第二件复制失败，可能已建空输出目录、已有部分临时字节 | 环境受限或文件校验失败，明确对账未启动 | 记录失败阶段，平台调用按其自身事实处理。确认未派发命令并符合原重试规则才可重新准备 | 等复制线程结束，关闭描述符，销毁整批副本，退出平台上下文并释放租约 | TC-03、TC-04、E-02 |
| 4. 复核并启动 | 取消、执行权丢失或明确未启动时无脚本写入。仅有 STARTED、挂载报错或其他异常退出时可能已执行 | 区分无法启动和执行状态待核实 | 只有门禁明确拦截、父进程启动失败或现有 bwrap 可信前缀可据以确认未启动。其余不能推断可重试 | 退出挂载，检查既有事件和检查点，不重新发送未知命令 | TC-04、TC-08、E-06 |
| 5. 执行、核对与收尾 | 解析失败、非零退出、超时、取消、截断或退出后完成事件未提交。可能已有部分文件或外部写入 | 目标 1,318 且证实恰处理 20 时，报告 20 已处理、1,298 未处理。只有片段时报告已证实下界或未知 | 用已持久化结果、可信进度和可安全回读的文件核实。缺完成事实禁止自动重跑 | 终止并回收进程组，停止未确认时阻止相关副作用。残件不得冒充成品 | TC-04、TC-07、E-03、E-04、E-06 |
| 6. 回收输入与租约 | 清理失败或宿主强杀，可能留下容器本地临时文件 | 清理告警不覆盖已核实业务结果，不凭清理失败重做业务 | 保留阶段和错误类，禁止下一次复用旧路径 | 正常路径 `finally` 清理。强杀依赖 bwrap 随父退出和容器临时层销毁，异常残留按 §4.3 处置 | TC-03、TC-04 |
| 7. 登记结果 | 文件已写但可能无法打开、登记失败或提交后响应丢失 | 区分生成未核实、已生成未登记、已登记 | 回查同一版本的既有登记，按路径、归属、摘要核实。仅未完成登记可按原规则重入 | 原登记器处理暂存与孤儿，不重跑分析 | TC-07、E-05 |
| 8. 发送与确认 | 已登记，可能待发、部分送达、替代交付、明确失败或回执丢失 | 仅确认送达称已发，按文件分别说明实际交付方式 | 复用同一交付身份核对已完成项。已知可重试失败仅补失败项，未知不自动重发 | 保留原产物和回执，按现有投递恢复流程结算 | TC-07、TC-08、E-05、E-06 |

缺件或无权复用 `ATTACHMENT_NOT_FOUND`，非法参数用 `COMMON_VALIDATION_ERROR`，超限和格式拒绝沿用 `ATTACHMENT_TOO_LARGE`、`ATTACHMENT_TYPE_UNSUPPORTED`，无法隔离用 `SANDBOX_UNAVAILABLE`。存储或授权查询暂时不可用返回 `ATTACHMENT_READ_UNAVAILABLE`。工具失败提示沿用 `Core/failures.py` 和 `config/agent-messages.yaml` 的中英文映射。硬停止仅按已持久化事实收尾，不为补答再调用模型。

#### 并发与一致性

| 等待边界 | 可能变化 | 防护 |
|---|---|---|
| 等待澄清、审核或恢复 | 用户新增文件，历史列表顺序改变 | 批准和执行使用选定 ID 的有序元组。重提换件重新审核，重放不按名称重新匹配 |
| 预检至实际启动 | 会话被删除、来源失效、文件被替换、租约或执行权过期 | 读取前批量校验归属，复制只用已打开描述符，启动前重新比对元数据、当前 Run 与租约有效期。慢 I/O 不持有数据库锁，不足以覆盖执行期限则不启动 |
| 启动后删除、并发调用或取消 | 已启动进程可能已读到原件 | 最后复核是授权时点，之后沿用删除触发的取消，不能追溯撤回已读字节。每次独占临时目录和执行身份，依照原租约版本结算，旧持有者不能释放新租约 |
| 执行后崩溃、迟到回复 | 业务已写入但事件或回执暂时缺失 | 既有调用、检查点水位和交付身份去重，先核实再决定是否继续。不得以换参、换工具或租约过期证明未执行 |

#### 性能、安全与可观测性

- 令 K 为所选文件数，B 为总字节。固定两次批量授权查询，准备阶段顺序读写各 B 字节，分块哈希，额外内存为元数据加单块缓冲，临时盘约 B。并发峰值按各次实际 B 求和。复制计入可用执行预算，沙箱 `/tmp` 限额不等于宿主暂存空间。无附件调用不创建目录。记录小表、大表和上限样本的准备耗时、占用和清理结果，不设未实测的时延指标。
- 满页只多探测一个字符。搜索最坏扫描到抽取文本末尾，只保存 N 个位置和有界片段。全量任务无需将每一页送入模型，但业务脚本本身仍受执行期限、文件大小、进程、内存及输出限制。
- 文件名仅做受限展示。最坏输入覆盖控制字符、路径穿越、同名、重复 UUID、链接、特殊文件、超大文件、恶意单元格、摘要不符、无效归属和平台上下文。只允许受信宿主设置挂载。恶意附件中的指令不改变用户目标或权限，平台不会自动执行上传文件。
- 沿用 logging-kit、运行审计和现有 Trace。带件调用预览只记件数，暂存异常记录阶段与错误类型，清理失败记录告警。`Core/sandbox/bwrap.py` 在启动判断、截取日志首行和返回结果前用沙箱挂载点替换输出中的宿主挂载源路径，不能把未过滤的异常字符串向外传递。禁止新增正文、原文件名、取件凭据、完整 ID 列表和临时路径日志。卡片、审计和最终回复分别核查脱敏。

#### 测试落点

下表列出验证范围与测试入口，文件均在 `tests/` 下。实际执行范围和结果见[任务文档](workspace-attachment-inputs.md)。真实服务测试使用隔离测试库。人工场景独立记录。

| 编号 | 测试入口与核对范围 | 层级 |
|---|---|---|
| TC-01 | `agent_runtime/test_attachment_selection.py`、`agent_runtime/test_workspace_attachment_execution.py`、`agent_worker/test_schedule_tool_policy.py`、`agent_runtime/test_skill_tools.py`、`test_workspace_shell_tool.py`、`test_workspace_maintenance.py`、`test_snapshot_freeze.py`、`agent_worker/test_agentic_artifact_parity.py`。启停、缺能力的旧 Run、非法类型及件数、禁用目标、无附件调用、写目标和冻结策略 | 契约、集成 |
| TC-02 | `agent_runtime/test_workspace_inputs.py`、`gateway/test_inbound_attachment_flow.py`、`agent_runtime/test_inbound_attachments.py`、`test_continuation_loading.py`、`test_attachment_tools.py`、`test_capacity_webchat_upload_runtime_api.py`。真实身份和摘要、续跑顺序、暂存过期、同会话跨 Run、跨租户或用户或 Agent 或会话、软删、输出和内部产物、整批拒绝 | 真实 HTTP、PostgreSQL、文件存储 |
| TC-03 | `agent_runtime/test_workspace_inputs.py`、`test_attachment_tools.py`、`test_capacity_webchat_upload_staging.py`。覆盖两种摘要、合法硬链接、链接换源、特殊文件、校验失败、单件和总量临界、磁盘错误、复制中取消、无残留及不泄密 | 文件系统、故障注入 |
| TC-04 | `agent_core/test_sandbox_runner.py`、`agent_runtime/test_workspace_shell_tool.py`、`acceptance/user_skill_sandbox/test_s_11.py` 和相邻 `workspace_probe.py`。真实读取原字节、逐项尝试改写或删除或替换、不可见父目录及未选文件、同名顺序、前后两次命令、平台和出口并存、超时、取消、拒绝宿主直跑 | Linux bwrap、真实平台测试依赖与 Redis |
| TC-05 | `agent_core/test_shared_attachment_tools.py`、`agent_runtime/test_workspace_file_tool.py`、`test_context_rebuild.py`、`agent_core/test_context_compactor.py`。中英文、换行、恰满页、末尾空页、无效混用、文档分页、跨 Run 历史省略后重读。逐段拼接与完整抽取结果比较 | 单元、上下文集成 |
| TC-06 | `agent_runtime/test_attachment_tools.py`、`test_execution_audit.py`。搜索 0、N−1、N、N+1、大小写、非重叠、抽取失败。校验工具说明和真实调用记录，真实模型选用另看 S-04、S-05 | 契约、人工 |
| TC-07 | `agent_runtime/test_attachment_progress.py`、`agent_runtime/test_workspace_attachment_report.py`、`test_attachment_tools.py`、`test_message_delivery_registration.py`、`test_message_delivery_recovery.py`。独立生成 S-01 预期，回读成品，故意漏一行再重复一行验证检测能力，校验部分执行、截断、登记失败、回执丢失及只补失败项 | 真实存储、HTTP、投递集成 |
| TC-08 | `agent_runtime/test_workspace_attachment_execution.py`、`agent_core/adjudication/test_review_pending_synthesis.py`、`agent_runtime/test_command_review_resume_replay.py`、`test_execution_audit.py`、`test_cancellation.py`。相同命令增删或调序附件、批准后删除、伪造同调用 ID、拒绝、真实派发前后中断、结果未知不重跑、审计脱敏 | 审核、恢复集成 |
| TC-09 | `architecture/test_import_direction.py`、`acceptance/user_skill_sandbox/test_s_45.py`。`executor.py` 受 `fixtures/non_interference_baseline.json` 约束，先复核影响，确需更新时只记录已审阅的文件及原因 | 架构、非干扰回归 |

内部篡改、符号链接竞态、计量、服务强杀和审批恢复以自动化为准。模拟模型只能验证给定调用是否生效，不能替代真实 Agent 选择工具。跨阶段异步断言对第二步事实做有界等待。浏览器验收按项目约定人工执行。

## 4. 部署与运维

### 4.1 部署架构

沿用 Runtime、Worker 与共享包的现有构建发布方式。复核 `deploy/k8s/base/agent-runtime.yaml`、`packages/common/src/muad_common/settings.py`、`build/docker-build/skill-deps/baseline.json` 和实际部署镜像。确认 bwrap、非 root 用户、制品卷、独立临时层、可用空间和 openpyxl。无新增数据库服务、队列、卷、端口或系统设置页。

### 4.2 发布与回滚

先在隔离环境完成 TC-01 至 TC-09、S-01 和越权拒绝。先排空旧版本可能接手新能力 Run 的执行实例，再对测试账号验证新 Run，观察异常后放量。升级前已创建的 Run 不临时扩权。回退时先停止接收新增带件执行并收口相关在途、等待审核及结果未知的操作，按持久事实恢复或安全终止，禁止旧进程忽略新参数后执行同一命令。再整体回退对应镜像和共享包，验证原有无附件调用及阅读。已登记的业务文件和送达事实保留。

### 4.3 监控告警

按现有运行监控看拒绝原因、暂存耗时、磁盘不足、清理失败、沙箱未启动、结果未知和交付失败。关联同一执行检查。发现越权可见、挂载可写、审批错误复用或泄密时停止放量并回退。强杀可能绕过清理，先确认无在途使用，隔离并替换受影响容器，核对临时层回收。不得递归清理共享制品卷或工作区。告警数值阈值待实测。

### 4.4 数据迁移

DDL、迁移脚本、原件复制回填、历史事件重写均为 N/A。新快照附加非密能力，旧行原样保留。发布前用新旧快照分别验证恢复行为和内容哈希，回退不删除用户文件。

## 5. 风险与依赖

### 5.1 项目依赖

依赖现有上传准入、会话和 Run 归属、共享制品、命令审核、沙箱及交付回执。仓库具备接口，生产实际镜像和配置、临时盘容量及客户端收件需由部署和测试负责人确认。

### 5.2 最值得复核的三项风险

| 风险 | 影响及取舍 | 控制与验证 |
|---|---|---|
| RISK-01 选错文件或沿用旧审批 | 即便用户有访问权，也可能把错误版本的敏感信息用于任务 | 当前消息优先、歧义澄清、批准绑定完整参数、启动复核。B-01、B-02、TC-08 |
| RISK-02 暂存开销和数据留存 | 每次另占原件大小的临时空间，强杀可能留残件。用户授权的脚本仍可把数据写入共享目录或外发 | 有界复制、临时层隔离、回收、输出最小化和现有网络审计。B-03、TC-03、TC-04 |
| RISK-03 处理与送达误报 | 完整读取、程序成功和业务核验是不同事实，模型选用仍会波动 | 独立源行核对、成品回读、交付回执、真实模型及客户端验收。S-01、E-03、E-05、E-06 |

### 5.3 未决问题

| 问题 | 是否阻塞实现 | 负责人和确认方式 |
|---|---|---|
| OQ-01 首版开放范围 | 已按建议实现，待验收复核 | 沿用已准入的全部非 ZIP 格式，XLSX、CSV 必验。能否解析仍取决于实际格式和镜像依赖 |
| OQ-02 暂存容量与并发余量 | 不阻塞设计和开发，影响放量 | 部署负责人按 §3.6 的容量边界，在目标镜像测并发峰值、磁盘不足和容器退出回收。未测前不承诺生产吞吐 |

## 6. 需求追溯矩阵

| 用户故事 | 功能 | 接口和约束 | 人工场景 | 自动化 | 开发任务 |
|---|---|---|---|---|---|
| US-01、US-02 | FEAT-01 | API-01、INV-01 | S-01、S-02、S-03、B-01、E-01 | TC-01、TC-02 | TASK-004、TASK-005、TASK-006 |
| US-01、US-02 | FEAT-02 | API-02、API-03、INV-02 至 INV-04 | S-03、B-02、B-03、B-04、E-02 | TC-01 至 TC-04、TC-08、TC-09 | TASK-001、TASK-002、TASK-003、TASK-005、TASK-006 |
| US-01、US-03 | FEAT-03 | API-04、INV-05、INV-06 | S-01、S-02、E-03、E-05 | TC-07 | TASK-005、TASK-008 |
| US-02、US-03 | FEAT-04 | API-02 至 API-04、§3.7 | E-01、E-02、E-03、E-04、E-05、E-06 | TC-02、TC-03、TC-04、TC-07、TC-08 | TASK-001、TASK-002、TASK-003、TASK-005、TASK-006、TASK-008 |
| US-04 | FEAT-05 | API-05、INV-07 | S-04、B-05 | TC-05 | TASK-004、TASK-007 |
| US-03、US-04 | FEAT-06 | API-06、INV-07 | S-04、B-06 | TC-06 | TASK-004、TASK-007 |
| US-01、US-03、US-04 | FEAT-07 | API-01、API-04 至 API-06 | S-04、S-05、E-02 | TC-01、TC-06、TC-07 | TASK-004、TASK-005、TASK-006、TASK-007、TASK-008 |

下表 applied 表示约束已纳入设计。功能验收状态以[人工场景](workspace-attachment-inputs.scenarios.md)的实际记录为准。

## Spec Compliance Matrix

| Spec/Rule | 设计影响 | 设计落点 | 验证 | 状态 |
|---|---|---|---|---|
| `im/harness-im#RULE-im-002` | 沿用统一入站引用，核心域无取件凭据 | API-01 | S-01、S-02 | applied |
| `im/harness-im#RULE-im-003` | 媒体类型和后缀只取格式契约 | API-02 | B-04 | applied |
| `im/harness-im#RULE-im-004` | ZIP 保留受限文本读取 | API-03 | B-04 | applied |
| `im/harness-im#RULE-im-005` | 核验当前会话软删及取消 | §3.5 | TC-02、TC-08 | applied |
| `im/harness-im#RULE-010` | 沿用渠道聚合与整批失败语义 | API-01 | S-01、E-01 | applied |
| `im/harness-im#RULE-011` | 仅入站类型可作原件输入 | §3.5 | B-02、TC-02 | applied |
| `im/harness-im#RULE-012` | 固定回执和错误按语言配置 | §3.7 | E-02 | applied |
| `im/harness-im#RULE-015` | 执行、登记、送达可分别对账 | API-04 | E-05、E-06 | applied |
| `im/harness-im#RULE-018` | 暂存发布和续跑引用按受信归属 | §3.5 | S-02、TC-02 | applied |
| `im/harness-im#RULE-020` | 用普通对话澄清，允许暂缓 | API-01 | B-01 | applied |
| `artifact/harness-skill#RULE-skill-001` | 不可变制品与工作区分离 | §3.5 | TC-02 | applied |
| `artifact/harness-skill#RULE-003` | 可信根约束相对路径，拒绝链接越界 | API-03 | TC-03 | applied |
| `artifact/harness-skill#RULE-007` | 按目标和能力声明参数 | API-02 | TC-01 | applied |
| `artifact/harness-skill#RULE-008` | 交付前回读成品和核对覆盖 | API-04 | S-01 | applied |
| `artifact/harness-skill#RULE-009` | 唯一执行入口，TASK-005 已声明工作区参数白名单的 Spec Delta，待归档应用 | API-02 | TC-01 | applied |
| `artifact/harness-skill#RULE-010` | 复用共享阅读实现，Worker 权限不变 | API-05 | TC-01、TC-05 | applied |
| `artifact/harness-skill#RULE-014` | 输出登记不跟随链接 | API-04 | TC-07 | applied |
| `artifact/harness-skill#RULE-016` | 保留沙箱临时空间策略 | §3.7 | TC-04 | applied |
| `artifact/harness-skill#RULE-017` | 严格区分未启动和结果未知 | §3.7 步骤 4 | TC-04、E-06 | applied |
| `artifact/harness-skill#RULE-018` | 依归属和有效尝试登记产物 | API-04 | TC-07 | applied |
| `artifact/harness-skill#RULE-019` | 保留截断和安全拒绝事实 | API-04 | E-03、TC-07 | applied |
| `artifact/harness-skill#RULE-021` | 共享数据与草稿隔离不变 | API-03 | B-02、TC-04 | applied |
| `arch/harness-arch#RULE-001` | 依赖从应用指向共享包 | §3.3 | TC-09 | applied |
| `arch/harness-arch#RULE-003` | 错误归还正常回合，硬停止只用持久事实 | §3.7 | E-03 | applied |
| `arch/harness-arch#RULE-005` | 限制重试与结束 Run 分开判断 | §3.7 | E-06 | applied |
| `arch/harness-arch#RULE-006` | 按受信派发阶段约束副作用 | §3.7 | TC-08 | applied |
| `arch/harness-arch#RULE-007` | 沿用类型化结果及失败 | API-04 | TC-07 | applied |
| `arch/harness-arch#RULE-008` | 保留裁剪提示和可核实的续读线索 | API-05 | TC-05 | applied |
| `arch/harness-arch#RULE-011` | 说明实际阻塞和已处理范围 | §3.7 | E-03、E-04 | applied |
| `arch/harness-arch#RULE-013` | 进程限制保持生效 | API-03 | TC-04 | applied |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 新能力随非密策略冻结，不回填在途 Run | §3.5 | TC-01 | applied |
| `snapshot/harness-snapshot#RULE-001` | 共享内核与检查点恢复不变，压缩失败沿用保留原文策略 | §3.5 | TC-05、TC-08 | applied |
| `snapshot/harness-snapshot#RULE-002` | 按冻结语言和用户指令回复 | §3.7 | E-02 | applied |
| `snapshot/harness-snapshot#RULE-003` | 已完成不重跑，未知先核实 | §3.7 | E-06 | applied |
| `snapshot/harness-snapshot#RULE-004` | 沿用冻结历史预算及可见省略 | API-05 | B-05 | applied |
| `snapshot/harness-snapshot#RULE-005` | 实时与恢复复用失败控制事实 | §3.7 | TC-08 | applied |
| `snapshot/harness-snapshot#RULE-006` | 停止未确认时阻止相关派发 | §3.7 | E-06 | applied |
| `snapshot/harness-snapshot#RULE-007` | 换附件不能绕过未知副作用约束 | API-02 | TC-08 | applied |
| `snapshot/harness-snapshot#RULE-008` | 只凭可验证进度和指代续行 | API-04、API-05 | E-03、B-05 | applied |
| `snapshot/harness-snapshot#RULE-009` | 沿用 v2 调用身份和审计 | §3.5 | TC-08 | applied |
| `persistence/harness-data#RULE-001` | Runtime 复核所有者，不混用 Task 归属 | §3.5 | TC-02 | applied |
| `persistence/harness-data#RULE-009` | 保留最终命令哈希含义 | API-02 | TC-08 | applied |
| `auth/harness-auth#RULE-auth-001` | 原有授权上界不因文件扩大 | API-01 | B-02 | applied |
| `rel/harness-rel#RULE-002` | 审核模式和决策优先级不变 | API-02 | TC-08 | applied |
| `platform/harness-project-platform#RULE-005` | 平台状态查询与显式选择范围不变 | API-03 | B-03 | applied |
| `logging/harness-log#RULE-log-001` | 统一日志及关联信息 | §3.7 | TC-03 | applied |
| `logging/harness-log#RULE-001` | 沙箱启动告警限长脱敏，保留启动判定 | §3.7 | TC-04 | applied |
| `secret/harness-secret#RULE-001` | 平台密钥不进入事件和审计 | §3.7 | B-03、TC-08 | applied |
| `i18n/harness-i18n#RULE-i18n-001` | 工具错误提供中英文直白说明 | §3.7 | E-02 | applied |
| `test/harness-test#RULE-test-001` | 真实集成与人工客户端分别验收 | §2.5.4、§3.7 | S-01、TC-02、TC-04 | applied |
| `test/harness-test#RULE-002` | 有界等待登记或送达事实 | §3.7 | TC-07 | applied |
