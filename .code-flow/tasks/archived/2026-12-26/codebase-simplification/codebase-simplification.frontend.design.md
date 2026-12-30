---
{"design_template":"frontend","description":"前端测试复用、授权列表与任务中心精简设计","requirement":"codebase-simplification"}
---

# 全仓代码精简与公共包复用 · 前端设计

## 1. 文档控制

FE-SIMPLIFY-01 · v0.4 · 2026-12-27 · C 版复核

本次修订依据 [PRD v0.3](codebase-simplification.prd.md)，以 C 版业务树和本轮冻结的前端测试为核对对象。Console 与 WebChat 维护者分别核对权限和交互，测试维护者核对用例与工具链。[后端设计](codebase-simplification.backend.design.md)定义全仓计量、发布与回退规则。[人工场景](codebase-simplification.scenarios.md)记录真实用户操作。

## 2. 需求分析

### 2.1 目标

C 版已交付会话深链单次详情和首次历史、真实可见后标读、定时计划第一页加徽标及指定版本产物下载。V4 以这些行为为基线。分别核对空页、深链、刷新、侧栏与任务中心。任务中心为 WebChat `/chat/tasks`，千计划场景覆盖 8 个助手共 1,000 条、首页 15 条和徽标。不能将聚合页当作 Console 概览，也不能将已减少的历史请求再次记为收益。切换面板、失败翻页、重试与标读 1、2、10 条分别保留请求序列和各自时间。

先修复会误导用户或发起无权请求的行为，补齐真实入口的验收，再精简测试设施、授权、分页和下载逻辑。按用户可见结果、权限、时序、数据库 IO、性能和维护成本决定共享范围。

### 2.2 功能方案

| 需求与来源 | 范围 | 验证 |
|---|---|---|
| FEAT-01、FEAT-08 · P0 · US-03、US-04 | 复核 F03、F04、F13、F14、F18 的入口、动态引用、测试和计量 | V1～V5 |
| FEAT-05 · P0 · US-04 | 测试域共用工具链，同域共用启动配置，保留九个入口 | V1、V2 |
| FEAT-06 · P0 · US-01、US-02 | 分别修正 Skill 只读权限、两域授权写入无响应时的反馈、任务列表新查询错显旧行和失败重试 | V3、V4 |
| FEAT-06 · P1 · US-01、US-02 | 授权列表与任务中心只共享等价片段，各项独立决定是否保留 | V3、V4 |

### 2.3 范围与边界

沿用当前 Console、WebChat 路由、登录、服务拦截器、双语词条、组件和响应协议。无新页面、全局状态、样式框架、自动重试或 API。应用内展示逻辑留在前端，Python 测试辅助留在 `tests/frontend`，同域浏览器配置留在 `e2e`。不为复用两个组件新建跨仓 UI 包。

每项存量缺陷先用反例记录旧行为、约定唯一允许变化，独立提交并验收。对应抽取以修复后的行为为准，最终仍对照全期初始基线核算成本。保留主列表和详情表的不同结构、下载和渠道投递各自的状态。额外发现的行为差异暂停相关抽取，另行评审。

### 2.4 验收条件

- NFR-01、NFR-04 覆盖 S-01～S-04、S-06、E-01、E-02、B-02～B-04。用户与资源不能串用，过期请求不得写入当前视图。任务中心切换不能打断对话。
- NFR-02、NFR-03 要求原调用点直接消费共享实现。函数单一职责且不超过 50 行，明确类型、显式处理错误。清除旧副本和无用导入，禁止兼容转发、裸请求与多层透传。
- NFR-05、NFR-06 统计组件、辅助、调用和测试总差异。原用例逐项与新用例关联，跳过必须同条件同理由，不能靠删断言或搬出内嵌脚本减行。
- NFR-07、NFR-08 沿用后端设计 §3.7 的统一基线和逐场景零回退判定。前端变更不得增加业务 IO，数据库降幅按服务端实测，前端请求数单列。

#### 2.4.1 验证环境

| 维度 | 前提与缺失处理 |
|---|---|
| 数据与容量 | 两个授权域各准备 ALL、SELECTED、空表、多页及末页单行。管理员及可读两域详情的普通账号、两组可区分的多页任务和下载样本。V4 控制器另用两个 Agent 制造乱序。测试维护者补齐缺口 |
| 环境与设备 | 使用相同锁文件、Node、esbuild、真实构建产物、浏览器、语言、时区和视口，记录实际版本及资源。使用桌面、窄屏和键盘。缺设备时标记未覆盖，前端维护者复验 |
| 服务与隔离 | 浏览器走真实登录、后端、隔离 PG 和 Redis。外部依赖仅用专用探针。禁止拦截业务请求伪造成功。开发库和残留 Worker 不参与 |
| 验证分层 | 纯逻辑和状态用单测，UI 四态、文案与无障碍用组件测试，权限和写入用真实集成。浏览器按人工场景独立执行，CI 执行组件和服务回归 |

## 3. 前端技术设计

### 3.1 现状与边界

下文应用路径相对 `apps/console-platform/frontend/src`，测试和配置路径相对仓库根。

