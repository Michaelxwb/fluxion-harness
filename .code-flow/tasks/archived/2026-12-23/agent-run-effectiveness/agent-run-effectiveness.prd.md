# PRD Agent 执行有效性、输出链路性能与 Runtime 长程 IO 容量优化

## 1. 文档控制

PRD-20261223-01 · v0.14 · 2026-12-23 · 待评审

v0.2 增补两个系统 Skill 的创建、审查、契约一致性及发布要求。平台负责 C01–C04。存量业务包由各自维护人按 [8 个业务 Skill 整改计划](../../../../docs/规划/20-生产业务Skill整改计划.md) 独立处理。

v0.3 明确待验证项按"先代码深度 review、再复现"推进；新增 A09 附件读取工具统一，承接 [agent-tools-package](../../2026-12-07/agent-tools-package/agent-tools-package.prd.md) 中的附件读取部分，其余工具仍由该需求单独跟进。

v0.4 合并原 `PRD-2026-12-19-02` / `2026-12-19/runtime-long-io-skill/runtime-long-io-skill.prd.md`（合并时可核对来源为 git HEAD v0.2；该文件删除前工作区有未提交修改，v0.4 已包含 A/B 复测新增项，无法逐字对照原 v0.3）：纳入 Runtime 长程 IO Skill 容量与并发、等待释槽、启动预编译、每槽批量探测、ASYNC/Worker、输出流式/IO 放大、容量基线与安全约束；原 `runtime-long-io-skill` 目录移除，本文件作为唯一需求入口。同步将 E2/E7/L2d A/B 回归问题并入 A10–A12（FEAT-12～14）。

v0.5 修正合并后的事实与口径：按当前代码与本地基线改写输出登记"整文件内存"证据（普通登记已流式，整文件路径只在 I05/I06）；FEAT-17/18 与 I01–I07 冲突处统一以 I 项验收口径为准；补齐归属、当前基线提交与证据路径；拆开 `im/harness-im#RULE-im-003` 的误映射并标注 §8 重复 Rule 口径；修正 "Rust/平台" 旧表述。

v0.6 根据 2026-12-23 深度代码复核调整范围：业务 Skill S01–S03 移出本需求，由 [8 个业务 Skill 整改计划](../../../../docs/规划/20-生产业务Skill整改计划.md) 独立跟进，本需求只保留系统 Skill C01–C04 的修复；增补 [代码复核报告](agent-run-effectiveness.review.md)，并据复核结果标注 A03/A04/A06/A07/A08 的现行代码事实，已修复项不重复实现。

v0.7 只保留当前真实问题：剔除代码复核确认已修复/已实现的 A04（Review 无进展停止已由归档 TASK-003 修复）与 A07（人工输入过期/取消状态与文案已实现）；A03 收敛为仍有缺口的 `SKILL_INVOCATION_INVALID` 提示与责任归属，不再描述已修复的旧门禁连坐问题。A04/A07 的复核留档见 [代码复核报告](agent-run-effectiveness.review.md)，ID 保留空号不重排。

v0.8 进一步只保留确定性缺陷/性能交付项：A05、A06、A12 移出交付清单（模型行为引导/待产品确认），FEAT-20（ASYNC/Worker 路径验证）与 FEAT-22（安全/完整性回归项）移出交付清单，转为独立需求或背景记录；安全/完整性要求继续由 §5.1 NFR-SEC-01 等通用约束覆盖。ID 保留空号不重排，复核见 [代码复核报告](agent-run-effectiveness.review.md)。

v0.9 修正 v0.8 残留引用（Spec 映射中已移出的 FEAT-20/14 改为保留项）；补充设计与实现约束（最简最优设计、优先封装复用、不做兼容改造、避免改动引发、降低 DB IO 且性能不降、规范可随验证结果修订）；A08 文案缺口补充 en-US `Applies to new sessions` 口径。

v0.10 按设计复核修订：A08 补后端详情响应脱敏与接口行为变更；A09 明确 Worker 文档抽取能力边界；A10 默认分页口径统一为字节上限主导；A11 标注 OQ-06 硬门禁；I02 默认保留流式双检（单遍方案仅隔离验证后另议）；FEAT-15 限定长执行 Sync Skill、优先评估复用 Worker JOIN 并补全本地等待所有权/取消/崩溃/关闭/资源约束；新增 A13 模型凭据编辑回显（ADMIN 受控出口，不落日志/审计）。

v0.11 按最终确认修订：A09 统一 Runtime/Worker 附件文档抽取（共享抽取器、归档读取/文本 helper 与解析依赖，不再保留 Worker 不支持 DOCX/PDF 的能力边界）；A11 明确无功能损失/缺陷门禁（仅当可证明 `fit_history` 无损时才允许跳过 summary，否则保持现有摘要，OQ-06 仍为硬门禁）；A08 保留 `runtime_config` 只读展示与详情响应脱敏（不含模型 Key，模型 Key 仅 A13 编辑回显）。

v0.12 按代码复核修正范围：`fit_history` 只有在无 dropped/degraded 且 `earlier_records == 0` 时才返回无裁剪结果，而 `compact_plan_layered` 已在该情形提前返回，故 A11 的“零 dropped/degraded 才跳过”在 E7 等触发 summary 场景不可达；按“不能有功能损失和缺陷”的产品约束，将 A11/FEAT-13 移出本需求交付清单（转背景/后续独立需求，OQ-06 保留为后续独立需求门禁），避免空转分支与摘要质量回退。A09 补充依赖单一来源、Runtime 重复依赖移除、函数内延迟 import、常量/归档/缓存 helper 迁移与 Worker 解析资源边界。

v0.13 修正评审小项：§8 Spec 约束表拆成两张三列合法表格；A09 解析并发固定为共享包进程级专用有界线程池（固定常量、不新增平台设置/ConfigMap）；NFR-OBS-02 去除 A11 summary 成本口径并补文档解析/依赖/启动观测。

v0.14 按任务拆分复核澄清 A13 契约：复用既有 ADMIN `GET /api/v1/model-credentials/{credential_id}?include_secret=true`，不新增专用编辑端点；其余交付范围不变。

承接 [agent-run-efficiency 问题台账](../../archived/2026-12-21/agent-run-efficiency/agent-run-efficiency.prd.md) 及其 [验收场景](../../archived/2026-12-21/agent-run-efficiency/agent-run-efficiency.scenarios.md)。历史 A/B 对照提交为 `758e02b2`；本轮本地复现基线在 `27db8d02`（见 [本地复现基线](agent-run-effectiveness.baseline.md)）。原需求 14 个 TASK 和历史验收结论保持独立。平台负责 A、I、C 项及保留的长程 IO FEAT 项（见 §6），测试和运维负责 V 项；业务 Skill（原 S01–S03）不在本需求处理，由 [8 个业务 Skill 整改计划](../../../../docs/规划/20-生产业务Skill整改计划.md) 独立跟进。产品确认行为边界和验收门槛。深度代码复核结论见 [代码复核报告](agent-run-effectiveness.review.md)。

## 2. 背景与目标

### 2.1 证据与适用范围

- 2026-12-04 至 12-21 的 76 份生产导出均来自同一会话。63 个 SUCCEEDED 中 12 个有失败节点，导出名为 partial。另有 8 个 CANCELLED、5 个 FAILED。13 个取消或失败 Run 占模型调用 2,701/3,688、工具调用 2,845/3,851。高消耗需要排查，不能据此认定操作无效或推算全站失败率。
- 141 条带错误码的工具调用中，参数校验占 63 条。24 次 SKILL_EXECUTION_FAILED 中 18 次来自自审，14 次输出契约违规集中在同一个 Run。统计按调用、受影响 Run、是否恢复、是否达成交付分别呈现。错误码本身不能确定平台责任。
- 旧需求 P-24 混合了平台参数、模型和业务权限问题，P-25 主要依赖指令引导，P-27 的验收允许收集和登记各算一次哈希。本轮分别核验，保留已通过的工作集、Review、取消、登记及清理回归。
- 证据索引为本地 `Downloads/run` 的 report.json、仓库本地 `.data/acceptance/agent-run-efficiency/REPORT.md`、`.data/acceptance/agent-run-efficiency/evidence/long-session-ab-summary.json` 及 `.data/acceptance/agent-run-effectiveness/baseline-2026-12-23.json`（摘要见 [本地复现基线](agent-run-effectiveness.baseline.md)）。Phase A 压测 harness 与原始采样未入库，§2.3 实测表只作背景参照，设计前按 FEAT-21 重建可复跑基线。复核用短 Run ID，禁止提交原始生产内容、密钥或客户数据。

### 2.2 目标

提高正确交付率，减少参数返错、无效往返和大文件收尾开销。分别对模型行为和确定性平台逻辑验收。输出链路只做保持现有用户行为的性能优化。历史固定轨迹验证机制，真实模型对照验证实际收益。 同时在固定 1C/2Gi Runtime Pod 上消除长程网络/磁盘 IO Skill 的可优化成本：等待不占执行槽、子进程启动成本下降且不形成启动风暴、输出登记流式化去重、减少 IO 放大与每槽固定探测开销，使更高的 `executionConcurrency` 真正可用且不退化安全/语义。

### 2.3 长程 IO 背景、实测基线与证据（并入自 runtime-long-io-skill）

目标是在**固定 1C/2Gi 的 Runtime Pod**上尽量提高 `service.executionConcurrency`（槽数）并保证真实可用，而不是通过新增固定 Skill 并发上限或降低槽数来规避问题。Phase A 本地隔离栈基线与代码审查发现：对话/流式负载下，现状主要瓶颈是单进程事件循环 CPU（GIL）；而**以长程大网络 IO、大磁盘 IO 为主的同步 Skill** 会暴露另一组可优化瓶颈——长等待占住执行槽、子进程启动固定 CPU、输出登记重复读盘/重复哈希与部分路径整文件入内存、IO 拷贝放大，以及随槽数线性增长的固定探测/续租开销。

**实测基线（Phase A，本地隔离栈；Runtime 单实例单进程；模型流式 20 chunks/s × 10s；单 HTTP 往返限速 2 MiB/s）**

| 场景 / N | Admission P95 | First-delta P95 | Runtime 父进程 CPU mean/max | Runtime 进程树 CPU mean/max | 结果 |
|---|---:|---:|---|---|---|
| 纯流式 N=8 | 80 ms | 310 ms | 0.176 / 0.67 核 | 0.176 / 0.67 核 | 8/8 完成 |
| 纯流式 N=32（ramp 1s） | 714 ms | 1816 ms | 0.447 / 1.01 核 | 0.447 / 1.01 核 | 32/32 完成 |
| 纯流式 N=64（ramp 5s） | 171 ms | 629 ms | 0.614 / 0.99 核 | 0.614 / 0.99 核 | 64/64 完成 |
| 纯流式 N=128（ramp 1s） | 4654 ms | 9846 ms | 0.802 / 1.01 核 | 0.802 / 1.01 核 | 128/128 完成，延迟已劣化 |
| 纯流式 N=256（ramp 1s） | 13117 ms | 22588 ms | 0.858 / 1.00 核 | 0.858 / 1.00 核 | 256/256 最终完成，算力已饱和 |
| 同步短 Skill N=64 | 1705 ms | 9725 ms | 0.675 / 0.99 核 | 1.259 / 11.88 核 | 64/64 完成，子进程启动 CPU 尖峰 |
| 同步长 sleep Skill 15s N=32 | 895 ms | 18680 ms | 0.275 / 1.01 核 | 0.973 / 11.32 核 | 32/32 完成，等待期父进程约 0.02 核 |
| 同步 CPU busy Skill 4s N=8 | 101 ms | 5041 ms | 0.204 / 0.82 核 | 4.005 / 8.06 核 | 8/8 完成，1C 下会严重限流 |
| **大 IO Skill N=8**（下载 16 MiB→写 data→写 8 MiB output） | 112 ms | 9966 ms | 0.133 / 0.83 核 | 0.391 / 4.37 核 | 8/8 完成，1 GiB 级别 IO 累计正常 |
| **大 IO Skill N=16** | 356 ms | 10836 ms | 0.237 / 0.97 核 | 0.736 / 7.62 核 | 16/16 完成 |
| **大 IO Skill N=32** | 845 ms | 12559 ms | 0.382 / 1.15 核 | 1.330 / 11.47 核 | 32/32 完成 |
| **大 IO Skill N=64** | 1839 ms | 17042 ms | 0.561 / 1.24 核 | 2.125 / 13.11 核 | 64/64 完成，收尾/启动尖峰明显 |

