---
design_template: full
---

# 后台任务执行稳定性与生产版本对齐 · 后端设计

> 本文为 [PRD](background-task-reliability.prd.md) 的后端技术设计，覆盖 FEAT-01 ~ FEAT-07（TASK-001 ~ TASK-007）。本需求为单域后端/运行时/部署变更，不改变 Console 界面结构，不另写 frontend design。人工验收场景见 [scenarios](background-task-reliability.scenarios.md)。

## 1. 文档控制

### 1.1 责任人

| 角色 | 责任 |
|---|---|
| 开发负责人 | `packages/agent-core` 沙箱层、Runtime 租约/终态、Worker 失败证据、部署与回归 |
| 测试负责人 | 真实 bwrap、真实 PG 瞬时故障/租约过期、Worker/Skill 失败信封、线上发布探针 |
| 运维/平台 | DBA 侧 PostgreSQL 恢复原因、镜像构建发布、滚动重启清理僵尸、补跑缺失窗口 |

### 1.2 修订历史

| 版本 | 日期 | 变更 |
|---|---|---|
| v0.1 | 2026-12-17 | 基于 PRD、线上 5 个任务导出包、节点线程数、`/Users/jahan/Downloads/数据库问题：.md` 与 SQL 复查完成初稿 |
| v0.2 | 2026-12-17 | 纳入第二轮 Review BTR-02/04/05/06/07/08/09/11/12/13/14/15/16/17/18：明确本地执行槽 vs PG 准入额度；续租锁后重判；心跳退出/唯一结算边界；Worker 证据打通 Console；交付 cutover 与升级回滚判定点；修正 Spec ID 并补 scenarios |

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|---|---|
| 模块名称 | 后台任务执行稳定性与生产版本对齐 |
| 需求类型 | Bug 修复 + 可靠性加固 + 发布对齐 |
| 业务背景 | `bwrap` 僵尸泄漏耗尽 UID `RLIMIT_NPROC` 导致沙箱全部启动失败；线上镜像停留 2026-12-12 构建版本，缺少 `7db95b2b`（Worker workspace 平台会话与 blocked 结果展示）；PostgreSQL 短暂恢复期间 Runtime 心跳/终态收尾失败导致 Run 被回收为 `RUN_ABANDONED`；终态收尾 SQL 存在 fencing/时钟/查询精简问题；Worker 失败现场证据未持久化 |
| 核心目标 | 沙箱执行不泄漏僵尸；后台任务失败可定位、终态真实且受 lease 栅栏保护；生产版本与本地修复对齐；既有修复经过代码复查 |

### 2.2 痛点与价值

- 线上 UID 10001 在节点上观测到 `ps -L -U 10001` 为 4094/4094/2565，`e84337b7` 的 14 次 workspace + 4 次 skill 调用全部报 `bwrap: Can't fork for pid 1: Resource temporarily unavailable`；任务却落 `COMPLETED/SUCCEEDED`，未产生数据或推送。
- `fcfa6886`、`b353a13e` 的旧版报错 `workspace target does not accept ['input']` 与缺失 `platforms` schema 证明线上 worker 早于 `7db95b2b`（2026-12-13），定时任务 workspace 取不到 `session-manager`。
- `9fefb93a`、`b353a13e` 的导出包缺少 stderr/exit code/lease 失败原因，只能靠已丢失日志排查。
- `/Users/jahan/Downloads/数据库问题：.md` 中 DBA 已确认 PostgreSQL 核心后台进程集中重启；应用侧在 DB 恢复期间把可恢复的失败放大成 `RUN_ABANDONED`。

### 2.3 功能方案

| 功能ID | 任务 | 设计落点 |
|---|---|---|
| FEAT-01 沙箱僵尸进程修复 | TASK-001 | §3.2 / §3.4 / §3.5；`bwrap --as-pid-1` + `_terminate` 内层进程组回收 |
| FEAT-02 后台任务失败证据补齐 | TASK-002 | §3.4 / §3.5 / §3.6；证据构造降级 + TaskEvent 同事务持久化 + Console 诊断/导出展示 |
| FEAT-03 既有修复代码复查 | TASK-003 | §3.2 / §3.7；复查 4096 上限、`7db95b2b` workspace 平台会话与 blocked 展示、租约链路 |
| FEAT-04 Skill 失败信封与配置收口 | TASK-004 | §3.4 / §3.7；v1.0.0 退役/升级、82ba 推送配置、失败信封回归 |
| FEAT-05 生产版本对齐与发布验收 | TASK-005 | §4.1 / §4.2 / §4.3 / §4.4 / §4.5；维护窗口 0067→0068→0069→0070、delivery_cutover、停用旧任务、回滚判定点 |
| FEAT-06 DB 瞬时故障下的快速恢复与执行资源保护 | TASK-006 | §3.2 / §3.4 / §3.7；有限快速恢复、本地槽 vs PG 准入边界、唯一结算意图、心跳覆盖准备/执行 |
| FEAT-07 终态收尾 SQL fencing、时钟与精简 | TASK-007 | §3.5；终态 UPDATE 栅栏、`renew_execution` 锁后时间判定、PG 时钟统一、CAS/锁/查询精简 |

### 2.4 范围与边界

| 类别 | 内容 |
|---|---|
| 范围 | `packages/agent-core` sandbox；`apps/agent-runtime` run lease/finalization；`apps/agent-worker` task failure evidence/回收事件；Console 已有 blocked/diagnosis 代码复查；Skill 信封测试与配置收口；线上镜像对齐、滚动重启与补跑 |
| 非范围 | 不新增持久化表/补偿队列/独立接入层；不把 Run 状态/租约迁 Redis；不重构生产 PostgreSQL（DBA 负责）；不自动重放 `TASK_RESULT_UNVERIFIED`；不放松 Skill 输出合同 |
| 前置假设 | 线上发布的镜像由包含目标提交的代码构建；worker Secret 注入 `INTERNAL_SERVICE_TOKEN`；可滚动重启 runtime/worker；Skill 制品可由管理员退役/升级 |
| 有意妥协 | DB 中断超过有限快速恢复预算/租约窗口时仍由 Reaper 落 `RUN_ABANDONED`（租约安全与用户执行槽优先）；本地执行槽快速释放但 PG 用户/租户准入额度仍由终态事务或 Reaper 恰一次释放，满额用户/租户在 Reaper 前可能继续 `RUN_CAPACITY_EXCEEDED`；暂不全局重试所有执行中 SQL，只做终态/心跳有限快速恢复 |

### 2.5 验收条件

#### 2.5.1 业务规则与约束

| ID | 描述 |
|---|---|
| RULE-01 | 沙箱正常/超时/取消退出后 Pod PID 1 下不新增 zombie；`start_failed` 识别与安全隔离不变 |
| RULE-02 | 终态写入继续以 PG 为唯一权威，owner/epoch/有效 lease 栅栏与 `status=RUNNING` CAS 不可绕过 |
| RULE-03 | DB 瞬时故障执行方案 C 有限快速恢复（终态最多一次快速重试、心跳短暂快速恢复；业务尝试硬预算覆盖首次尝试+唯一重试+连接池/DB/锁等待，并为取消清理预留预算；底层驱动清理耗时与业务停止/资源释放分别计量，清理超过预留时显式告警且不提前释放仍在执行的槽）；恢复失败释放本地资源交 Reaper；PG 准入额度由终态/Reaper 恰一次释放，不承诺同步释放；正常路径 SQL/Redis 调用次数与延迟不劣于基线 |
| RULE-04 | 失败证据脱敏、有界、可导出；不得写入凭据或原始平台敏感报文；证据构造失败降级不失败终态 |
| RULE-05 | 线上镜像包含 `7db95b2b` 与 TASK-001/002/003/006/007；维护窗口 0067→0070 + delivery_cutover + 滚动重启后节点 zombie 为 0 |
| RULE-06 | Skill 非零退出必须输出单行 JSON 失败信封；平台不得放宽 `SKILL_OUTPUT_CONTRACT_VIOLATION` |
| RULE-07 | 每个 execution epoch 最多一个终态意图（正常挂起/主动交还/失权允许零个）；失权/心跳恢复耗尽立即停止业务且不得重新结算；正常完成或正常挂起（WAITING）先提交并清除 lease 后并发心跳返回未续租必须按主动交还/已完成处理（提交事务窗口通过生命周期 pending 暂缓失权裁决，提交成功确认、回滚恢复失权判断；不取消、不重分类、不额外结算，不新增 PG 查询）；`renew_execution`/Worker 续租与 Worker 终态/CAS 锁后 PG 时间过期不得写入 |

#### 2.5.2 功能验收场景

场景唯一源见 [background-task-reliability.scenarios.md](background-task-reliability.scenarios.md)。