| 入口 | 现状与证据 | 受影响范围 |
|---|---|---|
| `tests/frontend` | 审计中 40 个文件涉及 esbuild，36 个文件命中五组重复定义。`test_capacity_webchat_activity_ui.py` 使用真实依赖链接，`test_async_skill_background_task_center_ui.py` 有显式替身选项 | 工具链可用性、跳过文案、别名、JS 驱动、临时输出和退出诊断 |
| `e2e/playwright.*.config.ts` | `support/isolated-datastores.ts` 首次建隔离存储，子进程继承环境，仅收集时不建库。WebChat 还冻结端口、缓存路径和探针地址 | 初始化次数、环境、筛选、项目依赖、服务销毁 |
| `modules/{skill-management,mcp-management}/SelectedUserTable.tsx` | `SkillPage` 已传 `canManage` 给 `SkillDetailSideSheet`，未传给子表。SELECTED 下普通用户也会请求候选并看到增删操作。MCP 已按 ADMIN 控制。Console `api/skills.py`、`api/mcp_servers.py` 写入均需 AdminAccount | 补齐 Skill 编辑边界，保留有权读名单的账号。该缺口未证明服务端允许越权写入 |
| `api/client.ts` 与两张表的 `remove` | 拦截器依赖错误消息，子表捕获后返回。受控离线错误下两域均无提示，有消息的拒绝各提示一次 | 区分拒绝、未确认和写后读取失败，避免重复提示与重复写 |
| `modules/agent-management/relation/usePagedRelation.ts` | 首次激活才读、保留页码、超界重取。两张授权表直接按当前页刷新，末页删空的请求序列不同 | 不直接替换。Agent、MCP、Skill 主列表保留旧行的行为与 `UserPage.tsx` 失败清空不同 |
| `modules/webchat/ChatPage.tsx` → `task-center/TaskCenterPage.tsx` | 当前未传 `agents`，两张列表均展示全部授权范围。`backgroundState.ts`、`taskCenterState.ts` 各自维护请求序号。受控翻页失败后两者均显示第二页页码配第一页数据，状态 READY，再次 `setPage(2)` 发出零请求，独立 `refresh()` 可重读 | 修复查询与行归属。B-02 走真实分页，Agent 交错放 V4。保留定时徽标并发、任务树、触发历史、待处理和聊天流的独立生命周期 |
| `task-center/TaskArtifactList.tsx`、`ScheduleDetailPanel.tsx` | 后台详情和子任务使用 `CompactTaskArtifactGrid`，定时执行实际使用 `RunFileList`。完整 `TaskArtifactList` 有渲染测试，未找到生产 JSX 调用 | 三处成功及错误反馈都要检查。不能仅修改完整列表就宣称覆盖定时详情，也不能根据静态搜索直接删导出 |

### 3.2 技术选型与取舍

沿用 React 18、TypeScript、Semi Design、React Router、i18next、模块 services 和共享 axios 实例。复用现有主体与权限信息、分页函数和 `useSyncExternalStore`。保留两张授权表和各自的任务控制器，避免通过策略参数模拟不同列、操作和失败时序。无需全局请求缓存、统一列表基类或跨域配置生成器。

### 3.3 页面与路由

| `App.tsx` 路由 | 组件树与边界 |
|---|---|
| `/skills`、`/mcp` | SkillPage 或 McpPage → 各自 DetailSideSheet → 授权用户页签 → DataTable 与 PaginationFooter。主列表继续用 RemoteTable |
| `/agents`、`/users`、`/audits` | 保留真实页面外壳与详情入口，作为分页差异及占位页删除的回归面 |
| `/chat/:entryId?`、`/chat/tasks`、`/chat/tasks/:scheduleId` | ChatPage → WebchatWorkspaceTabs → 原对话与按需挂载的任务中心。保留返回、深链、当前会话及选择的任务 |

### 3.4 组件与测试复用

#### CMP-01 授权页签

**P0 从详情到子表统一识别资源。** `SkillDetailSideSheet.reload` 并行读详情和产物，当前缺少序号校验，切换时可能把新 `skillId` 与旧 `detail.user_scope` 传给子表。MCP 已有序号，但关闭时的空资源分支未使旧响应失效。每次重读、换资源或关闭先作废旧序号，成功、失败与结束加载均检查当前实例和序号。仅在详情 ID 匹配当前资源时渲染名单。同资源刷新保持页签，避免因每次刷新重挂载而重复读名单和候选。

Skill 子表接收 SideSheet 已归一化的 `canManage`，MCP 沿用 `isAdmin`。读取与写入按下表处理，服务端继续鉴权。

| 触发 | 当前视图的处理 | 必须拦住的时序 |
|---|---|---|
| 进入或切换 | ALL 只显示提示。SELECTED 允许读取名单，仅管理员能搜索和编辑，提交时再次检查权限、范围与目标用户 | 变更身份、资源、权限或范围，撤销防抖和旧选择，废弃在途读写回调。覆盖 A → B → A 和确认框打开后撤权 |
| 翻页或搜索 | 名单与搜索独立判断新旧。输入变化立即废弃旧关键词的结果，保留原防抖和初始候选读取。只允许最新响应更新行、候选、错误和加载状态 | 旧词在新词防抖期间返回，旧页异常在新页成功后返回，ALL 后迟到的 finally |
| 确认添加或移除 | 绑定提交时的资源与用户，每次确认只写一次。成功后只清除仍对应本次添加的选择，重读当前页。读取结束后再核对资源并通知父级一次 | 请求期间换页，禁止旧闭包重读原页。切换资源后不刷新新详情，不清除新选择。名单刷新失败只重试读 |
| 明确拒绝或没有确认 | 保留页签、原行和选择。拒绝显示服务本地化消息。结果不明提示核实，引导重新打开该名单，不触发成功回调 | 不根据缺行推定删除成功，不自动重发、反向写入或扫描全部页。重读只展示服务端当前事实 |