> 说明：上述为本机 15 核/48GB 上 macOS 无 cgroup 限额的测量，RSS 进程树求和会把共享页重复计入；大 IO 为 loopback HTTP（无 TLS）+ 本地临时盘（不是生产 RWX PVC/NFS），用于定位应用层成本，不代表生产存储最终容量。
>
> **数据面与基础设施边界**：Skill 子进程内的网络数据面不经过 Runtime 事件循环，大流量本身不直接拖累父进程；但 TLS/协议解析 CPU 计入 Pod 配额，共享 RWX PVC/NFS 的吞吐与 IOPS 是应用内调度无法绕过的物理约束。可优先采用连接复用、流式读写、避免整文件入内存；CPU/IO 饱和时可评估另立后台交付需求或横向扩 Pod，并在目标环境实测共享卷吞吐（见 FEAT-18/OQ-05）。

**关键证据（代码/行为）**

| 问题 | 证据位置 | 影响 |
|---|---|---|
| Sync Skill 等待占槽 | `apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py::execute_skill` 默认 `_execute` 在当前 Run 执行任务内 await 子进程；`ExecutionSupervisor` 只按 Run 片段数限制槽；`run_service.py::_finish_segment` 仅对 `WAITING_TOOL/WAITING_INPUT` 结束片段释放槽 | 长 IO Skill 执行期间 Run 一直占槽；N 个长 Skill 占满槽后聊天排队；first-delta 包含完整 Skill 时长（实测 10–17s） |
| 对话/流式父进程 CPU 已受单核 GIL 约束 | `apps/agent-runtime/Dockerfile` 单进程 `uvicorn`；实测 N=128 后 Runtime CPU 贴 1 核，N=256 延迟秒级 | 不能靠单纯调大槽数解决；必须降低每槽成本或等待脱离槽 |
| Skill 子进程启动风暴 | 每次执行 `bwrap → Python 脚本`（`packages/agent-core/src/muad_agent_core/skill/sandboxed.py`、`sandbox/runner.py`）；同一 Skill 每次重复启动解释器与 import；实测大 IO N=8/16/32/64 进程树 CPU 峰值 4.37/7.62/11.47/13.11 核 | 1C Pod 下启动即被 CFS 限流；N 个同时启动会把父进程和所有 Skill 一起拖慢 |
| 输出登记重复哈希 + 部分路径整文件入内存 | `packages/agent-core/src/muad_agent_core/skill/contracts.py::collect_outputs` 用 `checksum_file` 对每个输出做 SHA-256（1 MiB 分块）；`apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py::_stage_output_file` 经 `stage_stream` → `immutable.copy_stream_to_temp` 再流式读一遍并重算 SHA-256，随后由 `SkillOutputArtifactRegistrar.register` 写 Artifact。正常登记已是 1 MiB 分块流式（**不是**整文件入内存）；整文件 `read_bytes()` 仍在离线发布（`sandboxed.py::_publish_offline`，I05）与 `_prepare_append_row`（I06）等路径 | 同一输出两次完整读盘、两次哈希（本地基线 16 MiB：2.0×）；`_publish_offline` 峰值 1.0×、`append` 峰值 2.0× 文件大小（I05/I06 基线）；N 个 Skill 同时完成时父进程收尾 CPU 峰值接近 1 核 |
| IO 放大 | 大 IO 实测链路：HTTP 下载 16 MiB → 写 `SKILL_DATA_DIR` 16 MiB → 读 8 MiB 写 `SKILL_OUTPUT_DIR` 8 MiB → 输出登记再读/哈希/写 Artifact；`collect_outputs` 与 registrar 都读文件 | 磁盘读写次数/字节数被放大；共享 RWX PVC/NFS 下的 IOPS 与带宽压力成倍增加 |
| 每槽固定探测/续租 | `run_service.py::_CancelProbe` 每 Run 每 250ms 查一次 Redis hint（4 次/s/槽）；`_renew_lease_loop` 每 Run 每 `run_heartbeat_sec` 开事务续租；Worker 每任务 2s Redis hint + 20s PG 续租 | 随 N 线性增长的 Redis/PG 操作与事件循环唤醒；虽然单次很轻，但高 N 下是纯固定开销 |
| 现有 ASYNC 路径与同步语义 | `skill_tools.py::execute_skill` 对 `SkillExecutionMode.ASYNC` 走 `_submit_background` 提交 Worker（DETACH 后台任务）；SYNC 走本进程执行；Worker 有独立 `TaskSlotSupervisor` 与 `WAITING_EXTERNAL` 释放租约/槽 | 长 IO Skill 可配置 ASYNC 交给 Worker，但会改变同轮交付语义；保留同轮同步答案需让等待脱离 Runtime 槽 |
| 输出信任状态是进程内 | `output_service.py::run_output_trust` / `_TRUST_REGISTRY` 仅在当前进程；`SkillOutputTrust` 由执行时 `allow_output` 写入 | 若 Sync Skill 等待释槽后由其他 Pod 恢复并登记输出，需要把可信归属/checksum 事实持久化或重新建立，不能依赖进程内内存 |
| 1C/2Gi 现有配置 | `build/helm-build/muad-agent-runtime/values.yaml` requests 1C/2Gi、limits 2C/4Gi；单进程 GIL；模型/MCP/控制池与 `DB_POOL_SIZE` 在独立容量讨论中已分析 | 本次不通过新增 Skill 并发上限或降低默认 `executionConcurrency` 规避；目标是优化掉应用层可消除成本，使同资源支持更大 N |

**Agent Run Efficiency 修复后 A/B 复测暴露的未覆盖问题（2026-12-23）**

同口径真实模型/WebChat 复测（基线 `293880e6` vs 修复 `758e02b2`；平台设置 rev58；`SANDBOX_MODE=dev-unsafe`）确认了 E2c、取消、输出登记等修复有效，同时暴露出以下此前未纳入本 PRD 的问题：

| 问题 | 复测证据 | 影响 |
|---|---|---|
| E2 中等文件默认分页回退 | `skill_draft read` 默认分页将 281 行文件拆成 200+81 两页，新增续页与确认读取；同 prompt/夹具下工具调用 7→11、模型调用 5→7、input tokens 244,650→348,551、耗时 46.0→67.8s（原有预算压缩也因结果体拆分未触发） | 分页对有界读取是必要的，但固定默认页大小会为中等文件制造额外回合与 Token，抵消长上下文效率收益 |
| E7 零工具长会话 summary 成本未降低 | 零工具追问仍触发 1 次 summary（历史 705,527→415,273 bytes，29 组）和 1 次 budget 降级（15 degraded groups）；input tokens 88,645→89,572、output tokens 711→1,849 | 无新增工具材料的长会话首请求仍为无收益摘要付费，且成本不可由用户感知 |
| L2d 模糊追问触发额外 workspace 探测 | 完成后“为什么这么久？”追问：基线 1 个只读工具/31,932 input tokens/9.4s；修复后 3 个工具（`read_skill_resource` + 2 次 workspace shell HTTP 探测）/70,294 input tokens/84.9s；未重跑技能 execute | 解释类追问虽未自动重跑技能，但模型为找证据发起不必要的外部探测，增加工具、Token、耗时与外部依赖风险 |

> 边界说明：外部模型瞬时 `MODEL_UNAVAILABLE` 重试已在复测报告中单独记录并影响部分耗时，不计入本需求代码问题；已归档 `agent-run-efficiency` 完成的 execute 在途取消、取消后不自动重跑、review 相同结果即停、业务密钥提交放行等不在本需求重复实现。输出登记已完成的流式暂存等基础优化不重做；本需求 I01–I07 与 FEAT-17/18 只覆盖复测后仍存在的部分（双读双哈希、离线/追加整文件内存、线程池/背压/零拷贝等长 IO 优化），两者重叠处以 I01–I07 为验收主表。A/B 回归中的 E2（A10）保留为交付项；E7（A11）、L2d（原 A12）、A05/A06 均已移出交付清单，转独立需求/背景记录（E7 仅保留为背景证据）。

### 2.4 长程 IO 目标与成功指标

| 维度 | 内容 |
|------|------|
| **核心目标** | 消除长程网络/磁盘 IO Skill 在 Runtime 中的可优化成本：等待不占执行槽、子进程启动成本下降且不形成启动风暴、输出登记流式化去重、减少 IO 放大与每槽固定探测开销；在固定 1C/2Gi 下让更高的 `executionConcurrency` 真正可用且不退化安全/语义 |
| **预期价值** | 长 IO Skill 不再饿死对话槽；同等 1C/2Gi 下可承载更多并发长 IO Skill 与对话；降低输出登记时的 CPU/磁盘/内存尖峰；减少共享 PVC 读写放大；为后续是否优化 Worker 提供可复现基线 |

**成功指标**

| 指标 | 当前值（Phase A 基线） | 目标值 | 衡量方式 |
|------|------------------------|--------|----------|
| Sync 长 IO Skill 执行期间的 Runtime 槽占用 | 整个 Skill 时长占用 Run 槽，N 个长 Skill 可占满槽并阻塞新对话 | 等待执行期间释放执行槽/lease，Run 以持久等待态保留；不新增固定 Skill 并发上限、不降低 `executionConcurrency` | 集成/验收场景：N 个长 Skill 在飞时提交新对话 Run，观察队列、槽与恢复；数据库/事件/租约断言 |
| 同一 Run 同步语义 | 当前同轮返回 | 若不改产品为后台交付，仍由同一 Run 恢复并在同一轮产生最终答案；取消/超时/租约/重启语义保持 | 集成测试 + 场景 |
| 每 Skill 启动 CPU（同包重复执行） | 每次重新启动/import；大 IO N=64 进程树峰值 13.1 核 | 同 artifact/包重复执行复用预编译字节码（或安全预热机制），单次启动 CPU 与并发启动峰值显著下降；A/B 有数据 | 压测 harness CPU 采样 + 单元/集成验证 pyc 复用与安全边界 |
| 输出登记 CPU/IO/内存 | 每个输出文件二次完整读盘 + 二次 SHA-256（本地基线 2.0×）；离线发布/追加仍整文件 `bytes`（I05/I06 基线 1.0×/2.0×）；N=64 收尾父进程约 1 核 | 按 I02 条件单次内容哈希（能同时证明内容一致、收集后同大小改写仍拒绝、重复命中无新增复制才去重，否则保留双检并记录）；I05/I06 不再整文件入内存；登记路径每输出最多一次读/写（可链接时零拷贝），收尾峰值与耗时显著下降 | 单元/集成 + 大输出并发压测 + CPU/磁盘/内存采样 |
| 每槽固定 Redis/PG 探测成本 | 取消 hint 4 次/s/槽 Redis；续租每槽独立 PG 事务 | 按进程/拍批量合并，随 N 增长的操作次数从 O(N) 降到 O(1) 或显著降低；取消检测语义不退化 | 单元测试操作计数 + 压测指标 |
| 1C/2Gi 大 IO Skill 容量 | N=8～64 本地均完成，但 1C 下启动/收尾尖峰与占槽未解决 | 在目标混合负载 profile 下，目标 N 达到 SLO 且无新增硬编码 Skill 并发上限；容量 profile/报告可复现 | 目标环境 + 真实 PVC/网络 1C/2Gi 复测（N 目标见开放问题 OQ-01） |
| 安全与完整性回归 | 现有沙箱/egress/输出契约 | 隔离、权限、输出完整性、不可变写入、审计、脱敏不退化 | 既有安全/产物/`tests/architecture` + 新增回归 |
| 工具读取分页开销（E2 回归） | 7 tools / 244,650 input tokens / 46.0s | 工具与 Token 不高于分页前基线（或给出等价收益解释）；大文件/长上下文 E2c 收益保持 | 同 prompt/夹具真实模型 A/B：model calls、工具数、input/output tokens、压缩/降级统计 |

