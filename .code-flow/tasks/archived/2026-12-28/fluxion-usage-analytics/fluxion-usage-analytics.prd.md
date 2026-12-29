# PRD · Fluxion 用量分析

> **文档编号** PRD-20261228-01\
> **版本** v0.6\
> **日期** 2026-12-28\
> **状态** 已确认进入设计

## 1. 文档控制

v0.1 基于用量分析 Demo 建立需求草稿。v0.2 根据评审反馈更新访问方式、七档规模、Trace 关联维度与历史数据口径。v0.3 将 Run 导出归入现有能力复用，明确本次新增的缓存用量字段。v0.4 将分档口径改为 Run 输入 Token。v0.5 简化趋势、缓存命中卡和列表维度，增加组合筛选与每页条数。v0.6 按验收反馈收敛为用量看板、现有 Run 详情与原下载入口。

## 2. 背景与目标

现有 Console 概览已有模型输入、输出 Token 聚合，运行观测已有 Run 详情和诊断导出。用户需要从高消耗请求或高消耗时段直接定位 Run，查看现有执行详情，并下载单次执行的证据进行离线分析。

验收以一条完整路径为准：在所选时间范围内发现高消耗 → 按档位或小时筛出请求 → 翻页定位目标 → 由 Trace ID 打开同一 Run → 下载可与看板核对的 Run JSON。

## 3. 用户与场景

任一已登录的 Fluxion Console 账号可查看所属租户的用量。Run 详情沿用现有可见范围，Run 导出沿用管理员门槛。

| 编号 | 用户故事 | 优先级 |
| --- | --- | --- |
| US-01 | 作为排查用量的 Console 用户，我希望按时间、用量大小、用户和 Agent 找到高消耗请求，缩小排查范围。 | P0 |
| US-02 | 作为排查用量的 Console 用户，我希望从档位或热力图定位单次请求，查看其用量和现有执行详情。 | P0 |

## 4. 功能需求与验收

| ID | 功能 | 用户故事 |
| --- | --- | --- |
| FEAT-01 | 查询与列表 | US-01、US-02 |
| FEAT-02 | 趋势、热力图与用量分档 | US-01、US-02 |
| FEAT-03 | Run 定位与现有导出 | US-02 |
| FEAT-04 | Token 与缓存口径 | US-01、US-02 |

### FEAT-01 查询与列表

- [ ] 概览页提供「运行概览 / 用量分析」两个 Tab。用量分析页签右侧固定提供今天、近 7 天、近 30 天与自定义范围，指标区显示总 Token、请求次数和缓存命中率。
- [ ] 提供请求、用户、Agent 三种列表维度。请求以 Run 为单位，Trace ID 用于定位执行。用户和 Agent 汇总可下钻到匹配的 Run。
- [ ] 页签右侧支持用量档位、用户、Agent、日期组合筛选，统一作用于指标、趋势、分档、热力图和列表。热力图小时与汇总对象可继续下钻到请求列表。分页默认 50 条，可选 100、200 条。历史资源名称缺失时仍可按 ID 查询。

### FEAT-02 趋势、热力图与用量分档

- [ ] Token 趋势展示总输入、缓存读取和输出。缓存读取作为总输入的子集单独展示。热力图按日期 × 小时显示总 Token，滚动时固定小时刻度，点击格子可按平台时区下钻到请求。
- [ ] 按单次 Run 的输入 Token 总量分七档，包含缓存读取在内的全部输入。档位图展示匹配请求次数，用量档位在页签右侧筛选。

| 档位 | 典型输入 Token |
| --- | ---: |
| 极小 | 0.5K |
| 小 | 1K |
| 中 | 5K |
| 较大 | 10K |
| 大 | 20K |
| 很大 | 50K |
| 超大 | 100K |

- [ ] 同条件下，图上的档位或小时与下钻中的请求集合可核对。空数据、实际零用量与采集缺失可区分。时间归桶建议见第 7 章。

### FEAT-03 Run 定位与现有导出