**反馈只由一处触发。** 这两表的候选请求和单关系写入在模块 service 使用现有 `errorTip: 'never'`，由有效回调调用 `Tips.error`，名单读取保留页内 `ErrorState`。共享客户端继续处理 401 跳转，页面不叠加提示。业务码和本地化消息沿用 `apiErrorBody`。客户端可能直接抛出业务封套，也可能由 HTTP 错误携带封套。仅在服务确实返回拒绝时展示拒绝原因。离线异常也有顶层 `code`，不能据此断定请求被拒。候选读取失败只提示读取问题。

写入以原 API 成功封套为准。Skill 删除返回含 `deleted` 的对象，MCP 删除返回空对象，两者均为合法成功响应。模块 service 遇到缺失确认的响应不得按成功处理。离线、超时、断连及无法判定的响应均提示结果未确认，沿用中英文词条。

**P1 复核结果。** 两域保留各自的名单读取、搜索和反馈。试用公共 Hook 后，请求、状态、渲染和清理轨迹一致，MCP 翻页 P99 两轮均升高，撤回抽取。[配对采集](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.025-paired.json)和[还原后复测](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.025-rollback-summary.json)显示同一源码也有较大波动，无法确认零回退。Skill 授权后保留产物重读，同版本的待审产物可能在授权期间被驳回。保留列、权限来源、确认、写入、空态和父级回调的领域差异。

#### CMP-02 任务分页

**P0 控制器和面板同批修正。** `backgroundState.ts` 和 `taskCenterState.ts` 目前先发布新页码，再进入 `requestList`。订阅者此时已能读到错页。改由本次读取一次发布目标查询、加载态和相应数据，沿用现有 `epoch`，无需另建查询缓存。

| 触发 | 发布与请求 | 失败及重读 |
|---|---|---|
| 首次读取、换页、变更筛选或页大小 | 目标查询变化清行、总数和旧错误，进入 LOADING。筛选或页大小变化回首页。切换授权范围同时清旧徽标和徽标错误 | 失败保留目标，发布 ERROR。重试按该目标读取，成功后以服务页码、页大小、行和总数为准 |
| 同查询刷新 | 有仍可见的行时保留数据。两面板的刷新和重试均调用现有 `refresh()` | 临时失败保留同页行并显示读取错误。明确不可见时清旧行与总数。只有 READY 且无列表错误才跳过同页或同页大小操作。同页大小重试不得把目标重置为首页 |
| 并发、切换和销毁 | 定时列表与徽标并行，分别处理成功和失败。每次新读取或销毁使此前请求过期 | 旧成功、旧错误均不得覆盖最新结果，徽标失败不触发列表补读。详情、子任务和执行记录保留各自的序号 |

`BackgroundTaskListPanel`、`ScheduleListPanel` 目前按非首次加载且无行显示空态，普通失败也会命中。仅在 READY、无列表错误且无行时显示成功空态。不可见提示沿用 `isNotFoundCode`，其他读取错误保留重试。V4 同时检查订阅的每次快照和面板渲染。

**P1 只共享等价计算。** 两张列表和 `listFires` 从已有的 `taskCenterState.ts` 复用 `pageQuery`，列表和历史各自保留首屏大小与页码归一化。见[抽取前](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.027-before.json)与[抽取后](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.027-after.json)的参数及订阅帧。筛选、徽标、订阅与子请求归原控制器。单行重复无需另加包装。

#### CMP-03 下载反馈

**已停止抽取保存反馈。** 手工构造同一产物 ID 对应多个版本时，原单飞逻辑共享反馈。写侧连续生成的 100 个版本都有独立产物 ID。按 §4.2 保留组件边界。单独修复迟到保存，在受控回放每轮 22 个场景中，9 个旧目标保存降至 0，有效保存保持 7 次。文件落盘与真实键盘操作仍由 S-04 验收。

原拟让 `TaskArtifactList`、`CompactTaskArtifactGrid` 和 `ScheduleDetailPanel` 中的 `RunFileList` 从原状态读取单个 `ArtifactDownloadEntry`，共用成功文案和带 `role="alert"` 的失败反馈。保留 `artifactErrorKey`、`artifactErrorNeedsCode` 和原始未知码。前两处仅在按钮行为等价时共享按钮。定时执行保留自己的按钮位置、下载中文案、逐文件分发的全部下载与交付汇总。

`TaskCenterPage` 按 `client` 创建下载控制器。定时执行与后台详情共用执行变更回调，历史跳转、直接换目标、切组、子项消失或刷新被拒时失效旧请求。同目标重读或暂时失败允许继续。发起、成功和失败时核内存中的 CHAT 身份与本次执行，覆盖身份清空或切换到页面重绘之间的间隙。下载参数仍含版本和校验值，`entries` 与单飞按产物 ID。