---

## 3. 用户与场景

### 3.1 目标用户与使用场景

| 维度 | 内容 |
|------|------|
| **用户画像** | 使用长程 Skill（大文件下载/上传、大磁盘读写、报告/数据转换等）的业务用户；与长 Skill 共用 Runtime 的普通对话用户；平台运维/容量负责人；使用异步 Task 的定时/后台任务用户；安全与审计管理员 |
| **使用场景** | 1C/2Gi Runtime Pod 上同时存在大量聊天流式 Run 与若干长网络/磁盘 IO Skill；Skills 可能运行数十秒到分钟级；100MB 级及以上的网络传输/workspace 读写；多个 Skill 同时完成并登记大输出文件；需要取消、超时、重启恢复、跨 Pod 续跑；另包含普通对话中的草稿文件读取、长会话上下文等 Agent 上下文与工具读取场景，需避免默认分页/无收益摘要带来额外模型轮次与 Token |

### 3.2 用户故事

| 编号 | 用户故事 | 优先级 |
|---|---|---|
| US-01 | 对话和企微用户希望 Agent 能纠正错误，汇报已有结果，遇阻时告诉我缺少什么，不擅自重跑 | P0 |
| US-02 | 草稿作者希望基于最新版本修复具体问题，保留其他人的修改，并能主动复查 | P0 |
| US-03 | 正式 Skill、定时任务和 Worker 用户希望高并发下仍能取回正确版本的文件，旧文件和共享数据保持可用 | P0 |
| US-04 | 平台与运维人员希望区分执行、等待、文件登记和投递耗时，按证据定位瓶颈和发布风险 | P1 |
| US-05 | Skill 作者希望按官方说明创建或修改草稿后，Review 能定位真实问题、给出修复示例，正式执行与草稿验证一致 | P0 |
| US-06 | 作为普通对话用户，我希望其他用户执行长程 IO Skill 时不长期占满 Runtime 槽，我的提问仍能及时受理、流式输出且不被拖慢 | P0 |
| US-07 | 作为 Skill 使用者，我希望长程 IO Skill 在同轮返回真实结果与可下载产物，取消、超时、租约丢失、Pod 重启后结果与副作用状态正确，不重复执行或重复登记产物 | P0 |
| US-08 | 作为平台容量负责人，我希望在固定 1C/2Gi 下通过优化执行路径与每槽成本提高可支撑的 `executionConcurrency`，而不是通过新增技能并发上限或降低配置来掩盖瓶颈 | P0 |
| US-09 | 作为平台运维，我希望多个 Skill 同时启动或完成大文件输出时不会制造 CPU/磁盘/内存尖峰，且能从指标与日志定位等待、启动、登记各阶段耗时 | P1 |
| US-10 | 作为安全/合规管理员，我希望任何释槽、预编译、流式输出、批量化改造都不降低沙箱隔离、出站授权、路径安全、产物不可变与密钥脱敏 | P0 |
| US-12 | 作为容量测试与研发人员，我希望有一套可重复的 1C/2Gi 大 IO Skill 混合负载 harness 与基线，支持优化前后 A/B 对比并防止回退 | P1 |
| US-13 | 作为使用长上下文的 Agent 用户，我希望读取中等长度草稿文件时不要因为固定分页产生额外模型轮次与 Token，同时大文件的按行分页与有界读取能力保持有效 | P0 |
| US-16 | 作为模型管理员，我希望在模型凭据编辑时看到当前物理 Key（仅编辑回显），避免误以为已丢失并覆盖重填 | P1 |

## 4. 功能需求与剩余问题台账

下表每项均包含来源、处置和验收。优先级代表核实顺序。待验证项先做基于代码的深度 review（定位机制、调用链、候选缺陷与可归因路径），再按 review 结论设计并执行复现（固定轨迹、本地测试或隔离栈）；复现确认后才修复，不能据历史错误直接放宽校验或新增拦截。设计阶段按 ID 保留对应场景、责任方和证据，未实施项明确记录原因。2026-12-23 代码复核结论见 [代码复核报告](agent-run-effectiveness.review.md)；已修复/非缺陷项仅做回归或证据核对，不重复实现。

**设计与实现约束**：所有交付项以最简最优设计为准，优先封装与复用既有能力，不新增无必要抽象；不得为兼容旧实现增加兼容层、双写或过渡适配，被替代的旧实现直接删除；改动不得引发无关行为、口径或性能变化；实现必须降低数据库 IO（减少往返/查询/事务）并保证性能不降；若现行规范与验证过的最优设计冲突，可按 Spec Delta 修订规范后实施。

### 4.1 平台执行有效性

| ID / 功能 / 用户 | 问题与证据 | 要求与验收 |
|---|---|---|
| A01 · FEAT-01 P0 US-01 | P-24 工具输入。39 次 SCHEMA_INVALID、24 次 COMMON_VALIDATION_ERROR。含 limit 25 次、context_lines 越界 9 次。代码复核未复现有效样例被误拒，`schema_problem` 已返回字段与合法范围；缺口是错误文本/描述缺最小合法示例 | 对照当时与现行模型可见 schema、工具描述、实际校验器。覆盖资源分页、路径、cursor、execute 各 target 和通道互斥。有效样例不误拒，历史无效样例返回可修正的字段、范围和当前合法示例，不执行错误请求；不放松现有 schema |
| A02 · FEAT-01 P0 US-02 | expected_revision 非正整数 10 次、版本冲突 7 次。草稿读写和跨轮状态可能脱节。代码复核确认：只传 draft_id 省略 expected_revision 时误报 `expected_revision must be a positive integer`；`expected_revision=0` 已由 schema 报 `SCHEMA_INVALID` | 区分“缺失，需显式 expected_revision”与“非法值”，保留 CAS 语义。验证创建、读取、编辑、分页、冲突刷新后模型能取得当前草稿身份和版本。合法修改继续，陈旧写拒绝并指导重新读取，不自动覆盖、不猜版本 |
| A03 · FEAT-02 P0 US-01 | 工具契约类失败的责任归属与下一步提示缺失：`skill_tools.py::_guard_invocation` 返回 `SKILL_INVOCATION_INVALID`（detail 带 `reason`/`repair`），但 `failures.py::failure_hint` 未对 `CONTRACT_MISSING`/`REIMPORT_SKILL` 做特判（同类 `SCHEDULE_INVOCATION_CONTRACT_MISSING` 已有特判），用户看到的是偏“修正输入”的通用提示且无 `action_owner` | 为 `SKILL_INVOCATION_INVALID` 补齐 `failure_hint`：区分可自纠入参与包/契约问题（`CONTRACT_MISSING`/`CONTRACT_INVALID`/`REIMPORT_SKILL` 归 ADMIN 或包维护人），给出明确下一步与责任归属；保持现有安全门禁与重试语义，不恢复全局 effectful 阻断、不重复派发未知操作 |
| A08 · FEAT-04 P1 US-04 | P-22。导出分类、实际冻结配置、失败后恢复和有效进展不易核对。代码复核：导出 `partial` 为有意命名且已有模型 scope/压缩统计；剩余缺口：① `settings.appliesTo.new_run` 中英文仍写“新会话生效”/“Applies to new sessions”；② Agent 详情未展示 `runtime_config`，且 `get_agent_detail` 当前直接返回未脱敏 `runtime_config`（与 `agent_snapshot` 的 `sanitize_payload` 口径不一致）；③ 12 个 partial 需生产导出复核 | 用现有审计与导出关联工具、终态、模型调用、Token、压缩、等待和交付。12 个 partial 逐条标明恢复、未恢复或证据不足，保留命名。修正中英文生效范围文案；Agent 详情返回前用 `sanitize_payload` 统一脱敏并只读展示已配置 runtime_config（属 API 响应行为变化，需测试覆盖）；配置编辑能力单列评估 |
| A09 · FEAT-11 P0 US-01/03 | 承接 [agent-tools-package](../../2026-12-07/agent-tools-package/agent-tools-package.prd.md) 的附件读取部分。Runtime `attachments/tools.py` 与 Worker 使用的 `packages/agent-core/.../tools/attachments.py` 各有一套同名 `read_attachment`/`view_image`：schema 相同（非法 `limit` 两边都先由 schema 返回 `SCHEMA_INVALID`），但描述与 handler 行为已漂移：读图片时 Runtime 返回引导文本、Worker 抛 `ATTACHMENT_TYPE_UNSUPPORTED`；Office/PDF 文档 Runtime 抽取文本、Worker 一律拒绝非文本附件；`limit` 直达 handler 时 Runtime 报 `ATTACHMENT_LIMIT_INVALID`、Worker 只校验非负；`view_image` 成功回执前缀不同。Runtime 有文档抽取与按 Run 缓存，Worker 只有纯文本分段 | 将两套附件读取工具（`read_attachment`、`view_image`）及文档抽取/归档读取/文本窗口/常量/按实例缓存 helper 合成一套共享实现，按规范收敛到 `packages/agent-tools/src/muad_agent_tools/shared/`（`attachments.py` 及迁入的归档/成员路径 helper）：共享模块提供唯一 handler、文本/图片/PDF/DOCX/XLSX/PPTX/压缩包抽取、游标/分页/错误码和按实例缓存；根常量与实现只保留一份，Runtime 独有 `search_attachment` 也复用同一异步抽取/缓存 helper。经单一窄端口解析附件归属与读取字节/文本段，共享包不 import app 或 DB/NFS 等宿主 IO；解析库依赖（`pypdf`/`python-docx`/`openpyxl`/`python-pptx`）只在 `packages/agent-tools/pyproject.toml` 声明（Runtime 删除重复声明、Worker 经共享包传递获得），只在解析函数内延迟 import（禁止模块顶层 import），同步修订旧 agent-tools-package 的依赖边界说明与架构测试；V01/FEAT-21 验证 `uv.lock`、镜像体积与启动/import 耗时无回归。Runtime 与 Worker 注入同一抽取器、限额、错误映射和线程执行方式：解析在共享包进程级专用有界线程池执行器（懒创建、固定最大工作线程常量，不新增平台设置/ConfigMap；常量按 FEAT-21/V01 基准标定）上执行，不占用默认 `asyncio.to_thread` 池；沿用现有读取/解析限额与错误码/文案，等待和解析受工具取消/Run 截止/任务租约约束，取消后迟到结果不写缓存/不返回，避免拖慢 Worker 心跳与其它 IO；不做模块级全局内容缓存。两端只保留注册条件、授权与端口装配。删除 agent-core 与 Runtime 的重复实现，不做转发、双写或兼容层。保持工具名、capability、owner scope 与跨租户 404、分页/cursor、图片误读引导、`externalizable_result=false` 与注册顺序；两宿主描述、错误码/文案/回执前缀及文档抽取能力统一。本轮只覆盖附件读取工具及共享 helper；`list_attachments`/`search_attachment`/`read_workspace_file`/`write_artifact`/`append_artifact`/`deliver_artifact` 等工具本身不迁，但 `search_attachment` 必须共用共享抽取/缓存 helper |
| A10 · FEAT-12 P0 US-13 | E2 中等文件默认分页回退（A/B 复测：281 行文件拆成 200+81 两页，新增续页与确认读取；工具 7→11、模型调用 5→7、input tokens 244,650→348,551、耗时 46.0→67.8s；详见 2.3） | 保持 `read_skill_resource`/`skill_draft read` 有界与按行分页语义：默认页由既有字节上限 `RESOURCE_PAGE_BYTES` 主导、默认 `limit_lines` 放宽至 `MAX_RESOURCE_PAGE_LINES`（显式 `limit_lines` 语义不变），中等文件尽量单次完整返回，超长文件仍按字节/行上限分页并保留 `content`/`next_offset_line`/`truncated`/`total_lines`/`size`/`revision`/`read_hint`；E2 轻压力工具/Token 不高于分页前基线且 E2c 强压力收益保持；空页、超长行、越界 offset、二进制/目录、revision 变化等边界回归通过；不通过取消有界读取或扩大字节上限换指标 |
| A13 · FEAT-23 P1 US-16 | 模型凭据编辑回显缺口：模型读取投影只返回 `configured`（`api/model_resources.py::_item`），`ModelCredentialPanel` 编辑时 `api_key: ''`，保存必须重填；与平台用户凭据 `include_secret=true` 编辑回显模式不一致 | 提供 ADMIN 受控编辑回显出口（复用既有 ADMIN `GET /api/v1/model-credentials/{credential_id}?include_secret=true`，不新增专用编辑端点；列表/默认读取仍只返回 `configured`），响应 `no-store`；前端编辑弹窗回显当前 Key，仅 Key 实际变化时提交 `api_key`（未改保持留空保留原值）；平台 Owner Key 不进日志/审计/Snapshot（加 canary 测试）；同步修订 `secret/harness-secret` 受控例外 Spec Delta 与既有测试 |