| 场景ID | 设计影响 / 备注 |
|---|---|
| S-01 / E-01 | 沙箱正常与异常故障注入零僵尸（TASK-001） |
| S-02 / E-02 | Worker 证据构造降级 + TaskEvent 同事务 + Console 导出（TASK-002）；E-02 仅构造满足前置条件的崩溃回收 `TASK_RESULT_UNVERIFIED`（见 TASK-002） |
| S-03 | 既有 workspace 平台会话/blocked 展示复查（TASK-003） |
| S-04 | Skill 信封与配置收口（TASK-004） |
| S-05 / E-03 | 生产维护窗口 0067→0070、完整租户范围 delivery_cutover、隔离冒烟/外部副作用门、回滚判定点与真实外发后对账（TASK-005） |
| S-06 / E-04 / E-05 | DB 有限快速恢复、本地槽 vs PG 准入边界、唯一结算/心跳退出、WAITING/已提交与心跳未续租竞态、实测预算上界（TASK-006） |
| B-01 / B-02 | B-01 按“A 持锁→B 在有效期内调用并确认等待→PG 时间跨过期→A 释放→B 返回 False”顺序执行；B-02 分“加锁前 owner/epoch 已切换”与“持锁期间租约自然过期”验证终态 SQL fencing/CAS/幂等（TASK-007） |

#### 2.5.3 非功能指标

| 指标ID | 要求 | 验证 |
|---|---|---|
| NFR-REL-01 | 僵尸归零且节点线程基线稳定；DB 短暂故障按有限快速恢复处理，不等待数据库恢复至租约过期 | 真实 bwrap 回归 + PG 故障注入 |
| NFR-REL-02 | 终态写入最多一次快速重试且幂等，admission/事件/消息不重复；业务尝试硬预算（首次尝试+唯一重试+连接池/DB/锁等待+取消清理预留）明确，底层清理实际耗时/槽释放单独计量并记录，不承诺驱动清理有绝对上界；本地槽及时释放，新用户执行延迟受保护；正常挂起/已提交与心跳未续租竞态不重分类不额外结算 | 提交成功响应丢失重放/槽释放/新用户延迟/预算实测/WAITING 与提交竞态测试 |
| NFR-SEC-01 | 失败证据仍遵循脱敏与长度上限 | 脱敏单测/导出断言 |
| NFR-OBS-01 | 失败任务导出含错误码、失败层、截断标记、exit code、stderr 预览 | Worker/Console 失败证据测试 |
| NFR-PERF-01 | 正常路径零新增 PG/Redis IO：正常完成/WAITING 挂起/心跳续租的 SQL/Redis 调用次数与实测延迟不劣于基线 | 调用计数与延迟基线对比门禁 |

#### 2.5.4 验证环境假设

| 维度 | 假设 | 不满足时 |
|---|---|---|
| 容量 | 真实 bwrap 单机连续执行/超时/取消；PG 瞬时故障用可控故障注入与真实 PG 集成测试 | 记录缺失并保留手工验证项 |
| 依赖 | 本地 Docker Linux 镜像（`fx-sandbox-test:local`）用于真实 bwrap；真实 PostgreSQL 测试库；Redis 用于模型实时容量控制（reservation/lease Lua）及 cancel/wakeup/leader 提示；PG 保存持久证据与 Run/Task 权威 | 标记未验证，不使用 mock 替代真实边界 |
| 测试预算 | 任务声明的 unit/integration pytest；部署验证为人工/发布验收，不放入 CI E2E | 由 TASK-005 记录发布证据 |

## 3. 技术设计

### 3.1 现状与边界（证据）

| 维度 | 证据 |
|---|---|
| 沙箱执行链 | `packages/agent-core/src/muad_agent_core/skill/sandboxed.py` / `sandbox/workspace_shell.py` → `BwrapRunner.run` (`sandbox/bwrap.py:75,139`) → `runner._execute` (`sandbox/runner.py:249`) → `bwrap --unshare-all --die-with-parent --new-session`；未传 `--as-pid-1`。默认 bubblewrap 额外 fork PID 1 reaper；命令退出后 monitor 经 eventfd 立即返回，reaper 被 pdeathsig 杀死并成为容器 PID 1 的 zombie（本地 Docker 实测每次 +1，`--as-pid-1` 为 0） |
| 进程上限 | `SharedSettings.sandbox_max_processes` 默认 4096（`packages/common/.../settings.py:75`），`deploy/k8s/base/configmap.yaml:27` 显式 4096；`runner._preexec` 对 bwrap child 设置 `RLIMIT_NPROC`；按真实 UID 统计线程/僵尸，节点共享 |
| Runtime 终态/心跳 | `run_service.py::_renew_lease_loop`（~3696）失败后等完整 `run_heartbeat_sec`；`_stream_run` finally 无条件 `heartbeat.cancel()`（~3945）；`_finalize_failed`（~4577）/`_finalize_run`（~4312）单次 DB 事务无重试；`_run_segment` 捕获异常后由 `_finish_segment` 调终态写入；`async_tools/supervisor.py::_finished` 只记录 `supervised_run_failed` 并释放槽 |
| 终态 SQL | `_finalize_run`/`_finalize_failed` UPDATE 仅 `id+status=RUNNING`，缺 `tenant_id/is_deleted/owner/epoch/lease_until`；`ensure_execution` 在慢查询前只检查一次；CAS 落败 re-read 后直接 `_terminal_event`；`database_now` 用 `statement_timestamp()`，终态 UPDATE 用 `sa.func.now()`，`RunSubmission.finalize_in` 用 Python `_now()`，`cancel_operations` 用 `datetime.now(UTC)` |
| 锁与查询 | `lock_run_source` 3 条 `SELECT ... FOR UPDATE`（Conversation→Run→Continuation）；`claim_continuation._claim_one` 已先锁 Conversation 后重复锁；`_finalize_*` 忽略返回的 continuation 但锁行；`reap_abandoned_runs` 选完整 `RunRecord`；`_terminal_event` 缺 `tenant_id`/`is_deleted`；`_finalization_facts` 用 savepoint 降级 |
| Worker 失败证据 | `worker/execution_outcomes.py` 计算 `evidence_preview/output_truncated/failure_layer/exit_code`；`worker/service.py::_handle_outcome` 转为 `TaskExecutionError` 时未持久化这些字段；`_reclaim_task` 写终态事件 payload 缺 `error_code` |
| Blocked/result_status | `record_result(blocked)` 在 `agentic/run.py` 产出 `result_status=blocked`，task `status=COMPLETED`；`execution_diagnosis.py:578`/`execution_export_render.py` 已有 `BUSINESS_ATTENTION`/业务结果展示（`7db95b2b`），但生产镜像未包含 |
| 生产版本 | 线上 `muad-agent-runtime/worker` 镜像 `1.0.0.2612121109release-20261030`（2026-12-12 11:09 构建），早于 `7db95b2b`（2026-12-13 15:53）与本地 HEAD `7cd3e756`（2026-12-17 15:15） |
| 约束 | `time/harness-time#RULE-002`（PG 时钟/行锁取消）、`worker/harness-worker#RULE-worker-001`（PG 权威/lease CAS）、`arch/harness-arch#RULE-003/005/011`（失败控制/收尾原因）、`artifact/harness-skill#RULE-016/017`（沙箱限额/启动未执行识别）、`platform/harness-project-platform#RULE-003/005`（平台会话） |

### 3.2 方案选型与关键决策