#### F04 测试工具链

`tests/frontend/test_*.py` 中 40 个文件涉及 esbuild。按顶层函数签名与去掉文档字符串的 AST 归组，五组共 50 份定义，分布在 36 个文件。下表的 90 个调用点按文件内直接调用统计，不能当作运行次数、用例数或净减行数。

| 现有辅助 | 定义 / 调用点 | 直接迁移到 `tests/frontend/toolchain.py` 的边界 |
|---|---|---|
| `_toolchain_problem` 常规 | 34 / 59 | 先查 Node，再查前端目录下的 esbuild 可执行文件，返回原跳过原因或空值。调用方保留原跳过时机 |
| `_toolchain_problem` 短提示 | 2 / 2 | `test_capacity_webchat_stop_command.py` 和 `test_capacity_webchat_thinking_indicator.py` 共用检查顺序，保留两种缺失时的原短提示 |
| `_bundle(..., aliases=...)` | 7 / 13 | 真实依赖链接已存在时复用，保留别名顺序、ESM、Node 平台和 `createRequire`。返回输出路径，含 `test_capacity_webchat_webchat_layout.py` 的 CSS 入口 |
| `_bundle(..., with_stub=...)` | 3 / 6 | 后台任务、定时任务和触发历史各有逻辑与渲染两个入口。逻辑显式传 Semi 替身别名，渲染无替身。原调用方提前建链接，合并到上一行的打包函数后只保留一次链接准备，原调用点无需返回值 |
| `_compile_tsx` | 4 / 10 | 模型管理、创建、测试结果与任务图标使用独立编译函数，保留 TSX loader、完整 external 列表和 UTF-8 产物文本返回，不引入真实打包依赖 |

提取检查、打包与编译。按 U13，原先部分 Python 调用在解析坏 JSON 时丢弃 stderr，补核同形 Node 子进程的失败诊断，只有参数、输出、错误处理与清理等价时才复用。失败保留退出码与经脱敏的诊断，不把原始输出写入日志。跳过原因按原文验证，编译、运行或断言失败必须失败。保留每例 `tmp_path`、工作目录、原始文件名、退出码和 stderr，JS 驱动、替身内容及业务断言留在原文件。`test_capacity_webchat_frontend_wiring.py` 和 `test_capacity_webchat_settings_ui.py` 的独立打包签名不随环境检查一起合并。浏览器机检使用 esbuild 包，不能用可执行文件存在代替包检查。

实施核对的 43 个 Node 入口中，29 个使用默认环境并返回 JSON 对象，可共用执行与解析。其他 14 个保留独立参数或诊断。另有 16 个浏览器替身打包入口共用相同调用。逐条比对 464 个原测试、子进程参数、目录和链接，见[前后对照](../../../../../.data/acceptance/codebase-simplification/archived-test-data/codebase-simplification.023-comparison.json)。

#### F03 浏览器配置

每域在 `e2e/support` 留一份自己的启动配置和关键用例正则。九个原入口分别直接组合本域配置与入口差异，仍由原文件导出 `defineConfig(...)` 的结果，保留相对目录。共享文件导入时不申请资源，不跨域初始化。入口求值时先调用原 `useIsolatedDatastores()`，再确定本域端口、路径与夹具环境，最后构造各服务的 `env` 快照。下表文件位于 `e2e/`，文件名前加 `playwright.`，后加 `.config.ts`。

| 全量 | 关键 | 回归 | 必须保持的差异 |
|---|---|---|---|
| `webchat` | `webchat-e2e` | `webchat-regression` | 全量显式 Chromium 能力，关键入口保留 `E2E_WAIT_SCALE` 等待倍率，回归的 `capacity-recovery.spec.ts` 依赖普通项目。四服务、入口代理、模型探针和预览共七项。保留临时工作根、分进程 Skill 缓存、回环直连与夹具地址 |
| `run-observability` | `run-observability-e2e` | `run-observability-regression` | 仅匹配 `run-observability.spec.ts`。Worker、Console、预览三项，保留端口偏移、不同租户与角色、种子文件、Console 产物根和原有等待配置 |
| `task-schedule` | `task-schedule-e2e` | `task-schedule-regression` | `tests/task-schedule` 使用 Worker 与 `tests.e2e.app` 两项，保留现有地址及整租户串行清理，不引入额外预览服务 |

**V2 先验证行为再抽取。** `test_e2e_suite_contract.py` 仅读顶层配置，`test_capacity_webchat_browser_harness.py` 还匹配入口源码。复用后者的独立 Node 进程求值方式，仅替代配置机检中的 Playwright 装配和建库命令，原配置和夹具代码真实求值。保留其他域、构建顺序、定位符和夹具来源检查。单引号插值检查扩至共享文件。

