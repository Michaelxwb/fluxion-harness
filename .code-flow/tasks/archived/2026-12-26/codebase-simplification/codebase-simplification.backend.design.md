---
{"design_template":"full","description":"全仓代码精简的计量、共享包、后端与测试设计","requirement":"codebase-simplification"}
---

# 全仓代码精简与公共包复用 · 后端与全仓设计

## 1. 文档控制

MOD-SIMPLIFY-01 · v0.4 · 2026-12-27 · C 版复核

依据 [PRD v0.3](codebase-simplification.prd.md)。本文负责计量、跨包契约、后端和服务夹具。[前端设计](codebase-simplification.frontend.design.md)负责 Console、WebChat 和浏览器配置。[人工场景](codebase-simplification.scenarios.md)由相应业务维护者执行。各服务维护者核签调用和数据归属，测试维护者核签前后对照，需求负责人复核收益和保留项。

## 2. 需求分析

### 2.1 目标

在权限、事务、恢复与业务行为正确的前提下，先兑现数据库 IO 下降和逐场景性能零回退，再衡量共享规则、维护复杂度和净减行数。已证实的存量缺陷独立修复和验收，等价重构只比较修复后相同输入的结果。整版仍对照最初工作区，逐项列明允许改变的缺陷行为及其成本。

### 2.2 收益边界

以 Agent Loop Performance 完整候选 C 的业务代码和最新测试为起点。冻结时工作区基于 `c51b7bd40b79`，含未提交改动。第一需求已独立提交至 `b69a5b2a5b89`，与冻结清单中的代码逐文件一致，见[提交核对](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.C-revision.json)。复核 2,765 个文件，共 779,282 行，其中生产 270,156 行、测试及验收 461,357 行、其余 47,769 行。50% 挑战目标需要可归属净减 389,641 行。按原口径实测 26 组相同函数体、67 个定义，额外跨度合计 307 行。

以[第一阶段报告](../../../../../.data/acceptance/agent-loop-performance/archived-test-reports/agent-loop-performance.comparison.md)中的 C 为独立复测起点。先校验在测业务树，再从干净种子重新采集 C，完成后用 D 与 C 双向对照。旧报告只用于发现问题，禁止把 A、B2 至 C 的收益计入本需求。 自动验收和真实硬件、人工渠道结论分列。

| 已做的局部试验 | 观测结果 | 不能推断的部分 |
|---|---|---|
| 前端 36 个测试文件加公共辅助 | 临时副本 32,915 → 32,429 行，前后各 451 例通过 | 当时隔离了根 conftest，仍须在项目环境复验 |
| 三域九份浏览器配置 | 内存投影 1,197 → 488 行，比较过 18 种入口与环境组合 | 未验证真实收集顺序与浏览器旅程 |
| 三份设置客户端 | 局部投影 268 → 110 行，四身份 × 两种连接归属 × 七种响应做过模拟对照 | 未含所有引用、包元数据及真实服务端统计 |

以上数字仅决定优先级。没有证据支持依靠等价重构达到整仓 50%。逐批核算，已证实的候选耗尽后据实报告缺口，不靠删除能力、断言或历史迁移补齐。

### 2.3 功能方案与字段约束

| 优先级 | 功能与用户 | 设计落点 |
|---|---|---|
| P0 | FEAT-01、FEAT-08 · US-03、US-04 | §3.1 两张清单，§3.7 计量、删除证明及回退验证贯穿各批 |
| P0 | FEAT-02 · US-01、US-03 | §3.3、§3.6 的工具预览、数值参数与会话报告 |
| P0 | FEAT-05 · US-04 | §3.6 服务、结构与解析测试，前端设计 §3.4 的编译及九入口 |
| P0 | FEAT-03、FEAT-04 · US-01～03 | §3.6 累计桶、Redis 种子、响应及设置客户端 |
| P0 | FEAT-06、FEAT-07 · US-01～04 | 前端 §3.4 修复权限、提示及错页，本文 §3.4 修复租约、提交与截断。§3.7 对照 Worker 工作区、Runtime 附件和 Console 导出，主路径降 IO |
| P1 | FEAT-06、FEAT-07 · US-01～04 | 前端局部交互复用，幂等、设置投影、调度和 IM 等价片段。无法证实等价或收益时保留原有职责 |

`revision` 只接收非布尔整型，`settings` 必须是字典，`tenant_id` 来自受信上下文。`available` 只认布尔假值，数值与字符串不互转。更多字段决策见 §3.6。没有新增用户输入、配置键或外部协议。

### 2.4 范围与边界

同一规则只有一个所有者。服务独有逻辑就地复用，跨服务纯规则放已有领域包。锁、授权、错误渲染、业务投影与资源回收留在原应用。实施依次为基线冻结、独立修复、共享基础规则、降 IO、指标与客户端、测试基础设施、界面及事务局部复用、清理和整版复验。每批独立验证和回退。

不做产品下线、库表迁移、统一宿主、全局缓存、重写 Agent 循环或修改平台设置默认值。仅将 M08、F05 合并受理校验、F07、F10、F11 草稿锁内复核、F12、F13 名单的用户租户复核及前端已列缺陷纳入独立修复。日历、标题、监控归类与新增跨服务执行代次协议另案处理。新发现的非等价行为先隔离和记录，禁止借抽取隐式改动。

### 2.5 验收条件

1. 对每个候选先冻结旧行为和测试，补反例，在同一基线上只应用本批差异。对齐成功、拒绝、异常、取消、未知、部分完成与重入。校验至少包含一次能让错误实现失败的反例。
2. 一个规则只有一份可达实现。迁完调用、测试、导出、安装依赖再删旧定义，同一变更交付。禁止兼容转发、双写、宽松类型、吞异常、未参数化 SQL、硬编码凭据和紧密循环内的网络调用。新增或重构函数单一职责且不超过 50 行。纯拆行没有收益。
3. 按 §3.7 逐项验收 NFR-07、NFR-08。Worker 带配额工作区端到端主路径必须降低单位成功 PG 逻辑块，其他受影响路径不升，吞吐、成功率与关键延迟无回退。全期可归属净减必须为正，50% 单独报告。P1 需要额外证明复用收益，任何一项证据不足均不得以减行数抵消。
4. 人工对照引用 S-01、S-05、S-06、E-03、E-04、B-01、B-04、B-05。机器才能可靠测量的时钟、锁、请求头、崩溃窗口和计数见 §3.7。前端交互见配套设计。

#### 验证环境

| 维度 | 前提和缺失处理 |
|---|---|
| 容量、硬件 | 依 `build/INTRANET-K8S-DEPLOY.md` §2.6 和 `build/nginx-entry.yaml` 复现副本数。Runtime 8、Worker 4，各单进程 8 槽，每 Pod 硬限 1 核、2 GiB，含子进程。资源上限以本需求为准。Console 2 副本各 2 进程，Gateway、启用的 Connector、Nginx 各 2 副本。核对就绪、HPA、进程与流量覆盖，滚动、扩缩容或单副本诊断均不用于正式结论。 |
| 服务、依赖 | 按 `build/PG-ENVIRONMENT.md`、`build/REDIS-ENVIRONMENT.md` 复现隔离 PG 15.5 同步提交及备库、Redis 6.2.20 Cluster 4 主 2 从。真实 HTTP、共享产物盘、相同迁移和数据种子。记录与生产的差异，缺少必要条件时性能未通过。验收前停开发服务并查残留 Worker，禁止共享开发库或对生产实例施压。 |
| 测试预算 | 各 TASK 只声明相关 unit、contract、integration 或组件测试。全量验收用 `make acceptance`，CI 独立跑 pytest、验收和组件。真实浏览器只按场景人工验证，未执行要标明 |

## 3. 技术设计

### 3.1 现状与边界

下文按应用名定位 `apps/<服务>/src/muad_<服务名>`，连字符对应下划线。Console 后端根目录为 `apps/console-platform/backend/src/muad_console_platform`。包名按 `packages/<包>/src` 下 Python 命名空间定位。表中 F 为原审计发现，G 为函数体组，T 为下文验证组合，同一改动只计一次。

#### 19 项发现与处置

| 编号 | 入口与证据 | 决策和核对方式 |
|---|---|---|
| F01 | Runtime `application/run_service.py` 的 `snapshot_policy` 与 `execution_defaults_of` | 审计时地区日历往返丢失。独立缺陷，实施前复现非默认地区，避免随精简改变时间结果 |
| F02 | 同文件消息持久化与 `application/channel_conversations.py` 的标题判断 | 纯暂存 ID 与直传附件检查不同。空文本标题另案，F10 不改标题，保留双语回放对照 |
| F03 | `e2e/playwright.*.config.ts` 三域九个入口 | P0，按域共享启动设置，保留入口和筛选，见前端设计 V2 |
| F04 | `tests/frontend` 的 esbuild、Node 辅助 | P0，只迁等价组，逐例比对，见前端设计 V1 |
| F05 | 三份 `infrastructure/platform_settings_client.py`、Connector `main.py`、Runtime `console_client.py` 的 `fetch_admission_materials` | P0，GET 与合并 POST 复用字段校验，后者的非法输入单独修复。G07、G08、G10、G22、G24 见 T3 |
| F06 | Console `application/model_credential_service.py` 与 `model_quota_service.py` | P1，只评估同表建锁、读回执和冲突，端点及指纹留在服务，T5 |
| F07 | Runtime、Worker `infrastructure/workspace_store.py`，Core `sandbox/workspace.py` | P0，先防迟到写入与误释放，再去掉 Worker 的重复读取。G06、G09、G11～G17 共用 T6，保留两个存储 |
| F08 | `tests/agent_runtime` 的 `_serve`、`tests/gateway/fakes.py`、四域 schema 比对 | P0，真实监听和领域预期保留，T4 |
| F09 | Runtime `run_service.py`、`context_settings.py`、`channel_uploads.py`、`channel_conversations.py` | P1，同次受理同修订多次解析可共享已校验值，保留分组错误和重取，T7 |
| F10 | Runtime `resolve_message_uploads` → `commit_inbound_attachments`（C 逐件调用 `load_owned_upload`） | P0，先验证提交未知不误删，再测有序读取与首错、清理竞争。新建、续跑均走 T7 |
| F11 | Worker `schedule_confirm.py` 的草稿行锁和 `scheduler/fire.py` 的 `write_fire` | P0，修复已加载实例掩盖并发确认、拒绝或易主。P1，预检与准入两条路径复查租约，不能丢失反转分支，T8 |
| F12 | Console `infrastructure/repositories/execution_export_repository.py` | P0，先修复来源事件静默截断，再对照空集合读取。保留根与子查询差异，不扩展格式，T9 |
| F13 | Skill 与 MCP 的 `SelectedUserTable.tsx` | P0，修复管理权限、写入反馈和服务端用户租户校验。P1，仅共享等价交互，见前端设计 V3 |
| F14 | WebChat `backgroundState.ts`、`taskCenterState.ts`、`TaskArtifactList.tsx` | P0，修复错页和重试。P1，复用分页计算与下载呈现，见前端设计 V4 |
| F15 | Gateway `application/inbound.py` 的 `_dispatch` → `_dispatch_sender` | P1，保持绑定分支和 G27 差异，核对入站到回执，T10 |
| F16 | G01、G02、G05，另有 Agent Core `agent/recovery.py` 与 `agent/termination.py` | 三组以外，在 termination 共用注册失败、引用和所需件数解析，供恢复与检查点按原语义取用。Runtime 两处复用 `MemoryCandidateRow.as_record`，Worker 两处复用 `worker/executor.py` 的 `platform_summary`。工具诊断另有限长和脱敏，Core 摘要对空值和映射的处理不同，分别保留，T1 |
| F17 | Worker `api/schedules.py`、`schedule_read.py`、`agentic/run.py`、`delivery/service.py`，Connector 企微适配器，Runtime 执行器与模型控制存储 | 原八项中四项已由第一需求移除，仅回归现有入口。剩余四项核查实际引用与部署，见 T11 |
| F18 | `pages/PlaceholderPage.tsx` 与样式契约 | 先迁等价断言再判定可删性，见前端设计 V5 |
| F19 | `tests/agent_core/test_skill_package.py` 与 `tests/sdk/test_skill_package.py` | 只合并输入、预期和类身份均相同的解析用例，T4 |