| 决策点 | 选择 | 被否决项 | 理由 | 可逆性 |
|---|---|---|---|---|
| 沙箱僵尸修复 | 共享 `agent-core` 加 `--as-pid-1`，`_terminate` 终止内层进程组并等待 monitor 回收 | 继续抬高 `SANDBOX_MAX_PROCESSES`；加 tini；去掉 `--unshare-pid` | 修根因、正常路径零额外 IO、保留 PID/用户隔离；tini 需改所有镜像入口，去掉 pid 隔离出现实泄漏风险 | 易回退（单处 argv/terminate） |
| DB 瞬时故障恢复 | 方案 C 有限快速恢复：终态成功/失败剩余预算允许时最多一次快速重试，心跳瞬时连接故障短暂快速恢复；次数+总时间严格有界（含首次尝试+唯一重试+连接池等待/DB 执行/锁等待+必要取消清理），独立于租约/心跳续租，不等待 DB 恢复至租约过期；失败快速退出/取消执行与心跳/释放本地执行槽，交 Reaper；正常挂起/已提交终态与心跳未续租竞态按主动交还处理 | 方案 A 完全不重试（丢失短暂恢复能力）；方案 B 执行槽内持续重试（长时间占用执行槽/准入额度/上下文并产生心跳请求）；Redis 做 Run 租约/终态权威；异步后台结算（新增生命周期/容量/恢复机制）；Redis 回写 PG | 用户正常执行优先于故障现场完整保留：持续重试会让 DB 恢复后新用户没有执行槽。有限快速恢复覆盖短暂断连且不破坏 PG 权威；不做异步结算避免新后台任务/持久化状态与准入一致性复杂度。本地执行槽（进程内）与 PG 准入额度（Run/run_admission_counter）独立：本地槽快速释放，PG 准入额度由终态事务或 Reaper 恰一次释放；不同用户有额度可立即执行，达上限的同一用户/租户在 Reaper 前仍可能 `RUN_CAPACITY_EXCEEDED`；若要求满额用户也立即恢复，方案 C 无法提供 | 易回退（局部 helper） |
| 终态 SQL fencing 与续租 | 终态 UPDATE 在同一 SQL 语句带 tenant/is_deleted/status/owner/epoch/`lease_until > PG 当前时间` 栅栏，统一 PG 时钟；CAS 0 行按终态/失权分流；`renew_execution` 取得行锁后重判 PG 实际时间（租约/绝对期限任一过期不续租），单次数据库往返；B-01/B-02 按真实锁等待顺序回归 | 仅依赖 `ensure_execution` 一次检查 + 行锁；仅用语句开始 `statement_timestamp` 判定续租 | 行锁挡不住 lease 时间流逝；`renew_execution` 在锁等待跨过租约后会按语句开始时间错误续租（上一轮真实 PG 已复现），必须锁后以实际时间重判，且不能全局替换时间函数规避 | 易回退（只改 SQL/CAS 分支） |
| 锁与查询精简 | 保持 Conversation→Run→Continuation 锁序，移除重复 Conversation 锁、评估终态不需 continuation 锁、抽离终态公共 helper、缩窄候选查询 | 为省查询改变锁序/合并 JOIN FOR UPDATE | 锁序一致优先于微优化；终态低频，重复锁/重复代码是主要维护成本 | 易回退 |
| 版本对齐 | 维护窗口内 0067→0068→0069→0070 直接升级并统一发布 runtime/worker/console-platform，滚动重启清理存量僵尸，使用 delivery_cutover（`--dsn` + 完整重复 `--tenant`、检查 `ambiguous`、apply 后只读复核）处理旧交付；冒烟期间真实调度与外部投递暂停/隔离，否则将启动真实投递服务前设为回滚判定点；不做旧调度兼容 | 只调大 `SANDBOX_MAX_PROCESSES`；只重启不升级；保留旧调度兼容/双写；冒烟时启动真实投递/定时触发 | 线上缺少 `7db95b2b` 的 workspace 平台会话/blocked 展示，且进程内修复未发布；抬高上限只延后复发；旧调度/交付结构不兼容且需保留已发事实 | 0070 后回滚需数据库备份恢复 + 上一版本镜像，不能只回滚镜像；回滚判定点在开放写入前 |

### 3.3 架构设计

```mermaid
graph TB
    subgraph "SandboxPath[沙箱执行路径]"
        Skill["SandboxedSkillExecutor / WorkspaceShellRunner / DraftShellRunner"] --> Bwrap["BwrapRunner.build_bwrap_argv (--as-pid-1)"]
        Bwrap --> Runner["sandbox.runner._execute"]
        Runner --> Proc["bwrap monitor + 内层 PID 1 命令"]
        Runner --> Term["_terminate: 读 /proc/<monitor>/children → 终止内层进程组"]
        Runner --> State["正常/超时/取消后 monitor 回收内层进程 → 无 zombie"]
    end

    subgraph "RuntimePath[Runtime Run 租约与终态]"
        Stream["RunService._stream_run + Continuation 准备"] --> HB["心跳覆盖准备/执行/终态 (受限快速恢复)"]
        Stream --> Exec["执行/事件写入/工具结果"]
        Exec -->|"最多一个终态意图"| Finish["_finalize_failed / _finalize_run"]
        Finish --> Retry["剩余预算允许时最多一次快速重试 (固定短总预算)"]
        Retry --> SQL["PG 终态事务: lock_run_source → fencing UPDATE → events/notification/admission"]
        Retry -->|"预算耗尽/失败"| Release["取消执行/心跳 → 等待本地执行结束 → 释放本地槽"]
        HB --> Renew["renew_execution (取得行锁后按 PG 实际时间判定租约/期限; 单次往返)"]
        SQL -->|"终态失败/失权"| Reaper["Reaper → RUN_ABANDONED → 释放 PG 准入额度"]
        Release --> Reaper
        Exec -->|"确定失权/心跳耗尽"| Stop["停止执行并回收，禁止再写终态"] --> Release
    end

    subgraph "WorkerPath[Worker 任务与证据]"
        Claim["WorkerLoop claim/heartbeat/reclaim"] --> ExecTask["Skill / Agentic 执行"]
        ExecTask --> Outcome["TaskOutcome evidence_preview/failure_layer/exit_code"]
        Outcome --> Event["证据构造降级 → TaskEvent 同事务持久化"]
        Reclaim["_reclaim_task"] --> Event
        Event --> Console["Console 诊断/导出 failure_evidence 展示"]
    end

    PG[("PostgreSQL: RunRecord/CanonicalEvent/TaskEvent/准入权威 + model_call_evidence")]
    Redis[("Redis: 模型实时容量/租约控制 + cancel/wakeup/leader 提示")]
    SQL --> PG
    Renew --> PG
    Event --> PG
    HB -.->|"cancel/wakeup hint 可降级"| Redis
    Exec -.->|"cancel/wakeup hint"| Redis
```

### 3.4 模型、不变量与失败边界

#### 核心对象与不变量

| 对象/状态 | 唯一事实源 | 不变量（违反时的行为） | 验证 |
|---|---|---|---|
| 沙箱进程树 | 内核 PID namespace + monitor | 正常/超时/取消都不得留下 Pod PID 1 下的 zombie；`--as-pid-1` 时业务命令是内层 PID1，monitor 负责 wait/reap；`_terminate` 先终止内层组，monitor 回收后退出 | 真实 bwrap 连续执行/超时/取消 zombie=0；`start_failed` 不退化 |
| Run lease/owner | PostgreSQL `RunRecord` | 只有 `status=RUNNING` + 匹配 `lease_owner/execution_epoch` + 有效 `lease_until` 与 `deadline_at` 时才能续租或写终态；`renew_execution` 必须取得行锁后按 PG 实际时间重判（任一过期不续租）；终态写入用 SQL 条件再次校验，失权即停 | 租约过期/owner 切换/并发回收/行锁等待跨租约或期限测试；终态 CAS 0 行断言无副作用 |
| Run 终态事务 | PostgreSQL 同一事务 | `RunRecord` 状态、`CanonicalEvent`（ASSISTANT_MESSAGE/终态）、`RunSubmission` 关闭、`release_admission_in`、通知/记忆入队同事务；每个 execution epoch 最多一个确定终态意图（正常挂起/主动交还/失权允许零个），首次尝试与唯一快速重试共享预算；重试提交已成功但响应丢失时按已有终态幂等返回，不重复写；终态提交失败不得被外层重新分类为另一种终态；正常完成/WAITING 已清除 lease 后并发心跳返回未续租必须按已完成/主动交还处理，不取消、不重分类、不额外结算 | `test_finalize_failed_append_many.py` + 提交丢失重放/唯一结算/挂起与心跳竞态测试 |
| 本地执行槽 vs PG 准入额度 | `ExecutionSupervisor`（内存）+ `runtime.run_record`/`run_admission_counter`（PG） | 本地执行槽随执行协程结束（需确认本地执行已结束/回收）释放；PG 用户/租户准入额度只在终态事务成功时恰一次释放，未提交终态的 Run 由 Reaper 在租约过期收尾时释放；有可用准入额度的新请求不因旧 Run 终态重试占槽等待；达 USER/TENANT 上限者在 Reaper 前仍可能 `RUN_CAPACITY_EXCEEDED`；不新增补偿队列/异步结算/Redis 准入计数 | `test_capacity_webchat_runtime_slots.py` + 三类准入场景测试 |
| 心跳与终态恢复生命周期 | 进程内任务 + PG lease | 正常路径零新增 PG/Redis IO 与延迟（调用次数/延迟门禁）；心跳覆盖领取后完整准备（含 continuation 准备）与执行；终态成功/失败写入剩余预算允许时最多一次快速重试，总时间严格有界（首次尝试+唯一重试+连接池/DB/锁等待+必要取消清理）且独立于心跳续租，绝不等 DB 恢复至租约过期；心跳瞬时连接故障仅短暂快速恢复、次数/时间有界且无重试风暴；明确正常完成/业务失败/正常挂起（主动交还 WAITING_TOOL/WAITING_INPUT）/确定失权/心跳恢复耗尽/取消六种退出处理：挂起与完成/失败提交清除 lease 后心跳返回 False 按已完成/主动交还处理（不取消协程、不重分类、不额外结算、不新增 PG 查询）；失权与耗尽停止新增外部操作、取消并回收执行、禁止进入终态结算、确认本地执行结束后释放槽交 Reaper；不引入异步后台结算/新持久化状态/队列/后台任务 | 故障注入终态重试/心跳/唯一结算/槽释放/新用户延迟/正常路径调用计数与延迟/WAITING 与提交竞态测试 |
| Task 失败证据 | Worker TaskEvent + Console 诊断/导出 | 证据链路：提取 → 有界裁剪与脱敏 → 构造失败降级（告警/指标）→ 既有 TaskEvent 与终态同事务写入 → Console 读取并展示；FAILED 事件保留 error_code/failure_layer/exit_code/output_truncated/脱敏预览；崩溃回收事件含 `error_code`；证据构造失败不得使终态事务失败；正常路径零新增 SQL/事务 | `test_execution_outcomes.py` / `test_worker_leases.py` / Console 导出集成断言 |
| 生产版本/交付升级 | 镜像 digest + K8s Deployment + 既有 migration/cutover | 维护窗口 0067→0068→0069→0070 直接升级，停写排空/备份/停用不兼容旧定时任务保留历史/`delivery_cutover.py --dsn ... --tenant ...`（完整租户清单、预检与 apply 同范围、检查 JSON `ambiguous` 而非退出码、apply 后只读复核、报告不含 DSN/凭据）/旧已发事实不重发/迁移与隔离冒烟通过前不开放写入；冒烟期间真实调度与外部投递暂停或隔离，否则回滚判定点为启动真实投递服务之前；发生真实外发后回滚须对账；0070 后不能仅回滚镜像 | TASK-005 发布与 cutover 人工证据 + 迁移回归测试 |
| Skill 结果合同 | 平台共享 `skill_result_outcome` | 非零退出必须有单行 JSON 失败信封；缺失信封判 `SKILL_OUTPUT_CONTRACT_VIOLATION`，不自动重试；已有 envelopes 正确透传 code/message/retryable | `test_outcome_parser.py` / `test_execution_outcomes.py` |
| 生产版本/发布 | 镜像 digest + K8s Deployment | 线上镜像必须来自包含目标提交的构建；滚动重启必须替换旧 Pod；节点 zombie 稳定为 0；workspace `platforms` 与 session-manager 可用 | TASK-005 发布探针与补跑证据 |

