# PRD: Runtime 长程 IO Skill 执行路径与并发容量优化

> **文档编号**: PRD-2026-12-19-02
> **文档版本**: v0.2
> **创建日期**: 2026-12-19
> **产品负责人**: 待定
> **状态**: 草稿

**评审边界说明**:
- **需求基线**: 第 2-8 章 → 通过后锁定
- **设计输入**: 第 3-8 章 → 为 `cf-task:align` 提供 US / FEAT / NFR / 范围 / Spec refs

**ID 体系**: US（用户故事）、FEAT（功能）、NFR（非功能指标）、Spec/Rule（已有规范引用）

---

## 目录

- [1. 文档控制](#1-文档控制)
- [2. 背景与目标](#2-背景与目标)
- [3. 用户与场景](#3-用户与场景)
- [4. 功能需求](#4-功能需求)
- [5. 非功能需求](#5-非功能需求)
- [6. 范围与边界](#6-范围与边界)
- [7. 依赖与风险](#7-依赖与风险)
- [8. Existing Spec Constraints](#8-existing-spec-constraints)
- [附录：术语表](#附录术语表)

---

## 1. 文档控制

### 1.1 责任人

| 角色 | 姓名 | 职责范围 |
|------|------|---------|
| 产品经理 | 待定 | 需求定义、业务验收、同步/异步语义确认 |
| 开发负责人 | 待定 | Runtime/Skill 执行路径、输出登记与容量方案 |
| 测试/容量负责人 | 待定 | 1C/2Gi 混合 IO 基线、压测环境与回归护栏 |

### 1.2 修订历史

| 版本 | 日期 | 作者 | 变更描述 |
|------|------|------|---------|
| v0.1 | 2026-12-19 | — | 初始草稿：基于固定 1C/2Gi Runtime 容量分析、Phase A 对话/同步 Skill/大 IO Skill 实测与代码审查，细化长程网络/磁盘 IO Skill 的执行与优化需求 |
| v0.2 | 2026-12-21 | — | 补充输出登记有界线程池/并发背压与零拷贝 API、网络数据面/TLS CPU/共享卷边界、节点本地临时盘与流式写最终交付物约定 |

---

## 2. 背景与目标

### 2.1 问题陈述

目标是在**固定 1C/2Gi 的 Runtime Pod**上尽量提高 `service.executionConcurrency`（槽数）并保证真实可用，而不是通过新增固定 Skill 并发上限或降低槽数来规避问题。Phase A 本地隔离栈基线与代码审查发现：对话/流式负载下，现状主要瓶颈是单进程事件循环 CPU（GIL）；而**以长程大网络 IO、大磁盘 IO 为主的同步 Skill** 会暴露另一组可优化瓶颈——长等待占住执行槽、子进程启动固定 CPU、输出登记重复读盘/重复哈希/整文件入内存、IO 拷贝放大，以及随槽数线性增长的固定探测/续租开销。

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
> **数据面与基础设施边界**：Skill 子进程内的网络数据面不经过 Runtime 事件循环，大流量本身不直接拖累父进程；但 TLS/协议解析 CPU 计入 Pod 配额，共享 RWX PVC/NFS 的吞吐与 IOPS 是应用内调度无法绕过的物理约束。可优先采用连接复用、流式读写、避免整文件入内存；CPU/IO 饱和时可评估迁到 ASYNC Worker 或横向扩 Pod，并在目标环境实测共享卷吞吐（见 FEAT-04/FEAT-06/OQ-05）。

**关键证据（代码/行为）**

| 问题 | 证据位置 | 影响 |
|---|---|---|
| Sync Skill 等待占槽 | `apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py::execute_skill` 默认 `_execute` 在当前 Run 执行任务内 await 子进程；`ExecutionSupervisor` 只按 Run 片段数限制槽；`run_service.py::_finish_segment` 仅对 `WAITING_TOOL/WAITING_INPUT` 结束片段释放槽 | 长 IO Skill 执行期间 Run 一直占槽；N 个长 Skill 占满槽后聊天排队；first-delta 包含完整 Skill 时长（实测 10–17s） |
| 对话/流式父进程 CPU 已受单核 GIL 约束 | `apps/agent-runtime/Dockerfile` 单进程 `uvicorn`；实测 N=128 后 Runtime CPU 贴 1 核，N=256 延迟秒级 | 不能靠单纯调大槽数解决；必须降低每槽成本或等待脱离槽 |
| Skill 子进程启动风暴 | 每次执行 `bwrap → Python 脚本`（`packages/agent-core/src/muad_agent_core/skill/sandboxed.py`、`sandbox/runner.py`）；同一 Skill 每次重复启动解释器与 import；实测大 IO N=8/16/32/64 进程树 CPU 峰值 4.37/7.62/11.47/13.11 核 | 1C Pod 下启动即被 CFS 限流；N 个同时启动会把父进程和所有 Skill 一起拖慢 |
| 输出登记整文件读入内存 + 重复哈希 | `packages/agent-core/src/muad_agent_core/skill/contracts.py::collect_outputs` 用 `checksum_file` 对每个输出做 SHA-256；`apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py::_read_output_snapshot` 再次整文件 `read()` 并重算 SHA-256，`SkillOutputArtifactRegistrar.register` 再写 Artifact | 同一输出两次完整读盘、两次哈希、整文件内存；N 个 Skill 同时完成时父进程收尾 CPU 峰值接近 1 核，内存为 `N × 文件大小` |
| IO 放大 | 大 IO 实测链路：HTTP 下载 16 MiB → 写 `SKILL_DATA_DIR` 16 MiB → 读 8 MiB 写 `SKILL_OUTPUT_DIR` 8 MiB → 输出登记再读/哈希/写 Artifact；`collect_outputs` 与 registrar 都读文件 | 磁盘读写次数/字节数被放大；共享 RWX PVC/NFS 下的 IOPS 与带宽压力成倍增加 |
| 每槽固定探测/续租 | `run_service.py::_CancelProbe` 每 Run 每 250ms 查一次 Redis hint（4 次/s/槽）；`_renew_lease_loop` 每 Run 每 `run_heartbeat_sec` 开事务续租；Worker 每任务 2s Redis hint + 20s PG 续租 | 随 N 线性增长的 Redis/PG 操作与事件循环唤醒；虽然单次很轻，但高 N 下是纯固定开销 |
| 现有 ASYNC 路径与同步语义 | `skill_tools.py::execute_skill` 对 `SkillExecutionMode.ASYNC` 走 `_submit_background` 提交 Worker（DETACH 后台任务）；SYNC 走本进程执行；Worker 有独立 `TaskSlotSupervisor` 与 `WAITING_EXTERNAL` 释放租约/槽 | 长 IO Skill 可配置 ASYNC 交给 Worker，但会改变同轮交付语义；保留同轮同步答案需让等待脱离 Runtime 槽 |
| 输出信任状态是进程内 | `output_service.py::run_output_trust` / `_TRUST_REGISTRY` 仅在当前进程；`SkillOutputTrust` 由执行时 `allow_output` 写入 | 若 Sync Skill 等待释槽后由其他 Pod 恢复并登记输出，需要把可信归属/checksum 事实持久化或重新建立，不能依赖进程内内存 |
| 1C/2Gi 现有配置 | `build/helm-build/muad-agent-runtime/values.yaml` requests 1C/2Gi、limits 2C/4Gi；单进程 GIL；模型/MCP/控制池与 `DB_POOL_SIZE` 在独立容量讨论中已分析 | 本次不通过新增 Skill 并发上限或降低默认 `executionConcurrency` 规避；目标是优化掉应用层可消除成本，使同资源支持更大 N |

### 2.2 目标与价值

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
| 输出登记 CPU/IO/内存 | 每个输出文件二次完整读盘 + 二次 SHA-256 + 整文件 `bytes`；N=64 收尾父进程约 1 核 | 流式处理、单次内容哈希（复用或单次流式校验）、不整文件入内存；登记路径每输出最多一次读/写（可链接时零拷贝），收尾峰值与耗时显著下降 | 单元/集成 + 大输出并发压测 + CPU/磁盘/内存采样 |
| 每槽固定 Redis/PG 探测成本 | 取消 hint 4 次/s/槽 Redis；续租每槽独立 PG 事务 | 按进程/拍批量合并，随 N 增长的操作次数从 O(N) 降到 O(1) 或显著降低；取消检测语义不退化 | 单元测试操作计数 + 压测指标 |
| 1C/2Gi 大 IO Skill 容量 | N=8～64 本地均完成，但 1C 下启动/收尾尖峰与占槽未解决 | 在目标混合负载 profile 下，目标 N 达到 SLO 且无新增硬编码 Skill 并发上限；容量 profile/报告可复现 | 目标环境 + 真实 PVC/网络 1C/2Gi 复测（N 目标见开放问题 OQ-01） |
| 安全与完整性回归 | 现有沙箱/egress/输出契约 | 隔离、权限、输出完整性、不可变写入、审计、脱敏不退化 | 既有安全/产物/`tests/architecture` + 新增回归 |

---

## 3. 用户与场景

### 3.1 目标用户

| 维度 | 内容 |
|------|------|
| **用户画像** | 使用长程 Skill（大文件下载/上传、大磁盘读写、报告/数据转换等）的业务用户；与长 Skill 共用 Runtime 的普通对话用户；平台运维/容量负责人；使用异步 Task 的定时/后台任务用户；安全与审计管理员 |
| **使用场景** | 1C/2Gi Runtime Pod 上同时存在大量聊天流式 Run 与若干长网络/磁盘 IO Skill；Skills 可能运行数十秒到分钟级；100MB 级及以上的网络传输/workspace 读写；多个 Skill 同时完成并登记大输出文件；需要取消、超时、重启恢复、跨 Pod 续跑 |

### 3.2 用户故事

| 编号 | 用户故事 | 优先级 |
|------|---------|--------|
| US-01 | 作为普通对话用户，我希望其他用户执行长程 IO Skill 时不长期占满 Runtime 槽，我的提问仍能及时受理、流式输出且不被拖慢 | P0 |
| US-02 | 作为 Skill 使用者，我希望长程 IO Skill 在同轮返回真实结果与可下载产物，取消、超时、租约丢失、Pod 重启后结果与副作用状态正确，不重复执行或重复登记产物 | P0 |
| US-03 | 作为平台容量负责人，我希望在固定 1C/2Gi 下通过优化执行路径与每槽成本提高可支撑的 `executionConcurrency`，而不是通过新增技能并发上限或降低配置来掩盖瓶颈 | P0 |
| US-04 | 作为平台运维，我希望多个 Skill 同时启动或完成大文件输出时不会制造 CPU/磁盘/内存尖峰，且能从指标与日志定位等待、启动、登记各阶段耗时 | P1 |
| US-05 | 作为安全/合规管理员，我希望任何释槽、预编译、流式输出、批量化改造都不降低沙箱隔离、出站授权、路径安全、产物不可变与密钥脱敏 | P0 |
| US-06 | 作为定时/后台任务使用者，我希望长 IO Skill 走 ASYNC/Worker 时沿用现有任务/等待/投递语义并共享输出登记优化，Runtime 与 Worker 行为一致 | P1 |
| US-07 | 作为容量测试与研发人员，我希望有一套可重复的 1C/2Gi 大 IO Skill 混合负载 harness 与基线，支持优化前后 A/B 对比并防止回退 | P1 |

---

## 4. 功能需求

### 4.1 功能清单

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源用户故事 |
|--------|---------|---------|--------|-------------|
| FEAT-01 | Sync Skill 等待期间释放 Runtime 执行槽并同轮续跑 | 将同步 Skill 的等待与执行片段解耦：可持久等待、释放 lease/槽，完成后同一 Run 恢复并继续工具回合 | P0 | US-01、US-02 |
| FEAT-02 | Skill 子进程启动成本与启动风暴优化 | 预编译字节码/复用安全缓存，优化启动 CPU 与并发启动方式，不新增硬编码并发上限 | P0 | US-03、US-04 |
| FEAT-03 | Skill 输出收集与 Artifact 登记流式化、去重复哈希 | 消除整文件入内存、双读双哈希与不必要的拷贝；流式/单次校验与不可变写入 | P0 | US-02、US-04、US-05 |
| FEAT-04 | Skill / Artifact 网络与磁盘 IO 放大优化 | 减少执行与登记路径中不必要的中间拷贝/重复读写；提供可选的流式辅助能力或路径优化，并明确共享存储边界 | P1 | US-03、US-04 |
| FEAT-05 | 每槽取消探测与续租/心跳批量化 | 取消 hint 与租约续租按拍/批量合并，降低随 N 线性增长的 Redis/PG 固定操作 | P1 | US-03、US-04 |
| FEAT-06 | ASYNC Skill / Worker 路径复用优化与一致性 | 复用现有 ASYNC Skill/Worker 机制承载长 IO Skill，共享输出登记优化；确认同步与异步语义边界 | P1 | US-06、US-02 |
| FEAT-07 | 可观测性、容量基线与回归护栏 | 新增/补齐等待、启动、登记阶段指标与日志；建立 1C/2Gi 大 IO Skill 混合负载 harness/profile/A-B 验收 | P1 | US-04、US-07 |
| FEAT-08 | 安全与完整性约束保持 | 保证沙箱、出站、输出路径、不可变产物、跨 Pod 信任、脱敏与错误语义不退化 | P0 | US-05、US-02 |

#### FEAT-01: Sync Skill 等待期间释放 Runtime 执行槽并同轮续跑

- **描述**: 同步长 IO Skill 发起后，若需等待子进程完成，Run 的执行片段应以现有 `WAITING_TOOL`/持久等待机制结束并释放本地执行槽与 lease；Skill 完成后由持久结果/续跑泵恢复同一 Run、同一工具调用身份与同一轮回答，不新增固定 Skill 并发上限，也不要求产品改为后台交付（除非 OQ-02 确认采用异步交付）。
- **验收标准**:
  - [ ] Sync Skill 执行期间（等待网络/磁盘 IO）Run 不占用 `ExecutionSupervisor` 本地槽；N 个长 IO Skill 在飞时，新的聊天 Run 仍能被正常受理、流式输出，且不因长 Skill 数量增加而线性恶化。
  - [ ] Skill 完成后通过持久事实恢复同一 Run，模型拿到与现有 Sync Skill 一致的 ToolResult/输出/产物，最终答案仍在同一用户轮次返回；不产生重复 Run/Task/模型调用。
  - [ ] 等待状态、结果就绪、恢复、工具调用顺序、串行/并行工具计划、`timeout_sec`、取消、绝对 deadline、租约丢失、进程重启、返回旧 Pod/任意 Pod 恢复均符合现有执行权/租约/CAS/幂等语义；丢失 ownership 的旧执行不得提交结果或重复副作用。
  - [ ] 等待/恢复期间不依赖进程内临时状态：Skill 输出信任事实（路径/checksum/执行归属）必须可持久或可重建，跨 Pod 恢复后可安全登记输出；进程内 `_TRUST_REGISTRY` 失效/缺失不得变成信任绕过或错误拒绝合法输出。
  - [ ] Skill 进程被取消/超时/租约丢失时回收整棵进程组，不遗留子进程、临时目录或未清理资源；失败收尾与现有工具失败控制规则一致。
  - [ ] 不通过固定 Skill 并发上限、降低 `executionConcurrency` 默认值或跳过工具执行来实现释槽；等待态仍受既有准入/预算/期限约束。

#### FEAT-02: Skill 子进程启动成本与启动风暴优化

- **描述**: 降低同一 Skill 包重复执行时的解释器启动/导入/编译成本与并发启动尖峰；保留每次执行的沙箱隔离、只读包、环境过滤与校验，不跨租户/用户泄漏进程状态，不新增硬编码并发上限。
- **验收标准**:
  - [ ] Skill READY 缓存准备阶段可安全预编译字节码（或等效优化），沙箱内只读挂载可直接使用；不向只读包目录写入，不影响 checksum/immutable artifact 语义；缓存准备失败时显式降级到现有执行方式（不得使主执行失败，降级可见）。
  - [ ] 同一不可变 artifact 的重复执行不再每次重新编译/解析相同 Python 源文件；不同 artifact/checksum 不混用缓存；缓存损坏/失配能被检测并重建或回退。
  - [ ] 多 Skill 并发启动时父进程事件循环不被启动过程阻塞，启动 CPU 与峰值相比 Phase A 基线有可复现 A/B 下降；不通过新增固定 Skill 并发上限或串行化到只允许一个 Skill 来换数字。
  - [ ] 若评估持久化/预热执行器（warm runner），必须证明跨执行不泄漏工作区、环境变量、凭据、文件描述符、线程或用户数据；不满足隔离则不得采用，改用其他优化。
  - [ ] 启动失败分类（父进程 spawn 失败、bwrap 启动前缀等）与现有 `execution_started`/重试安全规则一致。

#### FEAT-03: Skill 输出收集与 Artifact 登记流式化、去重复哈希

- **描述**: 优化 `collect_outputs` 与 `SkillOutputArtifactRegistrar.register` 的读取/校验/写入链路：不再把整个输出文件读入内存、不再对同一文件内容重复做完整 SHA-256 或重复整读，保持路径安全、trust 校验、不可变写入与并发幂等。
- **验收标准**:
  - [ ] 登记大输出文件时不把整文件读成 `bytes` 常驻内存；采用有界分块流式读取/哈希/写入，内存占用不随单个输出文件大小线性增长（除有界 chunk）。
  - [ ] 每一份输出内容在 collect + register 全链路中不重复做两次完整 SHA-256；复用已校验的 `OutputFile.checksum` 或流式单次校验，并仍能检测文件被篡改/大小不一致/路径越界/symlink，失败返回既有稳定错误。
  - [ ] 输出内容从 workspace 到 Artifact Store 的写入仍满足不可变（目标不存在才发布、无覆盖、失败不留半文件）；同 Run 同路径同内容重登记幂等，不产生重复 Artifact 行。
  - [ ] 当源/目标在同一文件系统且满足安全约束时，可使用原子移动/硬链接/零拷贝路径避免额外整文件复制；跨文件系统时必须流式 copy 并保持失败回滚，平台支持时优先评估 `sendfile`/`copy_file_range` 等内核零拷贝路径；不得为优化绕过受信根校验或路径安全。
  - [ ] 输出登记/文件搬运使用有界后台执行器（线程池或等效机制）执行，不在事件循环中做同步磁盘 I/O；多输出/多 Skill 同时完成时 CPU、内存和磁盘读写峰值相比 Phase A 基线下降且不阻塞其他 Run。
  - [ ] Artifact 登记器对同时在飞的登记/搬运任务数与队列长度设置可配置上限和背压，排队/限流/零拷贝回退指标可观测，不无界堆积；该限制只约束产物登记 IO 并发，不降低 Skill 执行并发或 `executionConcurrency` 默认值。
  - [ ] stdout/stderr 超限、输出目录超限、路径非法、结果契约失败等既有判定优先级与产物登记资格不变（与既有 Skill 输出边界口径兼容）。

#### FEAT-04: Skill / Artifact 网络与磁盘 IO 放大优化

- **描述**: 减少 Skill 执行与产物登记链路的重复拷贝/重复读写，明确框架层与应用可做的优化，不让共享存储/网络带宽被无效放大。
- **验收标准**:
  - [ ] 输出登记链路（FEAT-03）不再制造额外整文件中间副本；能从 workspace 直接流式/链接到 Artifact Store 的场景不先整文件读入再写。
  - [ ] 对 Skill 下载→落盘→产出的常见路径，提供/明确可供 Skill 使用的流式读写能力或约定（例如直接流式写最终输出、避免先写临时文件再整文件复制）；不改变既有 Skill 包执行契约与用户脚本语义，不强制所有 Skill 迁移。
  - [ ] 明确大中间文件处理边界：优先流式处理并直接写最终 `SKILL_OUTPUT_DIR`；确需落盘的中间产物可评估写入节点本地临时盘/沙箱临时目录（不落共享卷、不作为持久状态，耗尽或失败需清理），最终交付物再流式写共享 `SKILL_OUTPUT_DIR`/Artifact Store；不强制现有 Skill 迁移，不改变共享卷/对象存储架构。
  - [ ] 长网络 IO Skill 可评估连接复用、流式读写、避免整文件内存缓冲等实践；TLS/协议解析 CPU 计入 1C/2Gi Pod 配额并纳入 OQ-01 容量画像，CPU/带宽饱和时可评估转 ASYNC Worker 或横向扩容（OQ-05），不以新增固定 Skill 并发上限规避。
  - [ ] 压测 harness 能测量并报告每 Skill 的网络字节、磁盘读/写字节与应用层拷贝次数，能区分应用层 IO 放大与共享 PVC/NFS/网络物理上限；应用层内不再保留可消除的多余拷贝。
  - [ ] 不在本需求中引入降低正确性的异步落盘/丢失产物语义；产物一旦登记成功必须已完整持久化且可核对。

#### FEAT-05: 每槽取消探测与续租/心跳批量化

- **描述**: 将当前按 Run/Task 逐个执行的取消 hint 检查、Lease 续租与心跳从 O(N) 次独立操作改为按进程/时间拍合并，降低高并发长任务下的固定 Redis/PG 开销，同时保持取消、失约、epoch 与超时语义。
- **验收标准**:
  - [ ] 取消探测在一个进程/时间内对活跃 Run/Task 的 Redis hint 检查做批量 pipeline/MGET 或等效合并，操作次数不随活跃数量线性增长到 N 次/拍；PG 兜底仍只做权威确认并按现有批处理/回退语义执行。
  - [ ] 多 Run/多 Task 租约续租/心跳可按拍批量提交或等效降低 PG 事务数；每执行仍独立校验 owner/epoch/lease_until/deadline/cancel_requested，单个执行失败/失约不影响其他执行。
  - [ ] Redis 不可用、过期数据、跨 Pod、旧 epoch、取消后到达、并发恢复等场景行为与原语义等价；无法批量或批量失败时有界回退，不静默跳过租约检查。
  - [ ] 性能测试显示高 N 下每槽固定 Redis/PG 操作与事件循环唤醒显著下降；不得通过放宽取消检测延迟/租约安全窗口来达成。

#### FEAT-06: ASYNC Skill / Worker 路径复用优化与一致性

- **描述**: 确认并保留现有 `SkillExecutionMode.ASYNC` → Worker 提交路径用于长 IO Skill；Runtime 与 Worker 共享的输出登记/沙箱启动/路径优化保持一致，并给出同步与异步的产品语义边界。
- **验收标准**:
  - [ ] ASYNC Skill 通过现有 `_submit_background`/Worker Task 路径执行时，Runtime 不长期占槽，结果/产物/错误/等待/恢复沿用现有 Task 与 `WAITING_TOOL/WAITING_EXTERNAL` 语义；不引入第二套任务框架。
  - [ ] Worker 侧长 IO Skill 复用 FEAT-02/03/04/05 的共享优化；Worker 自身的执行槽与数据库/心跳/投递行为不因优化退化；Worker 容量是否需要额外优化作为后续独立结论（见 OQ-05）。
  - [ ] 明确 Sync（同轮续跑，FEAT-01）与 ASYNC（后台 Task/DETACH 或等待操作）的对外行为差异，避免同一 Skill 因模式不同出现输出登记、错误码、取消或重复投递不一致。

#### FEAT-07: 可观测性、容量基线与回归护栏

- **描述**: 补齐优化各阶段的指标/日志，建立可重复的 1C/2Gi 大网络/磁盘 IO Skill 混合负载基线与 A/B 压测入口，作为验收和防回退依据。
- **验收标准**:
  - [ ] 压测 harness（本地隔离栈 + 可选真实 K8s 1C/2Gi cgroup）包含大 HTTP 下载/上传 + workspace 大文件读写 + Output 登记 + 与流式对话混合的 profile，支持 N 阶梯与真实请求节拍；沿用真实 PG/Redis/HTTP 边界，不 mock 业务路径。
  - [ ] 报告可观测：父进程/子进程/各单元 CPU、RSS/内存（cgroup 可用时）、事件循环 lag、DB 池等待/提交率、Redis 操作、Skill 等待/启动/执行/收尾分阶段耗时、输出登记字节/耗时/并发/排队/背压/零拷贝回退、admission/first-delta/错误与队列/槽占用。
  - [ ] 新增指标/日志 label 仅低基数/脱敏字段，不包含 Skill 正文、文件路径原文、凭据或用户可控高基数维度；遵循现有日志/指标规范。
  - [ ] 回归测试/架构检查阻断“通过新增固定 Skill 并发上限/降低 executionConcurrency 默认值”冒充优化结果，并锁定输出登记不整文件读入、不重复哈希、沙箱隔离不退化等关键不变量。

#### FEAT-08: 安全与完整性约束保持

- **描述**: 所有释槽、预编译、流式登记、批量化与 ASYNC 复用改动必须保持 Rust/平台既有安全与完整性契约。
- **验收标准**:
  - [ ] 沙箱模式（bwrap）、只读 Skill 包、workspace 挂载隔离、环境白名单/敏感字段过滤、出站 broker 许可与审计、tmpfs/进程/FD 限制均不降低。
  - [ ] Skill 输出仍从受信 workspace 根逐级校验、拒绝 symlink/越界；Artifact 仍不可变、目标存在即失败；跨 Pod 恢复后的输出登记仍经过可信归属/校验和校验，不能凭路径或进程内缓存直接信任。
  - [ ] Skill 预编译/缓存/流式登记失败可降级且可见，但不得吞掉真实 Skill 失败或改写业务结论；凭据、API key、Cookie、正文和敏感路径不进入日志/指标/错误响应。

---

### 4.2 边缘情况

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
| Skill 配置为 ASYNC 但 Runtime 无提交能力/Worker 不可达 | 沿用既有 `BACKGROUND_SUBMIT_FAILED`/可重试语义显式失败，不偷偷退回本地同步执行占槽 |
| 长 IO Skill 与聊天共享 1C/2Gi | 在优化后仍须以真实混合负载 profile 标定 N 与 SLO；CPU/IO 带宽真实物理饱和时允许排队/降级可见，不新增静默失败或伪造成功 |

---

## 5. 非功能需求

| 指标ID | 类型 | 要求 |
|--------|------|------|
| NFR-PERF-01 | 性能/容量 | 在固定 1C/2Gi 下，通过本次优化使长 IO Skill 等待不占 Runtime 执行槽；每 Skill 启动 CPU、输出登记 CPU/IO/内存、每槽固定 Redis/PG 开销相比 Phase A 基线有可复现下降；同样负载下可支撑的 `executionConcurrency` 不低于现状且目标值按 OQ-01 锁定 |
| NFR-PERF-02 | 性能 | 不通过引入固定 Skill 并发上限、降低 `executionConcurrency`/Worker 槽数默认值、串行化所有 Skill 执行等方式掩盖；应用层不得留有可消除的整文件拷贝/整文件内存缓冲/重复哈希 |
| NFR-REL-01 | 可靠性 | Skill 等待/恢复/取消/超时/租约丢失/Pod 崩溃/重复结果下保持 Run/Task 执行权唯一、工具调用副作用不重复、产物完整不可变、终态不被迟到结果复活 |
| NFR-REL-02 | 可靠性 | 缓存预编译、批量续租/取消、流式登记失败均可显式降级或失败且可见；不得让主执行失败因可降级优化而失败，也不得静默吞错 |
| NFR-SEC-01 | 安全 | 沙箱隔离、只读包、工作区/输出路径防穿越与 symlink 防护、egress 许可/审计、Artifact 不可变、密钥/敏感字段脱敏全部保持；跨 Pod/跨租户不得出现信任或缓存隔离缺口 |
| NFR-COMPAT-01 | 兼容性 | 现有 `execute(target=skill)` 调用形状、超时/错误码/输出与结果契约、同步 Skill 同轮答复语义、ASYNC/Scheduled Skill 行为、已有 Run/Checkpoint/Artifact 数据读取保持兼容；必要状态演进遵循现有快照/迁移规则 |
| NFR-OBS-01 | 可观测性 | 等待、启动、执行、输出登记、批量探测各阶段有低基数指标/结构化日志；能定位瓶颈与降级原因；不含密钥、正文、原始路径等高基数/敏感信息 |
| NFR-TEST-01 | 测试 | 关键流程使用真实 PostgreSQL/Redis/HTTP 边界集成测试；覆盖等待释槽、跨 Pod 恢复、取消/超时/租约、输出篡改/symlink/不可变、缓存安全、批量探测与 ASYNC/Worker 语义；容量 harness 支持 A/B 对比并防止回退 |

---

## 6. 范围与边界

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | Runtime 同步 Skill 等待释槽与同轮续跑（含持久化工具调用/结果/输出信任事实）；Skill READY 缓存预编译/启动优化（含必要的安全预热评估）；输出收集与 Artifact 登记流式化、去重哈希、减少拷贝与事件循环阻塞；Skill 执行与登记路径的 IO 放大治理；每槽取消探测与续租/心跳批量化；ASYNC Skill/Worker 共享路径的一致性验证与复用；压测 harness、容量 profile、指标日志与回归护栏 |
| **非范围（Out of Scope）** | 1）新增固定 Skill/沙箱并发上限或降低 `executionConcurrency`/Worker 槽数作为“优化”；2）修改用户 Skill 的具体业务脚本/算法（提供可选流式能力与优化，不替用户业务代码重写）；3）重构为独立第五部署单元/新微服务（遵循固定四逻辑部署单元）；4）把存储从 RWX PVC 迁到对象存储/S3 或改造 NFS 基础设施（可作为后续独立容量/基础设施需求；本需求负责消除应用层放大、评估节点本地临时盘与流式落盘约定并给出真实基准，不改变存储架构）；5）模型池/MCP 池/DB 连接池容量调优（另行容量需求/配置变更）；6）前端长任务进度 UI 改造（除非 OQ-02 选择异步交付且需要交互变更，另行评估）；7）Worker 长 IO Skill 容量上限与参数定值（本需求验证共享路径与基线，Worker 是否需额外优化由 OQ-05 决定） |
| **前置假设** | 1）目标是固定 1C/2Gi Runtime 资源下最大化可用并发，不加人为 Skill 并发上限；2）同步 Skill 语义优先保留（若产品确认可接受异步后台交付，可按 OQ-02 调整）；3）Skill 可包含大网络 IO（TLS/HTTP）与大磁盘 IO（workspace/输出），生产共享 PVC/网络带宽需在目标环境复测；4）遵循 PostgreSQL 唯一权威、现有租约/幂等与输出信任契约；5）Skill 子进程网络数据面不经过 Runtime 事件循环；TLS/协议解析 CPU 计入 Pod 配额；共享 PVC/NFS 吞吐/IOPS 需在目标环境实测，本地临时盘结果不能直接代表生产共享卷。 |

---

## 7. 依赖与风险

### 7.1 项目依赖

| 依赖方 | 依赖内容 | 最晚交付时间 | 风险等级 |
|--------|----------|--------------|---------|
| Runtime 执行/续跑（`ExecutionSupervisor`/`ContinuationPump`/工具等待协议） | FEAT-01 等待释槽、同轮恢复、租约/CAS/取消/超时 | 与设计同步 | 高 |
| Skill 执行与缓存（`sandboxed.py`/`runner.py`/Skill cache/`contracts.py`） | FEAT-02 预编译与启动优化、FEAT-03 输出收集流式化、FEAT-04 IO 路径 | 与设计同步 | 高 |
| Runtime 附件/产物（`output_service.py`/`attachment` writer/Artifact Store） | FEAT-03 流式登记、去重哈希、不可变写、跨 Pod 信任 | 与设计同步 | 高 |
| Worker/ASYNC Skill 路径 | FEAT-06 共享优化与一致性、Worker 回归 | 与设计同步 | 中 |
| 可观测性与容量 harness（`tests/capacity`、`tests/acceptance/capacity`、metrics/logging） | FEAT-07 基线/profile/A-B/回归护栏 | 与设计同步 | 中 |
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

### 7.3 未决问题

| 编号 | 待确认问题 | 影响 | 建议 / 待确认 |
|------|------------|------|---------------|
| OQ-01 | 真实生产长 IO Skill 的画像（单次网络/磁盘读写字节数、典型时长、Sync/Async 比例、共享 PVC/网络形态与吞吐/IOPS 基线）以及 1C/2Gi 下目标 N 与验收 SLO | 锁定容量 profile、压测负载与“目标 N”验收值；未定前只能做 A/B 相对基线与无退化验收 | 由产品/容量负责人确认；建议在 `cf-task:align` 前提供至少一组真实 Skill 参数 |
| OQ-02 | 长 IO Skill 的交付语义：必须保留“同一轮等待并返回最终答案”（FEAT-01 挂起-续跑），还是允许/希望改为 ASYNC 后台任务交付（FEAT-06）？ | 决定同步路径改造范围、前端/接口行为与 first-delta SLO 口径 | 默认保留同轮同步语义并支持按 Skill 配置 ASYNC；需产品确认 |
| OQ-03 | 是否接受持久化/预热的 Skill 执行器进程池，还是仅做 pyc 预编译与缓存优化？ | 决定 FEAT-02 的安全评审范围与实现复杂度 | 默认先做只读预编译/缓存与启动优化；任何进程复用必须通过跨租户隔离评审 |
| OQ-04 | 跨 Pod 恢复时的 Skill 输出信任事实（执行归属/路径/checksum）以何种持久/可重建形态承载；是否需要数据迁移？ | 决定 FEAT-01/03/08 的恢复与输出登记设计 | 设计阶段结合现有 Snapshot/Checkpoint/ToolOperation 事实定案，不新增绕过校验的信任捷径 |
| OQ-05 | Worker 长 IO Skill 的容量测量与 `worker_executionConcurrency` 优化是否作为本需求后续 TASK，还是本需求只覆盖共享优化与 Worker 基线？ | 决定任务拆分与验收范围 | 建议本需求先做共享优化 + Worker 基线验证，Worker 参数优化另立任务/需求 |

---

## 8. Existing Spec Constraints

| Spec/Rule | 约束 | 对范围/验收的影响 | 状态 |
|-----------|------|------------------|------|
| `arch/harness-arch#RULE-arch-001` | 固定四逻辑部署单元；Runtime/Worker 无状态、可横向扩展、不绑定 Pod/bot/用户，同一会话可被任意 Pod 执行 | FEAT-01/06 必须支持任意 Pod 恢复，不新增服务/不绑定原 Pod；FEAT-07 容量按目标拓扑 | applied |
| `arch/harness-arch#RULE-003/005/006/007` | 工具失败为结构化事实；失败控制区分继续/重试/等待/作用域/宿主硬停止；执行事实与副作用未知约束重做；不解析正文猜成败 | FEAT-01/06/08 的等待恢复、取消/超时/失败收尾遵循既有工具失败与重试规则 | applied |
| `arch/harness-arch` Conventions「Runtime 执行归属只由 PG claim 产生」「断流不等于取消」「工具并发显式声明默认串行」 | 执行权由 PG claim/owner/epoch/lease 产生；HTTP/SSE 只订阅持久事件；工具并发/顺序由声明控制 | FEAT-01 释槽续跑必须由持久 claim/continuation 恢复；不得绑定 SSE 生命周期；保持工具顺序/并行规则 | applied |
| `artifact/harness-skill#RULE-skill-001` | Artifact Store 为 RWX PVC；DB 只存相对 storage_key；本地 emptyDir 缓存校验 checksum 后原子切换 READY；同一 checksum singleflight；Artifact 不可变（临时文件+`os.link`，目标存在即失败）；失败清理/孤儿扫描 | FEAT-02 预编译缓存与 FEAT-03 流式/链接写入必须保持不可变、校验与缓存口径；不得复用 `skills/` 外前缀作 Skill 产物 | applied |
| `artifact/harness-skill#RULE-004/005/007` | 可执行 Skill 契约冻结与校验；`execute(target=skill)` 统一入口与参数形状；Skill 调用在启动子进程/提交异步操作前校验契约 | FEAT-01/06 不新增绕过入口的 Skill 执行路径；SYNC/ASYNC 同契约校验 | applied |
| `artifact/harness-skill#RULE-006/012/014/016/017/018` | 结果契约与真实退出/停止事实；输出目录只放交付物；输出路径从受信根逐级校验拒绝 symlink；沙箱 tmpfs 使用部署配置；仅识别未启动事实可重试；输出登记基于可信执行归属/有效租约发布不可变版本 | FEAT-01/03/04/08 的释槽恢复、流式登记、安全校验与降级必须满足；不得破坏输出边界/失败判定 | applied |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 新 Run/Task 执行前冻结完整非密钥执行契约/策略/工具/依赖；检查点与恢复状态受状态/执行权 CAS 保护 | FEAT-01/06 释槽/恢复的持久状态与工具/权限材料必须可恢复，不重新解析当前定义；不引入重复快照或敏感字段 | applied |
| `snapshot/harness-snapshot#RULE-001/005/007` | 共享执行内核中立、持久检查点覆盖模型回合与异步工具挂起、恢复不重做未知外部操作；同会话续行基于可核验事实 | FEAT-01/06 的等待/续跑状态机、输出结果物化与幂等必须沿用既有内核事实 | applied |
| `worker/harness-worker#RULE-worker-001` | PostgreSQL 为 Schedule/Fire/Task Execution/lease 唯一权威；等待释放执行 lease，恢复同一 Execution 不消耗业务重试；claim/收尾/CAS/deadline/取消统一 | FEAT-01（Run 侧同类等待/lease 语义）与 FEAT-06（Worker ASYNC 路径）不得绕过 PG 权威与租约栅栏 | applied |
| `worker/harness-worker#RULE-001/005/009` | 异步工具调用身份/结果持久重放/幂等消费；Agentic ASYNC 子 Task 等待/扇入语义；Worker `execute(target=skill)` 经冻结路由与 allowlist | FEAT-06 ASYNC Skill 路径与结果/重试行为必须保持既有 Worker 契约 | applied |
| `logging/harness-log#RULE-log-001` 及 Spec 其他日志规则 | 统一 logging-kit 单行格式/关联字段/敏感字段脱敏；bwrap 启动失败限长 warning/重试分类；后台执行 Trace ID | FEAT-02/07/08 的日志与失败诊断遵循统一日志与脱敏要求，不把正文/密钥/原始路径写入日志 | applied |
| `test/harness-test#RULE-test-001` | 跨 API/DB/Runtime 关键流程需真实 PostgreSQL/Redis/HTTP 集成测试，明确不得 mock 的边界；不得通过减少功能、审计、事件、并发量掩盖退化 | FEAT-01/03/06/07 必须补真实集成/容量回归；A/B 报告需完整数据，不允许靠降低并发或删功能换指标 | applied |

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

---

*文档结束*