#### 28 组函数体复核

审计按生产 Python 函数去掉开头文档字符串后的语法树分组，函数体跨度至少 4 行、序列化语法树至少 200 字符，且跨至少两个 `apps/<服务>` 或 `packages/<包>` 目录。按路径前两段判定归属，同服务多文件不单独成组。基线清单实测 67 个定义，额外 41 份。以下 G01～G28 保留原审计编号，导出的组按文件顺序重新编号，可用路径与限定名对应。G19 与 G27 仍要核对语义，均已不属于同形组。该方法忽略签名和作用域。实施时还须核默认参数、闭包、装饰器、全局枚举、调用层、异常、读写及清理。反向从同一协议、表、指标、字段和端点补查不同写法，如整数参数与种子拆分。

| 组 | 函数与调用侧 | 去向或保留理由 | 验证 |
|---|---|---|---|
| G01 | `preview_head_tail` · Runtime 附件、Worker agentic 产物 | 共享 `agent-core/tools/result_budget.py`，脱敏预览另行维护 | T1 |
| G02 | `_float_param`、`_int_param` · Runtime `executor.py`、Worker `agentic/run.py` | 两函数放到 Core 现有 `model/provider.py` 的请求参数边界。主请求的 temperature、max_tokens 和 Worker 摘要 max_tokens 同迁，`ModelBudget` 仍只管预算 | T1 |
| G03 | `resolve_definition` · Runtime `executor.py`、Worker `agentic/tools.py` | 两处原闭包均把 `ToolRegistry.get` 的 `ToolNotFoundError` 映射为空。现直接向审核策略传 `ToolRegistry.find`，按原名查已有映射。严格 get、供应商名称映射与审核决策不变 | T1 |
| G04 | `aclose` · RunService、Worker 服务 | 各自取消和等待本实例后台任务，保留 | T6 |
| G05 | `_failed_platform_keys` · Runtime `skill_tools.py`、Worker `agentic/workspace.py` | 共享 `platform-sdk/skill_access.py`，提示及处置仍归宿主 | T1 |
| G06 | Runtime `skill_tools._release_execution_workspace`、Worker `executor._finish_workspace` | 保留各自入口，另查 `agentic_skills._release`。正常和异常释放均带原持有凭据，告警不覆盖主结果 | T6 |
| G07 | `error_code_from_payload` · Runtime Console 客户端、Worker 设置、Gateway 封套 | 共享内层优先解析 | T3 |
| G08 | `_decode`、`decode_json` · 八处 HTTP 响应 | 只合并已读取、解码失败原本返回空值的实现。流、解析异常和状态映射保留在调用端 | T3 |
| G09 | `database_now` · 两份 `infrastructure/db_clock.py` | 保留现有会话、锁后 PG 语句时间及空值错误，禁止把 ORM 带进纯规则包 | T6、T8 |
| G10 | `fetch_snapshot` · Runtime、Worker | 与 Gateway 近似实现一并迁入 `api-kit` | T3 |
| G11 | `_uuid` · 两份工作区存储 | 保留类型转换与异常，跟随存储边界 | T6 |
| G12 | `_validate_acquire` | 先比较执行归属互斥和参数拒绝顺序 | T6 |
| G13 | `_workspace_usage_query` | 带配额获取复用锁定行，独立用量读取按实际调用保留，确认无引用才删冗余查询 | T6 |
| G14 | `_user_usage_query` | 保留租户和用户聚合口径，不能与 G13 互换 | T6 |
| G15 | `finish_lease` | 用量和释放同事务，分别保护同执行续租及不同执行的扫描乱序 | T6 |
| G16 | `release` | 只释放仍属于本次获取的租约，迟到或重复释放不得改新行 | T6 |
| G17 | `record_usage` | 收口到带本次凭据的结算，移除无持权校验的写入旁路。清理仍归 Worker | T6 |
| G18 | `_bound_suffix` · api-kit 和 Worker | 沿用 api-kit 现有边界，在该包预计算后缀并复用 `record_duration` | T2 |
| G19 | `record_latency` · Runtime、Worker | 两端校验已不同。沿用 Runtime 对负值和非有限值的拒计及诊断，Worker 保留原转换和下限处理。计数和分桶共用 | T2 |
| G20 | `get_session` · Worker、Console | 保留服务自己的引擎、会话工厂和事件循环 | T6 |
| G21 | `dispose_engine` | 由创建方关闭和清缓存，保留 | T6 |
| G22 | `__init__` · Worker、Gateway 设置客户端 | 与 G10 同迁，显式调用身份，区分借入池和自建池 | T3 |
| G23 | `__init__` · 任务容量、Gateway Worker 客户端及产物解析器 | 端点、超时、协议各异，保留独立实现 | T3 |
| G24 | `_error_code` 等 · Console 五处及 SDK egress | 仅共享已解码载荷的顶层提取，保留 SDK 解码异常 | T3 |
| G25 | `_drain` · Connector probe 与 Gateway 三个渠道 | 保留协议所需空异步迭代器，复用无可见收益 | T10 |
| G26 | `_text` · Connector 出站、Gateway 入站、im-core | 由 `im-core` 的 `streams.stream_text` 统一解码，None 映射空串、bytes 按 UTF-8 严格解码、其他值转字符串。核对异常及 Gateway 独立安装 | T10 |
| G27 | `_is_command` · Connector 与 Gateway | 保留不同命令集合和调度含义，见 B-01 | T10 |
| G28 | `fixed` · Gateway 进度与 API 固定文案 | 由 api-kit 的 `FixedActivityMessages` 统一已加载模板查找与格式化，语言、缓存、缺项失败和进度模板各自保留 | T10 |

**C 版核对**

[跨需求路径核对](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.C-overlap.csv)将第一需求提交实际改动且仍在 C 计量范围的文件，与精简任务声明的路径取交集。复核时命中 200 个文件，其中生产 51、测试 147、其余 2。包含测试通配范围。用于检查遗漏，实际修改与净减按最终逐文件差异计算。

[实际交集与初查对照](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.CD-overlap.csv)以第一需求的独立提交与本期 D 逐文件相交。双方实际都改了 118 个文件，其中 106 个在初查清单内，另有 8 个生产文件和 4 个测试文件随实施补入。初查的另 94 个文件未在本期改动。下表单列补入部分，原清单保留当时口径。

| 本期 TASK | 清单外的实际交集 | 本次变更与复核 |
|---|---|---|
| 010、011 | Worker 的 result_repair、agentic/model | 修复流程改从 Core 引用同一预览函数，模型工厂显式规定调用参数。保留回传与准入 |
| 019 | Gateway metrics、容量驱动 worker_load | 设置拉取指标的名字从 api-kit 引用。负载驱动用共用 GET 客户端，保留 Worker 调用身份 |
| 031 | Worker 的 api/tasks、schedule_confirm、schedule_lifecycle | 复用命令预检和同键核实，确认时持锁刷新草稿状态，恢复仍须复查版本与准入 |
| 032 | test_connector_primitives、test_redis_degradation、test_inbound_publisher | 拆分回执与失败断言，新增严格解码用例。保留未知结果不重发、断连与重试验证 |
| 033、034 | Core 的 agent/failure、Runtime 的 execution_checkpoint | 复用失败证据、注册失败及产物引用解析。保留恢复时的重放校验与执行权检查 |

| 上一需求 TASK | C 版已具备的行为 | 本需求 TASK 与改动边界 |
|---|---|---|
| 001–005、030、048 | 区分监控库、业务窗、实际到达与排空 | 001、002、036 复用采集，重新冻结 C。增补真实工作区全链路、连接到期和外部协议对照 |
| 006–010、019–029 | 工具身份、整组提交、回执核实、取消及恢复 | 006、010–012、033、034 收敛预览、模型参数、失败识别及查找。外置失败整轮内联，保留执行权与重放校验 |
| 011–018、028 | 领取与停机、回传、跳过已锁计划、锁后授租 | 003、013 保护工作区租约后减少重读。031 单独验证 Fire 的锁后复查，不合并两类持有权 |
| 026、038 | 受理写入上限、上传登记前确认落盘 | 004、014 保护新建及续跑的提交未知，再批量核属。007、019、030 核同一次受理的设置修订和调用身份 |
| 031–037、039、045–047 | 有序交付、未知结果、可见后标读、分池预算、渠道生命周期 | 007、018–020、032、036 保持现有绑定、游标和投递键，分开验证控制池和外部 BFF。见 B-05 |
| 040–044 | 任务中心可信分页、徽标、产物版本、会话选择与历史权限 | 009、027、028 只处理错页、重试及下载反馈。保留首次加载请求数与核属边界，见 V4、B-02 |

- T3、T10 使用 [BFF 指南](../../../../../docs/operations/bff-agent-integration.md)核对两个构建。公开 handler、路由、断言、业务码、消息幂等与水位保持不变。已授权入口列表可早于快照就绪，测试等会话列表实际可读。普通文本增量与独立完成消息单独验证。
- 控制池与服务端同时到期的本机 TCP 实验出现读取失败。T3 在现有内部控制连接预算处提前回收，先复测短间隔、边界与超期，保留配额、代理、读超时、错误映射和单次业务提交。模型、MCP 与外部出站维持各自契约。跟踪实际连接数，新增连接成本纳入全链路。
- T8 围绕现有 Fire 预检及锁后重查、有效租约和唤醒执行。复核每日配额聚合在冷热统计、同用户或不同用户时的扫描成本，禁止用锁外结果替代受理裁决。
- 每批核对本批改动及 C 版触及的超长函数，按所有者拆分，保留锁范围、日志、指标、取消及清理。测试中也按职责组织公共前置和断言。

### 3.2 方案选型