- [ ] 由请求的 Trace ID 打开对应 Run。沿用现有 Run 详情，按列表所选请求的 Run ID 打开。
- [ ] 从看板定位到 Run 后，管理员可通过现有「导出运行链路」操作下载同一 Run。原有报告中的执行标识、消息事件、时间线和逐次输入/输出 Token 可继续用于离线分析。
- [ ] 看板和现有导出保留已知用量。历史 Run 缺缓存用量时仍提供已知输入和输出。未终结、保留历史缺失或导出裁剪时，界面和 JSON 显示对应限制；已知遗漏量可核对，未知量显式标记。符合现有导出预算与凭据脱敏规则。

### FEAT-04 Token 与缓存口径

- [ ] 新采集的逐次缓存用量随现有 Run 导出的结构化报告提供，用于和看板对账。明确上报的 0 和未上报分别保留，历史记录继续提供已有的逐次输入和输出。
- [ ] 以 Fluxion 实际调用记录为用量证据，同一条调用只汇总一次。总量以有效输入加输出为统一口径，缓存读取是输入的子集；`reasoning_tokens` 等输出细分项计入供应商已报的输出总量。失败、取消、重试或续跑按各自实际留存的调用证据处理，缺失值保留为未知。
- [ ] `prompt_cache_hit_tokens` 与 `prompt_tokens_details.cached_tokens` 是同一缓存命中量的两种表示，每次调用只取一个有效值。未缓存输入 = 输入 − 缓存读取；供应商的 `prompt_cache_miss_tokens` 可用于对照。样例输入 31、输出 46、总量 77，两种命中字段均明确为 0，未缓存输入 31，缓存命中率 0/31 = 0%。
- [ ] 看板缓存命中率用「缓存命中 / 总输入」，包含未上报缓存的已知输入。以输入 31 命中 0、输入 69 命中 30、输入 100 缓存未报为例，看板为 30/200 = 15%。没有缓存上报或总输入为零时，比率呈现为未知。Run 明细和调用覆盖仍按已上报的缓存字段核对。
- [ ] 部分上报时标明已记录 Token。输入不完整的 Run 仍可在请求列表查询，暂不归入七档。输入完整即可分档，输出和缓存用量按实际可用情况展示。

## 5. 非功能需求

| ID | 类型 | 要求 |
| --- | --- | --- |
| NFR-SEC-01 | 授权与租户隔离 | 聚合、搜索、筛选选项、分页结果、Run 详情与下载均由服务端按账号所属租户和现行访问规则校验。验收覆盖普通账号查看本租户用量与 Run、管理员导出、普通账号直接调用导出 API，以及用其他租户的 Run/Trace ID 查询。 |
| NFR-SEC-02 | 内容与脱敏 | 聊天与导出遵循现有保留和内容访问策略。API Key、Authorization、Cookie、访问令牌等凭据不得通过聊天正文、事件、工具结果或导出泄露。用含测试凭据的样本验证详情和 JSON，检查 Token 数值字段正常保留。 |
| NFR-REL-01 | 生产可用性 | 使用目标部署的真实 Fluxion Runtime、Console、数据存储和实际接入的模型端点验收。实测流式与非流式、缺失用量、部分上报、时区边界、跨页定位及同一 Run 的导出对账。记录数据可查时间范围与覆盖，区分现场证据与模拟验证。 |

## 6. 范围与边界

