# Agent Tools 需求与设计复核

## 等价优化实测

2026-12-26 · [需求范围](agent-tools-package.prd.md) · [后端设计](agent-tools-package.backend.design.md) · [任务](agent-tools-package.md) · [人工场景](agent-tools-package.scenarios.md)

**本期只接受功能等价且可证明有收益的优化。** 前三节保留实施前预研，表中的“当前”指预研时的原版。[实施基线](#task-001-实施基线)和[合并复测](#task-023-合并复测)使用固定版本与负载，最终判断以合并复测为准。工具定义移动本身不计作提速。本地结果不能外推到生产。

### 本人任务列表的查询成本

TASK-008。入口为 Worker 的 `TaskService.list → api/tasks.list_payloads`。当前分页、总数各查一次，`child_progress` 和 `artifact_presence` 分别读取子任务，最后按任务统计不同逻辑文件个数。候选保留分页和总数，合并后三次查询。用本页 ID 限定任务和直接子任务，一行一次判断有效产物是否存在，复用 `CURRENT_TASK_OUTPUT`、租户、未删除条件，并排除空逻辑文件 ID，等价于原去重计数大于零。按直接父子关系计算进度和文件标记，父子同页时各算各的直接关系。空页直接返回原有总数。

本地 dev PostgreSQL 同一只读、可重复读快照，按同租户、同创建者取未删除任务，每页 20 条。2,421 条记录分为 122 个非空页，再取首个空页。样本累计覆盖 2,019 个直接子关系、122 个有文件标记的列表项，单页最多涉及 49 个直接子任务。逐页比对完整返回对象、次序和总数，123 页均一致。未比对线上数据或并发写入期间的结果。

| 范围与指标 | 当前实现 | 三次查询候选 | 观察 |
|---|---:|---:|---|
| 每个非空页 / 空页的业务 SELECT | 5 / 2 | 3 / 2 | 空页继续跳过关联读取 |
| 遍历 123 页一次的业务 SELECT | 612 | 368 | 减少 39.9% |
| 遍历一次的共享缓冲区命中次数 | 215,429 | 154,554 | 减少 28.3% |
| 单页 P50 / P95，毫秒 | 11.160 / 14.473 | 10.209 / 14.061 | 分别下降 8.5% 和 2.8% |
| 四轮业务读取累计耗时，毫秒 | 5,763 | 5,202 | 下降约 9.7% |

用 SQLAlchemy 记录业务语句，首轮按原绑定参数另跑 `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)`，累加各语句执行根节点的块数。两组共享块读入、临时块读写均为零。共享命中包含重复访问，不能据此推断物理磁盘读取下降。随机打乱页序（种子 42），同页交替先后次序，去掉首轮后各测 492 次。计时覆盖会话、查询、对象装载和返回值组装，连接与外层只读事务已建立，不含鉴权、HTTP、模型和消息投递。

**尾延迟仍需复测。** 四轮中第三轮全页 P95 从 13.109 升至 14.344 毫秒。另一组单测空页的 P95 从 8.123 升至 8.827 毫秒，空页两组 SQL 完全相同。应控制并发和后台负载，分开复测空页、首页、深页和高扇出页。合计值不能抵消可重复的局部退化。

另外两组独立对照均在本地执行，绝对耗时不能跨组比较。

- 保留独立文件查询，仅合并两次子任务读取时，非空页为 4 次 SELECT。首页与第 50 页的共享命中分别由 971、1,655 降至 680、1,364。三次查询候选在相同页的命中为 453、1,159。生产分布未知，需另测相关子查询的实际循环次数、子任务返回行数和内存峰值。
- 取不同创建者范围的首页，交替预热两轮，再各测 60 次。范围内有 1、5、15 条记录时，当前与三次查询候选的 P50（毫秒）分别为 8.118 → 6.930、9.001 → 8.373、11.936 → 10.078，缓冲区命中分别为 42 → 11、194 → 49、648 → 132。样本结果均一致。

### 定时查询和其他按需取列

TASK-009。在同一租户、创建者和 Agent 的 2,385 条未删除任务范围内，复用真实 `DbTaskQuery.list_tasks`，在内存探针里给查询增加 `load_only(..., raiseload=True)`。按原创建时间倒序、ID 升序读取，保留 `result_json` 及原摘要提取逻辑。两组各一次 SELECT，53 列收窄为 11 列。每个上限交替预热 6 轮，再各计时 100 次，输出逐次相等。计时覆盖会话、查询、反序列化和摘要投影。

| 定时列表 | 当前 P50 / P95，毫秒 | 候选 P50 / P95，毫秒 | P50 降幅 |
|---|---:|---:|---:|
| 取 10 条 | 1.513 / 2.070 | 0.932 / 1.516 | 38.4% |
| 取 20 条 | 2.630 / 3.316 | 1.424 / 1.958 | 45.9% |

此前[定时端查询计划实测](#定时端查询计划实测)在取 10 条时全列和摘要列各命中 29 次。此处仅观察到耗时下降，不能由列数推断读块或传输字节的变化。定时端仍只收 `limit` 或任务编号，保持原范围和返回结构，不追加总数或遍历。该样本与上面的本人列表相差 Agent 条件。

以下仅核对了当前选列及调用方访问的属性，**未实测收益**。

| 任务 | 现有读取和使用范围 | 必须补测 |
|---|---|---|
| TASK-008 详情 | `TaskService.detail` 每个子任务读取 53 列，`_child_payload` 和计数只需 `id/status/item_key/create_time` | 本人、管理详情，空子集、多子任务、失败计数、待答与事件顺序。主任务与时间线保持完整，禁止逐行补查 |
| TASK-009 定时详情 | `DbTaskQuery.get_task` 与列表共用 `task_summary`，整行 53 列使用其中 11 列 | 存在、未找到、越权、摘要回退和大结果。保持相同错误和查询次数 |
| TASK-017 计划列表 | `ScheduleReadService.list_page` 主查询投影 48 列，列表使用 7 个计划字段、2 个修订字段，另需修订存在性 | 保留外连接、缺修订时跳过、筛选总数、排序、最近执行和待处理信息。核对大配置的传输量和解码成本 |

### 提示词与执行逻辑的局部耗时

下表为本地内存探针，单位为微秒。每行只比较同一输入、同一段代码的处理成本，不累计为整轮耗时。未请求模型或外部服务，未测数据库收益。

| 任务与入口 | 样本及现状 → 候选 | 等价边界与复测重点 |
|---|---|---|
| TASK-007 聊天 `SkillToolSet.search_skills` | 100 个中文技能，10 轮交替中位数。空查询 92.13 → 51.34，多词 96.17 → 95.37 | 无词时直接使用本次完整授权目录。10、100、500 项和 7 种输入的输出或错误一致，保留原匹配、排序、总数和截断 |
| TASK-018 `_catalog_skills` 与 `DefaultPromptBuilder.build` | 100 个短条目渲染 300 → 100 次，目录片段 33 → 12 | 单次生成同时保留丢弃项。空目录、恰满、条数超限、字节超限、首条超限共 5 组合成样本核对了片段和丢弃项。完整提示词仍须逐字节比较，保留日志与指标，检索使用完整授权目录 |
| TASK-019 `tools/pipeline.py` 参数校验 | `current_time` 的两次校验，5 组各 200 次的中位数 688 → 351 | 同一次调用复用校验器，钩子前后各校验一次。5 组输入含多错的 `schema_problem` 相同，保留原选错规则。补测钩子改参、无效 Schema、动态工具和并发 |
| TASK-020 `MemoryToolSet._definitions` | 三份静态 Schema 的重复生成与模板深拷贝 464 → 40 | 样本内容一致，按开关装配，身份、处理器和可变对象隔离。`_recall_payload` 重复序列化的收益尚未测量，另核对 UTF-8 字节边界、截断标志和超限错误 |
| TASK-021 `ToolRegistry.model_tools` | 30 份合成定义，5 轮列表构造合计 220 → 43 | 仅在同一注册表内复用，新增注册后失效。补测单轮、名称冲突、跨租户和动态 MCP，避免持有旧处理器 |
| TASK-022 `skill_resources.search_literal` | 2,000 行中文、158,890 字节，默认 20 个命中，10 轮交替中位数。隔行命中 631 → 301，无命中 596 → 526 | 发现额外命中确认截断后仍逐行解码。216 组长度、上下文、查询和异常尾部对照一致，未减少文件读取量 |

### 实施时复核

在隔离夹具中按 TASK-001 重建上述数据形状，固定版本和输入，分别记录每个入口的成功、拒绝、空结果、重试与并发。比较完整请求中的提示词、工具定义和顺序，逐项核对返回、错误、权限、事件与副作用。对目标负载分别记录语句、读写块、临时读写、WAL、传输字节、CPU、内存、吞吐及 P50/P95。关键路径的退化、结果差异或无法复现的收益均须单独排查。仅有微测、未覆盖样本或历史回归通过，均不足以通过本期性能验收。

TASK-001 和 TASK-023 在此分别记录实施前与合并后的结果。同一操作、数据分布、身份和负载使用同一组编号。原始记录只保存脱敏的统计与复测方法。各项候选只在其任务的 Verification 中记录单项差异，避免并行写入同一份证据。

#### TASK-001 实施基线

对照版本 `03454706`，macOS arm64，Python 3.12.13，SQLAlchemy 2.0.52，asyncpg 0.31.0，jsonschema 4.26.0，PostgreSQL 15.18，`uv.lock` 摘要前缀 `785eee480e1a`。预先固定以下组合，耗时分别报告，不用 CPU 微测抵消数据库路径退化。

- 隔离库每批重建。主租户 385 个父任务及 2,000 个子任务，首个父任务有 80 个子任务，其余各 5 个。含本次及旧尝试的产物共 2,368 行。另一租户 3 个任务。100 个计划各有 1 个修订及 5 次触发。任务快照和修订均含由固定种子 546 生成的 8 KiB 十六进制文本。
- 业务组合每轮下表各做一次。经 ASGI 访问 Worker 内部 HTTP，智能查询走真实 `DbTaskQuery`。并发 1，预热 5 轮，计时 40 轮，重复 3 批。每次校验 HTTP 状态，另取每项完整业务返回的有序 JSON 摘要，三批一致。每项均一个事务，智能查询两项只读回滚，其余提交。采样时不调用模型、外部脚本或投递渠道。
- 另行用原参数执行 `EXPLAIN (ANALYZE, BUFFERS, WAL, TIMING OFF, FORMAT JSON)`，逐语句累加根节点。下表为三批中位数，块指共享命中，字节为 `record_send` 行体积，排除协议头。基线共享读入、写脏、写出、临时读写及 WAL 均为零。原始 SQL、计划和逐次耗时留在本机临时目录，不写入业务日志。

| 入口 | SELECT | 块 | 字节 | P50 / P95 毫秒 |
|---|---:|---:|---:|---:|
| 本人首页 | 5 | 684 | 182196 | 10.987 / 16.248 |
| 管理首页 | 5 | 874 | 182196 | 12.428 / 17.152 |
| 后台筛选 | 5 | 1005 | 196779 | 12.745 / 18.058 |
| 越界空页 | 2 | 1124 | 20 | 9.004 / 11.658 |
| 小租户 | 5 | 490 | 27251 | 10.404 / 13.115 |
| 第 119 页 | 5 | 1639 | 183976 | 12.521 / 17.628 |
| 本人详情 | 3 | 35 | 736381 | 10.836 / 14.685 |
| 管理详情 | 4 | 252 | 736509 | 11.926 / 16.248 |
| 智能列表 10 条 | 1 | 5 | 90912 | 2.056 / 3.902 |
| 智能单条 | 1 | 3 | 9081 | 1.457 / 2.528 |
| 计划列表 | 4 | 82 | 182940 | 5.601 / 8.717 |
| 计划空页 | 2 | 15 | 20 | 3.125 / 4.976 |

每轮 42 条 SELECT，6,208 个共享命中，2,528,261 字节。三批各 480 次结果有效，累计耗时分别为 4,747 / 4,180 / 4,440 ms，吞吐中位数 108.10 次/秒，测试进程 CPU 中位数 2,902 ms，进程峰值 RSS 中位数 258.67 MiB。RSS 包含测试初始化，不代表单次请求分配。

CPU 另取九项各一次。100 个技能的空查、多词查和默认目录，回显工具双校验，一次记忆注册与 15 项召回，30 工具连续 5 次投影，168,890 字节真实文件的高命中及无命中各一次。单线程按种子 42 打乱顺序，预热 30 轮后测 300 轮，按线程 CPU 时间计三批，耗时 996.975 / 953.618 / 965.689 ms，输出摘要一致。另以 1 KiB / 1 MiB 文本各做 100 次 ZIP 校验、打包并解包核对原文，预热 10 次后打包 CPU 中位数 25.35 / 2133.81 μs。

消费端采用相同夹具再加 1 个其他 Agent 的计划。Console 走真实会话和 ASGI，Gateway 用已验证身份从服务层进入，均经 WorkerClient 直连隔离 Worker。每批预热 5 轮后测 40 轮，三批 720 次结果均有效，三批有序返回摘要一致。Console 任务、计划、空页各含一次既有会话更新时间写入，块数仅统计 SELECT。Gateway 计划汇集 101 条后按授权仅保留 100 条。

| 入口 | Worker 请求 | SQL 含写 | 共享命中 | P50 / P95 毫秒 |
|---|---:|---:|---:|---:|
| Console 任务 | 1 | 9 | 1387 | 18.164 / 23.534 |
| Console 计划 | 1 | 8 | 106 | 11.600 / 15.117 |
| Gateway 任务 | 1 | 5 | 1302 | 12.198 / 15.882 |
| Gateway 计划 | 2 | 8 | 343 | 13.409 / 17.476 |
| Console 空页 | 1 | 5 | 647 | 13.736 / 18.483 |
| Gateway 空页 | 1 | 2 | 104 | 7.749 / 10.160 |

每轮合计 37 条 SQL，3,889 个共享命中，三批耗时 3,298 / 3,235 / 3,187 ms，吞吐中位数 74.19 次/秒，进程 CPU 2,005 ms，峰值 RSS 261.78 MiB。两端模型输入分别用真实 Provider 和 HTTP MockTransport 捕获一次请求，核对原始字节摘要、工具顺序和动态名称。确认与拒绝、内部非定时提问分支另测。未连接真实模型或企微，未进行人工浏览器验收。

#### TASK-023 合并复测

2026-12-26，在同一台本机把 `03454706` 和本次工作区分别装入独立进程，复用 TASK-001 的依赖、隔离夹具及输入。每批重建库，同批两端共享只读样本。按操作与轮次交替先后顺序，预热 5 轮，每批 40 轮，共 3 批。12 个入口各 120 对请求，全部返回预期结果，有序响应摘要和事务边界一致。下表列合并样本，单位为毫秒。

| 入口 | 查询数 | 共享命中块 | 行字节 | 原版 P50 / P95 | 本次 P50 / P95 |
|---|---:|---:|---:|---:|---:|
| 本人首页 | 5 → 3 | 684 → 380 | 182196 → 178392 | 11.14 / 13.00 | 9.19 / 10.87 |
| 管理首页 | 5 → 3 | 874 → 570 | 182196 → 178392 | 12.73 / 14.78 | 10.40 / 11.85 |
| 后台筛选 | 5 → 3 | 1005 → 301 | 196779 → 192768 | 12.54 / 15.07 | 9.15 / 10.38 |
| 越界空页 | 2 | 1124 | 20 | 8.55 / 9.77 | 8.42 / 9.78 |
| 小租户 | 5 → 3 | 490 → 401 | 27251 → 26747 | 9.60 / 11.27 | 8.39 / 9.70 |
| 深页 | 5 → 3 | 1639 → 1302 | 183976 → 179059 | 12.18 / 14.00 | 10.01 / 11.47 |
| 本人详情 | 3 | 35 | 736381 → 15153 | 10.34 / 11.94 | 8.09 / 9.67 |
| 管理详情 | 4 | 252 | 736509 → 15281 | 11.65 / 13.29 | 9.40 / 11.16 |
| 智能列表 | 1 | 5 | 90912 → 1752 | 2.22 / 3.28 | 1.82 / 2.42 |
| 智能单条 | 1 | 3 | 9081 → 169 | 1.64 / 2.03 | 1.55 / 1.91 |
| 计划列表 | 4 | 82 | 182940 → 6280 | 5.40 / 6.49 | 4.84 / 5.92 |
| 计划空页 | 2 | 15 | 20 | 3.02 / 3.58 | 2.98 / 3.76 |
| 整轮合计及各操作分位数 | 42 → 32 | 6208 → 4470 | 2528261 → 794033 | 9.79 / 13.47 | 8.40 / 10.82 |

每轮共享命中减少 28.0%，二进制行体积减少 68.6%。完整计时 12,156 → 10,233 ms，下降 15.8%，吞吐 118.46 → 140.72 次/秒，CPU 7,141 → 6,487 ms。两进程峰值 RSS 分批中位 134.98 → 133.91 MiB。读块按 EXPLAIN 根节点累计，两边缓存已热，物理读入、写脏、写出、临时读写和 WAL 均为零。另按原单进程方法复跑的 1,440 次有序结果和事务也与基线一致。

**消费端**　与 TASK-001 同一流程，每端各 720 次有效操作。各自三批 P50 / P95 的中位数如下，单位为毫秒。

| 入口 | Worker 请求 | SQL 含写 | 共享命中块 | 原版 P50 / P95 | 本次 P50 / P95 |
|---|---:|---:|---:|---:|---:|
| Console 任务 | 1 | 9 → 7 | 1387 → 833 | 18.16 / 23.53 | 15.96 / 17.43 |
| Console 计划 | 1 | 8 | 106 | 11.60 / 15.12 | 9.88 / 12.05 |
| Gateway 任务 | 1 | 5 → 3 | 1302 → 333 | 12.20 / 15.88 | 8.80 / 9.63 |
| Gateway 计划 | 2 | 8 | 343 | 13.41 / 17.48 | 10.70 / 12.08 |
| Console 空页 | 1 | 5 | 647 | 13.74 / 18.48 | 13.29 / 15.37 |
| Gateway 空页 | 1 | 2 | 104 | 7.75 / 10.16 | 7.68 / 8.42 |

每轮 SQL 37 → 33，逻辑读块 3,889 → 2,366，下降 39.2%。耗时中位 3,235 → 2,722 ms，下降 15.9%，吞吐 74.19 → 88.16 次/秒，CPU 2,005 → 1,626 ms，峰值 RSS 261.78 → 261.59 MiB。原有会话更新时间写入、Worker 请求、事务、响应字节及摘要均一致。读块只统计查询。

**检查波动**　计划列表在单项实验中 P95 上升 2.4%，合并复测为 6.49 → 5.92 ms。计划空页在合并样本中上升 0.18 ms，查询数、块数和字节不变。另做三批每项共 420 对，任务空页、计划空页、智能单条的 P50 / P95 分别为 8.45 / 9.39 → 8.39 / 9.42、3.00 / 3.90 → 2.94 / 3.83、1.67 / 2.18 → 1.54 / 2.00 ms。同版对照也观察到 P95 波动，未发现可重复的空页耗时上升。Gateway 空页首轮总时间上升约 1.5%，把任务页固定查询部分移到模块内，身份和授权条件仍每次绑定。450 对复测 P50 / P95 为 7.75 / 8.84 → 7.73 / 8.64 ms，总时间 3545.55 → 3539.76 ms，CPU 2366.12 → 2371.16 ms。空页不计节省。

**模型输入与 CPU**　按基线的注册开关、互斥动作和内部提问分支构造六组请求，分别有 34、29、32、29、9、10 项声明。六组共覆盖 38 个静态名称，业务键、声明及 Provider 生成的请求一起比对，共 336,189 字节，摘要前缀均为 `6acaa6f3aef3`。另在 Runtime 和 Worker 的 HTTP 请求回归中核对原始字节与顺序，覆盖另外两项导出工具及动态 MCP。合计覆盖 40 个静态名称。九项 CPU 组合每版三批各 300 轮，有序输出摘要一致。下表为线程 CPU 微秒，仅覆盖本地函数调用。

| 操作 | 原版 P50 / P95 | 本次 P50 / P95 |
|---|---:|---:|
| 技能空查询 | 113.83 / 124.63 | 64.63 / 74.29 |
| 技能多词 | 93.90 / 103.58 | 90.37 / 100.25 |
| 默认目录与提示词装配 | 82.40 / 88.96 | 53.94 / 61.13 |
| 成功调用与双重校验 | 673.67 / 726.67 | 364.15 / 416.54 |
| 记忆声明 | 482.19 / 576.75 | 49.73 / 58.63 |
| 召回 15 条中文记录 | 157.85 / 166.21 | 44.38 / 50.88 |
| 已预热注册表连续投影五次 | 229.33 / 237.88 | 0.92 / 2.38 |
| 中文资源高命中 | 698.67 / 724.96 | 369.21 / 393.08 |
| 中文资源无命中 | 688.40 / 717.58 | 612.73 / 646.63 |
| 每轮合计 | 3236.12 / 3382.04 | 1656.06 / 1767.33 |

**保留的取舍与未采用的做法**

- TASK-002～006 将静态声明与无副作用的参数处理放入统一包。动态 MCP、权限决策、处理器、存储和投递仍由宿主管理。拒绝、确认、审批重放和等待中恢复走原契约。ZIP 按原输入完成解包核对，不把独立批次的打包波动计作收益。
- TASK-008、009、017 合并本页及直接子任务的进度和文件存在性查询，收窄读取，固定查询结构。没有增加总数查询、跨页遍历或对空页补查。两次读取子任务的做法比合并读取成本高。无授权、他人、缺失、缺修订、重试前旧产物和失败路径单独断言，未混入上述正常读的吞吐。
- TASK-007、018 只省去空查询的无效匹配，单次装配复用预算内条目，保留完整授权目录与首条丢弃告警。千项目录 P50 为 381.31 → 351.94 μs，跟踪分配峰值 112,177 → 105,153 字节，同时持有目录及文案时多占约 13.7 KB。未跨请求复用。
- TASK-019 仍做两次参数校验，仅在同次调用中复用自检过的校验器。Schema 变动或无法判定时重建。原参拒绝复测 P50 471.92 → 471.88 μs，P95 波动约 +0.86%。改写后拒绝、审批重放 P50 分别为 930.92 → 505.54、911.33 → 484.56 μs。保留错误选择、审计和派发次数。
- TASK-020 仅复用静态模板，逐次深拷贝，按 UTF-8 字节核算召回并校验最终封套。TASK-021 按注册表实例复用投影，注册成功后失效。另测 900 组含 30 个工具的完整请求构造，一轮 P50 / P95 为 89.36 / 105.04 → 86.88 / 91.92 μs，五轮 413.85 / 452.33 → 221.17 / 231.13 μs，35,280 字节相同。五轮构造对象 150 → 30，轮间每表多持有约 4,840 字节。释放 128 个注册表后存活注册表及处理器均为零。预热投影数据不能代替整次请求耗时。
- TASK-022 在确认额外命中后停止匹配，继续解码至文件末尾，避免漏报末尾的非法字节或读取错误。无命中与高命中都核对原结果。

**自动化回归**　16 项依次执行 task finish，声明未变，按每项末次结果统计，含交叉覆盖共 2,034 次通过。按文件去重核对，TASK-023 的 12 个文件 202 项，加上互不重复的 Runtime 546 项、Worker 254 项和其他 166 项。共 66 个文件、1,168 项通过，失败和跳过均为零。覆盖所有 59 个声明文件及 7 个补充文件。变更的 Python 文件通过 Ruff，32 个源文件通过 mypy，Console 前端构建通过。未执行仓库全量验收。

最后复查将 Runtime 的草稿包读取与写入、聊天挂起装配与 Runner 构造分开。新增空白来源不触发读写的测试，补充缺身份上下文时不提供聊天提问的断言。用 AST 对比变更文件，新增和修改的函数均未超出 50 行。重新通过 TASK-023、上述 546 项 Runtime 回归和六组声明原文对照。数据库与 CPU 测量在此次整理前完成，测量入口未改动。

**边界与回退**　保留原有 Worker 单选查询授权偏差，详见[后端设计](agent-tools-package.backend.design.md) §3.5。只选列表或详情时，仍可能一并注册两项。定时执行没有开放 `ask_user`。未新增数据库结构、运行时开关、兼容层或存量迁移。回退时将两个宿主、内核、工具包和技能 SDK 一起恢复到原版本。测试未访问生产存量、真实模型或真实企微。浏览器结果与人工验收状态单列在[场景记录](agent-tools-package.scenarios.md)。

### 文档修订时的检查

2026-12-26 在本地工作区（HEAD `1f2ba84d`）检查 v0.8。16 个任务均为草稿。声明测试去重后有 59 个文件，pytest 收集 1,071 项。单独通过现有 `scripts/run_required_pytest.py --forbid-skips` 运行下列现状样本，105 项通过，无跳过。它们不覆盖尚未实现的优化，也不替代实施时的声明测试、真实用户旅程或性能复测。

- 架构和 SDK 覆盖 `test_agent_tools_boundaries.py`、`test_import_direction.py`、`test_tool_registry.py`。
- 内核覆盖 `test_prompt_builder.py`、`test_tool_execution_pipeline.py`、`test_tool_contract.py`、`test_skill_context_window.py`、`test_tool_events.py`。
- 两端覆盖 `test_schedule_tool_policy.py`、`test_agentic_tool_capabilities.py`、`test_time_tools.py`。

## 本轮复核

> 以下保留 2026-12-25 至 26 日前一版的现状调查与方案比较。表中的旧验收方向和修订建议只供追溯。搜索扩展、权限调整、替换查询协议、文件排序及标记、行内游标、恢复与通知规则、WebChat 展示均需独立评审。原 TASK-010 至 TASK-016 不在本期执行范围。本期范围以[现行 PRD](agent-tools-package.prd.md)及[任务文档](agent-tools-package.md)为准。

2026-12-25 基线为 `3cc7ea45`（含当时的本地改动）。2026-12-26 对照 `7f11a36c` 复核工具清单、搜索与迁移边界。[PRD](agent-tools-package.prd.md) · [后端设计](agent-tools-package.backend.design.md) · [前端设计](agent-tools-package.frontend.design.md) · [人工验收](agent-tools-package.scenarios.md)

**优先纠正三处误判。** 重复建设会覆盖已有共享实现。把所有投递问题归成一个分支会误改触发准入。只查看最终数据库字段会漏掉等待前已经记录、恢复后又丢失的结论。下方保留观察到的事实及其影响，本期仅执行现行设计中的等价部分。

路径简写为 Runtime 的 `apps/agent-runtime/src/muad_agent_runtime`、Worker 的 `apps/agent-worker/src/muad_agent_worker`、前端的 `apps/console-platform/frontend/src/modules`。表内「复现」包含构造输入与隔离库探针，不代表真实渠道验收。

### 内置工具清单与搜索复测

2026-12-26 复核 `7f11a36c`。统计各条件下可注册的静态工具名称并集，含互斥的确认与拒绝、仅构造样本可达的 Worker 提问声明，不含动态 MCP、Skill 业务脚本或内部处理函数。Runtime 有 38 个名称，Worker 有 12 个，重合 10 个，去重共 40 个。单次注册仍由本次权限、快照、能力和会话决定。按正常创建入口比较聊天与定时智能执行，两端重合 9 个名称。

| 范围 | 现有证据及结论 |
|---|---|
| 两端同名 | `current_time` 已共用 `muad_agent_core.time_tools.TimeToolSet`。仅搬现有实现并改两端和测试导入。包内已有 `read_attachment/view_image/execute`。技能读取与任务查询的五项仍需收拢。第十项 `ask_user` 分别见 Runtime `human_question.HumanQuestion.definition` 与 Worker `agentic/tools._register_human`，输入和使用场景不同，保留各自声明 |
| Runtime 独有 | `SkillToolSet._definitions` 含 `search_skill_resource`，`BackgroundTaskToolSet._task_specs` 含 `answer_task`。两项工具声明移入 Runtime 子包。资源搜索仍按字面量，回答前仍核对任务和交互身份 |
| Worker 独有 | `ScheduledPlatformTools.register` 注册 `record_result`。`agentic/run.execute_agentic` 对定时和非定时执行都构造 `ListOutputsTool`，只有非定时传入提问端口。两类执行都需验证产物授权 |
| 动态工具 | Runtime `mcp_runtime_adapter.py` 和 Worker `agentic/tools._register_mcp` 依赖实际服务目录及授权。继续动态注册，不能把本次列表冻结成包内的固定能力 |

**搜索退化复现。** 内存构造 81 个授权技能，前 80 个仅描述含「日报」，末项键为 `sales-report`、名称「销售日报」。调用现有 `AgenticSkillTools.search_skills`，并以 `_matches` 和 `bounded_catalog` 对照两版候选规则。数字是该样本处理器返回的条目数，未测真实模型的可见窗口。

| 查询 | 当前 Worker | 原设计使用聊天目录行 | 修订方案模拟 |
|---|---|---|---|
| 日报 | 只返回销售日报 | 返回 58 项，漏掉销售日报 | Worker 保留唯一的名称命中，聊天将其放在描述匹配之前 |
| 空查询 | 81 项 | 58 项 | Worker 仍为原序 81 项，聊天沿用原预算 |
| 信息摘要，匹配前 80 项名称 | 80 项 | 58 项 | Worker 保留 80 项 |
| 仅描述「销售业绩」或仅平台「交易」 | 无 | 命中销售日报 | 无直接命中时，两端均能找到销售日报 |

另测完整名称、键的大小写、键名片段、多词和无命中，共 10 组查询。修订方案保留了这些样本原有的 Worker 键名命中。此处的排序调整和匹配扩展只作历史方案对照。现行 TASK-007 只优化聊天空查询的等价路径。其余实测沿用各自的版本。

**现状回归。** 按源码中的工具声明和任务工具元组核对，40 个静态名称全部见[后端搬迁清单](agent-tools-package.backend.design.md)的 §3.3。2026-12-26 实跑 `test_import_direction.py`、`test_agent_tools_boundaries.py`、`test_time_tools.py`、`test_skill_tools.py`、`test_task_pending_human_answer.py`、`test_schedule_tool_policy.py`、`test_agentic_tool_capabilities.py`、`test_skill_context_window.py` 和 `test_prompt_builder.py`，共 113 项通过。此处只验证迁移前的实现。

### 后台提问入口复核

2026-12-26 从创建入口复核 `ask_user`。Runtime 的 `executor._agent_runner` 在聊天上下文齐备时注册提问。立即后台任务由 `CreateTaskRequest` 限制为 `SKILL`，`worker/dispatch.py` 将其交给技能执行器。调度的 `scheduler/fire.py` 创建 `SCHEDULED` 执行，`application/agentic/run.py` 明确不为其提供提问端口。参数确认发生在聊天中。任务的 `needs_attention` 结论本身不会触发提问。已有待答项仍可通过 `answer_task` 回答。

`test_scheduled_v2_agentic_adapter.py` 的 `insert_task` 直接构造 `IMMEDIATE + AGENTIC`，绕过上述创建契约。用现有请求夹具逐项校验 `TaskType`，仅 `SKILL` 通过。定时工具注册的默认、通配和显式指定 `PLATFORM:ask_user` 样本均没有提问工具。为非定时智能执行样本注入挂起端口才注册。此处仅验证请求和注册，不表示用户可创建此类任务。创建契约、定时策略与答复测试共 10 项通过，与上面的回归有重合。

### 共享实现和重复范围

| 现状 | 代码证据 | 对原范围的影响 |
|---|---|---|
| 典型交互 Runtime 与定时 Worker 可同时出现的内置同名工具有 9 个，具体集合随能力变化 | Runtime `application/executor.py`、`application/skill_tools.py`、`application/task_tools.py` 对照 Worker `application/agentic/tools.py` 和 `run.py`。不含动态 MCP 和非定时人工提问 | 其中 4 个已共享，5 个仍有独立定义。不能用固定数量代替逐场景目录比对 |
| `current_time` 共用 `muad_agent_core.time_tools.TimeToolSet`。`execute` 共用 `muad_agent_tools/shared/execute.py` 的 `execute_definition`、`workspace_result` | Runtime `SkillToolSet._execute_definition` 和 Worker `_register_execute` 传入宿主能力。`muad_agent_tools/runtime/exports.py` 已含两项导出，`ports.py` 已有实际使用者 | 无需重建包、接入依赖、搬迁导出或重写执行工厂。时间工具仅调整模块归属。仍要校准传入的能力与提示 |
| `read_attachment` 和 `view_image` 共享 | `muad_agent_tools/shared/{attachments,archive_reader,member_paths}.py`、`AttachmentPort`。Runtime `application/attachments/tools.py` 分开注册读和看，搜索复用抽取缓存。Worker `application/agentic/run.py` 的 `_attachment_tools` 接入。解析库在函数内加载，抽取使用有界专用线程池 | [A09 / TASK-006](../../2026-12-23/agent-run-effectiveness/agent-run-effectiveness.md) 已落地。Runtime 的附件搜索、写入、交付和创建压缩包仍单独存在 |
| `load_skill/search_skills/read_skill_resource` 及 `list_tasks/get_task` 还有两套定义 | Runtime `application/{skill_tools,task_tools}.py`，Worker `application/agentic/{tools,task_query}.py`、`worker/agentic_skills.py` | 同名只收拢共性。清单字段、错误次序、结果外置与并发边界先锁定。Worker 独有的 `list_outputs` 也纳入盘点 |

### 用户可见问题与证据

| 原编号 | 现状、触发条件与根因 | 验收差距 |
|---|---|---|
| 01 | Worker `application/terminal_tasks.write_terminal` 将根任务最终正文和附件交给 `application/task_message_outbox`。`delivery/message_outbox._mark_failed` 和 `_settle_prepare_failure` 的部分路由错误会调用 `flag_schedule_attention` 清理下次触发。`delivery/service.py` 也有调用。现有 `test_route_failure_marks_outbox_failed_and_schedule_needs_attention` 断言此行为 | 区分发送失败、永久准入失败和人工暂停。`_route_row_to_push` 遇到无效目标还可能仅记警告，不能假定总有失败行 |
| 02、03 | `worker/agentic_executor._envelope` 已写结论。`ResultRecorder` 仅存本轮内存，`execute_agentic` 续跑时新建，恢复未归并已成功记录的结论。下方实验复现被改成 `done`。当前 `needs_attention` 本身不自动停调 | 先保护恢复事实，再补查询、提示和 WebChat 的缺口。保持不自动暂停 |
| 02 | `muad_contracts/scheduling.py` 的 `FireItem/ExecutionDetail`、`schedule_read`、管理 API 和 Gateway `application/task_center.py` 已投影 `result_status/delivery_summary`。Console 的 `task-schedule/{TaskBasicDetails,ScheduleHistoryTable}.tsx` 已用 `ExecutionResults` | `LastFireSummary` 无这两个字段。`webchat/types.ts` 的历史项和详情漏字段，`task-center/labels.tsx` 将执行完成显示为成功，`ScheduleDetailPanel.tsx` 的最近、历史、详情、统计和按附件推断的回执仍可能误导 |
| 04、05 | `_terminal_payload` 有摘要时会保留（见 `test_attachment_body_policy`），常规成功直接进入 `PENDING`。空正文加文件可绕过 `PREPARING` 的文案生成。`_rebuild_completed_payload` 在无文字时另有通用兜底。`no_change` 无文件静默、有文件仍交付 | 异常要有说明，正常纯文件和无变化保留原行为。重建与直接写入必须同义，不能新增第二次发送 |
| 06 | Runtime `BackgroundTaskToolSet` 传 `status/page`，`WorkerTaskClient` 已支持 `page_size`。`TaskService.list` 只按创建时间倒序。Worker `DbTaskQuery` 按创建时间倒序及 ID 排序，但只收 `limit`，工具层返回 `tasks` 和 `FOUND/NOT_FOUND`，`task_summary` 无结论 | 相同可见集合下的排序和结论需一致。Runtime 保留用户范围内的精确总数、结果和待处理投影。Worker 继续额外限制 Agent，仅按需取页 |
| 06 | 同一份带文件的任务在 Worker `api/tasks.list_payloads` 经过 `TaskService.artifact_presence` 批量核对为真，`detail_payload` 调用 `_payload` 时省略参数导致默认假。Runtime 的 `TASK_SUMMARY_KEYS` 又会在两处过滤掉这个字段 | 列表和详情应给出一致、可核实的文件线索。不能把缺省值当作没有附件，仍按任务权限列出及交付 |
| 07 | 注册表探针复现单选 `list_tasks` 或 `get_task` 都允许两项。`build_registry` 用 `any` 得到共享开关，`ScheduledPlatformTools.register` 一次注册两项。空配置、通配和双选允许两项，仅选时间则都没有 | 按名判权。测最终模型目录和调用决策，并验证拒绝时无查询。通配仅为已有注册分支的构造输入，不扩大计划准入 |
| 07 | 提供 `ListOutputsTool` 时模型目录有 `list_outputs`，`allowlist_decision` 仍返回 `TOOL_NOT_ALLOWED`。`AgenticToolRegistry.__init__` 复制了 `allowed`，随后 `outputs.register` 只更新了原字典。`test_agentic_output_listing.py` 直调处理器无法发现 | 验证真实策略链。仅列当前执行本次尝试的交付件，不能因终态可汇集子任务而扩大读权限 |
| 08 | 用 `test_schedule_authoring_compiler.py` 的 `_args/_context` 调用 `compile_schedule_plan`，`PLATFORM:pause_schedule`、`PLATFORM:cancel_task` 均能编译。`scheduling._validate_tool_entry` 只管形式，`schedule_drafts.check_agent_turn/check_plan_materials` 未逐名比对定时工具 | 预览、直接草稿、确认都核对可选平台工具。不能为满足配置而向后台开放管理动作 |
| 08 | `AgentTurnPayload.allowlist_entries` 只投影 Skill/MCP。仅选平台项时外部清单为空，Console `resolve_service._mode_skills/_mode_tools` 和 Worker `schedule_admission.build_snapshot` 存在沿用所有者授权的展开逻辑 | 提示真实外部范围，不能把「仅选择平台项」描述成「其他工具全部禁用」。未发现由此跨租户的证据 |
| 08、10 | 直接传 `skills=None` 已只显示工作区。`worker/assembly.py` 的 `skill_runner` 能为空快照构造对象。模拟空快照、有读方法的 runner 和工作区后，目录含 3 项 Skill 读取及 Skill 执行目标。Worker Skill 的 `timeout_sec` 参与指纹、未传入执行器，`_timeout` 用任务剩余期限 | 能力按冻结内容逐项判断。文案区分实际生效时限，不静默改变旧调用的执行期限 |
| 09 | 合成已授权技能 `daily`，名「日报」、描述「统计订单」、平台「销售」。两端查「日报」或空串均命中，查「订单」「销售 日报」均为 Runtime 1、Worker 0。前者使用 `_matches` 及 `bounded_catalog`，后者只匹配键和名称 | 共用授权后的匹配、预算和截断提示，不能通过搜索扩大目录 |
| 11 | [A10 / TASK-007](../../2026-12-23/agent-run-effectiveness/agent-run-effectiveness.md) 已处理默认分页。`muad_skill_sdk.skill_resources._line_page` 对单个超长首行整行返回。用 `RESOURCE_PAGE_BYTES` 个「汉」加换行和下一行 B 做探针，预算 24,576 字节，首段 73,729 字节，下一行 1，仍有后文 | 已有 `test_line_page_returns_an_overlong_first_line_instead_of_stalling` 锁定此行为。新问题是严格限定单页体积且不丢行内内容，需要单独评审 |

### 隔离库复现

使用仓库 pytest 租户夹具和临时探针，确认测试数据库为 `muad_tst_` 前缀。脚本化模型与内存外部操作，真实 Worker 循环、PostgreSQL、事件、恢复和发件箱写入。以下为七组现状观察，独立于下方回归数，未调用真实模型或发往企微。

1. 在 `test_scheduled_agent_turn` 的计划夹具上，以 `test_scheduled_v2_async_resume.build_harness` 创建排队的定时执行。依次调用 `record_result`、需等待的工具，看到 `WAITING_EXTERNAL` 后完成操作并回收，同一执行续跑仅回复 `end text`。
2. 分别传 `blocked`、`no_change`。两次都能从历史看到原结论的 `RECORDED` 回执，恢复次数为 1，最终都变为 `COMPLETED`、`result_status=done`、正文 `end text`。应保留原结论，除非随后有更新的成功记录。
3. 用 `test_task_message_outbox` 的路由、计划、执行和产物夹具，分别以 `blocked`、`needs_attention`、`no_change`、`done` 和空正文调用 `write_terminal`。四次均写入一行 `PENDING`，正文为空且各有一个附件。前两项缺少异常说明，后两项为保留样本。这里观察到的是发送前载荷。
4. 使用 `test_async_task_center_read._seed_background_tree` 生成一份有直接子任务文件的批量任务。对同一父任务调用 `list_payloads` 和 `detail_payload`，再经 `_task_summary` 与 `_task_detail` 投影。四处的 `has_artifacts` 依次为真、假、字段缺失、字段缺失。该夹具的子任务有独立创建者与 Agent，只用于对照投影字段。实际取件须另用同用户、同 Agent 的样本验证，不能据此认定文件丢失或授权可读。

### 重试后按任务取件

2026-12-25 在本地 dev 只读事务中，用参数化的合成行替换业务表输入，对照 `TaskService.artifact_presence` 与 `AttachmentToolSet.list_attachments(scope=task, direction=outbound)` 生成的 SQL。固定当前尝试为第 2 次，同名文件使用不同的逻辑文件 ID。未读取业务文件或调用发送接口。

| 同一任务的输入 | 任务侧有本次文件 | 聊天列出文件数 |
|---|---|---|
| 仅本次有效文件 / 同一逻辑文件两版 | 是 / 是 | 1 / 1 |
| 仅上次尝试 / 两次尝试同名 | 否 / 是 | 1 / 2 |
| 仅零字节 / 缺少尝试信息 / 仅内部结果 | 否 / 否 / 否 | 1 / 1 / 0 |
| 文件属主与执行人不同 | 是 | 0 |

`CURRENT_TASK_OUTPUT` 校验非空和所属尝试。聊天清单核验文件及任务归属，按逻辑文件取最新版，但没有标明哪份符合本次交付条件。`test_scheduled_v2_task_artifacts.py` 的 `test_new_attempt_is_a_new_logical_file` 证明重试会产生新的逻辑文件，按版本去重无法消除同名歧义。以上样本只证明查询差异，不能据此推断已发生误发或估算影响量。新增标记和调整文件顺序已从 TASK-008 移出。

另用同一只读环境验证候选 SQL。先限定租户、执行人、Agent、任务及直接子任务，在同一查询中复用 `CURRENT_TASK_OUTPUT` 标明本次文件，按逻辑文件取最新版，本次文件优先，再按创建时间和 ID 排序分页。上述 8 组样本均符合预期。补测父子尝试不同、越权、软删、孙任务、未限定方向和逐条翻页，授权旧件仍可见，当前文件未被同名旧件挤出首页。仅验证了合成数据上的查询结果，实际取件、交付和性能待实施后验证。

### 数据库访问实测

2026-12-25 在仓库隔离 PostgreSQL 夹具中，用 SQLAlchemy `before_cursor_execute` 记录现有调用。只计表中入口的业务语句，排除建库、夹具写入、鉴权、外层事务和后续投递。两项临时探针通过，独立于下方回归数。**这是当前语句数，尚未测得优化后的读写量或性能。**

| 样本及入口 | 实测业务 SQL | 成本来源与设计依据 |
|---|---|---|
| 本人任务列表，非空页，`TaskService.list → list_payloads` | 5 次 SELECT | 页和总数各一次。`child_progress` 汇总子任务，`artifact_presence` 又读一遍子任务，再聚合文件数。仅判断存在性不需要统计文件总数 |
| 同一范围翻至空页 | 2 次 SELECT | 分页和过滤总数。无任务时跳过子任务和文件查询，优化后仍须保留真实总数 |
| 已结束的本人任务，`TaskService.detail → detail_payload` | 3 次 SELECT | 本体、事件、子任务。直接补调 `artifact_presence` 会重复读取子任务。等待人工处理时还有单独的待办查询，不计入此样本 |
| 定时 `DbTaskQuery.list_tasks/get_task` | 各 1 次 SELECT | 当前读取整个 `TaskExecution` 再白名单投影。列表没有精确总数。候选计数方案已做同范围对照，见下文 |
| 定时推送，受阻、空正文和一个文件，`enqueue_task_message_outbox` | 3 次 SELECT 和 1 次 INSERT | 先读修订的目标 ID，再读路由，最后读产物并写入消息。若仅为生成说明一律延后准备，`rebuild_outbox_payload` 还会重读任务和产物 |

复测查询时用 `test_async_task_center_read._seed_background_tree`，以父任务的用户读取首页、空页和详情，同一租户、用户和 Agent 构造 `DbTaskQuery`。复测发件箱时用 `test_task_message_outbox` 的定时路由、修订、执行和产物夹具，先载入任务，再单独统计入箱调用。新增数据规模、并发、准备重试和发送回执的完整对照见[后端测试与性能](agent-tools-package.backend.design.md#测试与性能)。

### 本地存量与模拟核验

2026-12-25 22:19（北京时间），本地 dev PostgreSQL，迁移版本 `0073`。按用户指定只用本地环境。使用同一只读、可重复读快照，限制查询和等锁时间。按租户关联、去重后只汇总数量，未写入计划、草稿或事件。**本次没有生产数据，不估算线上占比。**

| 核对对象 | 本地观察 | 解释 |
|---|---|---|
| 未软删计划 | 56 个租户共 222 份。启用 7、暂停 6、待处理 52、已结束 52、已取消 105 | 前三类共 65 份，后两类只保留历史 |
| 65 份中的当前修订 | 29 份可核对，其中提醒 5、固定技能 24、智能任务 0。另 36 份待处理记录缺少当前修订指针 | 36 份历史修订均只见提醒。当前内容仍属未知，不按最近一条补指针，不当作 36 份工具权限故障 |
| 智能任务与切换窗口 | 未删除且当前修订为 `AGENTIC` 的 5 份均已终结，其中结束 3、取消 2。未过期待确认草稿 0，非终态定时执行 0 | 5 份均未见单项误授权配置、不可用平台项或已检查的旧参数关键词。无在用智能计划可用于估计风险率 |
| 历史定时智能执行 | 68 次未软删执行，创建于 2026-11-16 至 12-19。56 次留有事件，55 次有模型声明，54 次有工具事件 | 62 次对应已软删计划，6 次对应已终结计划。事件覆盖不完整，不能用缺少事件证明从未调用 |
| 旧查询证据 | 对齐声明与完成事件后，共 4 次 `list_tasks(limit)`、1 次 `get_task` 的 `OK` 回执，涉及 3 份已软删计划的 3 次执行。4 条记录明确进入处理器，另 1 条无该字段 | 未发现单项授权却使用另一项的成功回执。历史调用不能证明提示模板写死旧返回字段，也不构成改写历史的理由 |

**复核方法。** 计划从 `task.task_schedule` 左连同租户、同计划的 `current_revision_id`，仅将未删除且完整的 `task_schedule_revision.payload_json` 作为当前配置。按 `AGENT_TURN.tools_allow` 检查列表与详情异或、平台项是否超出时间与两项查询，区别空清单和通配。核对 `prompt` 中工具名、旧参数和结果字段的词界命中，命中只触发复核。另查 `task_schedule_draft` 的有效 PENDING、`task_execution` 的 SCHEDULED 非终态，不用历史计划状态代替执行状态。

历史执行按 `tenant_id + execution_id` 关联 `task_event` 的 EXECUTION 事件。用 `ASSISTANT_TURN.tool_calls` 的内部工具名、调用 ID、参数键和后续 `TOOL_CALL` 的 COMPLETED 回执对齐，按租户、执行和调用身份去重。按该次 `input_json.tools_allow` 判断权限，拒绝、未进入处理器和缺失事实单列。只取键是否存在和汇总数，未导出提示、结果、调用参数或身份。对应代码为 `scheduler/fire.py`、`application/agentic/{snapshot,events,tools}.py` 和 `muad_contracts/tool_events.py`。

**12 份合成计划。** 使用 `test_schedule_tool_policy` 的真实注册表、白名单裁决和假查询端口，配合 `test_schedule_authoring_compiler` 的编写夹具，构造声明和完成事件。将样本参数化传入本地只读 SQL 的临时查询结果集，复用上面的配置和回执分类，未向 dev 表插入样本。拒绝与重复回执由合成事件模拟，未调用外部模型或渠道。

| 样本 | 份数 | 实际分类及处置 |
|---|---:|---|
| 默认正确调用、双选正常调用、仅时间 | 3 | 保留 |
| 只选列表且只查列表、只选详情且只查详情、只选列表且另一项被拒绝 | 3 | 配置单选，未成功使用另一项。保持单选，不补权 |
| 只选列表却查到详情、只选详情却用旧参数列举 | 2 | 现有注册和裁决均放行。后者重复回执只算一次。收紧前由所有者决定删去依赖或确认新授权 |
| 跟随所有者且调用带旧参数、双选且模板提及旧结果字段 | 2 | 区分模型按当时目录发起的调用和模板文本线索，先复测，不能据此自动改提示 |
| 分别选了暂停计划、取消任务 | 2 | 现有编写端可编译，定时端不可用。确认原意后走新预览，不能自动删项或开放管理权限 |

断言通过。单选 5 份，成功调用另一项 2 份，旧参数 2 份，其中 1 份与越项调用重叠。无效平台项 2 份，模板词界线索 1 份。合计 8 次去重成功查询。各分类有交集，不能相加作为受影响计划量。

**脚本决策。** 当前证据不支持编写批量修正脚本。无可核实的在用智能计划需要修正。缺失当前修订应独立核实完整性。若后续目标环境出现同类、可确定且无需推测意图的重复问题，再单独评估生成待确认草稿的工具。原修订、历史与冻结执行保持不动。

### 三项体验复核

- 在内存构造 81 个已授权技能。前 80 个仅描述含 `daily`，末项的键为 `daily`。按该键查，Worker 现有实现返回目标，Runtime 按原序截断只返回前 66 项，目标缺失。临时将精确键、精确名称、其余命中稳定分组后沿用同一预算，返回 67 项并包含目标。空查询、普通词和无命中对照保持原样。未改产品实现。
- Worker `application/agentic/tools._register_task_query` 现有列表默认 10 条、上限 20 条。聊天 `application/task_tools._list_tasks` 省略页大小，Worker `api/tasks.list_tasks` 和 `TaskListQuery` 默认 20 条、上限 100 条。直接复用 HTTP 默认值会把定时端默认取数上限翻倍。聊天总数照旧，定时端保留原有查询规模。
- SDK `_line_page` 为计算总行数遍历到末尾。Runtime 草稿 `read` 在收到 Console `SkillDraftService.read` 的完整内容及版本后才分页。多次续读会重复服务调用和内容传输。对上文 73,729 字节首行，若严格按当前 24,576 字节预算返回，光这一行就至少需要 4 个片段。分片数量不等于模型实际轮次，必须核对读完耗时与成功率。

### 定时端查询计划实测

**定时业务报告由 Skill 生成。** `tests/agent_worker/test_schedule_authoring_e2e.py` 将固定值守日报和智能计划分为两个样例。`tests/agent_worker/test_scheduled_skill_plan_e2e.py` 的 `_skill_body` 指定值守日报 Skill、客户和前一天的日期。`SKILL_PLAN` 触发后由 `worker/dispatch.py` 分派至 `worker/executor.py` 的 `SkillTaskExecutor`。该用例用本地业务数据服务核对脚本输出、附件和重新执行时的冻结参数。查询平台任务记录不参与这份报告的生成。

**智能计划的只读工具。** Worker `application/agentic/run.py` 为定时智能执行注入 `DbTaskQuery`，`tools.py` 按冻结权限注册 `list_tasks(limit)` 和 `get_task(task_id)`。前者按创建时间取最近若干条，后者仅查指定编号。`task_query.py` 只读同租户、同创建者、同 Agent 的未删除执行摘要，包含多种触发类型，没有日期或定时触发过滤。当前两项权限合并的缺陷另见 07。

Worker `api/tasks.py` 的 HTTP 列表已有 `start_time/end_time/trigger_type`，时间条件按 `TaskExecution.create_time` 过滤。聊天工具只声明 `status/page`，智能计划直接调用 `DbTaskQuery`。两端模型均未获得 HTTP 的全部筛选参数。另有 `application/agentic/scheduled_turn.py` 读取本计划的 `last_result_json` 并渲染日期变量，供对比上次结果使用。日期出现在提示中不会自动给列表查询加上日期条件。

`tests/agent_worker/test_scheduled_agent_turn_e2e.py` 中「每天 9 点汇总昨天的定时任务执行，按失败原因分类」是另一份 `AGENT_TURN` 测试指令，仅用于核对工具链。`_agent_body` 允许时间与列表工具，脚本模型只发起一次 `list_tasks(limit=5)`。断言检查一条预置任务的编号和摘要可读，后续记录的是 `no_change`。这能验证时间模板、工具调用及策略，不能证明查全昨天、自动统计或实际用户需求。即使统计同范围所有历史，也得不到昨天的定时执行数。

以下成本只针对智能计划调用 `list_tasks`，与定时执行固定 Skill 生成报告的成本无关。

2026-12-25，本地 dev 只读事务，现有索引，选同租户、创建者、Agent 下未软删的 2,385 条任务。查询按 `create_time DESC, id ASC` 取最近 10 条，绑定相同参数，分别以 `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)` 交替正反顺序各两轮。表中列出剔除首轮后重复观察到的执行阶段共享缓冲区命中块次数，非不同物理块数量。各方案实际返回行数均为 10。

| 只读方案 | 共享缓冲区命中 | 观察 |
|---|---:|---|
| Worker 当前全列限页 | 29 | 不返回总数 |
| 仅取摘要所需列，包含用于提取摘要的结果列 | 29 | 未减少本次访问块。仍需测大字段传输、解码及完整操作 |
| 限页和同谓词精确计数在同一语句，计数左连页以支持空页 | 321 | 保留准确总数仍需遍历匹配范围 |
| 先取一页加一条窄键，满页条件计数，再取摘要 | 352 | 在此大范围首页重复取键及回表更贵 |
| 对摘要列用窗口计数再限页 | 1,536 | 同为一条 SQL，首页读取成本显著增加，空页也不能直接给出总数 |

这些执行均无共享块物理读入和临时块读写。该样本说明缓存访问量的差异，不证明实际磁盘读写下降或端到端性能达标。原需求仅要求状态筛选和稳定翻页，未采用逐页计数或新增 `require_total` 开关。聊天及管理接口继续返回原有精确总数。

### 本轮验证边界

定时分派另做了内存核验。直接调用 `tests/agent_worker/test_schedule_intent_golden.py` 的日报、智能计划、提醒三个测试函数和 `tests/agent_worker/test_scheduled_v2_executors.py` 的分派测试函数，均通过。用 `parse_schedule_payload` 和 `derive_schedule_mode` 核对两份执行测试的输入，固定日报为 `SKILL_PLAN → SKILL`，平台查询样例为 `AGENT_TURN → AGENTIC`。核验期间禁用网络连接，没有启动真实 Skill、数据库或渠道，不计入下方 pytest 数量。

三组现有回归合计 **515 项通过**。另单独复跑 `tests/agent_worker/test_schedule_tool_policy.py` 的 4 项均通过，已包含在第一组中，不重复累计。使用 `.venv/bin/python -m pytest -q --disable-warnings -rs` 加下列文件。通过代表现状可复现，部分断言明确锁定待改行为。测试未覆盖上述所有缺口。

<details>
<summary>定向回归文件，第一组 270 项，第二组 173 项，第三组 72 项</summary>

```text
tests/architecture/test_agent_tools_boundaries.py
tests/agent_core/test_shared_attachment_tools.py
tests/agent_core/test_skill_context_window.py
tests/agent_runtime/test_time_tools.py
tests/agent_runtime/test_schedule_authoring_compiler.py
tests/agent_runtime/test_skill_tools.py
tests/agent_runtime/test_task_pending_human_answer.py
tests/agent_worker/test_agentic_tool_capabilities.py
tests/agent_worker/test_workspace_assembly.py
tests/agent_worker/test_schedule_tool_policy.py
tests/agent_worker/test_agentic_output_listing.py
tests/agent_worker/test_schedule_channel_admission.py
tests/agent_worker/test_scheduled_v2_delivery.py
tests/agent_worker/test_scheduled_agent_turn.py
tests/agent_worker/test_delivery_messages.py
tests/agent_worker/test_task_message_outbox.py
tests/agent_worker/test_scheduled_v2_read_api.py
tests/message_delivery/test_summary.py

tests/agent_core/test_prompt_unattended_contract.py
tests/agent_runtime/test_export_tools.py
tests/agent_runtime/test_export_skill_package.py
tests/agent_worker/test_schedule_intent_golden.py
tests/agent_worker/test_agentic_skill_package.py
tests/agent_worker/test_agentic_skill_argv.py
tests/agent_worker/test_scheduled_v2_async_resume.py
tests/agent_worker/test_schedule_read_part_status.py
tests/gateway/test_scheduled_v2_task_center.py
tests/frontend/test_scheduled_v2_task_center_ui.py
tests/frontend/test_scheduled_v2_history_artifacts_ui.py
tests/message_delivery/test_receipts.py

tests/agent_worker/test_async_task_center_read.py
tests/agent_worker/test_task_queries.py
tests/agent_runtime/test_task_handoff.py
tests/frontend/test_scheduled_v2_console_ui.py
tests/frontend/test_async_skill_background_task_center_ui.py
```

</details>

未核实生产计划、旧提示和待恢复执行的实际数量。本地已核对所选入口的数据库语句次数及定时列表候选查询的缓存访问量，未做镜像、同负载性能、真实企微或浏览器验收。相邻需求中的人工跳过记录不能当作本需求通过。`worker/harness-worker#RULE-003` 已区分外发意图、受理和送达，撤销旧版需要修订「唯一状态源」的建议。

---

## 历史评审原文

> 以下为 2026-12-12 的原始记录，含当时的测试数字及已过时的投递路径。文中的「本期」仅指当时的建议。当前实施范围见[现行 PRD](agent-tools-package.prd.md)。

<details>
<summary>展开历史评审（932223bc）</summary>

2026-12-12 · 评审建议 · 对照 main 的 `932223bc`，原文提交 `c746d967`

[PRD](agent-tools-package.prd.md) · [后端设计](agent-tools-package.backend.design.md) · [原始基线](agent-tools-package.baseline.md)

> 范围承接（2026-12-23）：附件读取工具（`read_attachment`/`view_image`）部分已由 [agent-run-effectiveness · A09](../../2026-12-23/agent-run-effectiveness/agent-run-effectiveness.prd.md) 承接；本文其余内容仍作为本需求复核记录。

**本期统一优化明确改善体验的部分。** 可能影响后续执行、交付或已有用法的部分按 [PRD 体验清单](agent-tools-package.prd.md#体验优化与单独对齐) 逐项对齐。

下文的 Runtime、Worker 分别指 `apps/agent-runtime/src/muad_agent_runtime`、`apps/agent-worker/src/muad_agent_worker`。代码路径相对这两个目录，包路径相对对应 Python 模块。

## 用户体验影响清单

**优先处理漏执行、误报成功和漏交付。** 用户体验以原有合法操作能否完成、结果是否准确、需不需要额外操作衡量。下面是对 `932223bc` 的评估。表中的目标行为和验收点尚待实现或验证。

“复现”表示用本地构造输入调用现有函数或注册表，未向企微发消息。“集成”表示已跑过的隔离库测试覆盖当前行为。“源码”表示已定位分支，用户侧影响仍需场景验证。各项改进应覆盖所有受影响入口，同时保留授权与执行范围。

### 直接影响用户的结果与操作

| 优先级与场景 | 现有表现与证据 | 目标与验收边界 |
|---|---|---|
| 01 高 · 企微机器人失效 | 集成。文本和附件投递遇到部分路由错误会把活动计划置为待处理，后续可能不再执行。普通网络重试耗尽本身并非都触发停调 | 按已确认要求，当次发送失败可查，后续照常执行和尝试投递。演练连续两次失败、第三次恢复，仅送第三次结果。不得改投其他会话，也不自动恢复此前已停的计划 |
| 02 高 · 报表受阻却显示完成 | 复现。对同一份“缺少数据源授权”，blocked、needs_attention、progress 和 done 的普通文本通知都以“后台任务已完成”开头。Worker 查询摘要只返回执行状态。源码显示任务中心按 COMPLETED 展示成功样式 | 推送、详情和企微追问都能区分“有进展”“已完成”“被阻塞”“需要处理”。保留执行终态；缺少授权时给出原因和可执行的下一步，不要求用户从完成提示中猜测是否成功 |
| 03 高 · 系统自动暂停后收不到下次报告 | 源码。当前业务结论 needs_attention 本身未联动暂停。原设计拟新增自动暂停，会改变未来执行次数 | 告知原因和下一步，自动暂停单独对齐。blocked、投递失败、旧版本迟到均不能触发。一次性计划不得复活，企微仍能查询、修改、暂停、恢复 |
| 04 高 · 文件到了，原因没到 | 复现。普通单产物消息分支会返回空文字。多附件发件箱有正文就保留，未生成正文时为空。两条路径不应笼统判为相同故障 | 有异常且有交付件时，用户能同时收到原因和文件。正文为空时用已知结论给出下一步，不能虚构具体原因。正常的纯文件交付继续可用。验证两条路径不漏发、不重复 |
| 05 高 · “无变化”时文件消失 | 集成。现状为 no_change 静默正文，有交付文件仍发送。若把原 PRD 的“不推送”扩大到文件，用户会少收到原有文件 | 保留文件交付，扩大静默范围须单独对齐。分别验证 PUSH 有文件、无文件与 NONE，不改变后续投递意图 |
| 06 中 · 查询昨天的失败任务 | 复现与源码。聊天按 status/page 查询，Worker 只取最近有限条数，无法直接翻页或筛选状态。失败记录靠后时，定时汇总可能漏项 | 两端支持按状态翻页。以超过一页、跨页存在同时间戳的任务验证无重无漏。聊天保留结果与文件线索，Worker 仅见本租户、创建者和 Agent 的有界摘要 |

### 通过模型选工具和执行过程影响结果

| 优先级与场景 | 现有表现与证据 | 目标与验收边界 |
|---|---|---|
| 07 高 · 明确只授权查列表或查详情 | 复现。只配置 list_tasks 或 get_task 任一项，Worker 都注册并允许两项。修复后，依赖额外能力的旧计划可能无法再联查 | 按名称独立授权，缺少能力时说明限制。发布前盘点显式单项配置，不自动扩大授权。验证默认、通配、单项、双项和无授权配置。保留正常聊天中的管理动作 |
| 08 中 · 创建时选了能力，运行时却用不了 | 复现。编写端接受 PLATFORM:pause_schedule 和 PLATFORM:cancel_task，定时 Worker 没有对应的管理工具。仅提供 workspace 的构造场景仍会声明 skill，调用才报 SKILL_NOT_EFFECTIVE | 编写、预览、提示和注册表对可用能力保持一致。无效配置应在提交前指出，不为对齐而开放后台写权限。旧配置需评估影响，避免升级后整批计划失效 |
| 09 中 · 同一技能聊天找得到，定时任务找不到 | 复现。名称“日报”、描述“统计订单”、平台“销售”。用“订单”或“销售 日报”搜索，Runtime 各命中 1 项，Worker 各命中 0 项。精确名称两端均命中 | 统一在各自已授权目录内按名称、描述、平台及多词匹配，限制返回预算并提示截断。保留空查询和精确匹配，不把未授权技能带入结果 |
| 10 中 · 限时执行可能等得更久 | 复现与源码。给 Worker Skill 传不同的 timeout_sec，除参数指纹外，执行器收到相同输入。同步执行使用任务剩余期限。Workspace 已支持超时 | 说明实际生效的时限，提前中止或拒绝原可提交的请求须单独对齐。验证未指定时不变，不延长总期限或重复提交。保留多工具选择、草稿与 workspace 能力 |
| 11 中 · 图片读取和大文件续读 | 复现。对同一图片误用文本读取，Runtime 返回查看引导，Worker 抛出类型错误。共享分页函数对超长首行允许突破预算，测试中 24 KiB 预算返回 73,729 字节。是否导致实际回答截断尚未实测 | 图片应能转到查看工具，避免重复误读。保留文档抽取与文件核属。两端已按行分页，超长行处理需保证可继续、无漏字或重复、无死循环，不能简单截断后跳行 |

### 尚未证实的回归风险

- `record_result` 在每次执行入口新建。需验证记录结论后异步挂起再恢复时，是否会误回落到 done。只验证恢复事实，不能通过重复执行工具找回状态。
- 工具移动后验证存量计划、聊天追问、草稿确认、已生成文件补发、记忆和异步续接。冻结身份、操作幂等、授权范围及性能均要复测。没有证据表明这些正常流程当前已经失效。

### 证据范围

- 定时结果与投递依据 Worker 的 `delivery/messages.py`、`application/task_message_outbox.py`、`application/terminal_tasks.py`、`application/agentic/turn_result.py`，以及 `tests/agent_worker` 下的 `test_scheduled_v2_delivery.py`、`test_task_message_outbox.py` 和 `test_scheduled_agent_turn.py`。展示依据 Console 的 `TaskStatusIcons.tsx` 和 WebChat 的 `task-center/labels.tsx`。
- 工具行为依据 Runtime 的 `application/schedule_authoring.py`、`application/task_tools.py`、`application/skill_tools.py`，Worker 的 `application/agentic/tools.py`、`application/agentic/task_query.py`、`worker/agentic_skills.py`，以及 `muad_skill_sdk.skill_resources.line_page`。复现使用合成任务、模拟查询与执行端口、临时文本文件，未执行实际业务脚本。
- 本地库按租户只读核对。关联有效当前版本且有下次触发时间的活跃计划有 4 个 Skill 和 3 个提醒，没有活跃 Agentic 样本。现有本地数据不足以证明正式环境没有受影响的计划。此前 132 项通过验证的是改造前行为，不能作为修复验收结果。

## 一、重建需求基线

| 原假设 | 当前证据 | 修订建议 |
|---|---|---|
| 等待导出需求建包 | 两端 `pyproject.toml` 已声明依赖。包内已有 `ports.py`、`runtime/exports.py`，Runtime 的 `application/executor.py::_register_export_tools` 按交付路由、目录、草稿、导出客户端和 Skill 条件装配执行记录与 Skill 包导出。已有 `tests/architecture/test_agent_tools_boundaries.py` | 删除建包前置工作，保留两种导出和既有端口的回归。Worker 仍需接入 |
| 十个同名工具各有一套实现 | 两端均调用 `muad_agent_core.time_tools.TimeToolSet`。定时 Worker 不注册 `ask_user`。两端生产装配的内置名称交集最多九个，其中八个仍有独立定义路径 | 按可达场景计算目录。直接复用时间工具，沿用时钟、时区和工作日历注入 |
| Worker 缺少资源分页，统一为 `offset_bytes` | Runtime `application/skill_tools.py`、Worker `application/agentic/tools.py` 和 `worker/agentic_skills.py` 已用 `offset_line/limit_lines`，共用 `line_page`，返回 `next_offset_line`，页内仍有字节上限。与 `artifact/harness-skill#RULE-015` 一致 | 删除补分页需求。保留行游标、截断、二进制拒绝和资源索引。Runtime 独有 `search_skill_resource`，Worker 独有 `list_outputs`，两者补入基线 |
| Worker 的 execute 只支持 Skill | Worker `application/agentic/tools.py::_register_execute` 支持 skill、workspace。Runtime `application/skill_tools.py::_execute_targets` 按可用能力裁剪 skill、workspace、draft | 用每个 target 的字段和执行约束描述能力，废弃设计 §4.2 的宿主级 `timeout_sec` 开关 |
| 有附件时正文可能丢失 | 成功且有交付产物时，Worker `application/task_message_outbox.py` 从当次终态结果同时生成 text 和 attachments。普通文本走另一条路径 | 把验收重点改成两条路径的文案一致、缺正文处理、去重和路由冻结 |

## 二、统一包应解决哪些重复

**包内负责模型契约、通用参数校验、结果构造与分派。宿主保留装配顺序、授权、冻结快照、事务、锁、外部 I/O 和挂起落库。** 沿用现有导出工具的依赖方向，优先复用现成函数和窄接口。无需预先建立全部端口或统一注册器。共享内核不能反向依赖工具包。

| 工具 | 需要保留的差异与处理 |
|---|---|
| `execute` | Runtime 的 workspace 可传 `platforms`，draft 有 `reset_data`，ASYNC Skill 拒绝调用级超时。Worker 的 Skill 由 `SkillExecutionRouter` 解析冻结 key、tool、授权与 schema。workspace 实际使用超时，Skill 分支允许该键但未向 `skills.call` 传递超时。仅提供 workspace 时 Worker 仍声明两个 target 和 `SKILL_EXECUTE`。修正声明和超时语义需另审，纯搬迁先锁定现状。保留写资源身份、重试安全性、子任务和挂起端口同一实例 |
| `load_skill`、`search_skills`、`read_skill_resource` | 复用索引、分页和边界校验。Runtime 的 manifest 包含入口等额外信息，Worker 只给 key/name。路径与分页的校验先后、错误文本也有差异。对“无效路径同时带非法分页”做双端测试 |
| `read_attachment`、`view_image` | Runtime `application/attachments/tools.py` 先核属，图片误读返回引导文本，支持文档抽取与缓存。Worker 通过 `muad_agent_core.tools.attachments.AttachmentReadTools` 先校验窗口，按租户和执行读取，图片误读抛 `ToolError`。复用游标和分段逻辑，保留核属、抽取与缓存边界。成功与失败会影响重试，统一前需显式决定 |
| `list_tasks`、`get_task` | Runtime `application/task_tools.py` 走 Worker HTTP，按租户、用户查询，列表用 status/page 和 items，详情可含 result。Worker `application/agentic/task_query.py` 额外限定 Agent、排除软删，只给有界摘要，列表用 limit 和 tasks，详情有 FOUND/NOT_FOUND。共享分页输入可沿用已定 status/page/page_size，须同步修改查询、排序、分页响应和错误语义。显式投影字段，禁止把完整结果、输入或快照带进 Worker 摘要 |
| 宿主专有工具 | Runtime 的导出、草稿、归档、任务管理、记忆和聊天提问保留各自门控。Worker 的 `list_outputs` 只列本次任务可交付产物，`record_result` 只记录结论。中间 `TOOL_RESULT` 与当前尝试的 `OUTPUT` 分开。MCP 仍按冻结目录装配 |

### 已复现的授权偏差

Runtime `application/schedule_authoring.py::_platform_tool_entry` 允许独立选择两个查询工具。Worker `application/agentic/tools.py::build_registry` 用 `any(...)` 把二者合成一个开关，随后 `_register_task_query` 同时注册并写入 allowed。用现有 `test_schedule_tool_policy.py` 的冻结输入和假查询端口得到下表。

| 显式 tools_allow | 实际出现在 registry 和 allowed 的任务查询工具 | 建议 |
|---|---|---|
| 仅 `PLATFORM:list_tasks` | list_tasks、get_task | 仅 list_tasks |
| 仅 `PLATFORM:get_task` | list_tasks、get_task | 仅 get_task |

这是注册范围扩大，未证明跨租户读取。建议在宿主按名称分别门控，单独审查目录差异，覆盖空策略、通配、单项、双项、无授权和无查询端口。另查编写端允许的 `cancel_task` 等名称，当前 Worker 没有对应工具。不要因共享定义自动开放写能力。

## 三、后台人工交互与企微异常处理统一延期

两者合并登记为[后台任务人工交互与企微异常处理](../../2026-12-12/wecom-background-task-interaction/wecom-background-task-interaction.prd.md)。本期保持后台缺参处理、提问、等待、回答、续跑和数据现状。

保留定时任务创建、查询、修改、暂停、恢复、取消、删除和结果获取。恢复调度（`resume_schedule`）与回答后继续某次执行（`answer_task`）相互独立。投递失败不影响后续执行的规则仍在本期。

## 四、定时结果和企微通知

1. **确定目的地**。Runtime `application/schedule_authoring.py` 已优先采用来源出站会话。WebChat 默认取排序后的首个有效出站目标。当前 `muad_contracts.enums.OUTBOUND_CHANNELS` 仅含 WECOM，多绑定时选的是企微目标。定时执行只读冻结 Revision 的 PUSH 路由，无目标或显式 NONE 不发送。建议保留此规则，创建预览时明确目标，禁止发送时猜测或换绑。
2. **区分执行和业务结论**。Worker `application/agentic/turn_result.py` 支持 no_change、progress、done、blocked、needs_attention。`run.py` 在满足成功条件且未记录时默认 done，无正文也无产物仍会失败。`worker/agentic_executor.py` 将结论写入 result，`application/terminal_tasks.py` 保存最近有意义的结果。执行态仍可为 COMPLETED。建议在现有查询与详情中单列结论，为缺省 done 加日志与指标。记录器每次执行入口重建，需验证先记录再异步挂起、恢复后未重复记录时结论是否保留。
3. **区分两条交付路径**。成功且有 OUTPUT 优先写 TaskMessageOutbox，取本次事务刚写入的结果。无附件、失败、取消等按条件走 TaskDelivery。两者沿用已冻结目标和稳定键。建议共用结论文案生成逻辑，提供 blocked、needs_attention 的原因和下一步。当前工具只收 status，原因来自最终正文，缺失时提供可执行的通用提示，不能编造原因。不要只改 `delivery/messages.py`，也不要另发第二条推送。
4. **暂停规则**。`blocked` 不暂停。`needs_attention` 的业务提示与暂停决策分开。未经单独确认，不新增基于业务结论的暂停行为。保留准入校验和用户操作，覆盖旧版本迟到、已暂停、取消、结束和删除的计划。
5. **投递失败处理（用户已确认）**。投递失败只影响当次发送。重试耗尽或目标不可用时，记录失败原因，结束本次投递，不改变执行结论、投递意图或后续调度。下次按计划正常执行，对当次应推送的新结果重新尝试，不补发旧结果，不切换到未授权目标。现有 Worker 的 `delivery/service.py`、`delivery/message_outbox.py` 在特定路由错误时会暂停计划，后续实现需同步调整两条路径与对应测试。验收覆盖连续投递失败后计划仍正常触发、目标恢复后只收到新结果。
6. **静默范围**。`delivery_intent` 是计划版本的投递意图（PUSH 或 NONE），`no_change` 是定时 Agent 通过 `record_result` 记录的单次业务结论，保存在 `result_json.result_status`。`muad_agent_core.prompt.unattended`、工具描述以及 `test_no_change_suppresses_text_but_delivers_attachments` 都明确只静默正文，有附件仍交付。保留文件交付，`NONE` 仍不主动投递。

## 五、建议的评审顺序与验收依据

1. 先审授权范围和当前工具矩阵。以最终送模的 `registry.model_tools()` 为准，覆盖聊天有无提交身份、草稿确认与拒绝、导出门控、定时工具策略、workspace 单独可用和 MCP 混排。校验顺序、模型名、schema、描述、effect、capabilities、重试、外置、并发、资源与写入键。回调以实际参数比较结果。
2. 工具搬迁按组验收。单独锁定每个宿主的合法与非法调用、取消、事务、事件、产物与 checkpoint 恢复。统一分页和失败语义另列允许差异。性能按后端设计 §7.3 同条件重复对比，逐项排查差异。任何可归因的性能下降均阻断验收。
3. 回归现有交互行为，验证企微查询、暂停、恢复计划后可再次触发，以及草稿确认、聊天提问和异步恢复。定时结果变更最后验收，覆盖有无附件、PUSH/NONE、路由失效、旧版本迟到、已结束单次计划及企微查询、补发、恢复。

## 六、验证范围

- 首轮无数据库模式下，架构、内核挂起、无人值守提示、计划编写、时间、导出和选定 Skill 用例合计 124 项通过。
- PostgreSQL 和 Redis 启动后，使用项目的隔离数据库与 Redis 测试夹具，13 个测试文件共 132 项通过。包含此前单跑的 5 项，覆盖 Worker 工具策略、定时回合、产物清单、消息发件箱、投递与企微路由、查询、表结构一致性、后台问答及竞态、Runtime 回答与聊天挂起。验证的是现有行为。
- 规范复核时单独执行 `test_agent_tools_boundaries.py`、`test_time_tools.py` 和 `test_schedule_tool_policy.py`，16 项通过，验证当前实现的依赖边界、时间工具和定时工具策略。
- 本轮没有验证其他环境的存量、真实企微、浏览器或性能基准。应用代码和已接受规范未改动。

</details>