#### 失败与副作用矩阵

| 步骤 | 失败/中断后已发生什么 | 能否重试（幂等） | 证据/资源处理 | 补偿/恢复 |
|---|---|---|---|---|
| bwrap 正常退出 | 内层命令/后代退出，monitor 应回收 | N/A | `--as-pid-1` 无额外 reaper；无 zombie | 修复后无需清理；存量通过滚动重启 runtime/worker 清掉 |
| bwrap 超时/取消/输出超限 | 进程树仍在运行 | 终止后返回 `SandboxTimeout/Cancelled/OutputLimit` | `_terminate` 终止内层组并等 monitor 回收；`start_failed` 不受影响 | 失败结果返回现有调用方；不自动重试有副作用命令 |
| 心跳续租瞬时 DB 失败 | 上次续租成功，租约尚有效 | 短暂快速恢复：仅瞬时连接/恢复错误，次数与总时间有界（无重试风暴），每次锁后按 PG 实际时间与 owner/epoch/lease 判定；预算不足快速放弃 | 记录失败日志/指标；不无限重试、不占槽等待；心跳退出后停止新增外部操作并回收当前执行 | 恢复后续租成功；持续故障在预算内快速停止心跳与执行、确认本地执行结束后释放槽，不写终态，由 Reaper 兜底并释放 PG 准入 |
| 失败/成功终态写入 DB recovery | 执行片段完成/失败，终态尚未落库 | 剩余预算允许时最多一次快速重试（成功和失败终态均同），固定短预算同时限制连接池等待、DB 执行和锁等待，独立于心跳续租/租约窗口；资源饱和/预算不足放弃；非瞬时错误/失权/取消不重试 | 失败证据在内存 `TaskOutcome`/异常；不写本地新状态；提交已成功响应丢失时下次识别已终态幂等返回 | 一次重试成功写真实 FAILED/COMPLETED；连续失败立即取消执行/心跳、释放本地槽，不等待 DB 恢复；Run 留在 RUNNING 直至 Reaper 落 `RUN_ABANDONED` 并释放 PG 准入 |
| 终态 commit 成功但连接中断返回异常 | PG 已提交终态/事件/通知/准入释放 | 是：重试先 `lock_run_source` 发现终态并返回既有终态事件，不再写一次 | 无重复事件/消息；admission 只释放一次 | 日志记录未确认提交，最终幂等收敛 |
| lease 过期/其他实例接管 | 旧执行器仍存活但失去 fence | 否：终态 UPDATE 0 行，按 `ExecutionLeaseLost` 停止；`renew_execution` 锁后实际时间过期返回 False | 不覆盖新 owner；不写终态/事件/通知/准入 | Reaper/新 owner 负责；旧进程停止执行、清理并释放槽 |
| 心跳恢复预算耗尽 | 心跳无法确认租约 | 否：不重试终态 | 停止新增外部操作，取消并等待本地执行回收；不调用 `_finalize_failed` | 释放本地槽交既有回收机制；PG 准入由 Reaper 释放 |
| 正常挂起/已完成与心跳未续租并发 | 终态提交或 WAITING 已清除 lease；并发心跳返回 False | N/A：按主动交还/已完成处理 | 不取消正在完成的协程、不重分类为失败、不额外结算、不新增 PG 查询；WAITING 明确交还执行权并结束心跳/本地段，零终态意图、不释放 PG 准入 | 由既有续接/终态路径收敛 |
| Redis 不可用 | 模型实时容量控制/租约控制及 cancel/wakeup/leader 提示不可用 | 模型控制按既有故障策略（本需求不改变），Run/终态/准入不以 Redis 为权威 | 既有日志/metrics；不把 Redis 当终态事实 | Run 正确性依赖 PG；本需求不把 Run 租约/终态迁 Redis |
| Skill 非零退出 | 命令可能已产生外部效果 | 默认不重试（`retryable` 按信封/宿主事实判定） | 失败信封/证据预览同 TaskEvent 持久化；Console 诊断/导出展示（本需求） | 修复旧 Skill 版本/配置后人工重跑；缺信封保留合同违规 |
| 生产发布/交付切换 | 旧 Pod 存量僵尸/旧代码；旧任务投递/旧交付可能待发；冒烟若启动真实投递/定时会触发外部副作用 | 滚动发布替换；旧投递停止后按 delivery_cutover 规则接管；隔离冒烟（真实调度/外发暂停，只使用隔离测试租户/目标）；无法隔离则在启动真实投递服务前设回滚判定点 | 镜像 digest、节点 zombie/线程、cutover inventory/apply/只读复核报告（完整租户范围、检查 ambiguous、无凭据）；已发生外部发送事实保留 | 0070 后回滚需数据库备份恢复+旧镜像（不能只回滚镜像）；开放/真实外发前完成判定；真实外发后回滚须对账，不能仅靠数据库恢复 |

### 3.5 数据设计

#### 3.5.1 存储与迁移结论

- **本需求自身不新增表、不新增 DDL/迁移**；不引入 Redis 新 key 作为 Run 终态权威；不恢复已删除的 `*_running_lease_until` 索引。
- **生产升级仍必须执行既有 `0068 → 0069 → 0070` 迁移**（见 §4.1/§4.4）；不支持旧调度结构兼容运行；`0070` 后不能只回滚应用镜像。
- 依赖既有表/索引：`runtime.run_record`（`ix_run_record_running(id) WHERE status='RUNNING'`、PK `id`）、`runtime.canonical_event`（`ix_canonical_event_run_seq(run_id, seq)`）、`runtime.tool_call_audit`（`ix_tool_call_audit_run(run_id, create_time)`）、`runtime.run_submission`（`ix_run_submission_run_create_time`）。
- Worker 失败证据落既有 Task 事件/结果结构，按现有 `TaskEvent`/导出字段承载，不改变 Task 状态机；Console 诊断/导出直接读取 TaskEvent 证据。

#### 3.5.2 终态 SQL 改造（TASK-007，服务 TASK-006 有限快速恢复）