> 范围说明：A04/A07 已按 v0.7 移出（见 [代码复核报告](agent-run-effectiveness.review.md)）；A05/A06/A12 于 v0.8 移出交付清单，转为独立需求/背景记录（判定见同一复核报告）；ID 保留空号不重排。

**A10 验收细则（来自 2026-12-23 A/B 复测）**

**A10 · FEAT-12: 草稿/技能内容读取分页与上下文效率回归治理**

- **描述**: 保留 `read_skill_resource`/`skill_draft read` 等文本读取的有界与行分页安全语义；默认分页由既有 `RESOURCE_PAGE_BYTES` 字节上限主导、默认 `limit_lines` 放宽到 `MAX_RESOURCE_PAGE_LINES`，避免中等长度文件被固定 200 行无条件拆成多轮读取；显式 `limit_lines` 与续读字段语义不变。
- **验收标准**:
  - [ ] `skill_draft read` 默认分页由 `RESOURCE_PAGE_BYTES` 字节上限主导（默认 `limit_lines` 放宽到 `MAX_RESOURCE_PAGE_LINES`，不增大字节上限）：中等文件尽量在单次读取中完整返回；超长文件仍分页有界，保留 `content`/`next_offset_line`/`truncated`/`total_lines`/`size`/`revision` 等既有字段与越界空页语义。
  - [ ] 写入侧与历史重建侧共享的 `read_hint`/分页元数据不丢失；同参数重复读取可被识别/避免，共享文件版本变化后的重新读取仍视为有效读取。
  - [ ] 同 prompt/夹具真实模型 A/B：E2 轻压力场景工具调用数与 input/output tokens 不高于分页前基线（或给出等价效率收益并说明模型随机性）；E2c 强压力场景读取次数、压缩降级、Token 收益保持，不得因调整分页而重新出现当前 Run 结果被降级/丢弃。
  - [ ] 空页、超长行、越界 offset、二进制/目录、revision 变化、超大资源拒绝等既有分页边界与安全契约回归通过；不通过取消有界读取或扩大内存限制换指标。

---

### 4.2 输出与共享存储

> 并入的 Runtime 长程 IO FEAT-17/18 与本表 I01–I07 为同一工作流，验收以 I01–I07 为准（含 I02 双检保留条件、I03 禁止移动/硬链接可写源、I04 仅在实测争抢时限流），FEAT-17/18 仅保留长 IO 特定补充条款，不重复计数；任何表述冲突都以本表 I 项为准。

| ID / 功能 / 用户 | 问题与证据 | 要求与验收 |
|---|---|---|
| I01 · FEAT-05 P0 US-03/04 | 原 bench_output_nfs.py 预构造 OutputFile，hashes_once 仅统计登记 | 建立从 Skill 生成结束、扫描、信任判定、查重、暂存、发布、提交至可下载的分段基线。另计生成、排队与投递。区分逻辑读取、网络流量、缓存命中和实际哈希字节数，分别测 Runtime 与 Worker |
| I02 · FEAT-05 P0 US-03 | contracts.py 的 collect_outputs 与 immutable.py 的 copy_stream_to_temp 各算 SHA-256。16 MiB 首次登记共读取并哈希 32 MiB | 默认交付保持流式双检（1 MiB 分块、无整文件内存）并补齐双哈希字节/耗时指标与限制记录；单遍方案只在隔离验证能同时证明内容一致、收集后同大小改写仍拒绝、重复命中无新增复制且目标 NFS 可靠后才另议，不在本轮改 `collect_outputs`/Worker 产物契约或提前 staging。不得直接信任旧 checksum |
| I03 · FEAT-05 P1 US-03 | Python 分块复制仍有 CPU 成本。workspace 和 artifact 可跨卷，暂存到最终键已硬链接 | 对比现有分块、可用的 sendfile / copy_file_range 和同卷条件，记录校验所需额外读取、跨卷支持和净收益。禁止把可写源硬链接成不可变产物或移走用户文件。无净收益保留现状 |
| I04 · FEAT-06 P1 US-03/04 | 单次输出顺序登记，多 Run 共用线程池，暂存期间不占 DB 连接。1 MiB 为块大小，非线程内存上限 | 对比多 Run、Worker、重复冲突、大小文件混合及慢盘。记录活跃复制数、RSS、线程等待、连接池、短请求尾延迟与公平性。只有实测争抢才评估限流，取消能退出等待，不在排队或搬运期间持锁占连接 |
| I05 · FEAT-06 P1 US-03 | sandboxed.py 的 _publish_offline 仍 read_bytes 整文件，JS 隔离发布另有一次复制 | 验证有界复制，文件大小翻倍时缓冲峰值不随文件线性增长。保持隔离、路径校验、配额、取消清理；Review 不发布输出，正式 Python 不增加复制 |
| I06 · FEAT-06 P1 US-03 | P-31。append 仍读旧全文，其他 bytes、归档、图片与路径交付入口成本各异 | 分别测 save、append、ZIP、最终媒体、附件与 Worker 工作区登记。确认可优化的额外复制，验证版本 CAS、旧版下载、重试复用、批量顺序和错误语义。不得把已在内存的输入计为流式收益 |
| I07 · FEAT-06 P1 US-04 | P-20 及 Q13–15。共享目录扫描、租约往返、并发写冲突、长期数据 TTL 和共享凭据可见性 | 量化共享单树扫描与租约成本，验证合法重读、并发覆盖和清理边界。跨 Agent 共享、草稿读正式数据、长期保存策略及密钥隔离仅登记评估，不迁移或修改现行策略 |

### 4.3 系统 Skill 创建与审查

现场依据为 2026-12-23 导出的 8 个业务包，**仅作为脱敏验证样例**，本需求不修改或发布业务包（业务整改见 [8 个业务 Skill 整改计划](../../../../docs/规划/20-生产业务Skill整改计划.md)）。按 manifest 名称还原临时目录后，当前 Review 允许其中 6 个通过，含警告。5 个导入校验通过的包至少有一条失败分支无法提取错误码。Creator 主流程只强调 stderr 和非零退出，Review 的 SS-R009 正例只写 `{"ok":false}`，Runtime 无法取得错误码。无法据此认定存量包均由 Creator 生成。C01–C04 已由代码复核与本地基线确认真实（见 [代码复核报告](agent-run-effectiveness.review.md)）。

| ID / 功能 / 用户 | 平台交付 | 验收 |
|---|---|---|
| C01 · FEAT-07 P0 US-05 | 统一 self-skill-creator 主流程、参考资料和自检清单。按有无执行入口选择契约，明确 argv 长选项、stdin、必填值、布尔开关及 CLI 解析失败。真实失败最后一条 stderr JSON 给出 ok=false 和 error 对象，含非空 code、安全 message、布尔 retryable，并非零退出。示例覆盖参数、鉴权、业务异常 | 从空草稿与既有包修改两条路径验证。成功、有效空结果、待选择及真实失败可区分。大结果用有界摘要和附件，必要交付失败不得报已交付。直接生成最终文件，共享状态原子替换，并发读改写另做互斥或版本检查 |
| C02 · FEAT-08 P0 US-02/05 | 更新 self-skill-review 的 SKILL.md、references/rules.md、检查器和测试。修正 SS-R009 正例及严重级别说明。每项发现提供文件、行号、原因、修复动作，按下表区分确定性错误与疑点 | 对 8 包脱敏最小样例逐条验证正反例。多文件封装、合法空结果、纯知识包、临时原子写不误拦。版本目录名与 Skill key 分开校验。相同输入结果稳定，修复后可复查，不绕过既有无进展保护 |
| C03 · FEAT-09 P0 US-05 | 对齐 Creator、业务 Python 模板、Review、Console 导入校验和 Runtime/Worker 结果判定。区分调用契约、可选 result_contract 和通用失败信封 | 同一组示例走创建、静态检查、导入及隔离草稿执行，断言实际退出码、错误码、重试提示及附件状态。覆盖 argparse 提前退出、嵌套异常、超时、截断、取消和受信 profile 例外。不执行生产包做负例，不向仓库复制生产凭据 |
| C04 · FEAT-10 P1 US-04/05 | 两个系统包现有 0.1.7 ZIP 与工作树内容有差异。更新时分别升版（C04 基线 0.1.8；A14 门禁后统一升为 0.1.12，0.1.7 回滚夹具不变），通过现有 skills/package.sh 仅重建 creator 与 review，记录制品清单和摘要 | 对照源码检查每个文件，重复打包摘要一致，验证导入、生效快照和新会话创建至提交闭环。旧 Run 保持冻结；失败可切回已验证版本。不得同版本覆盖，不自动重打或发布 self-skill-upload 和用户包 |

**Review 规则候选**。最终编号在对齐阶段核对。沿用已有规则能表达的检查，避免同一问题重复计数。

| 候选 | 可判定的问题 | 处置边界 |
|---|---|---|
| SS-R015 | 真实失败分支缺少可解析的错误信封 | 已证明缺码或格式不合法才报错；委托函数、动态生成及受信结果契约无法确定时提示复核 |
| SS-R016 | 默认入口与声明的通道、长选项或必填参数矛盾 | 确定矛盾报错，合法包装入口或纯指导包不拦截。缺契约沿用 SS-R004 |
| SS-R017 | 大结果同时写文件和完整 stdout | 警告，提示验证实际输出上限，保留必要的小型结果 |
| SS-R018 | 共享状态直接覆盖或存在并发丢更新风险 | 警告，区分普通交付、原子替换和读改写 |
| SS-R019 | 指令体积达到告警线 | 复用平台体积口径，提示按需拆分，导入硬上限保持不变 |
| SS-R020 | 疑似将同一最终文件跨目录重复搬运 | 警告，排除必要格式转换、缓存和防止过程件误交付的处理 |