1. 每个入口用干净环境求值，记录一次存储申请。更换进程并继承该轮环境再求值，不能再申请或提前释放，端口、临时根和内部身份与父进程一致。单独验证 `--list` 零建库。验证 `globalTeardown` 和创建进程退出兜底，异常清理不能删除其他轮次资源。
2. 对照求值后的服务顺序、命令、工作目录、就绪地址、环境、时区、串行数、等待、项目与清理入口。正则保留表达式和标志，路径按原配置目录解析。凭据只比较相等关系。用错误时区、预览去掉 `--strictPort`、误用开发服务、错指 Console、子进程二次建库等反例校验。
3. 真实 Playwright 分别 `--list` 收集，按文件、完整标题和场景编号核对逐入口顺序与重复次数。关键入口 `grep`、回归 `grepInvert` 按业务用例去除项目差异后应互斥且合计覆盖全量，项目与依赖单独核对。缺项或基线已有交叉都要查明，不借精简改筛选规则。机检、真实收集与人工浏览器结果分开记录。

### 3.5 组件接口契约

| 组件 | 输入、输出与职责 | 迁移边界 |
|---|---|---|
| CMP-01 | 保留 `skillId` 或 `serverId`、`userScope` 与 `onChanged?()`。Skill 子表必传 `canManage: boolean`，由原 SideSheet 传已归一化值。候选读取受同一权限判断约束 | 保留 `SkillGrantItem`、`McpGrantItem`。写成功后按 CMP-01 处理选择和当前页，等名单刷新结束并通知仍匹配的父级一次。刷新失败按读取错误处理，不能重发写入或再次通知 |
| CMP-02 | 已有 `setFilter`、`setPage(number)`、`setPageSize(number)` 均返回 `Promise<void>`。共享 `pageQuery(page, pageSize)` 返回 `WebchatPageQuery` | 页码不低于第一页，页大小为正才带入。初始值沿用 `TASK_CENTER_PAGE_SIZE`，后续以服务返回为准。筛选字段由各自端口决定 |
| CMP-03 | 保留 `artifacts: readonly TaskArtifact[]` 和 `onDownload(artifact)`。网格与完整列表使用 `state`，定时文件列表使用 `downloads`。反馈片段只读当前 entry，按钮只回传原产物 | 由现有控制器负责单飞和浏览器保存。版本、校验值、文件名原样传递，不能回退到最新版本。下载中、失败与已触发保存互斥 |

迁移时更新所有真实使用方、测试驱动及直接导入。Skill 子表和调用点同批迁移，事件与 URL 不变，不留兼容分支。回退时整体恢复相应组件、Hook、调用方、测试和构建产物。持久格式演进、回填为 N/A，不新增存储和本地缓存键。

### 3.6 状态与数据流

#### 请求所有权

| 来源 | 调用路径与唯一事实源 | 拒绝过期结果的条件 |
|---|---|---|
| 授权页签 | `services/skills.ts` 与 `services/mcpServers.ts` 各自的 `listSelectedUsers` 读取 `/skills/{id}/users` 或 `/mcp-servers/{id}/users`，`addSelectedUser`、`removeSelectedUser` 对末尾指定的 userId 单项写。候选走 `user-identity/services/users.ts` 的 `listUsers` | 资源域、ID、登录身份、管理权、授权范围或挂载实例变化即废弃旧请求。每次列表读取递增本地序号，成功、失败、finally 都比对。候选搜索独立取消和清定时器 |
| 任务中心 | `services/taskCenterApi.ts` 发往 `/webchat/task-center`，`listTasks`、`listSchedules`、`getBadges`、`listFires` 分别读取当前范围。页面仅通过 typed client 消费 | 控制器实例持有 epoch。切目标、更新查询或销毁使旧响应失效。详情、子任务、触发记录和执行详情各自维护序号。徽标与定时列表同一查询范围、独立失败 |
| 产物 | `downloadArtifact` 以产物 ID、版本及校验值读取字节。`artifactDownload.ts` 管理 entries、generation 和未释放 URL | 在途按产物 ID 防重，身份切换和卸载使上一代失效。行标识和请求含版本不代表控制器按版本隔离，同 ID 多版本必须额外核对 |
| 聊天 | `ChatPage` 持有会话和流。任务中心仅在可见时挂载，清理时销毁自己的控制器与订阅 | 不重建聊天控制器，不把刷新任务当作重新发送。完成消息和历史按原 Run 与序号去重 |

#### 不变量与违规处理

| 编号 | 要求 | 违规时 | 验证 |
|---|---|---|---|
| UI-01 | ALL 不拉授权名单和候选。Skill 与 MCP 普通账号只展示可读名单，服务端复核写权限 | 禁止候选请求、编辑入口与越权写入，撤权后废弃旧请求 | V3、B-03 |
| UI-02 | 当前身份、资源和最新请求独占视图写权 | 旧响应、旧异常、旧 finally、旧写回调均不得覆盖新资源。切换后按对应资源重读 | V3、V4、B-02 |
| UI-03 | 单次授权写入由服务确认。名单、详情与主表分别刷新 | 明确拒绝保留原行，结果未知提示核实，刷新失败只重读。禁止自动反向写 | V3、S-02、E-01 |
| UI-04 | 任务页不接管聊天执行，行与页码必须属于同一查询。刷新和徽标独立 | 过期结果丢弃，换查询不沿用旧行，切走清订阅并保留对话 | V4、S-01、S-03、S-06、B-02 |
| UI-05 | 只保存指定的不可变版本，每个文件独立反馈，与交付分开 | 失败不显示已保存，旧身份不触发下载，所有路径释放临时 URL | V4、S-04、E-02、B-04 |
| UI-06 | 测试等价包含收集、筛选、环境和断言 | 任一遗漏、重复或新增跳过均停止本批并复原原入口 | V1、V2、V5 |