- **范围**　Fluxion Console 用量分析、请求到 Run 的追查，以及复用现有 Run 详情和运行链路导出。基于 Fluxion 自身模型调用链。
- **非范围**　新增权限管理、独立导出入口或导出流程、接入 New API、模型自动分类、周报、估算费用、会话统计。用量分析界面移除独立模型调用统计、指标卡、调用次数列和独立调用明细。逐次用量随 Run JSON 提供。既有运行审计的产品行为以其现行规范为准。
- **交互参考**　[本机 Demo](http://127.0.0.1:5186/) 在 Chrome 上验证了模拟数据的筛选、下钻、热力图和 JSON 下载。生产数据覆盖与部署待验。

## 7. 现有能力、依赖与待确认项

当前工作区源码核对基于 `a652752c` 及本地工作区。已登记的 `upstream/main` 位于 `9407fca9`，本地落后 41 个提交。以下为静态观察，待设计时复核目标基线及部署。

| 现有事实 | 需求依赖与验收缺口 |
| --- | --- |
| [OpenAI 兼容 Provider](/Users/guxianggao/Documents/Work/fluxion-harness/packages/agent-core/src/muad_agent_core/model/openai_provider.py) 的整包与 SSE 解析只提取 `prompt_tokens` 和 `completion_tokens`。SSE 可读收到的 usage chunk，当前流式请求未显式发送 `stream_options.include_usage`。 | 实测目标供应商的实时与流式尾包、无 usage 的结束方式、字段别名和异常值。网关样例仅证明该次响应带缓存字段。核对重试、续跑和历史数据的覆盖。 |
| [Runtime 模型审计](/Users/guxianggao/Documents/Work/fluxion-harness/apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py) 的逐次用量行含租户、Run ID 和可空输入/输出，Run 记录有 Trace ID、用户、Agent、状态及渠道信息。[概览查询](/Users/guxianggao/Documents/Work/fluxion-harness/apps/console-platform/backend/src/muad_console_platform/application/overview_query_service.py) 通过平台设置取统计时区。 | 验证逐次用量按租户及 Run ID 汇总后能关联正确 Trace。用户名可由平台用户关联；Skill 候选证据是实际执行审计；「场景」用于描述业务用途，当前 Run 记录未见可直接使用的通用业务场景字段。「触发方式」用于区分用户发起、定时触发等执行来源，须核对渠道或关联任务的实际记录。 |
| [Run API](/Users/guxianggao/Documents/Work/fluxion-harness/apps/console-platform/backend/src/muad_console_platform/api/runs.py) 已有按 Run ID 的详情、事件、导出，现有 Run 详情和事件使用已登录账号的租户上下文，Console 导出另有管理员门槛。[导出报告](/Users/guxianggao/Documents/Work/fluxion-harness/apps/console-platform/backend/src/muad_console_platform/application/execution_export_view.py) 已投影执行标识、时间线与逐次输入/输出；[可见消息投影](/Users/guxianggao/Documents/Work/fluxion-harness/apps/agent-runtime/src/muad_agent_runtime/application/public_events.py) 以用户与助手消息事件为来源。 | 确认各入口的真实聊天留存、Run 归属、脱敏和截断行为。现有 Console 导出默认下载 ZIP，包内含 `report.json`，原 API 也支持 JSON。验收从看板打开同一 Run 后可沿用现有导出，并在原报告中核对新增的缓存用量。 |

**待确认的统计规则**

1. **档位边界**　建议按输入 Token 最接近的典型输入量归档，相邻典型值的中点作为分界，正好到分界值进入较高一档。七档起点依次为 0、750、3,000、7,500、15,000、35,000、75,000 输入 Token。
2. **时间归属**　建议按 Run 创建时间将整条请求归入一个小时。热力图下钻和时间范围筛选沿用相同时间字段与平台时区。
3. **数据核验**　核对首版实际可关联的触发来源、历史可查时段及消息与用量覆盖。可用字段按留存展示，缺失项显式标记。

## 8. Existing Spec Constraints

| Spec/Rule | 对范围或验收的影响 | 状态 |
| --- | --- | --- |
| `api/harness-api#RULE-api-001` | FEAT-01 下钻分页沿用 Console 列表契约。 | applied |
| `api/harness-api#RULE-007` | FEAT-03 的事件、字节预算与导出完整性提示。 | applied |
| `time/harness-time#RULE-time-001` | FEAT-02 统计按明确平台时区，API 时间含 offset。 | applied |
| `secret/harness-secret#RULE-secret-001`、`secret/harness-secret#RULE-001` | NFR-SEC-02 的密钥存储、事件、审计与响应边界。 | applied |
| `model/harness-model#RULE-model-001` | FEAT-04 基于现有 OpenAI 兼容模型链路。 | applied |
| `ui/harness-ui#RULE-ui-001`、`ui/harness-ui#RULE-001`、`ui/harness-ui#RULE-003` | FEAT-01/02 的 Console 导航、共享时间过滤、列表及看板规则，设计阶段结合入口适用。 | applied |
| `ui/harness-ui#RULE-002` | 第 6 章所述独立模型调用界面调整限于本用量分析需求。 | applied |