| 决策 | 放弃的方案及理由 | 可逆性 |
|---|---|---|
| 依现有领域包共享纯计算，边界差异由调用方表达 | 全仓 `utils`、按服务名分支或继承通用客户端会隐藏授权和资源归属 | 包和直接消费者一起回退 |
| 先旧行为对照，再原子替换 | 在线新旧双跑会重复写入、发送和计数，无法独立解释差异 | 仅在隔离副本对照，生产单路径 |
| 服务内复用已锁行和 RETURNING，跨宿主共享最小契约与测试矩阵 | 跨服务仓储会耦合 ORM、会话、锁序和清理，难以核查旧持有者与越租户问题 | 保留本地事务，一次回退相关生产者和消费者 |
| 用现有 Python、FastAPI、SQLAlchemy、httpx 和 pytest | 不加运行框架、度量平台或新微服务 | 无新运行设施 |

### 3.3 架构与依赖

- Runtime 和 Worker 在原工具预算、模型组装点直接导入 `muad_agent_core`。平台会话纯判断直接导入 `muad_platform_sdk.skill_access`。`agent-core` 无需知道宿主类型。
- 平台设置的读侧快照与读取协议归 `muad_contracts`，HTTP 实现、封套和指标归 `muad_api`。`api-kit/pyproject.toml` 需直接声明仓内已有 `httpx`、`muad-contracts`。`contracts` 无应用和 `api-kit` 反向依赖。`platform-sdk` 已依赖 `muad-api`，不得反向导入。Console 管理快照还含操作人和更新时间，保留自己的类型。
- 普通 Redis 文本拆分归 `muad_common.redis_client`。渠道公用解析只进入 `muad_im_core`。当前 Gateway 的包声明未直接列 `muad-im-core`，若动此边界，同批补齐。Runtime 直接使用 httpx 的路径也核对直接声明。同步检查根工作区依赖、`uv.lock`、包公开导出、镜像安装清单和启动探针。
- 外部依赖沿用现有内部 HTTP 控制池、PostgreSQL 会话、Redis 客户端、产物存储与 IM 通道。超时由原客户端、共享池与调度设置所有者决定，不增加重试层。Gateway web 不接数据库，渠道 SDK 留在 Connector 适配器。四个逻辑业务部署单元保持不变。

### 3.4 模型、不变量与并发

| 不变量 | 唯一事实源、状态变化与守卫 | 违反时的动作 | 验证 |
|---|---|---|---|
| INV-01 | 冻结的执行设置和工具结果决定模型请求。实时、恢复均按相同调用身份与消费水位组装 | 摘要失败保留原历史，批量失败整轮内联，须有 warning 与失败指标。取消原样传播，未核实操作不重做 | T1、T7、S-01 |
| INV-02 | 租户、用户、入口、Agent、服务身份和授权由各 Owner 复核。默认账号存在性按租户计数 | 允许 Connector 按原规则暂存。未获权时业务侧不得取件、建立引用或执行。拒绝后不泄露其他租户事实。发现密钥泄漏立即停止该批 | T3、T5、T7、T10、V3、E-03、B-03 |
| INV-03 | 计量依赖调用侧及原始样本，连接由创建者持有。共享函数无跨请求可变状态 | 错标、重复计数、池泄漏或误关均回退 | T2、T3 |
| INV-04 | 幂等身份由租户、端点和键决定，按端点核对首次提交的回执类型 | 相同指纹按回执定位，异指纹拒绝，事务失败不留孤立回执 | T5、T7 |
| INV-05 | Schedule、Fire、Execution、工作区与租约由 PG 决定。提交前仍须是有效持有者 | 撤权、取消、过期或版本变化按原路径拒绝或重新认领，旧执行者不得覆盖新用量或释放新租约 | T6、T8、S-06 |
| INV-06 | 业务终态、不可变产物和逐目标交付分别对账 | 未知不自动重发，部分成功保留明细，禁止因投递重跑业务 | T1、T7、T9、T10、B-04 |
| INV-07 | 原用例、输入矩阵、真实边界和部署入口构成覆盖基准 | 断言缺失、新跳过、场景漂移或无法解释的差异阻止合并 | T4、T11、V1、V2 |

#### P0 修复与降 IO 边界

**F07 工作区获取、续租和结算**

同一执行续租沿用租约 ID，见 `test_workspace_lifecycle_transactions.py`。两端 `finish_lease` 当前只凭工作区 ID 写用量、租约 ID 释放。Worker `executor.py`、`agentic_skills.py` 能重复使用同一 Task ID，另有不同执行共享目录。前者要区分两次授租，后者要区分两次目录扫描。

| 步骤 | 存储内的判定和写入 | 退出与代价 |
|---|---|---|
| 锁定工作区 | 将 INSERT DO NOTHING、整行锁读、touch 合成一条 UPSERT。按未删除的租户、用户、Agent 唯一键冲突时仅更新 ACTIVE 行的访问和修改时间，RETURNING 只取 ID、字节数、文件数和工作区比较值 | 保持工作区写锁至本事务结束。未返回行时仅在该异常分支按原租户、用户、Agent 和未删除条件窄读状态，保留 `WorkspaceDeleting` 的当前状态和缺行的 `WorkspaceUnavailable`，不得激活正在清理的目录 |
| 授租 | 工作区锁到手后另发租约 UPSERT，复用未删除的工作区、执行 ID 唯一键，返回 ID、执行身份、到期和租约比较值。到期按本条语句的 PG 时间加租期，保留原 Run、Task 绑定写入 | 统一工作区 → 租约锁序，避免把等工作区锁的时间扣进租期。两个比较值分别用对应行的 `update_time`，首次显式用 PG 时间，更新取 PG 时间与旧值加一微秒的较大者，防同刻及回拨 |
| 配额与准备 | 从已锁工作区读大小和件数，正常配额再查本租户内用户聚合。豁免跳过聚合，保留告警。获取与配额一个事务，提交成功才准备目录 | 拒绝整笔回滚，续租失败不破坏上一代。准备、建目录失败或取消，仅按本次凭据清理。保留草稿准备锁及等待准备线程收尾的语义 |
| 首次结算 | 锁外扫描，复用当前用量 SELECT 锁住有效工作区。版本相同，按工作区、租约 ID、执行 ID、租约比较值、未删除、锁后仍未过期做条件释放。命中才在同事务写变化的用量并推进工作区比较值 | 释放未命中不写用量。用量相同零工作区 UPDATE，不查其他执行。写失败连同释放回滚。单独释放或扫描失败只做带原租约凭据的条件释放，不按工作区比较值拦截其他执行释放自己的租约 |
| 版本冲突 | 丢弃扫描值。仅当本次租约仍有效，在工作区锁内用带上述租约 EXISTS 条件的 UPDATE RETURNING 推进工作区比较值，取得独立的新值后提交。锁外重扫一次，再走相同结算守卫 | 不得直接借用别人取得的比较值。再次冲突则不回写，按本次凭据释放并告警。失权、过期或工作区已删除均不改新行，不返回未采纳用量。清理仍由 Worker 按租约及目录 TTL 判定 |

**选型依据**　`migrations/versions/0037_skill_sandbox_schema.py` 已有 `uq_workspace_tenant_user_agent` 和 `uq_workspace_lease_workspace_execution`。两端 ORM 离线编译的冲突键、未删除条件和两条写入投影一致。工作区更新时间取执行更新时的 PG 时钟，授租取下一条语句的 `statement_timestamp()`。不把两次写入并成一条，避免语句起点早于取锁。T6 用独立会话验证并发创建、清理者持锁、配额回滚和同执行续租，确认精度、锁冲突和实际行数。

**反例**　A 持版本 1，B 获取版本 2。若 A 在冲突后直接带版本 2 重扫，B 先以相同用量结算而不改版本，A 仍能写入旧值。冲突时只给 A 新版本 3，B 的旧扫描也必须重新核实。T6 交换先后顺序，另测同执行续租、冲突时续租、重扫被抢占、扫描失败、目录清理和事务回滚。单次扫描只反映目录观测值，无法保证外部文件系统与 PG 的原子快照，不跨扫描持锁。

**接口与迁移**　Core `WorkspaceLeaseRecord` 携带两个比较值，`WorkspaceLease` 保留这份不可变记录。`WorkspaceMetadataStore` 直接声明 `acquire_with_quota`、`finish_lease(record, usage, *, allow_rescan)`、`release(record)`，结算成功返回已采纳的用量，未采纳返回 `None`，仅首次可重扫冲突返回带新工作区比较值的记录。Core 仅首轮置 `allow_rescan=True`。若需重扫，末次冲突直接条件释放，不再推进版本。两端保留本地 ORM 和事务。移除 `getattr` 和按 ID 写入、释放的旁路，扫描开关沿用装配配额的语义，单次豁免不改变扫描开关。

同步核对 Runtime `workspace_shell.py`、`skill_tools.py`、`draft_test_workspace.py`，Worker `assembly.py`、两个 Skill 入口，Core `workspace_shell.py`、两条 `_release_quietly` 和全部假存储。验收中单独刷新再释放的五处改走 `finish`，直接写用量的测试用夹具预置。核对 `sandbox/__init__.py` 和仓外导出，删除已无职责的分离用量写口，不保留绕过校验的适配。

**F10 新建和恢复的附件事务**

新建与 `_persist_human_resume` 都会在提交异常时清理 `staged_written`。当前提交成功但确认丢失时清单仍在，第二次取消还可能中断对提交的等待。沿用 `run_service.py` 和 `attachments/inbound.py`，按以下时序划分唯一清理责任。

1. **查重与读取。** 沿用受理键（未显式指定时为消息 ID）、原端点、指纹和现有加锁点。新建由现有查重及唯一约束裁决，续跑保留 `lock_identity` 后复查。受理入口已命中重放或无暂存件时不查上传，续跑锁内才发现胜者则停止发布。保留空消息、重复、数量门禁的先后，在原核属点传入有序 ID 数组及主体参数。递归查询以首行的 PG 语句时间为共同检查时刻，每步只按租户、未软删和指定 ID 读取一件。前一件的用户、入口、有效期全部通过才查下一件。违规件本身必须留在结果中，应用按原序先判越权再判过期，结果变短且此前均合法才报缺失。指纹排序不改变发布顺序。
2. **提交前。** `os.link` 成功立即登记本批键，逐件 flush。批内失败由发布函数删除本批新链，批成功后外层只接管本次暂存发布所得的 `PersistedAttachment`。直投引用、历史件、冲突目标和暂存源均不在可删集合。提交前明确失败按原事务回滚，唯一键落败查原胜者，禁止删除胜者文件。
3. **发起提交。** 无暂存发布物沿用原提交。有发布物时先复制本次提交身份、主体、Run、会话、首序号和本批产物 ID 与存储键，再将清理责任一次性交给受保护的提交任务。外层即使多次取消也只 shield 同一任务直至结束，取回结果后传播原取消，不能并发复用或提前关闭该 session。正常提交沿用原唤醒和执行入口，零新增查询。
4. **确认丢失。** 仅在提交异常且去向不明时，结束原会话的失败事务，用新短会话按 `RunSubmissionService.find_replay_in` 核租户、端点、键、指纹，再核提交 ID、主体、Run、会话与首序号。沿用 `attachments/commit_verification.py` 的独立核实方式，不能直接以仅查 ID 的 `absent` 证明回滚。一次集合查询核对本批全部 ID 与键、归属、非删除及 `task_id IS NULL`。同一 Run 的历史附件不能代替本批。空查、部分命中、身份冲突、核实失败都不能证明回滚。保留文件并脱敏告警，沿用非终局的 `COMMON_INTERNAL_ERROR`，禁止误记为持久拒绝、补发或重启执行。仅有明确未提交证据时才清本批。
5. **核实已提交。** 用新会话中核实的值构造原回执，保留 `resumed`、执行状态、`first_seq` 和提交后的唤醒。普通事件从原起点跟随，澄清回复只读本次 `_submission_events` 且保持等待。不能无条件用固定 `resumed=False` 的 `_replay_start`。不重启已受理执行，尚未启动的 CREATED 交现有恢复流程。T7 验证丢确认后无人重试也能推进，原键重放不重复消息、计数或启动。