**问题现状**：
- `_finalize_run`/`_finalize_failed` 的 UPDATE 仅 `id = :run_id AND status = 'RUNNING'`，`ensure_execution` 之后还有 facts/locale/partial/attachments 等查询，期间租约可能过期；缺 `tenant_id`/`is_deleted`/`lease_owner`/`execution_epoch`/`lease_until` 栅栏。
- **BTR-02：续租锁等待租约复活** `renew_execution` 单条 UPDATE 以语句开始的 `statement_timestamp()` 判定 `lease_until`/`deadline_at`；等待 Run 行锁期间租约过期后仍可能返回 True 并续期（上一轮真实 PG 已复现）。
- 终态事务混用 `database_now()`（`statement_timestamp()`）、`sa.func.now()`（事务时间）与 Python `datetime.now(UTC)`（`RunSubmission.finalize_in`、`cancel_operations`）。
- CAS 0 行后 re-read 行；若仍 `RUNNING`，当前直接发 `_terminal_event` 会合成终态事件。
- `lock_run_source` 每次 3 条 `SELECT FOR UPDATE`（Conversation→Run→Continuation）；`claim_continuation._claim_one` 已先锁 Conversation 又重复锁；终态收尾忽略 continuation 返回值仍锁行；`_terminal_event` 缺 `tenant_id`/`is_deleted`；`reap_abandoned_runs` 读取整行 ORM。

**目标设计**：

1. **共享终态事务 helper**：抽取 `_finalize_run`/`_finalize_failed` 共用的锁→fence→CAS→admission→事件→submission→notification 骨架，参数化状态/事件/文本；避免两处 SQL 漂移，并让 TASK-006 最多一次快速重试包裹内层一次尝试。
2. **语句级 fencing UPDATE**（同一语句使用 PG 当前时间）：
   ```sql
   UPDATE runtime.run_record
   SET status = :target,
       ...,
       end_time = statement_timestamp(),
       update_time = statement_timestamp(),
       admission_released_at = COALESCE(admission_released_at, statement_timestamp()),
       lease_owner = NULL,
       lease_until = NULL,
       queue_stage = NULL
   WHERE id = :run_id
     AND tenant_id = :tenant_id
     AND is_deleted = false
     AND status = 'RUNNING'
     AND lease_owner = :owner
     AND execution_epoch = :epoch
     AND lease_until > statement_timestamp()
     AND (deadline_at IS NULL OR deadline_at > statement_timestamp())
   RETURNING id
   ```
   事务内其余业务时间（`RunSubmission.finalize_in`、`cancel_operations` 的 operation/outbox 时间、admission release 等）使用同一锁后 PG `database_now()` 值或同一 SQL `statement_timestamp()`，不再混用 Python 墙钟；`ensure_execution` 可保留作早退，但最终正确性由 UPDATE 栅栏保证。该终态 UPDATE 在 `lock_run_source` 已持有行锁后的独立语句中执行，`statement_timestamp()` 为该锁后语句时间；不要直接套用到 `renew_execution` 单语句锁前求值场景（BTR-02 按下方第 4 点使用锁后实际时间）。
3. **CAS 0 行分支**：同一语句返回 0 行后 rollback/re-read：
   - 行已是终态 → `_terminal_event` 返回既有持久化终态（幂等）；
   - 行仍 `RUNNING`（lease 过期/owner/epoch 不匹配/deadline）→ 抛 `ExecutionLeaseLost`/停止重试，绝不合成成功/失败终态事件，不写事件/通知或释放 admission；
   - 行不存在/软删 → `COMMON_NOT_FOUND`。
4. **续租锁后时间判定（BTR-02）**：`renew_execution` 必须在同一单次数据库往返内先锁定 Run 行（`FOR UPDATE`），待锁等待结束后再按 PG 实际时间（例如锁定 CTE 后外层用 `clock_timestamp()` 评估，具体方案以真实行锁等待测试为准）判定 `lease_until` 与 `deadline_at`；任一过期返回未续租（False）且不修改行；不得仅在语句开始用 `statement_timestamp()`，也不得全局替换时间函数规避。新增真实 PG 行锁等待跨租约/绝对期限回归测试。
5. **锁/查询精简**：
   - `lock_run_source` 增加显式参数（如 `conversation_locked` / `with_continuation`），`_claim_one` 传入已锁 Conversation，终态 helper 在确认所有 continuation 写入方均先持 Conversation/Run 锁后跳过不需要的 continuation 锁；锁序固定 Conversation→Run→（必要时）Continuation，不做改变锁序的 JOIN `FOR UPDATE`。
   - `_terminal_event` 增加 `tenant_id` 与 `is_deleted=false` 过滤，按需投影列（`stream_type/payload_json/seq/create_time`）。
   - `reap_abandoned_runs` 候选查询只取 `id/tenant_id/conversation_id/lease_until` 等必要列（或轻量对象），不加载 `input_text` 等大列；保持 `ORDER BY lease_until, id LIMIT 128`。
   - `_finalization_facts` 的 `begin_nested()` savepoint 保留（审计读取失败必须降级不污染终态事务）。

#### 3.5.3 Worker 失败证据数据与 Console 导出（TASK-002）

- 证据链路：**提取 → 有界裁剪与脱敏 → 证据构造失败降级（warning/metric，不让终态事务失败）→ 既有 TaskEvent 与 Task 终态同事务写入 → Console 读取并展示**。
- 共享脱敏 `muad_logging.redaction` 对结构化字段恢复完整敏感词搜索（仅诊断 token 计数字段显式豁免）、支持普通日志前缀的多段 Cookie/Set-Cookie 与截断 JSON；Cookie 值按分号分段线性处理，避免同步脱敏阻塞事件循环；Console 导出复用共享判定并保留 `data_policy` 元数据。
- Worker 在 `TaskOutcome` → Task 终态事件中保留：`error_code`、`error_message`、`failure_layer`、`exit_code`、`output_truncated`、`evidence_preview`（脱敏有界）；崩溃回收 `_reclaim_task` 写终态事件补 `error_code` 与必要摘要。
- 证据字段写入与终态 `TaskEvent` 同事务（原子），正常路径不新增额外 SQL/事务；证据提取/脱敏/构造失败只降级空证据并显式告警/指标，不使终态事务失败；若终态/TaskEvent 数据库事务本身失败按既有事务回滚语义处理，不重放另一种终态。
- Console `execution_diagnosis`、`execution_export_view`（`failure_evidence`）、`execution_export_render` 必须读取 TaskEvent/Worker 失败证据并输出（不能只依赖 Runtime `finalization.business_failure_evidence`）；现有 `7db95b2b` 的 blocked/`BUSINESS_ATTENTION` 展示由 TASK-003 复查。

#### 3.5.4 沙箱与部署数据（TASK-001/005）

- `bwrap` argv 只在 `build_bwrap_argv` 增加 `--as-pid-1`；不改既有挂载/env/uid/RLIMIT 配置；`SANDBOX_MAX_PROCESSES=4096` 保留，由 TASK-003 复查。
- 部署无新配置键；镜像构建需包含目标提交与当前 ConfigMap `SANDBOX_MAX_PROCESSES=4096`；发布通过 rollout 替换旧 Pod，清理存量僵尸。
- 生产升级必须按 §4.1 执行既有 `0068/0069/0070` 迁移及 `scripts/delivery_cutover.py --dsn ... --tenant ...` 交付切换（完整租户范围、检查 `ambiguous`、apply 后只读复核、报告无凭据）；本需求自身不新增 DDL/表。

### 3.6 接口设计（内部契约）

无新增 HTTP/对外 API。内部实现契约：