### 4.4 协作与验收待办

原业务 Skill 跟进项 S01–S03 已移出本需求，统一由 [8 个业务 Skill 整改计划](../../../../docs/规划/20-生产业务Skill整改计划.md) 承接；本项目只保留以下跨团队验证待办。

| ID / 责任方 | 独立跟进内容与关闭依据 |
|---|---|
| V01 · 运维/测试 | 目标 RWX PVC/NFS 多节点、双卷吞吐与 IOPS、正常及峰值混合负载、八项基线和普通短 Run A/B。验证跨 Pod 可见性、容量与尾延迟。节点本地盘、流式写共享卷、对象存储、扩 Worker/Pod 仅在定位瓶颈后比较，分别评估故障恢复与共享语义 |
| V02 · 渠道/测试 | 跟进 S-01 曾出现的 16 MiB UNKNOWN，核对实际渠道大小限制、网关与传输超时、回执、重试去重和最终下载哈希。真实企微输入与 Runtime API 分开留证，未确认送达不算成功 |
| V03 · 发布/测试 | 最终候选版本重跑隔离 CI 分片和相关组件，记录单进程残留与分片差异。目标预发执行 B-05 在途任务排空、滚动发布、回滚和共享数据核验。复测 S-12 同步抢占、关闭清理、事件落库和探测恢复，不重复认定既有修复为新缺陷 |

**已移出交付清单（背景记录/独立跟进）**

- A05（模型行为引导）、A06（轮次耗尽收尾，待产品确认）、A12（追问/解释类回合工具护栏）：无确定性平台缺陷或需产品确认，转独立需求/背景记录；判定与证据见 [代码复核报告](agent-run-effectiveness.review.md)。
- A11 · FEAT-13（零工具长会话跳过无收益 summary）：`fit_history` 只有在无 dropped/degraded 且 `earlier_records == 0` 时无裁剪，而 `compact_plan_layered` 已在该情形提前返回，导致“无损才跳过”在 E7 等触发 summary 场景不可达；按“不能有功能损失和缺陷”的产品约束，本需求不实现跳过，移出交付清单转背景/后续独立需求。OQ-06 保留为后续独立需求门禁。
- FEAT-20（ASYNC Skill / Worker 路径复用验证）：现有 ASYNC/Worker 路径已存在，不再列为本需求交付项，转独立需求/背景记录。
- FEAT-22（安全与完整性约束保持）：不再单列交付项；其安全/完整性要求继续由 §5.1 NFR-SEC-01 及现有回归约束覆盖。

### 4.5 Runtime 长程 IO 容量与并发优化（并入自 runtime-long-io-skill）

以下 FEAT-15～19、FEAT-21 对应原 Runtime 长程 IO Skill 需求（原 FEAT-01～08）；原 FEAT-09～11 中保留 A10（FEAT-12）并入 4.1；A11（FEAT-13）、A12（FEAT-14）及原 FEAT-20/22 已移出本需求交付清单（背景记录见 §4.4/§6）。

#### 4.5.1 功能清单（FEAT-15～19、FEAT-21）

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源用户故事 |
|--------|---------|---------|--------|-------------|
| FEAT-15 | Sync Skill 等待期间释放 Runtime 执行槽并同轮续跑 | 仅对进入长执行等待的 Sync Skill：短 Sync 保持 inline 快路径；长执行转为持久等待并释放 lease/槽，完成后同一 Run 恢复并继续工具回合（复用现有 Worker JOIN 路径评估优先；不改变短 Sync 行为） | P0 | US-06、US-07 |
| FEAT-16 | Skill 子进程启动成本与启动风暴优化 | 预编译字节码/复用安全缓存，优化启动 CPU 与并发启动方式，不新增硬编码并发上限 | P0 | US-08、US-09 |
| FEAT-17 | Skill 输出收集与 Artifact 登记流式化、去重复哈希 | 消除整文件入内存、双读双哈希与不必要的拷贝；流式/单次校验与不可变写入 | P0 | US-07、US-09、US-10 |
| FEAT-18 | Skill / Artifact 网络与磁盘 IO 放大优化 | 减少执行与登记路径中不必要的中间拷贝/重复读写；提供可选的流式辅助能力或路径优化，并明确共享存储边界 | P1 | US-08、US-09 |
| FEAT-19 | 每槽取消探测与续租/心跳批量化 | 取消 hint 与租约续租按拍/批量合并，降低随 N 线性增长的 Redis/PG 固定操作 | P1 | US-08、US-09 |
| FEAT-21 | 可观测性、容量基线与回归护栏 | 新增/补齐等待、启动、登记阶段指标与日志；建立 1C/2Gi 大 IO Skill 混合负载 harness/profile/A-B 验收 | P1 | US-09、US-12 |

#### FEAT-15: Sync Skill 等待期间释放 Runtime 执行槽并同轮续跑

- **描述**: 仅对进入长执行等待的 Sync Skill 做持久等待释槽；**短 Sync Skill 保持现有 inline 快路径，不增加 ToolOperation/等待/续跑开销**。设计先评估复用现有 Worker `CompletionMode.JOIN` 路径，不能复用时明确记录拒绝原因（含 `BACKGROUND_RESULT` 变为 USER 消息、Task artifact 归属、Worker 容量语义等差异）；若保留本地 Supervisor，必须补齐持久所有权/fencing/取消/崩溃扫描/关闭清理/资源约束，并由 Spec Delta 明确执行归属规则。不要求产品改为后台交付。
- **验收标准**:
  - [ ] 短 Sync Skill（在快速阈值内完成）保持 inline 路径，行为/延迟/事件不出现新增等待态或额外 DB 写入。
  - [ ] 长执行 Sync Skill 进入等待后 Run 不占用 `ExecutionSupervisor` 本地槽；N 个长 IO Skill 在飞时，新聊天 Run 仍能被正常受理、流式输出，不因长 Skill 数量线性恶化；子进程数量受既有 sandbox 配额/RLIMIT/cgroup 资源约束，不新增固定 Skill 并发常量。
  - [ ] 长 Skill 完成后通过持久事实恢复同一 Run，模型拿到与现有 Sync Skill 一致的 ToolResult/输出/产物，最终答案仍在同一用户轮次返回；不产生重复 Run/Task/模型调用；结果消费路径不得把 ToolResult 误变成 USER `BACKGROUND_RESULT` 外部数据。
  - [ ] 等待状态、结果就绪、恢复、工具调用顺序、串行/并行工具计划、`timeout_sec`、取消、绝对 deadline、lease/fencing（持久 owner/epoch/lease 列或受信等价机制）、进程重启、返回旧 Pod/任意 Pod 恢复均符合既有执行权/租约/CAS/幂等语义；丢失 ownership 的旧执行不得提交结果或重复副作用。
  - [ ] 等待/恢复期间不依赖进程内临时状态：Skill 输出信任事实（路径/checksum/执行归属）必须可持久或可重建，跨 Pod 恢复后可安全登记输出；进程内 `_TRUST_REGISTRY` 失效/缺失不得变成信任绕过或错误拒绝合法输出。
  - [ ] Skill 进程被取消/超时/租约丢失时回收整棵进程组，不遗留子进程、临时目录或未清理资源；跨 Pod 取消可到达原执行 Pod（PG 取消标记/批量探测），Pod 崩溃后由恢复扫描判定结果未知并避免无限等待，Pod 关机/关闭清理不留下孤儿。
  - [ ] 不通过固定 Skill 并发上限、降低 `executionConcurrency` 默认值或跳过工具执行来实现释槽；等待态仍受既有准入/预算/期限约束。

#### FEAT-16: Skill 子进程启动成本与启动风暴优化

- **描述**: 降低同一 Skill 包重复执行时的解释器启动/导入/编译成本与并发启动尖峰；保留每次执行的沙箱隔离、只读包、环境过滤与校验，不跨租户/用户泄漏进程状态，不新增硬编码并发上限。
- **验收标准**:
  - [ ] Skill READY 缓存准备阶段可安全预编译字节码（或等效优化），沙箱内只读挂载可直接使用；不向只读包目录写入，不影响 checksum/immutable artifact 语义；缓存准备失败时显式降级到现有执行方式（不得使主执行失败，降级可见）。
  - [ ] 同一不可变 artifact 的重复执行不再每次重新编译/解析相同 Python 源文件；不同 artifact/checksum 不混用缓存；缓存损坏/失配能被检测并重建或回退。
  - [ ] 多 Skill 并发启动时父进程事件循环不被启动过程阻塞，启动 CPU 与峰值相比 Phase A 基线有可复现 A/B 下降；不通过新增固定 Skill 并发上限或串行化到只允许一个 Skill 来换数字。
  - [ ] 若评估持久化/预热执行器（warm runner），必须证明跨执行不泄漏工作区、环境变量、凭据、文件描述符、线程或用户数据；不满足隔离则不得采用，改用其他优化。
  - [ ] 启动失败分类（父进程 spawn 失败、bwrap 启动前缀等）与现有 `execution_started`/重试安全规则一致。

#### FEAT-17: Skill 输出收集与 Artifact 登记流式化、去重复哈希

- **描述**: 在 4.2 I01–I07 写定的验收口径下优化 `collect_outputs` 与 `SkillOutputArtifactRegistrar.register` 的读取/校验/写入链路：避免整文件入内存与不必要的重复哈希/重复整读，保持路径安全、trust 校验、不可变写入与并发幂等。与 I 项重叠的部分以 I 项为准，本节只列长 IO 特定补充条款。
- **验收标准**:
  - [ ] 登记大输出文件时不把整文件读成 `bytes` 常驻内存；采用有界分块流式读取/哈希/写入，内存占用不随单个输出文件大小线性增长（除有界 chunk）；离线发布与 `append` 路径同样有界（I05/I06）。
  - [ ] 按 I02 条件避免重复完整 SHA-256：只有能同时证明内容一致、收集后同大小改写仍拒绝、重复命中无新增复制时，才复用 `OutputFile.checksum` 或流式单次校验；否则保留双检并记录限制与指标。无论是否去重，都仍能检测文件被篡改/大小不一致/路径越界/symlink，失败返回既有稳定错误。
  - [ ] 输出内容从 workspace 到 Artifact Store 的写入仍满足不可变（目标不存在才发布、无覆盖、失败不留半文件）；同 Run 同路径同内容重登记幂等，不产生重复 Artifact 行。
  - [ ] 按 I03 口径评估复制路径：暂存副本到最终键的硬链接（现有路径）可继续使用；不得把可写源硬链接成不可变产物，也不得移动或移走用户文件；跨文件系统必须流式 copy 并保持失败回滚，平台支持时评估 `sendfile`/`copy_file_range` 等内核零拷贝路径，无净收益保留现状；不得为优化绕过受信根校验或路径安全。
  - [ ] 输出登记/文件搬运使用有界后台执行器（线程池或等效机制）执行，不在事件循环中做同步磁盘 I/O；多输出/多 Skill 同时完成时 CPU、内存和磁盘读写峰值相比 Phase A 基线下降且不阻塞其他 Run。
  - [ ] 登记并发上限与背压按 I04 口径：先实测多 Run、Worker、慢盘与大小文件混合是否存在争抢，只有实测争抢才评估可配置上限/排队与背压（如实施须有排队、限流、零拷贝回退指标，不在排队或搬运期间持锁占连接）；不降低 Skill 执行并发或 `executionConcurrency` 默认值。
  - [ ] stdout/stderr 超限、输出目录超限、路径非法、结果契约失败等既有判定优先级与产物登记资格不变（与既有 Skill 输出边界口径兼容）。