#### 失败与副作用矩阵

| 步骤 | 中断后的可见结果 | 重试与证据 | 清理与补偿 | 验证 |
|---|---|---|---|---|
| U01 等待输入与搜索候选 | 当前读取失败清候选并保留读取提示 | 有权限时下次输入重查，核参数、顺序及提示次数 | 取消计时，旧请求不得回填或提示，普通账号零候选请求 | V3、B-02、B-03 |
| U02 读取授权页 | 列表失败展示重试，旧响应可能晚到 | 仅读当前页，保留最后一次查询及错误证据 | 废弃旧序号，ALL 不暴露旧内容 | V3、B-02、B-03 |
| U03 新增授权 | 明确拒绝保留选择。没有确认时可能已提交，显示可读提示 | 只重读对应资源，核目标用户、写次数与审计 | 结束当前提交态，不自动重发或本地插入 | V3、S-02，失联自动验证 |
| U04 确认移除 | 取消无写入。拒绝或断连不先删行，分别提示拒绝或未确认 | 核实服务状态，记录删除与读取次数。当前页缺行不足以证明移除成功 | 未确认不补建、不重发、不触发成功回调 | V3、S-02、E-01 |
| U05 写后刷新列表、通知父级 | 写已成功但列表可单独失败。现有 reload 捕获读取错误后仍通知父级 | 只重试读，分别核对回调、详情和主表刷新次数 | 绑定原资源，切换后不得刷新错误的详情 | V3、S-02 |
| U06 请求任务列表 | 同查询刷新失败保留可见行，翻页、改页大小或换筛选失败不显示旧结果 | 失败后允许同页重试，核请求次数、页码、页大小和行 | 销毁或切换使旧请求失效，错误与成功空态互斥 | V4、S-03、B-02 |
| U07 并发读取定时徽标 | 徽标失败不阻塞列表，旧值仅属同一授权范围 | 下次刷新读取，核列表、徽标各自结果 | 不清空成功列表，切换范围立即清旧徽标 | V4，自动 |
| U08 打开详情与子项 | 部分内容成功，其他分区失败或目标已切换 | 只读重试，保留当前目标、分区错误及触发顺序 | 变更目标使旧请求失效，按需读取执行 | V4、S-06、B-02 |
| U09 订阅与离开任务中心 | 任务读取未完成，对话仍在生成 | 返回读取当前服务状态，核聊天记录及消息次数 | 退订并 dispose 任务控制器，不取消聊天 | V4、S-03 |
| U10 下载单个文件 | 可能只有部分文件成功，失效身份或版本不能保存 | 用户仅重试失败项，仍绑定相同版本，核下载参数及文件内容 | 防重复点击，旧 generation 的响应丢弃 | V4、S-04、E-02 |
| U11 创建 URL 并触发浏览器保存 | 回调可能抛错，成功态只代表已触发保存 | 保留可读错误、文件名与释放次数。用户再次操作前核本地下载记录 | finally 释放 URL，reset 和 dispose 兜底 | V4、E-02 |
| U12 建临时目录、链接与编译 | 工具缺失按原原因跳过，编译失败可留下半成品 | 独立目录重新编译，保留退出状态和 stderr | 使用每例 tmp_path，不删除链接指向的依赖 | V1，自动 |
| U13 执行 Node 驱动 | 非零退出、坏 JSON 或断言失败 | 该例明确失败，保留脱敏输出和原用例身份 | 等待退出，异常时回收进程和临时产物 | V1，自动 |
| U14 配置求值和分配隔离资源 | 可能已建库或目录，子进程重复求值 | 继承本轮环境，不重复分配。比对初始化次数和脱敏后的路径对应关系 | 只回收本轮拥有的资源，仅收集时不建库 | V2，自动 |
| U15 启动服务和执行用例 | 部分服务已起，余下未就绪或用例失败 | 保留启动顺序、退出信息和失败证据，换隔离环境再运行 | 停止已启动的服务，禁止复用开发进程 | V2、S-01、S-06 |
| U16 退出和全局清理 | 中断可能留下端口、库或目录 | 保留原始错误和清理诊断，核实归属后单独清理 | 复用现有 teardown 与残留检查，不清共享环境 | V2，自动 |

#### 性能与资源

- 采用后端设计 §3.7 的生产副本、负载、隔离数据库和测量窗口。按同一批用户操作核对 HTTP、SQL、逻辑块、物理 IO、CPU、成功率、吞吐和延迟分位数，覆盖首屏、翻页、搜索和写后刷新，故障另测。缺样或结果不稳定不判通过，前端减少请求不能替代 FEAT-07 的数据库实测。
- V3 验证 ALL 零名单及候选请求、只读账号零候选及写请求。稳定视图下，单次成功变更后 Skill 的名单、详情、产物页和主表各读一次，MCP 的名单、详情和主表各读一次。核对父级重绘没有额外候选和名单请求。仅在产物页新鲜度、错误反馈和其他视图均等价时，才省去无关重读。两域分别用隔离的错配关系和软删用户核验分页前过滤及写后重读。服务端校验用户与关系的租户归属，前端不做二次筛选。按后端设计 F13 分别核对 Skill `list_with_users`、MCP `list_grants` 的字段投影和租户、可见范围、排序与计数，确认没有延迟补查。
- V4 每次有效后台列表读取发一个请求，定时列表并行请求一次列表与一次徽标。成功同页跳过零请求，失败重试只执行一轮。按文件核对在途请求数和字节数。
- 保留搜索防抖与候选页大小。相同行数和输入节奏下对照渲染次数、加载时长、订阅和未释放 URL。列表与产物渲染按页线性，V4 保留定时列表与徽标并发。V1 以 `pytest --durations` 分开比较 setup 与 call，核对编译次数，新增跳过不得算提速。