1. **沙箱 runner**：`build_bwrap_argv` 输出 `--as-pid-1`；`_terminate` 在 Linux bwrap 模式通过 `/proc/<monitor_pid>/task/<monitor_pid>/children` 定位内层进程（仅异常终止路径读取，正常路径零额外 IO），向该进程组发终止信号并等待外层 monitor 回收；取不到时回退现有进程组终止；`DevUnsafeRunner` 不变。回归覆盖准备阶段取消、`/proc` 子进程读取失败、输出超限、后代 setsid、业务进程 PID 1 终止行为，不新增进程管理机制。
2. **Runtime DB 故障快速恢复 helper 与执行监督**（TASK-006/007）：
   - `is_transient_db_error(exc)`：只匹配数据库连接/恢复类错误（asyncpg `CannotConnectNowError`/`ConnectionDoesNotExistError`、SQLAlchemy `DisconnectionError`/连接失效 `InterfaceError`/`OperationalError`），排除 `IntegrityError`、`AppError`、`ExecutionLeaseLost`、取消、业务异常；
   - `run_terminal_once_with_fast_retry(operation, ...)`：成功/失败终态写入在剩余预算允许时最多一次快速重试；固定短总预算中为取消后的 Session 回滚/连接释放预留清理时间（至多一半总预算），独立于心跳续租/租约，不以 lease 续租窗口延长；每次重试使用新 Session；资源饱和/预算不足/失败立即返回，由 `_stream_run`/supervisor 取消并回收执行/心跳、释放本地槽交 Reaper；终态事务提交与提交后通知/追尾唤醒分离，提交后提示 bounded 超时且失败只告警/指标，不改写已提交终态也不重新进入终态重试；清理超过预留只告警记录，不提前释放仍在执行的槽；
   - 心跳 `_renew_lease_loop` 必须在领取后立即启动并覆盖完整准备（含 `continuation_execution` snapshot/凭据/输入准备）与执行/终态阶段；仅瞬时连接/恢复错误允许短暂快速恢复（有界次数/间隔/总时间，不产生重试风暴）；恢复以独立等待任务计量，预算截止时立即标记停止并取消业务执行，不等待 DB 操作取消清理；清理耗时单独记录后再回收心跳任务；持续不可用快速停止；
   - 执行监督复用现有协程/取消/`ExecutionSupervisor`：正常完成/业务失败进入最多一个终态意图；正常挂起（`WAITING_TOOL`/`WAITING_INPUT`）主动交还执行权、结束心跳与本地执行段，不写终态、不释放 PG 准入；确定失权与心跳恢复预算耗尽必须停止新增外部操作、取消并回收当前执行、**不得调用 `_finalize_failed` 或进入终态结算**；用户取消/关闭沿用既有语义；确认本地执行结束后才释放本地槽；不新增独立后台任务；
   - 每个 execution epoch 最多一个终态结算意图（正常挂起/主动交还/失权允许零个），首次尝试与唯一快速重试共享总预算（覆盖首次尝试 + 唯一重试 + 连接池等待 + DB 执行 + 锁等待 + 必要取消清理）；`continuation_execution` 的通用异常捕获不得把已尝试终态提交的异常重新分类成另一种终态或再次触发结算；
   - **BTR-19 心跳未续租竞态**：终态提交或正常挂起（WAITING）先提交并清除 lease 后，并发心跳可能观察到未续租（False/无匹配行）；主动挂起与事务结果通过同一生命周期协调：三个挂起入口共享 `active_yield_scope`，在提交期间保持 pending 暂缓失权裁决，提交成功后确认主动交还，回滚/异常撤销并恢复正常失权判断。此情况下必须按主动交还/已完成处理：不得取消正在完成的协程、不得把已完成重新分类为失败、不得再次结算；不新增 PG 查询或状态机区分“主动交还”与“失权”（由完成/挂起协程上下文已知其主动清除 lease）；仅在仍执行中收到未续租才按失权/心跳耗尽处理；
   - **本地槽 vs PG 准入**：本地槽/连接/上下文快速释放；PG 用户/租户准入额度只在终态事务或 Reaper 恰一次释放；不承诺同步释放 PG 准入额度，不新增补偿队列/异步结算/Redis 准入计数；
   - 终态 helper 内层单次尝试由 TASK-007 的 fencing SQL 实现，外层由 TASK-006 最多一次快速重试包裹；`renew_execution`/Worker `_renew_lease`、Worker 终态写入与 `_cas`（重试入队/等待）统一使用 `MATERIALIZED` 锁定 CTE 返回 lease/deadline 字段，外层只基于锁定字段以 PG 实际时间（`clock_timestamp()`）判定，避免执行计划影响锁后时间正确性且不增加数据库往返；瞬时 DB 错误仅按明确连接失效证据（连接失效标志、连接/恢复类异常、SQLSTATE 08/57P01-03 等）分类，恢复重试带轻量抖动。
3. **Worker Task 事件与 Console 导出**：FAILED/DEADLINE 等事件 payload 增加既有字段 `error_code`/失败证据字段；证据构造失败只降级并告警/指标；Console `execution_diagnosis`/`execution_export_view`/`execution_export_render` 读取 TaskEvent 证据并展示，正常路径零新增 SQL/事务；崩溃回收 `TASK_RESULT_UNVERIFIED` 测试严格按非 BATCH/未取消/未过 deadline/attempt<max_attempts/冻结 NON_RETRYABLE/lease 过期/结果不确定构造，不改 reclaim 安全策略。
4. **指标/日志与性能门禁**：新增/复用 `run_lease_renew_failures_total`（记录续租失败）、终态重试日志（含 run_id、attempt、error_type，限频/可观测但不含凭据）、`worker_task_failure_evidence` 相关日志；不新增高基数 label。正常路径（正常完成/WAITING 挂起/心跳续租）以 SQL/Redis 调用计数与实测延迟对比改动前基线，并记录恢复固定总预算实测上界（首次尝试+唯一重试+连接池/DB/锁等待+必要取消清理）。
5. **部署/交付接口（运营命令）**：`scripts/delivery_cutover.py --dsn <DSN> --tenant <TENANT> [--apply]`；`--tenant` 重复提供完整生产租户清单，预检与 `--apply` 同范围；只读退出 0 仍须检查 JSON `ambiguous` 字段，`ambiguous` 非空禁止 `--apply`；apply 后以同范围再次只读复核；归档报告不含 DSN/凭据。冒烟必须保持真实定时调度与外部投递暂停/隔离（只使用隔离测试租户/目标）；无法独立隔离时以“启动真实投递服务之前”为回滚判定点。

### 3.7 质量实现方案

#### 并发与一致性

- 终态写入与租约续租都以 PG 行锁/条件 UPDATE 为 fence；任何重试不能绕过 `ensure_execution`/`UPDATE ... lease_until > PG now`；`renew_execution` 必须在取得行锁后按 PG 实际时间判定租约与绝对期限，不能仅用语句开始时间。
- 终态写入最多一次快速重试，预算严格有界（首次尝试 + 唯一重试 + 连接池/DB/锁等待 + 必要取消清理），不能随心跳续租延长；连续失败/资源饱和立即退出，取消并回收执行/心跳，确认本地执行结束后释放本地槽；绝不等待 DB 恢复至租约过期。
- **BTR-19 竞态处理**：终态提交或 WAITING 主动清除 lease 后，并发心跳返回未续租（False/无匹配行）不得被当作失权去取消完成协程、重分类状态或额外结算；WAITING 挂起结束心跳/本地执行段且零终态意图、不释放 PG 准入；正常路径不为此增加 PG 查询/新状态机。
- 本地执行槽（进程内）与 PG 准入额度（`run_record`/`run_admission_counter`）独立：只承诺快速释放本地槽/连接/上下文；PG 额度由终态事务或 Reaper 恰一次释放；有可用额度的新请求不因旧 Run 重试占槽等待；达 USER/TENANT 上限者在 Reaper 前仍可能 `RUN_CAPACITY_EXCEEDED`，不由本方案承诺即时恢复。
- 终态重试的幂等性：前一次提交成功但客户端收到断连错误时，新 Session 重新 `lock_run_source`，发现 `status in TERMINAL_RUN_STATUSES` 返回既有终态事件；不重复写 canonical event、通知、admission。
- 心跳瞬时连接故障只短暂快速恢复（有界次数/时间、无重试风暴），持续故障快速停止；心跳覆盖领取后的完整准备（含 continuation 准备）与执行；确定失权/心跳恢复耗尽停止执行并回收，禁止重新进入 `_finalize_failed`；每个 execution epoch 最多一个终态意图（正常挂起/主动交还/失权允许零个），外层不得重复分类/结算；只有成功终态确认后才结束正常心跳生命周期。
- 不重放任何已执行业务操作（模型/Skill/Workspace/外部 API）；普通事件写入不增加通用重试；不引入异步后台结算/新持久化状态/队列/后台任务；正常路径零新增 PG/Redis IO。
- 沙箱 `--as-pid-1` 下若超时/取消，`_terminate` 必须等待 monitor 回收内层；若超时无法确认仍按现有 `SandboxUnavailable` 语义，不把未知当成功。
- **Redis 职责边界**：模型实时容量/租约控制由 Redis（Lua reservation/lease 等）承担，PG 保存持久化 `runtime.model_call_evidence` 证据；Redis 同时承担 cancel/wakeup/leader 提示。本需求不改变该边界，不把 Run 租约/终态/准入决定写 Redis，Redis 不可用时 Run 正确性依赖 PG。

#### 测试矩阵