#### FEAT-18: Skill / Artifact 网络与磁盘 IO 放大优化

- **描述**: 减少 Skill 执行与产物登记链路的重复拷贝/重复读写，明确框架层与应用可做的优化，不让共享存储/网络带宽被无效放大。与 I03/I05/I06/I07 重叠的部分以 I 项为准。
- **验收标准**:
  - [ ] 输出登记链路（FEAT-17）不再制造额外整文件中间副本；能从 workspace 直接流式写入 Artifact Store 的场景不先整文件读入再写；链接/零拷贝路径遵守 I03 边界（不得硬链接可写源或移动用户文件）。
  - [ ] 对 Skill 下载→落盘→产出的常见路径，提供/明确可供 Skill 使用的流式读写能力或约定（例如直接流式写最终输出、避免先写临时文件再整文件复制）；不改变既有 Skill 包执行契约与用户脚本语义，不强制所有 Skill 迁移。
  - [ ] 明确大中间文件处理边界：优先流式处理并直接写最终 `SKILL_OUTPUT_DIR`；确需落盘的中间产物可评估写入节点本地临时盘/沙箱临时目录（不落共享卷、不作为持久状态，耗尽或失败需清理），最终交付物再流式写共享 `SKILL_OUTPUT_DIR`/Artifact Store；不强制现有 Skill 迁移，不改变共享卷/对象存储架构。
  - [ ] 长网络 IO Skill 可评估连接复用、流式读写、避免整文件内存缓冲等实践；TLS/协议解析 CPU 计入 1C/2Gi Pod 配额并纳入 OQ-01 容量画像，CPU/带宽饱和时可评估另立后台交付需求或横向扩容（OQ-05），不以新增固定 Skill 并发上限规避。
  - [ ] 压测 harness 能测量并报告每 Skill 的网络字节、磁盘读/写字节与应用层拷贝次数，能区分应用层 IO 放大与共享 PVC/NFS/网络物理上限；应用层内不再保留可消除的多余拷贝。
  - [ ] 不在本需求中引入降低正确性的异步落盘/丢失产物语义；产物一旦登记成功必须已完整持久化且可核对。

#### FEAT-19: 每槽取消探测与续租/心跳批量化

- **描述**: 将当前按 Run/Task 逐个执行的取消 hint 检查、Lease 续租与心跳从 O(N) 次独立操作改为按进程/时间拍合并，降低高并发长任务下的固定 Redis/PG 开销，同时保持取消、失约、epoch 与超时语义。
- **验收标准**:
  - [ ] 取消探测在一个进程/时间内对活跃 Run/Task 的 Redis hint 检查做批量 pipeline/MGET 或等效合并，操作次数不随活跃数量线性增长到 N 次/拍；PG 兜底仍只做权威确认并按现有批处理/回退语义执行。
  - [ ] 多 Run/多 Task 租约续租/心跳可按拍批量提交或等效降低 PG 事务数；每执行仍独立校验 owner/epoch/lease_until/deadline/cancel_requested，单个执行失败/失约不影响其他执行。
  - [ ] Redis 不可用、过期数据、跨 Pod、旧 epoch、取消后到达、并发恢复等场景行为与原语义等价；无法批量或批量失败时有界回退，不静默跳过租约检查。
  - [ ] 性能测试显示高 N 下每槽固定 Redis/PG 操作与事件循环唤醒显著下降；不得通过放宽取消检测延迟/租约安全窗口来达成。

#### FEAT-21: 可观测性、容量基线与回归护栏

- **描述**: 补齐优化各阶段的指标/日志，建立可重复的 1C/2Gi 大网络/磁盘 IO Skill 混合负载基线与 A/B 压测入口，作为验收和防回退依据。
- **验收标准**:
  - [ ] 压测 harness（本地隔离栈 + 可选真实 K8s 1C/2Gi cgroup）包含大 HTTP 下载/上传 + workspace 大文件读写 + Output 登记 + 与流式对话混合的 profile，支持 N 阶梯与真实请求节拍；沿用真实 PG/Redis/HTTP 边界，不 mock 业务路径。
  - [ ] 报告可观测：父进程/子进程/各单元 CPU、RSS/内存（cgroup 可用时）、事件循环 lag、DB 池等待/提交率、Redis 操作、Skill 等待/启动/执行/收尾分阶段耗时、输出登记字节/耗时/并发/排队/背压/零拷贝回退、admission/first-delta/错误与队列/槽占用。
  - [ ] 新增指标/日志 label 仅低基数/脱敏字段，不包含 Skill 正文、文件路径原文、凭据或用户可控高基数维度；遵循现有日志/指标规范。
  - [ ] 回归测试/架构检查阻断“通过新增固定 Skill 并发上限/降低 executionConcurrency 默认值”冒充优化结果，并锁定输出登记不整文件读入、不重复哈希、沙箱隔离不退化等关键不变量。

#### 4.5.2 边缘情况

| 场景 | 预期行为 |
|------|----------|
| 长 IO Skill 执行期间用户取消 | 立即停止本地宿主执行并回收整棵子进程组；等待态/恢复态被取消，不提交结果/产物；不重复副作用 |
| Skill 超时 / Run 绝对 deadline 到期 | 宿主停止子进程并回收；Run/Task 按既有失败/期限规则收尾，不因释槽产生孤儿执行或迟到结果复活终态 |
| Pod 在 Skill 等待/执行中崩溃或被驱逐 | 租约到期由其他 Pod 按现有 claim/恢复/回收规则处置；无法确认外部副作用的 Skill 按 `retry_safety` 处理，不盲目重做；旧执行无权提交 |
| Skill 完成后恢复请求落到另一 Pod | 通过持久工具调用/结果事实与租约/CAS 恢复；输出信任/checksum 事实可重建或持久化，不依赖原进程内存 |
| 同一结果重复到达 / 重放 | 工具调用身份幂等，只恢复/消费一次；产物/事件/通知不重复 |
| 同一 Run 连续多个工具调用 / 并行只读工具 | 保持原有顺序/串行/并行规划与障碍语义；释槽恢复不改变工具顺序或结果配对 |
| 输出文件在 collect 后被篡改/截断/替换为 symlink | 登记失败返回稳定错误，不发布不完整/被篡改 Artifact；既有 partial/rejected 语义保持 |
| 输出文件超大小/文件数/目录越界 | 与既有输出限额与错误码口径一致，不登记受拒文件，不影响其他合法输出的既有判定 |
| 大量 Skill 同时完成大输出 | 流式登记、内存有界、调度不阻塞事件循环；DB/磁盘/CPU 压力可见，不出现无界内存或长时间事件循环停顿 |
| 同一 Skill 包被多租户/多 Pod 并发执行 | 预编译缓存按内容寻址安全共享/原子发布，不写到只读挂载；缓存损坏/缺失可重建；进程预热不得跨租户泄漏状态 |
| Redis 短暂不可用/节点重启 | 批量取消探测与续租降级/回退，不误判取消/失约，不丢租约安全；恢复后继续正常工作 |
| 长 IO Skill 与聊天共享 1C/2Gi | 在优化后仍须以真实混合负载 profile 标定 N 与 SLO；CPU/IO 带宽真实物理饱和时允许排队/降级可见，不新增静默失败或伪造成功 |
| 中等文件处于分页阈值边界 | 能一次读完成的文件不产生多余续页回合；超过有界上限时明确返回截断与续读信息，模型按提示续读后得到完整内容；分页参数边界均可解释 |
| 上游模型瞬时重试/不可用 | 区分真实代码回退与外部模型 `MODEL_UNAVAILABLE` 重试；对比报告分别记录重试 attempt、成功调用 tokens/工具计数与总耗时，不把重试计入 Token/工具结论 |

---

### 4.6 生产场景回归补齐（2026-12-25）

| ID / 功能 / 用户 | 问题与证据 | 要求与验收 |
|---|---|---|
| A14 · Skill 创作门禁 | 生产长任务与 P-04 模糊创建请求中，模型未先问清数据来源/署名，默认加载同类业务 Skill、读取源码配置并探测 session-manager，长时间无产出 | `self-skill-creator` 增加提示词层开始前门禁：缺必要信息先 `ask_user` 一次问完；无 `ask_user` 的非交互 Run 列出缺失项停止；未明确要求时不得读取/搜索其他业务 Skill 的源码/配置/脚本，不得探测平台；明确要求基于现有 Skill/对接平台时走 `skill_draft import` 整包复制。说明：提示词无法硬拦截，允许并行 `load_skill` 说明或提前创建空草稿作为已知残余，严格拦截需另做运行时硬门禁。系统包版本不可变：creator/review 统一升版为 0.1.12 并同步发布包测试与回滚夹具说明 |
| A15 · 模型调用总时长上限 | P-04/P-04b 审计出现 MODEL_UNAVAILABLE 120s/151s 静默重试，页面长时间无反馈 | provider 的 complete/stream 外层总时长统一受 `MAX_MODEL_REQUEST_MS=60s` 全局上限约束（显式传更大 timeout 的调用方也取 min）；超时映射 `ModelUnavailableError`，保留流式已收到的部分增量及现有重试/退避/取消/deadline 语义；不新增平台设置、事件或前端 UI |

## 5. 非功能需求

- **NFR-01 正确性**。5 个失败 Run、8 个取消 Run 和 12 个 partial 各留归因和验收去向。用其他会话及未见任务验证泛化，同模型、同预算、同输入交替对照。记录每百次工具参数错误、同错误再犯率、正确交付率、无效调用、Token 和耗时。目标为返错与无效调用下降，正确交付率不降。固定轨迹、模拟结果与真实任务分开统计。
- **NFR-02 性能**。沿用 B-06 八项，分别为普通短 Run、长会话压缩、100 小文件、16 MiB 文件、高并发登记、共享目录扫描、孤儿清理、重复登记。留存样本数、P50/P95、CPU、峰值内存、DB 往返、事件循环间隔和锁泄漏。同环境 P95 退化超过 5% 触发复测与解释。无文件请求无额外扫描，正常路径无新增逐调用 DB 往返。
- **NFR-03 可靠性**。文件缺失、同大小替换、符号链接、配额、磁盘满、NFS 异常、并发输家、提交结果不确定、取消和进程退出均需验证。已登记且持有校验值的命中保持零源读取、零暂存写入。已确认事实不丢失，未知提交不误删，孤儿清理有界。压缩故障保留原文并告警。
- **NFR-04 兼容与隔离**。保持现有接口、路径、同 tenant/user/agent 的正式 Skill、会话及定时任务共享、跨 Agent 隔离、草稿保护、JS 断网、版本与投递语义。平台凭据与诊断继续脱敏，禁止生产副作用重放。

### 5.1 长程 IO 非功能需求（并入自 runtime-long-io-skill）