### 3.7 UI 状态

| 视图 | 加载中 | 空态 | 错误态 | 成功态 |
|---|---|---|---|---|
| 授权列表 | 保留 DataTable 加载与提交按钮反馈 | Skill ALL 用 EmptyState，MCP ALL 用 Banner。SELECTED 空表沿用各自提示 | 读失败可重试，写拒绝和结果未确认分别提示，不伪造行变更 | 授权行与时间可读，编辑仅限管理员，保留原分页 |
| 远程候选 | 沿用防抖，保持选择 | 无匹配时无候选 | 失败清候选并显示原提示 | 显示名称和用户编码 |
| 任务列表、详情 | 首次和切查询显示加载态，同查询刷新不闪空 | 仅读取成功且无行时显示空态 | 区分不可见、无数据可用的读取失败、同查询刷新失败和徽标失败 | 服务端页码、总量、详情和分项状态 |
| 下载 | 当前按钮 loading，保留各布局原文字 | 无文件时沿用所在页面空态 | 可读错误，未知码保留原回退和播报 | 仅相应文件显示已触发保存，业务状态不变 |
| 对话 | 等待首字时保留占位和计时，首字后撤下 | 新会话保持原引导 | 原断流与恢复反馈 | 任务中心返回后同一对话继续显示，刷新无重复 |

### 3.8 样式方案

复用 `components/common`、`styles/app.css`、现有主题 token、布局类和断点，不新增固定宽度或颜色。保留主列表操作区、详情页签、网格与列表的布局差异。授权表保留显示字段和确认动作，长文件名与多语言换行不遮挡操作。

### 3.9 可访问性与兼容性

在现有受支持浏览器和真实构建中检查中英文、亮暗主题、窄屏、Tab 键可达、键盘确认与取消、焦点回到原操作。下载按钮可访问名称包含文件名，失败保留 `role="alert"`。组件层通过用户可观察的角色、文案和交互断言验证，浏览器场景不依赖源码、选择器或像素值。

## 4. 风险与依赖

### 4.1 评审优先质疑的三项风险

| 风险 | 已发现的差异和处置 | 验证 |
|---|---|---|
| 权限与请求归属丢失 | 先录制两域末页删空、切换 ALL、操作中换资源和两列表翻页失败的行为。修复权限、提示与错页后单独验收，再决定是否抽取 | V3、V4、E-01、B-02、B-03 |
| 下载成功状态串到其他版本 | 保留现有在途策略，覆盖同名异 ID 和同 ID 不同版本的回放。若有串用，暂停相关复用，单独处理行为修正 | V4、S-04、E-02 |
| 配置抽取遗漏用例或破坏隔离 | 保留入口、目录、筛选、依赖、收集模式与清理副作用，逐入口核对 | V1、V2 |

### 4.2 未决问题

| 问题 | 是否阻塞 | 负责人及确认方法 |
|---|---|---|
| 授权变更后产物页是否必须同步刷新，末页删除及切换资源时的回调顺序 | 只阻塞对应 P1 精简 | Console 维护者通过真实角色、并发产物变化和受控读取失败确认页面及回调等价，证据不足保留原读取 |
| 同 ID 多版本在同一下载控制器内能否并存 | 正常写入为每个版本分配独立产物 ID。越过该约束构造的同 ID 多版本会共用反馈，保留原版本与校验参数，暂停抽取 | WebChat 与产物维护者核对服务返回、详情切换和在途回放 |
| 占位页和相关词条是否存在动态或仓外引用 | 只阻塞删除 | 前端维护者追踪 `main.tsx`、动态导入、词条拼接、部署入口、构建结果和所有测试 |
| 九个入口实际用例是否互补且顺序未变 | 阻塞配置合入 | 测试维护者逐入口对照新旧收集结果，另验证原有等待、隔离及清理 |

### 4.3 验证与回退

下列路径相对仓库根，按受影响范围附加到 `uv run python -m pytest -q`。迁移后应运行全部受影响文件，以下列出可直接复核的代表入口。