| 设计点 | 真实边界 | 回归测试 |
|---|---|---|
| bwrap 正常/超时/取消零僵尸 | 真实 Linux bwrap（Docker `fx-sandbox-test:local`）；真实进程树 | `tests/agent_core/test_sandbox_runner.py`、`tests/acceptance/user_skill_sandbox/test_e_02.py`（正常/超时/取消/输出超限/准备阶段取消/`/proc` 读取失败/后代 setsid/业务进程 PID 1 故障注入） |
| bwrap 启动失败/进程树语义不退化 | 真实 bwrap + fake bwrap | `tests/agent_core/test_sandbox_runner.py` |
| Worker 失败证据/崩溃回收事件/Console 导出 | 真实 PostgreSQL/Worker/Console 导出 | `tests/agent_worker/test_execution_outcomes.py`、`test_worker_leases.py`、`test_task_events.py`、`tests/console_platform/test_execution_diagnosis.py`、`test_execution_export_task_events.py`、`test_execution_export_render.py`（含证据构造失败降级、正常路径零新增 SQL/事务） |
| 已修复项复查（4096/workspace/session/blocked/租约） | 当前代码与既有测试 | `tests/agent_core/test_sandbox_runner.py`、`tests/agent_worker/test_workspace_assembly.py`、`tests/agent_runtime/test_workspace_shell_tool.py`、`tests/console_platform/test_execution_diagnosis.py`、`test_execution_export_task_events.py`、`test_execution_export_render.py`、`tests/agent_worker/test_worker_leases.py` |
| Skill envelope/config | 真实 `skill_result_outcome` 测试 | `tests/agent_core/test_outcome_parser.py`、`tests/agent_worker/test_execution_outcomes.py` |
| DB 瞬时故障有限快速恢复 | 真实 PG + 可控瞬时故障注入（第一次失败第二次成功；连续失败；心跳瞬时/持续失败） | TASK-006 声明套件 + 新增故障注入用例（含最多一个终态意图/零终态挂起、心跳覆盖 continuation 准备、失权/耗尽停止且不结算、WAITING/已提交与心跳 False 竞态） |
| DB 故障期资源保护与性能门禁 | 真实 Runtime 执行槽/并发 Run；故障后新用户请求；正常路径 SQL/Redis 计数与延迟 | 多槽同时终态失败在固定预算内释放本地槽；不同用户可立即执行；同一用户达上限/租户达上限在 Reaper 前 `RUN_CAPACITY_EXCEEDED` 三场景；恢复预算实测上界（首次尝试+唯一重试+连接池/DB/锁等待+必要取消清理）；正常路径（完成/WAITING/心跳）SQL/Redis 调用次数与延迟不劣于基线；无重试风暴；WAITING/已提交终态与心跳 False 竞态不取消/不重分类/不额外结算 |
| 终态 SQL fencing/时钟/CAS/锁精简 | 真实 PostgreSQL 行锁/租约过期/并发 owner | TASK-007 声明套件 + 新增 SQL/并发断言（B-01 顺序：A 持锁→B 在有效期内调用并确认等待→PG 时间跨过期→A 释放→B 返回 False 且无修改；B-02 分别验证加锁前 owner/epoch 已切换与持锁期间租约自然过期，CAS 0 行仍 RUNNING 不合成终态）；`renew_execution` 锁后 PG 实际时间判定 |
| 生产发布/恢复 | 真实集群/镜像/worker 探针/节点 `ps`；隔离冒烟与 cutover 报告 | TASK-005 人工发布验证与补跑记录（不在 CI）：完整租户清单只读预检检查 `ambiguous`、apply 后只读复核、无 DSN/凭据；冒烟期间真实调度/外投暂停或隔离；真实外发后回滚对账记录 |

#### Spec 合规矩阵

| Spec Rule | 约束 | 落点 |
|---|---|---|
| `time/harness-time#RULE-002` | Run/Task 租约/迟到/期限判断用 PG 时钟；取消检查行锁事务 | TASK-006/007：`statement_timestamp`/`database_now`、终态 UPDATE 栅栏、时钟统一 |
| `worker/harness-worker#RULE-worker-001` | PG 为 Schedule/Task/lease 唯一权威；claim/收尾 owner/epoch/有效 lease CAS | TASK-006/007：lease fence、失权停止、不迁 Redis |
| `worker/harness-worker#RULE-007` | Worker 持久化原始退出事实/判定/结论/结果引用 | TASK-002/003/004：失败证据持久化、Skill 合同 |
| `arch/harness-arch#RULE-003/005/011` | 工具失败控制、宿主硬停止、收尾直白原因 | TASK-006：终态真实错误码与心跳；TASK-007：CAS 落败处理 |
| `artifact/harness-skill#RULE-016/017` | 沙箱限额来自设置；仅识别启动未执行 | TASK-001/003：`--as-pid-1`、`start_failed` 保留、4096 复查 |
| `platform/harness-project-platform#RULE-003/005` | Skill/Workspace 平台会话范围与交互 workspace 省略 platforms | TASK-003：`7db95b2b` 复查；TASK-005：线上验证 |
| `logging/harness-log#RULE-001` | bwrap 启动失败 warning 与启动未执行语义 | TASK-001/003：日志与分类回归 |
| `test/harness-test#RULE-test-001` | 真实 PG/Redis/bwrap 边界与集成测试 | 各 TASK 声明测试；TASK-005 发布验证 |

## 4. 部署与运维

### 4.1 部署架构与发布顺序

生产当前迁移版本为 `0067`，仓库最新为 `0070`（`0068` 定时任务草稿预览调整、`0069` 消息交付机制调整、`0070` Runtime PG IO 优化及模型容量治理）。**明确不考虑旧版定时任务兼容**，维护窗口内一次性切换、零兼容改造：

1. 提前发布维护公告。
2. 停止新请求、定时任务领取、任务领取及旧投递执行，排空在途 Run/Task/投递并确认无活跃执行。
3. 完整备份数据库并校验恢复点；盘点旧定时任务及未完成交付/未完成执行。
4. 停用不兼容的历史定时任务，保留历史执行记录；升级后按新版本重新创建。
5. 执行 `0068 → 0069 → 0070` 数据库迁移（`0070` 含不可逆结构调整；失败按数据库备份恢复）。
6. **交付切换（0069）**：以默认只读模式运行 `scripts/delivery_cutover.py --dsn <DSN> --tenant <TENANT>` 盘点旧交付；`--tenant` 重复提供完整生产租户清单，预检与 `--apply` 使用完全相同的租户范围；只读退出 0 仍必须检查 JSON 报告 `ambiguous` 字段，仅在 `ambiguous` 为空时 `--apply` 将明确未发送且原路由有效的遗留外发行按既有规则移交接管；存在发送风险/不确定行时人工核实，禁止盲目迁移或丢弃已发生的外部发送事实；`--apply` 后以同租户范围再次只读复核；归档报告不得含 DSN/凭据；确认无重复发送风险后才启动新投递链路。停写排空后预检为零时直接通过，不增加兼容逻辑。
7. 统一部署最新版本 `agent-console-platform`、`agent-runtime`、`agent-worker`（包含 `7db95b2b`、TASK-001/002/003/006/007）；完成初始化与**隔离冒烟**：真实定时调度与外部投递必须保持暂停/隔离，只使用隔离测试租户/测试目标，不得产生真实外部发送或触发线上定时任务；若现有部署无法独立暂停/隔离，则不启动真实投递服务，将“启动真实投递服务之前”明确设为回滚判定点并在此之前完成全部冒烟。
8. 迁移、交付切换、部署与隔离冒烟全部通过前**不开放生产写入**；通过后恢复调度/投递与流量并通知用户 `/new` 创建新会话；按新版本重建定时任务后补跑缺失窗口（`e84337b7` 18:00–19:00、`b353a13e` 对应小时、`fcfa6886` 待审巡检），记录无副作用确认。一旦发生真实外部发送，回滚必须对已发生外发对账/去重，不能仅靠数据库恢复。

发布后验证：
- 数据库 `alembic_version=0070`，历史执行/审计/产物仍可查；旧定时任务不再领取/触发；
- 交付 cutover 只读 inventory/apply 报告与人工核实记录；已发生外部发送事实保留、无重复外发；
- 节点 `ps -L -U 10001 -o stat= | grep '^Z'` 为 0，`ps -L -U 10001 -o lwp= | wc -l` 回落且随任务执行不增长；
- worker `INTERNAL_SERVICE_TOKEN` 存在；真实 workspace `session-manager list-platforms` / `get-state --platform mssp` 可取 state 文件；
- `record_result(blocked)` 任务的 Console/导出显示业务阻塞状态与失败证据；
- 发布证据（公告/停写/备份/盘点、回滚判定点、迁移版本、cutover 报告、镜像 digest、节点线程/zombie、探针输出、补跑任务 ID）归档到 TASK-005。

### 4.2 发布与回滚

- 不做旧版本兼容层/双写/双调度；`0070` 为不可逆结构调整，**回滚方案为数据库备份恢复 + 上一版本镜像**，不能只回滚代码；回滚判定点在**真实外部写入/发送之前**（迁移/隔离冒烟/交付切换失败时恢复备份+旧镜像；若无法隔离外部投递，则把启动真实投递服务之前设为明确判定点）；开放写入后再恢复备份涉及新数据丢失风险，须评估并记录；已发生真实外部发送后的回滚必须对账/去重，不能仅靠数据库恢复。
- 滚动重启禁止 `--force --grace-period=0` 除非节点已不可用；存量僵尸只需旧 Pod 退出即可被内核清理，无需重启节点。