**清理竞争**　分别注入 `channel_retention.cleanup_staging_uploads` 与 `channel_uploads.cleanup_expired_staging`。软删先可见为 `COMMON_NOT_FOUND`，读后核验源已失为 `UPLOAD_EXPIRED`，校验不符或目标冲突为 `COMMON_CONFLICT`，校验后硬链接其他 I/O 故障为 `COMMON_INTERNAL_ERROR`。混合越权、过期、缺失时对照原首错和引用，保留活跃引用与宽限保护。对照直接集合、先取首件、按序停止和独立取时后，选择由同一语句传递检查时刻。20 件首项缺失时，直接集合读取访问 59 块，按序停止与 C 均为 2 块。逐件 flush 仍单独执行。

**F12 导出完整性和空查询**

1. `ExecutionExportRepository.task_bundle` 读到来源 Run 时，保留 `_TASK_SOURCE_EVENT_SQL` 的租户、Run、软删、事件类型和关联筛选，按原序取 `max_events + 1`。成功且越界时先用原长度调用 `_record_truncation(truncation, "events", max_events, None, observed)`，再裁回上限。复用 `omitted_events_lower_bound`，无需 COUNT。读取失败保留局部告警。
2. `execution_export_view._timeline` 的 TASK 主时间线仅含根任务事件。来源事件属补充证据，`_fit_and_render` 与 `_finalize_report` 继续按 `task_events` 计算主总数和遗漏。主事件 2 条全保留、来源 3 条上限 2 时，`X-Export-Event-Count`、`X-Export-Total-Events`、`X-Export-Omitted-Events` 应分别反映 2、2、0，来源遗漏至少 1。整包 `X-Export-Truncated` 为真、`X-Export-Complete` 为假。主线再裁至 1 条时主遗漏为 1，计数失败时保留未知。T9 比对 JSON、ZIP 内的报告、摘要、事件 CSV 和对应响应头。
3. RUN 与 TASK 在原只读 REPEATABLE READ 快照内，只有父段成功、未截断且确知无对应行才跳过子查询。TASK 树先排除根，子任务为空省 `_TASK_EVENT_SQL`。操作为空省 `_CONTROL_OUTBOX_SQL`。各保留 `ExportSection(status="ok", rows=())`，每项省一次 `_read` 及保存点。父段失败、截断、无法解析 ID 不推断为空。RUN 的 `_ARTIFACT_SQL` 仍可能按 Run 命中，TASK 自有审计、消息与产物不依赖来源 Run，均照常读。

离线用现有截断函数和渲染器对照两种格式各四组输入，恰好达限、来源超限、主线再裁、主总数未知的计数与完整标志符合上述预期。该探针手工传入截断信息，仓储取数、HTTP 头和实际 SQL 留给 T9。

#### P1 的局部复用边界

| 入口 | 可复用的最小部分 | 跨等待或跨事务必须证实的事实 |
|---|---|---|
| F06 | 同一 Console 仓储的 `ModelCreateReceipt` 持有当前租户、端点、键和既有指纹。加锁查重、写 ID 时传入调用方的同一 session，仓储不提交 | 保持原锁键派生与 `pg_advisory_xact_lock`，锁后过滤软删，部分唯一索引兜底。业务写、回执、审计同事务。凭据和配额回执只存 ID，重放回读当前资源，核对后续修改与软删。禁止承诺还原第一次的资源快照。各端点投影独立 |
| F09 | 同一次受理、同一修订复用 `parse_platform_settings` 完整结果，分别生成执行默认、学习、语言和上传投影 | 修订倒退退出事务重取，恢复使用冻结值。`ExecutionDefaults.learning` 缺完整字段，不能反向组装 `frozen_learning_payload`。核对非默认学习开关、检索数、字段全集、错误优先级与快照哈希。仅计 CPU 收益 |
| F11 | 确认预检后，`_locked_draft` 在原行锁查询上用 `populate_existing` 覆盖会话缓存中的旧草稿 | 按数据库中的归属、状态、有效期重新判断。同键沿原回执重放，不同键并发仅一个可新建计划、版本和回执并触发一次唤醒。已拒绝返回 409，易主返回 404。回执写入失败须整笔回滚 |
| F11 | 保留 `write_fire` 两条权威查询原分支。九组对照中合并判定未减少 SQL，函数仍超长。Worker 共用命令预检和动作指纹，远端取消无端口或无目标时省去回执取时 | 锁外预检后锁内核版本、下次时间、token、数据库时钟及取消。预拒后转允许仍返回 `PRECHECK_RACED_ALLOW` 并按原条件认领。无 FIRE 或准入失败保留锁后取时。保持 operation → Schedule → Fire → 任务树 → 事件和发件锁序、唯一触发及同事务进度 |
| F13 | Skill `list_with_users` 与 MCP `list_grants` 先修复本租户授权关联到其他租户用户时可读取其信息的问题。授权与用户都按受信租户、软删条件过滤，行与总数同条件，分页前过滤。再对照名单 DTO 选取字段 | 隔离库构造错配和软删关系，对照全部用户、只读、末页、宽元数据和写后刷新。修复不改历史数据、单关系写入或资源页按授权记录计数的含义。禁止隐式补查。确认授权变更不影响产物页时才省去无关刷新，核对下游逻辑块与请求数，见 V3 |
| F15 | 无载荷和回复设置在前，`/bind` 单独处理。之后由 `_dispatch_sender` 解析身份并分派新会话、停止、技能和普通消息。停止命令核实时失权仍回执，普通消息仅保留占位 | Connector 先按 route 登记和物化媒体，Gateway 确认授权后业务侧才可取件。未绑定或撤权没有新 Run 和业务引用，验证暂存清理与拒绝回执。保留单条回复会话、上下文复原、占位和解析失败重试，互斥分支不计请求节省 |

### 3.5 数据设计

工作区比较值仅在两宿主本次执行的内存句柄中传递，复用现有时间列，不写入 Run 或 Task 快照。表结构、索引、持久事件、快照字段和 Redis 键不变。ER 变更图和新增数据容量估算均为 N/A，沿用现有模型和生命周期。数据演进、回填和双版本读写为 N/A，候选版本须能直接读取基线生成的快照、回执、租约与产物，回退后基线同样能读取候选写入。以相同脱敏种子独立恢复两份数据库和产物目录验证，避免共用队列。

### 3.6 函数与调用契约

以下是拟迁入的内部接口，原有 HTTP、命令和模型可见载荷保持不变。只使用已有类型及精确的 JSON 值类型，外部未校验输入先按 `object` 收窄。

| 接口 | 输入与输出 | 保护的边界 |
|---|---|---|
| `preview_head_tail(text, *, head_bytes, tail_bytes) -> str` | UTF-8 字节切片，恰好容纳则原文返回，零尾长为空。省略量按实际解码保留的两段重新编码后扣减 | 负长度抛原 ValueError。固定换行和省略标记，保留重叠、中文、表情边界。`outcome.bounded_preview` 的脱敏规则不进入此函数 |
| `float_param`、`int_param` | 读取 `Mapping[str, object]` 的指定键。前者接受整数或浮点转浮点，后者仅收整数 | 两者拒绝布尔、缺键与数值字符串，返回 `None`，不做额外取整、钳制或默认值替换 |
| `failed_platform_keys(report) -> tuple[str, ...]` | 输入为可空的 `Mapping[str, object]`。`PlatformSessionReport.payload` 的 platforms 列表中，仅对映射项且 `available is False` 取非空字符串 key，首次出现顺序去重 | 空或坏结构沿用空结果或跳过该项。零、缺失与未知不得当作明确失败。保留分平台声明范围、错误分类及脱敏 |
| `record_duration(name, value, labels)` | 复用已有累计桶、总和与次数。仅预计算固定边界的不可变后缀，沿用 inc_counter | 负值、非有限值及标签分别按宿主既有规则处理，微秒、毫秒、秒命名及零样本渲染逐项核验 |
| `split_cluster_seeds(raw) -> list[str]` | 可空字符串按逗号切分、逐项去空白、滤空、保序，暂不去重 | `parse_cluster_seeds(url, seeds)` 继续负责地址校验、主节点优先和去重。不动单机与集群连接模式 |

**调用点与测试迁移**

- G01 直接导入 `tools/result_budget.py`。Runtime 的 `attachments/tool_results.py`、`executor.py`、`skill_tools.py`、`async_tools/local_skill_wait.py`，Worker 的 `agentic/artifacts.py` 与 `worker/service.py` 一起替换。移除旧定义与转出，预览测试从公共包导入，宿主测试对照实时、恢复、内联和外置消息。
- G18、G19 只删除 Worker 中与 api-kit 相同的计数副本。两端各自验证时长，独立固定桶清单。保留 Runtime 的 db_timing 和 main 注入异常测试、独立注册表、零样本与多进程聚合。
- Redis 共用拆分覆盖五个服务的 `main.py`（Runtime 三处）、Runtime `notification_publisher.py`、`event_tail_hub.py`、`model_capacity_service.py`，Console `api/deps.py`、`model_control_drain_reader.py` 和平台 SDK 的 `configured_egress.py`、`skill_access.py`。两端模型控制缓存键仍用原始 seeds 文本和当前事件循环，创建客户端时才切分。单机限流池归创建它的 Redis 客户端管理，退出时回收当前循环自建的连接，借入连接和会话恢复原有归属。装配失败按逆序回收，见[连接对照](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.017-redis.json)。同步调整 Console 的连接夹具，保留独立样例。渠道清单、路由字段不参与替换。

**G01 与 M08 的职责分离**　两端预览在含中文、表情、空串与负预算的 1,620 组离线输入中，结果和异常一致，可以直接共用。Worker `TaskArtifactRoundWriter` 逐项外置，模拟三件中第一件成功、第二件失败时发出两次请求，整轮回退内联，出现一次告警，未见失败指标增量，模拟上游错误值进入日志。该探针不能证明真实远端是否残留文件。

Core `AgentRunner._round_results_or_inline` 只接收完整替换结果。任一件失败则丢弃本轮局部替换，保留原顺序、正文和原有引用，告警只留可信分类与件数，不输出异常文本、上游码或内容。Worker 在 `TaskArtifactRoundWriter.finish_round` 整轮出口对异常用现有 `record_outcome` 记一次压缩失败，再交 Core 回退。逐件写入与 Core 不重复计数，正常取消原样传播。Runtime 观测不变。