| 指标ID | 类型 | 要求 |
|--------|------|------|
| NFR-PERF-01 | 性能/容量 | 在固定 1C/2Gi 下，通过本次优化使长 IO Skill 等待不占 Runtime 执行槽；每 Skill 启动 CPU、输出登记 CPU/IO/内存、每槽固定 Redis/PG 开销相比 Phase A 基线有可复现下降；同样负载下可支撑的 `executionConcurrency` 不低于现状且目标值按 OQ-01 锁定 |
| NFR-PERF-02 | 性能 | 不通过引入固定 Skill 并发上限、降低 `executionConcurrency`/Worker 槽数默认值、串行化所有 Skill 执行等方式掩盖；应用层不得留有可消除的整文件拷贝/整文件内存缓冲/重复哈希 |
| NFR-REL-01 | 可靠性 | Skill 等待/恢复/取消/超时/租约丢失/Pod 崩溃/重复结果下保持 Run/Task 执行权唯一、工具调用副作用不重复、产物完整不可变、终态不被迟到结果复活 |
| NFR-REL-02 | 可靠性 | 缓存预编译、批量续租/取消、流式登记失败均可显式降级或失败且可见；不得让主执行失败因可降级优化而失败，也不得静默吞错 |
| NFR-SEC-01 | 安全 | 沙箱隔离、只读包、工作区/输出路径防穿越与 symlink 防护、egress 许可/审计、Artifact 不可变、密钥/敏感字段脱敏全部保持；跨 Pod/跨租户不得出现信任或缓存隔离缺口 |
| NFR-COMPAT-01 | 兼容性 | 现有 `execute(target=skill)` 调用形状、超时/错误码/输出与结果契约、同步 Skill 同轮答复语义、ASYNC/Scheduled Skill 行为、已有 Run/Checkpoint/Artifact 数据读取保持兼容；必要状态演进遵循现有快照/迁移规则 |
| NFR-OBS-01 | 可观测性 | 等待、启动、执行、输出登记、批量探测各阶段有低基数指标/结构化日志；能定位瓶颈与降级原因；不含密钥、正文、原始路径等高基数/敏感信息 |
| NFR-PERF-03 | 性能/回归护栏 | Agent 循环侧的读取分页不得造成净回退：E2 轻压力工具数/Token 不高于分页前基线，E2c 强压力收益保持；真实模型 A/B 同时记录 model calls、工具数、input/output tokens、重复读、压缩/降级统计与取消时延 |
| NFR-OBS-02 | 可观测性 | 可观测读取页数/截断/续读、文档解析排队/耗时/失败、依赖单一来源与启动/import 成本；对比报告区分外部模型重试 attempt 与成功调用 tokens，避免把基础设施重试算作代码回归 |
| NFR-TEST-01 | 测试 | 关键流程使用真实 PostgreSQL/Redis/HTTP 边界集成测试；覆盖等待释槽、跨 Pod 恢复、取消/超时/租约、输出篡改/symlink/不可变、缓存安全、批量探测、读取分页边界；容量 harness 支持 A/B 对比并防止回退 |

---

## 6. 范围与边界

平台交付 A01–A03、A08–A10、A13、I01–I07、C01–C04 及 FEAT-15～19、FEAT-21 的验证及已证实问题的修复，先基线后改动（其中 FEAT-17/18 与 I01–I07 重叠，以 I 项验收口径为准）。A05/A06/A11/A12 与原 FEAT-20/22 已移出交付清单（转背景记录/独立需求，见 §4.4 与 [代码复核报告](agent-run-effectiveness.review.md)）；原 FEAT-22 的安全/完整性要求由 §5.1 NFR-SEC-01 继续约束。A09 只承接 [agent-tools-package](../../2026-12-07/agent-tools-package/agent-tools-package.prd.md) 的附件读取工具（`read_attachment`、`view_image`）；不建立 `packages/agent-tools` 整包搬迁，也不统一 `list_tasks`/`get_task`/`read_skill_resource`/`execute` 等其它同名工具和定时任务增强，那些仍由原需求单独跟进。业务 Skill（原 S01–S03）不在本需求处理，由 [8 个业务 Skill 整改计划](../../../../docs/规划/20-生产业务Skill整改计划.md) 独立跟进；V01–V03 分别留证。平台成果、业务通过、生产可发布分别下结论。不得使用全局重复调用短路、自动放宽 schema、跳过版本校验、加预算或自动重做外部写入来提高表面成功率。

### 6.1 长程 IO 范围与边界（FEAT-15～19、FEAT-21）

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | Runtime 同步 Skill 等待释槽与同轮续跑（含持久化工具调用/结果/输出信任事实）；Skill READY 缓存预编译/启动优化（含必要的安全预热评估）；输出收集与 Artifact 登记流式化、去重哈希、减少拷贝与事件循环阻塞；Skill 执行与登记路径的 IO 放大治理；每槽取消探测与续租/心跳批量化；压测 harness、容量 profile、指标日志与回归护栏；Agent 循环侧的工具读取分页回归治理（A10，FEAT-12） |
| **非范围（Out of Scope）** | 1）新增固定 Skill/沙箱并发上限或降低 `executionConcurrency`/Worker 槽数作为“优化”；2）修改用户 Skill 的具体业务脚本/算法（提供可选流式能力与优化，不替用户业务代码重写）；3）重构为独立第五部署单元/新微服务（遵循固定四逻辑部署单元）；4）把存储从 RWX PVC 迁到对象存储/S3 或改造 NFS 基础设施（可作为后续独立容量/基础设施需求；本需求负责消除应用层放大、评估节点本地临时盘与流式落盘约定并给出真实基准，不改变存储架构）；5）模型池/MCP 池/DB 连接池容量调优（另行容量需求/配置变更）；6）前端长任务进度 UI 改造（除非 OQ-02 选择异步交付且需要交互变更，另行评估）；7）Worker 长 IO Skill 容量上限与参数定值（本需求只覆盖已列共享路径回归，Worker 容量优化另立任务/需求，见 OQ-05）；8）重做已归档 `agent-run-efficiency` 已完成的修复（execute 在途取消、取消后不自动重跑、review 相同结果即停、业务密钥提交放行、输出登记基础 hash/内存/lag 优化等）；除非新 A/B 证明仍不满足，否则不重复实现，本需求仅覆盖其上暴露的回退/遗留问题与长 IO 深度优化；9）A05/A06/A12 与 FEAT-20/22 移出交付清单，转独立需求/背景记录（安全/完整性约束由通用 NFR 保持） |
| **前置假设** | 1）目标是固定 1C/2Gi Runtime 资源下最大化可用并发，不加人为 Skill 并发上限；2）同步 Skill 语义优先保留（若产品确认可接受异步后台交付，可按 OQ-02 调整）；3）Skill 可包含大网络 IO（TLS/HTTP）与大磁盘 IO（workspace/输出），生产共享 PVC/网络带宽需在目标环境复测；4）遵循 PostgreSQL 唯一权威、现有租约/幂等与输出信任契约；5）Skill 子进程网络数据面不经过 Runtime 事件循环；TLS/协议解析 CPU 计入 Pod 配额；共享 PVC/NFS 吞吐/IOPS 需在目标环境实测，本地临时盘结果不能直接代表生产共享卷；6）真实模型 A/B 存在输出随机性与外部模型瞬时重试，需以同 prompt/夹具、成功调用 tokens/工具计数和重试分离口径判断代码回退。 |

---

## 7. 依赖、风险与评审决策

- **系统包决策**。建议新增检查只在创建和复审时生效，确定性错误阻断、启发式问题提醒。存量只读盘点，不批量停用、改写、重新提交或放宽 SS-R012。静态检查无法证明的错误需隔离执行验证。系统规则修订与业务包整改可并行，分别验收。

- **证据风险**。旧版与 758e02b2 本地单节点 NFS 每版 100 个 16 MiB 样本，登记 P95 从 129.247 降至 83.945 ms，早期 +11.2% 未复现。该结果不含收集，不能代替 I01 或目标环境验收。
- **依赖**。需可脱敏复用的多会话样本、隔离测试库及 Redis、目标卷、渠道回执与发布窗口。未具备条件时单列未验项，不以模拟替代。
- **待确认**。新增强制停止或改变等待期限需独立确认。I02 以行为等价优先，无法证明时保留双检。I04 按实测决定是否限流。A09 合并后只有一套实现，模型可见差异（错误码、文案、图片回执前缀）先列清单再定统一值。本轮不含存储架构迁移。

**长程 IO 项目依赖、风险与未决问题（并入自 runtime-long-io-skill）**

### 7.1 项目依赖

| 依赖方 | 依赖内容 | 最晚交付时间 | 风险等级 |
|--------|----------|--------------|---------|
| Runtime 执行/续跑（`ExecutionSupervisor`/`ContinuationPump`/工具等待协议） | FEAT-15 等待释槽、同轮恢复、租约/CAS/取消/超时 | 与设计同步 | 高 |
| Skill 执行与缓存（`sandboxed.py`/`runner.py`/Skill cache/`contracts.py`） | FEAT-16 预编译与启动优化、FEAT-17 输出收集流式化、FEAT-18 IO 路径 | 与设计同步 | 高 |
| Runtime 附件/产物（`output_service.py`/`attachment` writer/Artifact Store） | FEAT-17 流式登记、去重哈希、不可变写、跨 Pod 信任 | 与设计同步 | 高 |
| 可观测性与容量 harness（`tests/capacity`、`tests/acceptance/capacity`、metrics/logging） | FEAT-21 基线/profile/A-B/回归护栏、NFR-PERF-03/NFR-OBS-02 指标 | 与设计同步 | 中 |
| Agent 循环/工具/上下文（`draft_tools.py`、`skill_resources.py`、`context_builder.py`、`context/compactor.py`） | FEAT-12 工具读取分页与续读 | 与设计同步 | 高 |
| Specs | `arch/harness-arch`、`artifact/harness-skill`、`snapshot/harness-snapshot`、`worker/harness-worker`、`logging/harness-log`、`test/harness-test` 的 Delta（如口径变化） | archive 前 | 中 |

### 7.2 风险识别

| 风险ID | 描述 | 影响 | 缓解方案 |
|--------|------|------|---------|
| RISK-01 | 释槽后同一 Run 由其他 Pod 恢复，工具调用/结果/输出信任若依赖进程内状态（如 `_TRUST_REGISTRY`）会导致错误拒绝或信任绕过 | 高 | 设计前明确持久化/重建事实；输出登记信任经 DB/事件/租约校验；回归跨 Pod 恢复与输出篡改用例 |
| RISK-02 | Skill 在等待期间是外部副作用操作，崩溃/重启后的重试必须区分已发送/未确认；错误重做会重复外部副作用 | 高 | 沿用 `retry_safety`、执行身份/幂等/`ToolOperation` 持久事实与现有失败控制；不把等待恢复设计成无条件重跑 |
| RISK-03 | 预编译缓存/进程预热若隔离不严可能导致跨租户代码或状态泄漏、只读挂载写入或 artifact 污染 | 高 | 内容寻址只读预编译、校验 checksum/字节码、独立执行命名空间；预热方案需安全评审与隔离测试，必要时只做 pyc |
| RISK-04 | 输出流式化/去重哈希若放松完整性校验，可能发布被篡改或截断的产物 | 高 | 保持受信根/无 symlink/大小与校验和验证、不可变发布、失败回滚；先补安全/产物回归测试再改 |
| RISK-05 | 本地 harness 无法代表真实 1C/2Gi cgroup、NFS/PVC 带宽、TLS/公网与大文件 IO；本地数字可能偏乐观 | 中 | 先在本地做 A/B 定位应用成本，再到隔离 K8s 1C/2Gi + 真实存储/网络复测，验证共享卷吞吐、TLS CPU、连接复用、节点本地临时盘与零拷贝收益；报告中明确边界，不用本地数字冒充生产容量 |
| RISK-06 | 批量化取消探测/续租若语义不等价可能造成取消延迟、误失约或漏检 | 中 | 保持逐执行 owner/epoch/deadline 权威判定与 PG 兜底；覆盖 Redis 故障/旧 epoch/并发恢复测试 |
| RISK-07 | 过度优化/改动执行路径影响已稳定的流式对话、定时 Skill、ASYNC 行为 | 中 | 分 FEAT 独立提交/开关与 A-B 压测；完整回归 `tests/architecture`、Skill/产物/异步/容量测试；不改变默认 `executionConcurrency` 除非有目标环境数据 |
| RISK-08 | 同步长 IO Skill 一经发起 first-delta 仍受 Skill 时长影响；若产品 SLO 要求首字 ≤ 固定阈值，需语义层改为异步/进度交付 | 中 | 在需求评审确认 OQ-02；PRD 区分执行容量优化与产品交付语义，不用优化掩盖 SLO 定义问题 |
| RISK-09 | 调整 `skill_draft read` 默认分页可能让超大文件一次返回过多、内存/上下文超限或破坏现有续读/审计口径 | 高 | 以字节/Token 预算和既有硬上限双约束；保留分页字段/越界/二进制/空行/修订版本契约；用 E2 轻压力与 E2c 强压力同时做 A/B 回归 |
| RISK-12 | 外部模型瞬时不可用/重试会让 A/B 耗时失真，掩盖或伪造代码回退结论 | 中 | 分开统计失败重试 attempt、成功调用 tokens、工具数、压缩/降级与耗时；对回归结论要求重复样本或确定性基准佐证 |