| 组合 | 现有测试 | 增补验证与人工场景 |
|---|---|---|
| V1 | `tests/frontend/test_capacity_webchat_activity_ui.py tests/frontend/test_capacity_webchat_composer_uploads.py tests/frontend/test_capacity_webchat_webchat_layout.py tests/frontend/test_capacity_webchat_stop_command.py tests/frontend/test_capacity_webchat_thinking_indicator.py tests/frontend/test_task_status_icons.py tests/frontend/test_async_skill_background_task_center_ui.py` | 五组所有消费点对比收集身份、参数、断言和跳过原因。缺工具、打包失败、真实组件和替身分开核对。S-01 复验上传与对话 |
| V2 | `tests/frontend/test_capacity_webchat_browser_harness.py tests/frontend/test_e2e_suite_contract.py` | 按 §3.4 核对九入口求值、反例、收集、隔离和清理。真实浏览器另按 S-01、S-03、S-06 手工验证 |
| V3 | `tests/frontend/test_api_client_contract.py tests/frontend/test_common_tips_contract.py tests/frontend/test_mcp_user_scope_contract.py tests/frontend/test_skill_user_scope_contract.py tests/frontend/test_agent_detail_relation_pagination_contract.py tests/console_mcp/test_user_scope_api.py tests/console_skill/test_user_scope_api.py` | 在替换源码位置断言前先用服务调用与组件行为验证对应约束。两域核撤权、末页、详情乱序、写中换页或换资源。让原拦截器处理业务封套、HTTP 拒绝、401、离线和提交后失联，分别核提示次数。写成功后列表与父级读取失败分开验证。真实服务核归属、审计、单次写入，组件核提示与父回调次数。S-02、E-01、B-02、B-03 |
| V4 | `tests/frontend/test_scheduled_v2_task_center_ui.py tests/frontend/test_async_skill_background_task_center_ui.py tests/frontend/test_scheduled_v2_history_artifacts_ui.py tests/frontend/test_capacity_webchat_message_history_ui.py tests/frontend/test_scheduled_v2_workspace.py` | 两列表对照同查询刷新和翻页失败、失败同页再读、成功同页跳过。控制器注入两个 Agent，交错返回旧成功、新失败及旧异常，核对徽标、行和总数。覆盖错误与空态互斥、同页大小重读、卸载、子任务、单项与全部下载交错、换执行后迟到响应、保存抛错与 URL 释放。S-01、S-03、S-04、S-06、E-02、B-02、B-04 |
| V5 | `tests/frontend/test_ui_style_contract.py tests/frontend/test_audit_page_contract.py tests/frontend/test_capacity_webchat_chat_route.py` | 用真实 `SkillPage.tsx` 补足页面外壳覆盖，保留审计真实页面、主题和品牌断言。确认无引用才删 `PlaceholderPage.tsx` 和中英文 `page.placeholder`、`page.planned`、`page.plannedHint`。词条不计代码收益 |

补跑 `uv run python scripts/check_frontend_i18n.py` 与 `npm --prefix apps/console-platform/frontend run build`，后者含类型检查。每项分别记录前后请求和交互，按后端设计 §4.2 回退该批构建并复验原入口。测试配置回退先结束本轮隔离服务，不能删其他任务的资源。

## Spec Compliance Matrix

下列规则已应用到设计，验证仍待实施。

| Spec/Rule | 约束与落点 | 验证 |
|---|---|---|
| `frontend/harness-frontend#RULE-front-001` | §3.6 请求只走服务和共享客户端 | V3、V4 |
| `frontend/harness-frontend#RULE-front-002` | V1 保留上传格式来自配置及非法配置失败用例 | V1、S-01 |
| `frontend/harness-frontend#RULE-front-003` | §3.7 等待首字占位和时钟清理 | V4、S-03 |
| `frontend/harness-frontend#RULE-004` | UI-02、UI-04 身份隔离和切换保流 | V4、S-03、B-02 |
| `frontend/harness-frontend#RULE-005` | UI-04 消息和历史去重 | V4、S-01 |
| `ui/harness-ui#RULE-ui-001` | §3.3、§3.8 主列表、菜单和组件保持 | V3、V5 |
| `ui/harness-ui#RULE-003` | §3.3 主列表 RemoteTable 与嵌入关系表边界 | V3、V5 |
| `ui-detail/harness-ui-detail#RULE-ui-detail-001` | CMP-01 SideSheet、页签与关系生效 | V3、S-02 |
| `i18n/harness-i18n#RULE-i18n-001` | §3.9 保留双语、未知码与原提示 | V3～V5、E-01、E-02 |
| `rel/harness-rel#RULE-rel-001` | U03、U04 单关系提交 | V3、S-02 |
| `auth/harness-auth#RULE-auth-001` | UI-01 资源范围和授权链不可放宽 | V3、B-03 |
| `api/harness-api#RULE-api-001` | CMP-02 列表封套和服务端分页 | V3、V4 |
| `im/harness-im#RULE-006` | UI-05 授权任务与不可变版本 | V4、S-04、E-02 |
| `im/harness-im#RULE-015` | CMP-03 业务、下载和交付各自独立 | V4、B-04 |
| `im/harness-im#RULE-019` | UI-04 完成消息、重放与刷新 | V4、S-01 |
| `test/harness-test#RULE-test-001` | §2.4 真实边界与分层 | V1～V5 |
| `test/harness-test#RULE-001` | §3.6 测试耗时按 pytest durations 归因 | V1 |
| `test/harness-test#RULE-002` | U05、U07 有界等候独立结果 | V3、V4 |
| `e2e/harness-e2e#RULE-e2e-001` | F03 保留域配置，浏览器独立人工执行 | V2、S-01、S-06 |