已确认的远端写入按租户、执行、产物 ID、版本及校验值核实。`TaskArtifactWriteRequest` 未携带执行代次，文件名会清洗、截断调用 ID。不能靠文件名或校验值推断调用归属，证据不足保留、告警，禁止跨服务补删或自动重发。Worker `service.py` 还有独立的最终结果外置，`TaskArtifactError.code` 可来自远端，该处告警同样只用可信分类，不并入整轮指标。保持 `skill_outputs.py`、`agentic/workspace.py`、`run.py`、`compaction.py` 原异常契约，不全局改写客户端错误。

#### 设置客户端与响应

1. 三份 `application/ports.py` 的读侧 `PlatformSettingsSnapshot` 统一到 `muad_contracts.platform_settings`，保留冻结、slots、独立空映射默认值和 `revision`。`PlatformSettingsClient.fetch_snapshot(*, tenant_id, trace_id="")` 保持异步。三份 `NullPlatformSettingsClient` 随读取协议统一，限现有显式无设置源的场合，返回修订 0 和空文档，禁止 HTTP 失败时切换到空对象。
2. `muad_api` 中一份 `ConsolePlatformSettingsClient` 要求显式传 `caller`。Runtime `main.py` 和 `api/deps.py` 用 `runtime`，Worker、Gateway、Connector 各自 `main.py` 分别用 `worker`、`gateway`、`connector`。Connector `main.py` 与 `platform_settings.py` 删除从 Gateway 借入的客户端和协议。Worker `scheduler/service.py` 从同一客户端模块取设置超时，保持控制池读取超时、设置超时与写锁余量的原关系。同步迁移路径常量、直接构造、类型、夹具、模拟替换目标和包导出。TASK-019 实施前复扫测试与负载驱动，共 9 个文件 33 处直接构造，另有 1 个探针子类。计入 TASK-007 的 Runtime 反例和 Worker 负载驱动，同步核对本地导入、协议消费者、空对象及快照构造。用独立字面样本核请求路径与响应，避免旧新共用错误常量。

   [地址边界](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.019-boundary.json)中，非法端口和控制字符在 Runtime 自建池的构造阶段即报错，其他身份和借入池在发起请求时报错。保留该差异，防止缓存无效客户端。独立安装时补上 Runtime 的上传解析、Gateway 的 IM Core 和 Console 的外部断言直接依赖。见[调用清单](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.019-map.json)、[隔离安装](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.019-install.json)与[启停记录](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.019-lifecycle.json)。
3. 以原 `base_url.rstrip("/")` 和固定路径构成绝对 URL，GET `/internal/v1/platform-settings`。始终传 `X-Tenant-Id`、`X-Caller-Service`，有值才传 `X-Internal-Service`、`X-Trace-Id`。请求头按次构造。借入客户端沿用超时、传输和关闭责任。自建池使用原超时与 transport，由创建方关闭。Runtime 还设置了池的 base_url，对照带路径前缀、尾斜线和无 base_url 的共享池，不能只测根路径。
4. 独立 GET 的 HTTPError 转原内部错误并保留异常链。状态至少 400 时走内层优先策略。其他状态仍按 `data.settings`、`data.revision` 校验，拒绝缺项、数组、布尔修订和浮点修订。GET 每次失败由调用侧计一次，成功不记失败。完整设置解析、Connector 每租户缓存和过期失败使用上次值或默认值并告警、Gateway 语言兜底、Worker 投递预算留在各自调用侧。
5. **观测差异已有证据。** Console `api/internal_platform_settings.py` 的 `CALLERS` 仅列 runtime、worker、gateway。Connector 发 `connector`，服务端 `_caller` 当前归到 `runtime`，客户端失败仍标 `connector`。Connector `metrics.py` 的预注册目录也未列此项。分别保存无流量、成功、认证拒绝、服务端异常、网络失败时两侧的实际样本。需要纠正归类时单独交付。
6. Runtime `run_service.py` 新建 Run 调用 `ConsoleResolveClient.fetch_admission_materials` 的合并 POST。当前 `int(value or 0)` 会把布尔、数字字符串、浮点修订转成整数，空数组会被当作空设置。独立修复此入口。GET 取 `revision`，POST 取 `settings_revision`，分别连同 `settings` 交给 `PlatformSettingsSnapshot.from_fields(*, revision, settings)`，入参先按 `object` 校验。两端不互认字段别名。只核读侧外形，完整文档仍由原消费点解析。POST 保持定义、设置、凭据的校验顺序。仅接受非布尔整数和字典，合法零修订与空文档保留，缺项、null、数组等非法值抛 `PlatformSettingsError`，在宿主边界映射为安全内部错误。禁止额外 GET、重试、默认填充或向日志暴露物料。POST 不计作 GET 失败。
7. 下表仅适用于已解码载荷。`muad_api` 只保留顶层取码与内层优先两个明确入口，内层无有效码时复用顶层逻辑。G08 只抽取原先在 `response.json()` 抛 ValueError 时返回 `None` 的实现。Runtime 的凭据读取及导出失败也直接迁移原 `_decode` 调用。Gateway 流式错误先 `aread()`，`application/envelope.py` 继续向 Runtime、Worker 与 Console 客户端提供 `data`、已渲染 `msg` 和 `require_data_*` 校验。Console 的 `model_control_admin_service`、`model_probe_service`、`runtime_learning_client`、`runtime_memory_client`、`worker_client` 及 SDK egress 沿用 G24。实测 SDK `egress_client.py` 在 503 坏 JSON 时先抛 `JSONDecodeError`，保留该解析边界，禁止全局替换同名函数。

| 响应中的非空字符串 | G07 内层优先 | G24 仅读顶层 |
|---|---|---|
| 仅 `error.code=INNER` | INNER | COMMON_INTERNAL_ERROR |
| 仅 `code=OUTER` | OUTER | OUTER |
| 内外冲突 | INNER | OUTER |
| 内层为空或类型错，顶层有效 | OUTER | OUTER |
| 已解码但均无效或非字典 | COMMON_INTERNAL_ERROR | COMMON_INTERNAL_ERROR |

#### 测试复用

- Runtime `test_capacity_webchat_*` 的 `_serve` 分两组复用。admission 的 create、policy、release 均先取空闲端口，再由 uvicorn 监听并按单调期限等就绪。reply_generations、provider_pool、background_pool 则传入已监听的 socket，按原次数等就绪并关闭该 socket。两组均保持 `lifespan="off"`、真实 HTTP、各自超时和诊断，分别用同域异步上下文管理器收尾。启动失败、用例抛错及等待退出超时均核无残留。租户造数、设置脚本和引擎重置仍归原夹具。
- Gateway 的 bind_command、commands_integration、message_routing_integration 共享 `console_server` 夹具，继续逐例创建 `fakes.ConsoleProcess`，使用各自临时目录，在 finally 停止。`test_stop_integration.py` 有独立环境处理，`StubConsole` 属于另一种监听和处理器，保留差异。
- Runtime、Worker、Console channel 与 platform 的四份 schema parity 用例中，`_column_diffs`、`_primary_key_diffs`、`_foreign_key_diffs` 分别有相同语法树。只共享这三项纯比较，保持差异顺序和完整诊断。反射、表集合、索引、默认值和额外的同 schema 外键断言各归原域。分别注入缺列、可空性、主键顺序及外键目标差异，原用例和新用例必须同时报出对应差异。
- 容量报告与负载驱动的真实 PG 种子、Token 交换由 `tests/capacity/webchat_seed.py` 统一。各场景仍独立指定凭据并发额度、记忆策略、入口、虚拟用户规模和探针行为。一个事务建种子，入口快照加载前提交，实际 HTTP 回填探针，交换后核用户与会话。复用原验收模块的凭据回填和行为设定，回填失败也要拆栈。纯逻辑报告输入与真实证据分开构造。[改前与改后核对](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.036-fixtures.json)。
- SkillPackage 原设计列出七对，按最新代码逐项核对 fixture、异常、资源集合、调用契约与导出身份后，实际等价八对，覆盖九项输入。另有三对近似用例保留，见[节点映射](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.022-mapping.json)。SDK 持有公共解析断言，Agent Core 保留 `test_agent_core_reexports_skill_sdk_names`、独有集成和未覆盖用例。不同部署常量、租户、角色、状态的测试全部保留。

### 3.7 质量实现方案

#### 失败与副作用矩阵

以下按实际副作用分行。重试均服从原调用方的权限、期限和预算。进程硬退出时不能假设执行过 finally。涉及旧实现尚未证实的恢复能力，按表做故障注入，不能仅凭函数相似通过评审。