### 7.3 未决问题

| 编号 | 待确认问题 | 影响 | 建议 / 待确认 |
|------|------------|------|---------------|
| OQ-01 | 真实生产长 IO Skill 的画像（单次网络/磁盘读写字节数、典型时长、Sync/Async 比例、共享 PVC/网络形态与吞吐/IOPS 基线）以及 1C/2Gi 下目标 N 与验收 SLO | 锁定容量 profile、压测负载与“目标 N”验收值；未定前只能做 A/B 相对基线与无退化验收 | 由产品/容量负责人确认；建议在 `cf-task:align` 前提供至少一组真实 Skill 参数 |
| OQ-02 | 长 IO Skill 的交付语义：保留“同一轮等待并返回最终答案”（FEAT-15 挂起-续跑），还是另立后台异步交付需求？ | 决定同步路径改造范围、前端/接口行为与 first-delta SLO 口径 | 默认保留同轮同步语义；ASYNC 后台交付已移出本需求（原 FEAT-20），另立需求确认 |
| OQ-03 | 是否接受持久化/预热的 Skill 执行器进程池，还是仅做 pyc 预编译与缓存优化？ | 决定 FEAT-16 的安全评审范围与实现复杂度 | 默认先做只读预编译/缓存与启动优化；任何进程复用必须通过跨租户隔离评审 |
| OQ-04 | 跨 Pod 恢复时的 Skill 输出信任事实（执行归属/路径/checksum）与本地等待执行所有权/租约/fencing 以何种持久形态承载；是否需要数据迁移/受控 Spec Delta？ | 决定 FEAT-15/17 的恢复与输出登记设计 | 已按 backend design §3.4.4/§3.5.2 定案：显式物理列 + trust 事实随转等待事务持久化、恢复重新校验；仍按设计走 Spec Delta |
| OQ-05 | Worker 长 IO Skill 的容量优化已不在本需求交付清单；是否仅记录共享登记回归所需 Worker 基线？ | 决定任务拆分与验收范围 | Worker 容量/参数优化另立任务/需求，本需求只覆盖已列共享路径回归 |
| OQ-06 | 零工具且无新增工具材料的长会话是否跳过 summary / 轻量摘要？可接受的 E7 成本上限/降幅是多少？**（A11/FEAT-13 已移出本需求交付清单；保留为后续独立需求门禁，不得有功能损失和缺陷）** | 仅影响后续独立需求的 A11 策略，不阻塞本需求 | 后续独立需求立项时再确认：仅接受可证明 `fit_history` 无损的跳过/有界方案，否则保持现有摘要；由产品确认门槛 |

---

## 8. Existing Spec Constraints

> 同一 Rule 因合并前后来源不同重复出现时，表示不同约束角度；写 Spec Delta 或任务文档引用时按 Rule ID 去重归属，不重复计数。

| Spec / Rule | 对应要求 | 状态 |
|---|---|---|
| artifact/harness-skill#RULE-004、005、006、011、012、014、019、020 及 arch/harness-arch#RULE-005、007、012 | C01–C04 对齐调用与结果契约、受信入口、结构化失败、不可变版本、输出边界和隔离；不得由 Skill 声明绕过宿主重试判定 | applied |
| arch/harness-arch#RULE-003、005、006、007、010、011、012 | A01–A03、A08–A10 保持结构化失败、重试作用域、无进展及终止事实 | applied |
| arch/harness-arch#RULE-008、persistence/harness-data#RULE-007 | A08、NFR-03 保持上下文和摘要覆盖边界 | applied |
| artifact/harness-skill#RULE-004、005、006、007、009、011、015 | A01–A03、A09、A10 保持调用、资源分页、导入及结果契约 | applied |
| artifact/harness-skill#RULE-skill-001、RULE-002、003、008、012、014、018、019、020 | I01–I07 和 NFR-03/04 约束共享卷、不可变发布、受信路径、限额及隔离 | applied |
| artifact/harness-skill#RULE-010 | A09 约束 `read_attachment`/`view_image` 由共享工具实现，文本/图片读取按 tenant + task execution 限定 | applied |
| im/harness-im#RULE-im-003 | V02 按渠道附件契约验收 | applied |
| secret/harness-secret#RULE-secret-001、RULE-001 | A13：模型 Owner Key 仅 ADMIN 编辑回显受控出口，列表/默认读取只 `configured`，不进日志/审计/Snapshot；需同步 Spec Delta 记录新受控例外 | applied |
| persistence/harness-data#RULE-data-001、RULE-001 | FEAT-15：新增本地执行所有权/租约/fencing 必须显式物理列、约束/索引并经 Spec Delta，不复用 task 身份或隐藏于 JSON | applied |
| test/harness-test#RULE-test-001 | A10、FEAT-15～19、FEAT-21、V01–V03 按真实集成与容量回归边界验收 | applied |

| Spec / Rule | 对应要求与落地影响 | 状态 |
|---|---|---|
| `arch/harness-arch#RULE-arch-001` | 固定四逻辑部署单元；Runtime/Worker 无状态、可横向扩展、不绑定 Pod/bot/用户，同一会话可被任意 Pod 执行；FEAT-15 必须支持任意 Pod 恢复，不新增服务/不绑定原 Pod；FEAT-21 容量按目标拓扑 | applied |
| `arch/harness-arch#RULE-003/005/006/007` | 工具失败为结构化事实；失败控制区分继续/重试/等待/作用域/宿主硬停止；执行事实与副作用未知约束重做；不解析正文猜成败；FEAT-15 的等待恢复、取消/超时/失败收尾遵循既有工具失败与重试规则 | applied |
| `arch/harness-arch` Conventions「Runtime 执行归属只由 PG claim 产生」「断流不等于取消」「工具并发显式声明默认串行」 | 执行权由 PG claim/owner/epoch/lease 产生；HTTP/SSE 只订阅持久事件；工具并发/顺序由声明控制；FEAT-15 释槽续跑必须由持久 claim/continuation 恢复，不得绑定 SSE 生命周期，保持工具顺序/并行规则 | applied |
| `artifact/harness-skill#RULE-skill-001` | Artifact Store 为 RWX PVC；DB 只存相对 storage_key；本地 emptyDir 缓存校验 checksum 后原子切换 READY；同一 checksum singleflight；Artifact 不可变（临时文件+`os.link`，目标存在即失败）；失败清理/孤儿扫描；FEAT-16 预编译缓存与 FEAT-17 流式/链接写入必须保持不可变、校验与缓存口径，不得复用 `skills/` 外前缀作 Skill 产物 | applied |
| `artifact/harness-skill#RULE-004/005/007` | 可执行 Skill 契约冻结与校验；`execute(target=skill)` 统一入口与参数形状；Skill 调用在启动子进程/提交异步操作前校验契约；FEAT-15 不新增绕过入口的 Skill 执行路径，SYNC/ASYNC 同契约校验 | applied |
| `artifact/harness-skill#RULE-006/012/014/016/017/018` | 结果契约与真实退出/停止事实；输出目录只放交付物；输出路径从受信根逐级校验拒绝 symlink；沙箱 tmpfs 使用部署配置；仅识别未启动事实可重试；输出登记基于可信执行归属/有效租约发布不可变版本；FEAT-15/17/18 的释槽恢复、流式登记、安全校验与降级必须满足，不得破坏输出边界/失败判定 | applied |
| `artifact/harness-skill#RULE-015` | Skill 与 `skill_draft read` 内容读取有界、按行分页、越界返回空页；工具结果外置 `reference_payload` 保持四键并附确定性 `read_hint`；FEAT-12 在保持分页/续读/安全语义下优化默认分页与 Token 成本，不得为减少轮次取消有界读取或破坏 `read_hint` | applied |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 新 Run/Task 执行前冻结完整非密钥执行契约/策略/工具/依赖；检查点与恢复状态受状态/执行权 CAS 保护；FEAT-15 释槽/恢复不重新解析当前定义，不引入重复快照或敏感字段，恢复状态可审计可恢复 | applied |
| `snapshot/harness-snapshot#RULE-001/005/007` | 共享执行内核中立、持久检查点覆盖模型回合与异步工具挂起、恢复不重做未知外部操作；同会话续行基于可核验事实；FEAT-15 的等待/续跑状态机、输出结果物化与幂等必须沿用既有内核事实 | applied |
| `worker/harness-worker#RULE-worker-001` | PostgreSQL 为 Schedule/Fire/Task Execution/lease 唯一权威；等待释放执行 lease，恢复同一 Execution 不消耗业务重试；claim/收尾/CAS/deadline/取消统一；FEAT-15（Run 侧同类等待/lease 语义）不得绕过 PG 权威与租约栅栏 | applied |
| `logging/harness-log#RULE-log-001` 及 Spec 其他日志规则 | 统一 logging-kit 单行格式/关联字段/敏感字段脱敏；bwrap 启动失败限长 warning/重试分类；后台执行 Trace ID；FEAT-16/21 的日志与失败诊断遵循统一日志与脱敏要求，不把正文/密钥/原始路径写入日志 | applied |
| `test/harness-test#RULE-test-001` | 跨 API/DB/Runtime 关键流程需真实 PostgreSQL/Redis/HTTP 集成测试，明确不得 mock 的边界；不得通过减少功能、审计、事件、并发量掩盖退化；FEAT-15/17/19/21、A10 必须补真实集成/容量回归，A/B 报告需完整数据，不允许靠降低并发或删功能换指标 | applied |

---

## 附录：术语表

| 术语 | 定义 |
|------|------|
| PRD | Product Requirements Document，产品需求文档 |
| US | User Story，用户故事 |
| FEAT | Feature，功能项（US 的实现载体） |
| NFR | Non-Functional Requirement，非功能性需求 |
| SLO | Service Level Objective，服务等级目标 |
| Sync Skill | `SkillExecutionMode.SYNC`，在当前 Run 执行路径内返回结果 |
| ASYNC Skill | `SkillExecutionMode.ASYNC`，提交 Worker Task，后台执行并回流结果 |
| WAITING_TOOL | Run 等待工具结果/外部操作的持久状态，结束时释放执行 lease/槽 |
| Artifact Store | 不可变制品存储（RWX PVC，按相对 storage_key 寻址） |
| Trust Registry | 进程内记录 Skill 输出路径/checksum/归属可信状态的 `SkillOutputTrust` |
| A/B 复测 | 同 prompt/夹具/配置对比修复前基线与修复后版本的模型调用、工具、Token、压缩/降级与耗时证据 |

---

*文档结束*