### 4.3 监控告警

- 观察 `run_lease_renew_failures_total`、`run_lease_renew_seconds`、终态重试/失败日志、`worker_loop_restart_total`、节点 UID 10001 zombie/线程数、任务 `result_status=blocked/needs_attention`、`TASK_RESULT_UNVERIFIED`/`SKILL_OUTPUT_CONTRACT_VIOLATION` 数量。
- 告警建议：节点 zombie 数 > 0 或 UID 线程持续上升；DB recovery 后 `RUN_ABANDONED` 激增；blocked 任务连续多轮；Worker 崩溃/重启事件。

### 4.4 数据迁移与交付切换

- 本需求自身不新增 DDL/表；**生产升级必须执行既有 `0068 → 0069 → 0070` 迁移**，从 `0067` 直接升级到最新版本；不支持旧调度结构兼容运行；`0070` 后不能仅回滚应用镜像，只能通过数据库备份恢复 + 上一版本镜像回滚（且需评估开放写入后的新数据丢失风险）。
- `0069` 交付切换复用现有 `scripts/delivery_cutover.py --dsn <DSN> --tenant <TENANT> [--apply]`：`--tenant` 必须重复提供完整生产租户清单，预检与 `--apply` 使用相同租户范围，不得只查单租户后全局 apply；默认只读 inventory，只读即使存在 `ambiguous` 也可能退出 0，必须检查 JSON 报告 `ambiguous` 字段而非只看退出码；`ambiguous` 非空时禁止 `--apply`；`--apply` 只把明确未发（`attempt_count=0/sent_at/lease/last_error_code` 等条件满足、原路由有效）且执行已终态的遗留外发行以 `PREPARING` 写入新 outbox 并取消旧行，重复执行幂等；`--apply` 后以同租户范围再次只读复核；归档报告不得含 DSN/数据库凭据；旧已发送/失败/未知/runtime legacy notification 按要求保留/人工核实，不盲目迁移或重复发送。
- 旧定时任务可停用重建，历史执行/审计/产物保留可查；外部已发生发送事实不得随旧任务停用丢弃；失败证据字段仅对新数据生效，旧记录保持空值。

### 4.5 代码交付与运营操作边界

| 类型 | 范围 | 验证责任 |
|---|---|---|
| 代码交付 | TASK-001/002/003/006/007 涉及的共享包、Runtime、Worker、Console 代码与自动化回归测试 | 声明 pytest 套件与真实边界集成测试 |
| 运营操作 | TASK-004 的 Skill 版本/推送配置；TASK-005 的维护窗口公告/停写排空/备份/旧任务停用/迁移/cutover/部署/隔离冒烟/探针/补跑 | 人工执行并按 TASK Log/Verification 记录镜像 digest、SQL/迁移输出、cutover 只读/apply/复核报告与 ambiguous 检查（无 DSN/凭据）、隔离冒烟/外部副作用暂停证据或回滚判定点、节点/探针证据；真实外发后回滚记录对账；不能仅凭代码单测宣称完成 |
| 平台外部 | DBA 修复 PostgreSQL crash recovery 根因；管理员配置推送参数 | 依赖方给出证据；本需求不伪造外部验证结论 |

## 5. 风险与依赖

| 风险ID | 描述 | 影响 | 缓解 |
|---|---|---|---|
| RISK-01 | `b353a13e` worker 失联日志已不可得，根因无法事后确认 | 只能通过 TASK-003 代码复查与 TASK-002 可观测性加固降低黑盒 | 记录无法确认边界，不伪造结论 |
| RISK-02 | 生产从 0067 直接升级到 0070（经 0068/0069）跨多个版本且 0070 不可逆 | 迁移失败/发布回归/历史数据 | TASK-005 维护窗口停写排空、完整备份与恢复点校验、旧定时任务盘点停用保留历史、迁移后验证历史可查；回滚走数据库备份恢复 + 旧镜像 |
| RISK-03 | PostgreSQL 持续不可用超过短恢复预算/租约窗口 | 终态仍由 Reaper 写 `RUN_ABANDONED`；本地槽释放后 PG 准入额度需等 Reaper 释放 | TASK-006 有限快速恢复严格限次数/总时间，失败立即释放本地槽交 Reaper；不同用户有额度可执行，达上限的同一用户/租户在 Reaper 前仍可能 `RUN_CAPACITY_EXCEEDED`（已文档化边界）；DBA 侧修复根因 |
| RISK-06 | 若采用执行槽内持续重试/异步后台结算，或误承诺释放 PG 准入额度 | 正常用户新执行延迟、执行槽/准入占用、新生命周期复杂度/错误承诺 | TASK-006 明确否决持续重试与异步结算；清晰区分本地槽与 PG 准入额度，不承诺 Reaper 前释放用户/租户额度 |
| RISK-07 | `renew_execution` 行锁等待跨越租约后错误续租（BTR-02） | 旧执行器在过期后继续续租并写终态，快速重试放大风险 | TASK-007 锁后 PG 实际时间重判、单次往返、真实行锁等待跨租约/期限回归测试（B-01 指定顺序）；B-02 覆盖加锁前 owner/epoch 切换与锁内租约自然过期 |
| RISK-08 | 心跳退出后业务执行未停止/重复终态结算（BTR-15/16/19） | 槽释放后旧业务仍运行、成功被改写成失败或多重结算；正常 WAITING/完成与心跳未续租竞态被误判为失权 | TASK-006 定义六种退出处理（含正常挂起主动交还）、心跳覆盖 continuation 准备、最多一个终态意图与共享预算；并发心跳 False 在完成/挂起清除 lease 后按主动交还处理，不取消/不重分类/不额外结算 |
| RISK-09 | 生产冒烟启动真实投递/定时触发产生外部副作用；cutover 仅检查单租户、只看退出码或报告含凭据（BTR-20/24） | 重复外发/漏切换/凭据泄露 | TASK-005 强制隔离冒烟或启动真实投递服务前回滚判定点；完整重复 `--tenant` 清单、检查 `ambiguous`、apply 后只读复核、报告脱敏；真实外发后回滚先对账 |
| RISK-10 | 有限恢复或正常路径保护引入额外查询/延迟或预算未实测（BTR-06） | 正常执行性能退化或故障恢复超出承诺窗口 | TASK-006/007 以正常路径 SQL/Redis 调用计数与延迟基线为门禁；记录恢复总预算实测上界（首次尝试+唯一重试+连接池/DB/锁等待+必要取消清理） |
| RISK-04 | `wecom-poc-push` 旧版本/配置不在仓库内 | 需管理员操作，不能由代码自动修复 | TASK-004 验收清单明确制品退役/升级与配置补齐 |
| RISK-05 | 并发/锁精简若不慎改变锁序引入死锁 | 发布回归 | TASK-007 限定保持 Conversation→Run→Continuation 锁序，静态/集成测试覆盖；必要时保留 continuation 锁 |

## 6. 需求追溯矩阵

| FEAT | TASK | 关键验证 |
|---|---|---|
| FEAT-01 沙箱僵尸修复 | TASK-001 | 真实 bwrap 正常/超时/取消 zombie=0；`start_failed` 回归 |
| FEAT-02 失败证据补齐 | TASK-002 | Worker 失败证据/崩溃回收事件测试 |
| FEAT-03 既有修复复查 | TASK-003 | 4096/workspace platforms/blocked 展示/租约既有测试与复查结论 |
| FEAT-04 Skill 信封/配置 | TASK-004 | outcome parser/worker outcome 测试；运营验证 |
| FEAT-05 生产对齐发布 | TASK-005 | 维护窗口公告/停写排空/备份/旧任务盘点停用、0067→0070 迁移、完整租户范围 cutover（ambiguous/只读复核/无凭据）、隔离冒烟无外部副作用或回滚判定点、镜像 digest、节点 zombie/线程、session-manager 探针、补跑记录、真实外发后对账 |
| FEAT-06 DB 瞬时故障快速恢复 | TASK-006（depends TASK-007） | 终态最多一次快速重试成功/失败快速释放槽、心跳短暂恢复/无重试风暴、正常路径零新增 IO 与调用计数/延迟门禁、恢复预算实测上界、新用户执行延迟与槽释放速度、WAITING/已提交与心跳 False 竞态、退出语义与唯一结算、E-02 前置条件 |
| FEAT-07 终态 SQL fencing/时钟/精简 | TASK-007 | 真实 PG lease 过期/CAS 落败/时钟/锁查询回归、B-01 真实锁等待顺序、B-02 锁前切换与锁内自然过期 |