| 步骤 | 中断时已发生的事与可见结果 | 重试、防重及证据 | 清理或补偿 | 验证 |
|---|---|---|---|---|
| M01 构造控制池和 Redis 客户端 | 可能只创建部分资源，非法配置按原错误退出 | 启动可重试，记录服务和错误类别 | 按装配逆序关闭自有资源，不关闭借入池 | T2、T3 |
| M02 读取设置或合并受理物料 | 可能未达、被拒或已读取，响应格式错误 | 核身份、trace、两侧计数和请求数。GET 按原边界重读，POST 不追加请求 | 拒绝非法字段，释放响应，取消原样传播，池归创建者 | T3、E-04 |
| M03 更新宿主设置缓存 | 读取失败、旧值或冷启动，调用者反馈不同 | 原租户内回退规则，保留修订与告警，Worker 未实际发送不消耗投递尝试 | 失败不得覆盖最后有效值，结束时释放宿主状态 | T3 |
| M04 记录指标与日志 | 进程中断可能只写过部分桶 | 不补记整个样本，记录完整调用及中断窗口，检查脱敏和多进程渲染 | 每个对照进程隔离 registry 与输出目录 | T2、T3 |
| M05 请求摘要 | 上游可能已接受，摘要尚未成为历史 | 不重做业务或覆盖原历史，记录 warning 和失败指标 | 原覆盖范围、当前输入、独立尾部与固定材料保留 | T1 |
| M06 准备 Runtime 产物文件 | 可能已有本轮部分文件，无已提交引用 | 只使用确定的本轮写入清单，保留错误类别和计数 | 明确提交前失败则撤本轮写入，整轮内联，取消后等待准备清理 | T1 |
| M07 提交引用与事件 | 提交抛错可能已成功 | `_confirm_commit_outcome` 用独立会话核实，已提交沿用原引用，取消仍传播 | 未核实保留文件和告警，禁止盲删或重发。核实归属后再清理 | T1、S-01 |
| M08 Worker 外置工具结果 | 前几件可能已持久化，回执也可能丢失 | 停止后续写入，核对不可变产物和归属，不根据文件名推断或重发 | 整轮内联，安全告警和失败指标各一次，禁止盲删。取消仍传播 | T1、S-01 |
| M09 Console 加锁并读取回执 | 同键可能已有胜者或正在提交 | 取事务锁后读首份，异指纹报冲突，保留端点与租户证据 | 事务结束释放锁，不嵌套提交 | T5 |
| M10 写业务、回执、审计并提交 | 提交前任一步可失败，完成后也可能丢响应 | 按端点同键重读回执及相应资源，核对业务记录、回执与审计条数 | 同事务回滚，未知先查询，凭据不进回执或日志 | T5 |
| M11 获取或续租工作区 | 工作区已锁，旧执行可能还在扫描 | 复核有效状态与配额，锁后按 PG 时间授租并返回本次凭据 | 拒绝回滚，目录准备失败只清本次有效租约 | T6 |
| M12 结算用量及释放 | 扫描时可能已续租、过期、另有执行完成或清理 | 核对租约代次与工作区变化，冲突不提交旧用量。记录拒绝原因和最终值 | 只释放仍持有的租约。扫描或释放失败不覆盖主结果，过期不再阻止工作区 TTL 清理 | T6 |
| M13 校验并发布暂存附件 | 前一份可能已发布，后续项过期或发布失败 | 按输入顺序返回首错，已受理重放走原提交身份 | 明确未发起提交或已回滚才清理本次发布物，保留仍有效的暂存源和已提交文件 | T7 |
| M14 提交 Run、快照、消息与事件 | 提交可与断连、重复取消或回执丢失交错 | 仅异常用独立会话核对提交和本批产物。原键重放核序号、引用、内容与执行次数 | 已提交或未知均保留文件，未知告警且不重做。确认回滚才清本次发布物，取消仍传播 | T7、S-01 |
| M15 确认草稿、认领计划并锁后复核 | 预检期间已确认、拒绝或易主，旧令牌、取消、撤权、版本漂移或预检反转 | 锁内刷新草稿。由当前有效持有者按数据库时间重判，保留原因 | 不重复建计划或唤醒。丢失执行权停止写，认领和释放沿用原条件 | T8、S-06 |
| M16 写 Fire、Execution、事件和进度 | 可能提交中断或相同触发竞争 | 先查唯一触发和当前进度，核失败分支无错误执行 | 原子提交或全部回滚，提交后提示丢失由持久状态恢复 | T8、S-06 |
| M17 读取并裁剪导出 | 可选段失败、计数未知或来源事件越界 | 父段读取失败不得短路为空。只读可重试，重试为新快照，保留不完整标记与遗漏下界 | 退出只读事务，释放读资源，同份最终报告产生各输出 | T9 |
| M18 Connector 聚合与发布 | 授权前可能已物化部分媒体、下载失败或租约移交 | 同 route 核批次、租约和成员去重，保留失败证据 | 失败整批不执行，原持有者失效，按原归属释放临时资源 | T10、S-05、B-01 |
| M19 Gateway 解析、取件与受理 | 未授权、依赖失败或提交结果未知 | 未获权时业务侧不取件、不建引用或 Run。核暂存回收，未知查原身份，终结拒绝须有回执依据才确认 | 恢复回复上下文、释放槽和会话，按原规则保留或释放去重占位 | T10、E-03、E-04 |
| M20 逐目标外发与回执 | 已占位，可能仅部分已送达或发送后失联 | 仅确认未发且可恢复才重试该目标。晚到回执核同目标、同尝试和无更新事实 | 未知保留证据，释放过期尝试，禁止整条重发和改写业务终态 | T10、B-04 |
| M21 启动测试服务、准备租户 | 部分监听成功、造数失败或启动超时 | 独立目录和租户重跑，保留原始错误与端口信息 | 有界等候退出并回收子任务、端口和本例数据，异常路径也验证 | T4 |
| M22 发布或撤销一批 | 包、应用、镜像可能处于不同构建 | 核对构建版本、独立安装及存量读取，失败暂停扩散 | 按第 4 章恢复同一批构建，保留脱敏对照 | T11 |

#### 可执行的相关回归建议

下表列已有回归入口。各组从根目录用 `uv run python -m pytest -q` 加相应测试路径，涉及数据库先确认隔离环境。验收域按项目的隔离验收流程执行，浏览器另按人工场景。反例与实现同批补齐，异步结果有界等待并核对最终事实，命令和样本设计均不代表已经通过。

| 组合 | 现有测试路径 | 需对照的内容 |
|---|---|---|
| T1 | `tests/agent_runtime/test_artifact_round_budget.py tests/agent_runtime/test_context_compaction_artifacts.py tests/agent_runtime/test_workspace_shell_tool.py tests/platform_sdk/test_platform_session_report.py tests/agent_core/test_tool_result_budget.py tests/agent_worker/test_agentic_artifact_parity.py tests/agent_worker/test_scheduled_v2_agentic_adapter.py tests/agent_core/test_scheduled_v2_kernel_ports.py` | 加两宿主预览、数值参数、审核查找命中及缺失、坏报告、恢复、第二件失败、丢回执、晚到写入、整轮内联、原值不进日志、降级只计一次，核远端行和文件。S-01 |
| T2 | `tests/agent_worker/test_scheduled_v2_observability_metrics.py tests/agent_runtime/test_runtime_metrics.py tests/agent_runtime/test_runtime_capacity_metrics.py tests/agent_runtime/test_runtime_diagnostics.py tests/common/test_redis_client.py tests/architecture/test_redis_client_construction.py` | 每个桶的前、等、后和超界，独立比对累计桶名、标签和多进程渲染，复测单位 CPU。空白、重复、坏地址及主节点顺序，验证模型控制客户端缓存命中及关闭责任 |
| T3 | `tests/agent_runtime/test_platform_settings_source.py tests/agent_runtime/test_console_client.py tests/platform_sdk/test_skill_bridge.py tests/console_tasks/test_worker_client.py tests/gateway/test_runtime_client.py tests/agent_worker/test_task_defaults_from_settings.py tests/gateway/test_progress_settings.py tests/im_connector/test_platform_settings_client.py tests/console_internal/test_platform_settings_internal.py` | 四身份 × 两种池，加封套冲突、无 token、取消、超时、缓存、错误计数和真实 HTTP。补合并 POST 单请求、非法修订和设置、Gateway 流式及 Console 各顶层策略。另补 SDK egress 直接边界用例，覆盖 503 坏 JSON，不能只依赖 Skill 桥接测试。E-04 |
| T4 | `tests/agent_runtime/test_capacity_webchat_admission_create.py tests/agent_runtime/test_capacity_webchat_admission_policy.py tests/agent_runtime/test_capacity_webchat_admission_release.py tests/agent_runtime/test_capacity_webchat_reply_generations.py tests/agent_runtime/test_capacity_webchat_provider_pool.py tests/agent_runtime/test_capacity_webchat_background_pool.py tests/gateway/test_bind_command.py tests/gateway/test_commands_integration.py tests/gateway/test_message_routing_integration.py tests/gateway/test_capacity_webchat_upload_gateway.py tests/agent_runtime/test_runtime_schema_parity.py tests/agent_worker/test_task_schema_parity.py tests/console_channel/test_channel_schema_parity.py tests/console_platform/test_schema_parity.py tests/agent_core/test_skill_package.py tests/sdk/test_skill_package.py` | 扩至所有迁移夹具的消费文件，核对逐例映射、错误诊断及异常清理 |
| T5 | `tests/console_platform/test_capacity_webchat_credential_api.py tests/console_platform/test_capacity_webchat_credential_service.py tests/console_platform/test_capacity_webchat_quota_groups.py tests/console_auth/test_rbac.py` | 并发同键、冲突、资源修改和软删后重放、跨端点、租户和回滚。另补默认租户无账号而其他租户有账号 |
| T6 | `tests/agent_runtime/test_workspace_lifecycle_transactions.py tests/agent_runtime/test_workspace_maintenance.py tests/agent_runtime/test_workspace_shell_tool.py tests/agent_runtime/test_draft_shell_occupancy.py tests/agent_core/test_shared_workspace_data.py tests/agent_worker/test_worker_maintenance.py tests/agent_worker/test_task_executor.py tests/agent_worker/test_worker_lifecycle.py tests/acceptance/user_skill_sandbox/test_workspace_store.py tests/acceptance/user_skill_sandbox/test_e_06.py tests/acceptance/user_skill_sandbox/test_workspace_cleanup.py tests/acceptance/user_skill_sandbox/test_workspace_cleanup_dialogue.py` | 分别实例化两端真实存储，同一 PG 矩阵。配额正常、豁免、拒绝回滚，锁等待超过租期、同 ID 续租、旧持有者迟到释放、双执行逆序结算、用量未变、取消、撤权和清理竞争。同步迁移 workspace_probe 和同域假存储，核最终行、文件、SQL 和 IO |
| T7 | `tests/agent_runtime/test_run_idempotency.py tests/agent_runtime/test_capacity_webchat_upload_staging.py tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py tests/agent_runtime/test_execution_defaults_settings.py tests/agent_runtime/test_inbound_attachments.py tests/agent_runtime/test_capacity_webchat_retention.py` | 版本重取、空值、混合错误排序、首件及末件失败、读后清理、重复取消、提交成功后丢确认、核实失败、不同提交共用 Run、澄清与同键重放。新建和续跑均断言引用可读、消息不重复、快照完整。S-01 |
| T8 | `tests/agent_worker/test_scheduled_v2_fire.py tests/agent_worker/test_schedule_lease_fencing.py tests/agent_worker/test_scheduler_misfire.py tests/agent_worker/test_scheduled_v2_drafts.py tests/agent_worker/test_scheduled_v2_confirm.py` | 预检不执行、确认时重检、双调度者、旧令牌、预检反转、夏令时、准入失败、提交回滚和唯一触发。S-06 |
| T9 | `tests/console_platform/test_execution_export_repository.py tests/console_platform/test_execution_export_render.py tests/console_platform/test_execution_export_api.py` | 有无来源 Run、恰好达限、多一项、来源与主线同时截断、计数失败、跨租户、空子项和空操作、父段失败。断言所有格式和头部一致，实测保存点与 SQL |
| T10 | `tests/im_connector/test_runtime_inbound.py tests/gateway/test_inbound.py tests/gateway/test_scheduled_v2_wecom_flow.py tests/im_connector/test_delivery_replay.py tests/agent_worker/test_scheduled_v2_delivery.py tests/agent_runtime/test_message_delivery_recovery.py` | 两端命令表、重入、物化后撤权、零业务引用和暂存回收、聚合失败、部分发送、未知及迟到确认。S-05、E-03、E-04、B-01、B-04 |
| T11 | `tests/architecture/test_import_direction.py tests/architecture/test_im_gateway_boundaries.py tests/architecture/test_channel_neutrality.py` | 配合各候选原业务测试、逐服务安装、导入、启动、停止和反向回退。SQL 监听复用 `tests/sql_capture.py` 的 `capture_sql`，在异常时同样卸载，条数与片段仍由各用例核对 |

#### 数据库 IO 与性能验收（NFR-07、NFR-08）

复用 `tests/capacity`，沿用同期 Agent Loop Performance 后端设计 §3.3.6、§4.2 的采样方法。先确认工具实际具备所需能力。冻结输入清单、唯一业务身份、负载、版本、统计窗口和判定方法后再测。基线与候选使用 §2.5 相同拓扑，各自从相同数据、索引统计和产物种子恢复，保持并发、模型与工具耗时分布、缓存预热、连接池、配额及后台开关一致。每批对比改动前后，最终对比初始基线与完整候选。顺序交替重复，保留失败轮及原始样本。

| 对照与主张 | 必测输入 | 验收依据 |
|---|---|---|
| T6 Worker 带配额的工作区执行，指定降 IO 主路径 | 固定同一 Skill 和工作量，按已入队的唯一 Task 从领取到终态及收尾对账。主样本使用已有工作区、正常配额和固定目录规模。首次创建、存储接口的配额豁免、用量变化和多执行竞争单独对照 | `worker/assembly.py` 在生产装配配额策略。普通获取目标共 3 条 SQL，豁免共 2 条，详见下文。包含所有工作区锁、维护、审计、事件与下游成本后，正常带配额主路径的单位成功 PG 逻辑块必须可重复下降。其他组不得回退 |
| T7 Runtime 新建、恢复 | 无附件、单件、多件、配置上限、首件与末件失败，清理竞争单列 | 入口无件仍 0 次校验读取。成功 N 件的核属从 `1 + N` 条缩为 1 条，保留独立取时与批读分开的两条语句对照。另计 flush、文件访问与持锁时间，首项失败也测访问块。完整设置解析次数单列 |
| T9 Console 导出，V3 授权 | 空与非空子项、无操作、大量事件、宽用户字段、授权后刷新 | 空集合各可省一次查询和对应保存点。核对行数、读取字节、执行计划及最终成品。先单列错配用户隔离前后成本。再用隔离版对照字段裁减。前端少发请求和后端减少投影分别计量 |
| T1～T3、T5、T8、T10、V4 受影响路径 | 预览大小与条目数、四身份读取与合并受理、幂等重放、触发、入站、交付、翻页与下载 | 预览按输入字节线性，平台识别按条目线性，指标按桶数线性。纯函数不产生 IO，合并受理不追加请求。分别测正常、拒绝、取消、断连和部分成功 |
| T4、T11、V1、V2、V5 测试与清理 | 工具可用或缺失、打包失败、实际收集、各部署入口、回退 | 核对覆盖、跳过、耗时和残留。只影响测试的批次验证无新增业务 IO，不能用测试提速抵减业务回退 |

**T6 固定负载与计量窗**

1. 用 `tests/agent_worker/test_task_executor.py` 中的 `policy_check` 回显 Skill 及冻结材料作样本。一次打包并冻结相同字节与校验值，输入固定为 `{"customers":["A"]}`。沿用 `tests/agent_worker/helpers.py` 的 `persist_task` 的数据结构，显式覆盖每次随机生成的用户、Agent 和 Skill，每轮使用独立的隔离租户，前后租户一一映射。固定用户、Agent、Skill、执行清单和目录分布，按本轮租户重算存储键与快照哈希。每条输入分别构建冻结的工作区身份并使用匹配的快照哈希，避免复用测试默认哈希或嵌套可变对象。各 Task 使用独立执行 ID 与幂等键，按同一清单重建两套数据。
2. 窗外预建工作区、目录和用量，逐 Pod 预热实际缓存。主样本每个并发执行分配已有独立目录，固定文件数、字节和用户总量，使用正常配额且不越界。共享目录冲突、首次创建、用量变化与拒绝另开窗口。四个真实 Worker 副本走 `build_workspace_store`、领取、子进程、结算与终态，不能直接调用测试里的裸执行器或内存存储。现有 long-io-skill 混合负载含同步 Skill，不能代替该路径。
3. 窗前完成入队并统一安排 `not_before`，按冻结的到达序列放行。吞吐从首批可领至最后一项业务收尾或统一截止，保留未领、积压和超时。入队准备、对账、监控探测与统计刷新不计业务墙钟。前后分别核工作区租约与用量，窗外按租户、Task 核 `COMPLETED`、结果回显、领取与唯一终态事件、执行权释放和应有的回传。单次子进程成功、单条任务行或多次尝试均不能多算成功。截止未收尾的成本单列追踪，不能从全链路中剔除。
4. 复用 `test_workspace_lifecycle_transactions.py` 的 SQL 捕获方法，先逐句对照获取。以下仅统计事务内业务语句，提交与回滚另计。按现存调用及 flush 推算，Worker 带配额 7 → 3 条，豁免 5 → 2 条。Runtime 已有带配额 5 条、无配额 4 条的基线断言，目标分别为 3 条和 2 条。两端均为工作区和租约各一条 UPSERT，正常配额再加用户聚合。保留精确条数验证，把对旧 `FOR UPDATE` 字样的依赖改为双会话验证实际阻塞、锁后授租和失败回滚。结算无竞争时复用原读取加行锁，变化才多一次用量写入。分别测加锁、RETURNING、冲突重扫与 WAL 成本。语句预算只用于定位，若新增守卫抵消节省，保留安全要求重新优化，本轮降 IO 未过。

**取数与判定**

1. 按租户和 Run、Execution 或用户操作身份去重，核实成功终态及预期结果。保留原始输入分母、部分轮次、超时、拒绝、重试、积压及实际交付次数。故障单列，按同一输入和结局对账，用每次注入的成本和处理时长对比，无业务成功预期的场景按预期处置率验收。旧实现漏处理或误报成功时只作缺陷证据，修正项独立测量额外开销，不把漏做的工作算作性能优势。
2. 先用 `tests/capacity/test_capacity_webchat_load_driver.py` 和采集探针校准。`metrics.py` 在独立监控库运行时，统计、连接、锁和库大小查询均须显式绑定业务库名称或 OID，不能沿用 `current_database()`。独立监控库空闲而业务库有负载时核对归属，业务 COUNT、执行计划、结果核对移出窗口。采集前后等统计刷新，核重启、重置、负增量和所有 Pod、进程覆盖（含 Console 四进程）。`driver.py` 整体超时不能只留 `turn_index=-1`，第三轮超时仍保留前两轮身份和耗时。固定到达按原定时刻计入计划分母，不能靠等待上轮返回降低压力。边界探测另计，不直接使用包含控制步骤的总时长。同期采集修正可复用，正式对照必须在本需求两份构建上独立运行。
3. 成功吞吐为 `Σ唯一成功 / Σ集群业务墙钟秒`，不平均各轮吞吐。合并同场景原始样本取最近秩 P50/P95/P99，分别报告受理、首字、终态、领取到完成和用户操作端到端延迟。成功率、吞吐不降，错误率和关键延迟不升。单位成功 CPU 取所有相关容器 CPU 增量之和（已含子进程，不重复加总）除以成功数，须不升。记录峰值内存、限流与积压。
4. 每次成功 PG 逻辑块为 `ΣΔ(blks_hit + blks_read) / Σ唯一成功`。各路径分窗，计入其引发的对端和后台负载。物理读写从隔离实例或卷采集，WAL 取同一实例增量。分列 SQL、提交、回滚、扫描行数、连接等待及持有、锁等待、HTTP 和 Redis 调用。PG 15.5 不假定有语句统计扩展，标明客户端与服务端来源。大表用窗外 `EXPLAIN (ANALYZE, BUFFERS)` 验证。
5. 其他路径逻辑块不升，各正常场景单位成功物理读写、WAL、SQL、锁等待、事务持有时间、HTTP 与 Redis 成本不升。固定到达率和空闲另按累计增量除以累计秒校验总压力不放大，饱和另报每秒压力和余量。不能用减少 SQL 代替逻辑块和物理采样。提交未知核实等必要成本逐项列明，计入整链对照。
6. 逐对公布原始结果及累计值，整轮配对复采样检查方向。无默认容差，缺样、应有成功的场景分母为零、缺墙钟、环境漂移或无法排除回退均判未通过。降 IO 批次及最终整版均要求主路径实降，其他批次要求触达路径零回退。主路径未降 IO 时全期未通过，不得事后换主路径。可选项失败则撤回并重测整版，禁止跨批或跨场景抵消。

**局部证据**　G18、G19 以两宿主真实 Registry 对照 47 组输入，预计算固定桶后缀的内存投影渲染一致。交替 10 轮、每轮每版 6,000 次，单次 CPU 中位数约 7.047 → 5.694 μs，约降 19.2%。仅用于安排 T2 复验，不能外推端到端或数据库收益。

#### 代码计量和删除证明

- 固定实施前 commit、已暂存和未暂存差异、未跟踪文件内容摘要及工具版本。`git ls-files -co --exclude-standard -z` 去重，仅保留存在的文件。按 UTF-8-sig 解码后用 `splitlines()` 数含空行、注释的物理行。扩展名为 `.py .ts .tsx .js .cjs .css .html .sh .sql .tpl`，另含 `Makefile` 和文件名以 `Dockerfile` 开头的文件。先分 `tests/`、`e2e/` 和路径含 `/tests/` 的测试，再分 `apps/`、`packages/` 下含 `/src/` 的生产，其余单列。文档正文、锁文件及 JSON、YAML、TOML 均在口径外。
- 同一基线复制两份，只给候选应用本批差异。逐类列基线、候选、新增、删除、物理净减、剔除理由、可计净减、净减率、距目标差值。物理净减 = 基线 − 候选。剔除纯格式压缩、删注释、移往未统计文件等虚减，新增导入、共享实现、测试一并扣除。全期以同一基线重放本需求全部差异复算，禁止加总百分比或重叠函数跨度。目标差值 = max(0, 向上取整的基线一半 − 可计净减)。并行 AgentLoop 改动单独归属，无法分离则暂停该项核算。
- 每批记录输入与版本、调用边界、测试映射、旧新输出、数据库和事件差异、测量数据、回退复验与未解风险。只对生成 ID 和时间作有依据的一一映射，保留顺序、相对时差、租户边界、错误码、次数和校验值。使用无敏感内容的样本及脱敏记录。
- F17 按[两次提交的定义核对](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.C-F17.json)分组。第一需求已移除 `_fire_payload`、`page_fires`、`_visible_ids`、`_completed_content`，不重复删除或计收益。仅反查 `_route_input`、`_degrade_to_fetch_link`、`_tool_error_code`、`list_settled_tombstones`。覆盖导入、重导出、路由注册、反射、配置、部署、脚本、夹具及仓外调用证明。保留 `page_schedules`、`fire_history`、`_degrade_to_fetch_link_to_target`、`list_due_tombstones` 的真实调用和测试。未能排除仓外调用则保留原项，不记收益。

## 4. 部署与运维

### 4.1 部署架构

在隔离环境分别安装 Console、Runtime、Worker、Gateway web、Connector 角色的实际依赖并启动探针。检查镜像构建上下文、锁文件、导出、启动日志、健康与就绪、指标目录、正常退出。不能只依赖开发工作区全量安装的结果。

### 4.2 发布与回滚

1. 每批包含包改动、全部消费者、测试、依赖和删除记录。保存基线构建、候选构建及可重放输入，对照全通过才发布。未涉运行时的测试变更只回退测试文件。变更租约持有校验时先停止新获取、排空两宿主旧持有者，核对过期清理后再放量。回退同样排空，禁止旧释放逻辑与新持有者交叉运行。
2. 观察设置读取失败、权限拒绝、压缩失败、计数和延迟分布、积压、旧租约、重复执行与按目标交付。对照实际业务记录，一次越权、数据丢失、重复副作用或不可解释偏差即停止扩大范围。
3. 阻止异常版本继续接收受影响工作，按原生命周期排空或交还租约。撤回该批及依赖该批的构建，恢复对应包、锁文件和各消费者。不要覆盖并行需求。不得清空队列、删数据或重发未确认消息。
4. 基线版本读取候选留下的已提交状态，重放同键、恢复已有会话、读取原产物，复核实际执行和交付次数、指标及连接回收。记录回退结果，无法安全复原则保留证据并暂停此项。

### 4.3 监控告警

复用现有 logging-kit、trace、请求和租户标识。保留执行独立 trace 与业务追踪号，核对日志、事件、指标、导出和 Redis 无测试密钥标记。仅记录必要定位字段、状态和错误类别。沿用现有告警策略，不引入新阈值、无界标签和原始响应日志。

### 4.4 数据迁移

N/A。没有格式变更或回填。出现需要补写数据才能回滚的候选即超出本次范围。

## 5. 风险与依赖

### 5.1 依赖

应用与包维护者核对包依赖、全部调用方及删除证据。第一阶段已交付会话核属、历史与产物授权、领取与按数据库时钟授租、分项投递、工具与指标等功能。本轮保留真实来源、锁后权威检查及过期拒绝，核算仅从 C 开始。

### 5.2 评审优先质疑的三项假设

| 风险 | 影响 | 证伪方式与处置 |
|---|---|---|
| R1 同函数体意味着同策略 | 内外层错误码、命令或监控归属漂移 | 用冲突载荷、Connector 双端计数和 B-01 反例推翻错误合并，T3、T10 |
| R2 仅凭租约 ID 或一次提交异常可以安全清理 | 旧扫描覆盖新用量、误释续租、误删附件或盲删远端写入 | 续租与双执行逆序结算、提交后断连及重复取消、第二件外置失败分别注入，T1、T6、T7。不可核实的结果保留证据 |
| R3 减行或减少 SQL 就能证明降 IO 和性能不降 | 忽略锁成本、首错读放大、统计污染或覆盖丢失 | §3.7 全链路独立对照、T4、T6、T7、T9、T11、V1～V5 逐例映射与整版回退 |

### 5.3 未决问题

| 待证事实 | 是否阻塞 | 负责人和确认方式 |
|---|---|---|
| 实施基线和并行修改最终归属 | 阻塞对应批次计量，不阻塞设计 | 需求维护者保存差异和文件摘要，重跑分组 |
| 采集能否覆盖业务库、所有副本、物理 IO 与真实墙钟 | 阻塞正式基线和性能结论 | 容量维护者执行 §3.7 监控归属、进程覆盖与部分超时自检。未通过先修正采集，不引用同期报告代替 |
| Worker 远端部分写入的实际留存及修复后告警与指标是否准确 | 阻塞受影响的产物路径合入 | Runtime、Worker 维护者在隔离服务中注入第二项失败和回执丢失，查实际文件、行、日志、计数 |
| 四身份真实服务计量、各包独立安装及自建池关闭是否一致 | 阻塞客户端合入 | API 与部署维护者执行 T3、T11，客户端和服务端分开比较 |
| 旧租约、重叠扫描、提交未知和导出截断是否满足修复要求 | 阻塞对应 P0 及依赖抽取 | 两宿主及 Console 维护者在隔离 PG、文件盘、真实 HTTP 上执行 T6、T7、T9，核对最终归属、用量、文件和导出完整性 |
| 集合读取与清理竞争、触发反转能否保持等价 | 阻塞相应优化 | Runtime 和 Worker 维护者执行 T7、T8，无法证明则保留原查询与分支，主路径降 IO 门槛不变 |
| 仓外是否仍调用 F17 导出或间接入口 | 只阻塞对应删除 | 组件维护者核消费项目、发布清单和运行入口，无法确认则不删 |

## 6. 需求追溯矩阵

| 用户故事 | 需求与原则 | 接口或路径 | 验证 |
|---|---|---|---|
| US-03、US-04 | FEAT-01、FEAT-08，NFR-02、NFR-03、NFR-06～08 | F01～F19、G01～G28、§3.7 | T6、T7、T9、T11、V5、全期性能和差异复算与人工审查 |
| US-01、US-03 | FEAT-02，NFR-01、NFR-04 | 预览、参数和会话报告与外置失败降级 | T1、S-01 |
| US-02、US-03 | FEAT-03，NFR-01、NFR-04 | 指标与种子解析 | T2，自动比对桶和地址 |
| US-01～03 | FEAT-04，NFR-01～05 | 独立 GET、合并 POST 与错误解析 | T3、T11、E-04，协议细节仅自动化 |
| US-04 | FEAT-05，NFR-05 | 启停、结构、解析与前端测试 | T4、V1、V2，自动与人工分层 |
| US-01、US-02 | FEAT-06，NFR-01、NFR-04、NFR-07、NFR-08 | 关系与任务中心 | V3、V4、S-02～S-04、E-01、E-02、B-02、B-03 |
| US-01～04 | FEAT-07，NFR-01～05、NFR-07、NFR-08 | 工作区、附件、导出、幂等、调度、分发 | T5～T10、S-01、S-05、S-06、E-03、E-04、B-01、B-04 |

## Spec Compliance Matrix

每行均已应用到设计，验证列指后续应运行的组合或人工场景。T 组合只在可观测到该事实的层级验证，不把内部故障转嫁给人工验收。

| Spec/Rule | 设计约束与落点 | 验证 |
|---|---|---|
| `arch/harness-arch#RULE-arch-001` | §3.3 保持四逻辑部署单元与 IM 双角色 | T11 |
| `arch/harness-arch#RULE-001` | §3.3 包不反向依赖应用 | T11 |
| `arch/harness-arch#RULE-002` | §3.3 Gateway 无库、渠道边界 | T10、T11 |
| `arch/harness-arch#RULE-007` | INV-01 预览不能改变结构化成败 | T1 |
| `arch/harness-arch#RULE-014` | M01 不改变 PG 权威与 Redis 控制边界 | T2、T8 |
| `snapshot/harness-snapshot#RULE-snapshot-001` | F09 冻结、同版本和读回 | T7 |
| `snapshot/harness-snapshot#RULE-001` | M05～M08 整轮回退、宿主分离 | T1、S-01 |
| `snapshot/harness-snapshot#RULE-003` | INV-01 规范结果与防止重复派发 | T1、T7 |
| `snapshot/harness-snapshot#RULE-004` | M05 保留历史预算与覆盖区间 | T1 |
| `platform/harness-project-platform#RULE-001` | G05 按查询范围识别实际可用性 | T1 |
| `platform/harness-project-platform#RULE-002` | G05 失败详情和主文案分离 | T1 |
| `platform/harness-project-platform#RULE-003` | G05 不扩大声明的平台范围 | T1 |
| `secret/harness-secret#RULE-001` | §4.3 平台密钥不进事件、审计或导出 | T1、T5、T9 |
| `secret/harness-secret#RULE-002` | §3.6 保留适配器凭据及请求头脱敏 | T1、T3 |
| `secret/harness-secret#RULE-003` | §4.3 反查会话令牌和 Cookie | T1、T3 |
| `secret/harness-secret#RULE-005` | M01、§4.3 Redis 控制字段不含密钥 | T2 |
| `logging/harness-log#RULE-log-001` | M04、M08 关联字段、日志脱敏 | T1、T2、T3 |
| `logging/harness-log#RULE-002` | §4.3 执行与业务追踪区分 | T8、T9 |
| `api/harness-api#RULE-api-001` | §3.6 保留封套和文案所有者 | T3 |
| `api/harness-api#RULE-api-002` | M09、M10、M14 原键重放和冲突 | T5、T7 |
| `api/harness-api#RULE-001` | F11 保留真实用户确认、原键重放和版本检查 | T8、S-06 |
| `api/harness-api#RULE-003` | F11 草稿预检无执行和交付副作用 | T8 |
| `api/harness-api#RULE-004` | F11 确认时重新预检，提醒与 Skill 契约分开 | T8、S-06 |
| `api/harness-api#RULE-007` | F12 最终报告一致与未知总量 | T9 |
| `auth/harness-auth#RULE-auth-001` | INV-02 保留授权链和软删过滤 | T5、T10、E-03 |
| `auth/harness-auth#RULE-005` | M02 服务端认证门控不可绕过 | T3 |
| `artifact/harness-skill#RULE-008` | G01 截断预览保留省略标记，不能从中推断原文缺失 | T1、S-01 |
| `artifact/harness-skill#RULE-010` | INV-02 附件读取核对租户与执行归属 | T1、T7 |
| `artifact/harness-skill#RULE-018` | F07、M08 有效执行和不可变产物引用 | T1、T6 |
| `artifact/harness-skill#RULE-021` | F07 保持共享目录和草稿隔离 | T6 |
| `rel/harness-rel#RULE-rel-001` | F13 单关系写入，重读不重复修改 | V3、S-02、E-01 |
| `im/harness-im#RULE-im-002` | F15 渠道取件实现仅留在适配器 | T10、T11 |
| `im/harness-im#RULE-008` | F10、F15 入口独立传递 | T7、T10 |
| `im/harness-im#RULE-010` | M18 聚合完整性 | T10、S-05、B-01 |
| `im/harness-im#RULE-012` | G28 原语言与错误兜底 | T3、T10、E-04 |
| `im/harness-im#RULE-015` | M20 未知、迟到、部分成功 | T10、B-04 |
| `im/harness-im#RULE-016` | G27 普通文本入 Run，待确认问题按稳定身份投递 | T10、B-01 |
| `im/harness-im#RULE-017` | M19 拒绝回执与确认顺序 | T10、E-03 |
| `im/harness-im#RULE-018` | M13、M14 暂存核属、发布和回滚 | T7 |
| `time/harness-time#RULE-002` | INV-05 PG 时钟和锁内取消 | T6、T8 |
| `persistence/harness-data#RULE-001` | INV-02、M08 资源身份和写入归属 | T1、T6 |
| `persistence/harness-data#RULE-data-001` | F07 保留现有时间列、软删和有效行唯一性 | T6 |
| `worker/harness-worker#RULE-worker-001` | F11 唯一触发、锁序、执行权 | T8、S-06 |
| `worker/harness-worker#RULE-003` | M20 分离投递与业务终态 | T10、B-04 |
| `worker/harness-worker#RULE-006` | M15 当前契约重新准入 | T8 |
| `worker/harness-worker#RULE-007` | M08、M20 保留结算和产物证据 | T1、T10 |
| `worker/harness-worker#RULE-011` | G27 确认须来自同一会话已展示预览后的真实用户动作 | T8、T10、S-06、B-01 |
| `worker/harness-worker#RULE-012` | M03 设置故障不扣发送次数 | T3、T10 |
| `test/harness-test#RULE-test-001` | §2.5、§3.7 隔离真实 PG、Redis、HTTP 及单位成功 IO 和性能判定 | T3～T10 |
| `test/harness-test#RULE-001` | §3.7 若报告测试耗时，分离 setup 与 call，以 pytest durations 归因 | T4 |
| `test/harness-test#RULE-002` | §3.7 有界等待最终写入 | T4、T8、T10 |
| `test/harness-test#RULE-003` | F11 保留 Draft、Confirm 预检和 Fire 契约漂移用例 | T8、S-06 |
| `e2e/harness-e2e#RULE-e2e-001` | §2.5 真实浏览器独立人工执行 | V2、S-01、S-06 |
