# Agent Run Effectiveness 需求代码复核

2026-12-23 · 对照 `07753120` / `27db8d02`（含 `758e02b2`）· 关联 [PRD](agent-run-effectiveness.prd.md) · [本地复现基线](agent-run-effectiveness.baseline.md)

## 范围与结论

本轮只做代码与本地基线复核，不修改业务代码。结论分三类：**确认真问题**（需在本需求修复或验证）、**部分真实/已有修复**（剩余边界需保留或另确认）、**非当前代码缺陷**（产品规则、模型行为或待生产样本验证）。业务 Skill 整改（原 S01–S03）移出本需求，由 [8 个业务 Skill 整改计划](../../../../docs/规划/20-生产业务Skill整改计划.md) 独立处理；系统 Skill（C01–C04）保留在本需求一起修复。

## A. 平台执行有效性

| ID | 判定 | 代码/基线证据 | 处置建议 |
|---|---|---|---|
| A01 | 部分真实 | `packages/agent-core/src/muad_agent_core/tools/pipeline.py::schema_problem` 能给出字段与合法范围（`limit must be >= 1` 等），本地基线未发现“有效样例被误拒”；错误文本与工具描述都不带合法示例 | 保留严格校验，补最小合法示例/当前范围到模型可见错误或描述；不按历史错误放宽 schema |
| A02 | 确认真问题 | `apps/agent-runtime/src/muad_agent_runtime/application/draft_tools.py::_optional_int` 与 `write`/`submit`：只传 `draft_id` 且省略 `expected_revision` 时 `resolved is None`，报 `expected_revision must be a positive integer`；`expected_revision=0` 已由 `_INT` schema 报 `SCHEMA_INVALID`（基线 A02） | 区分为“缺失，需显式 expected_revision 或改用 key 默认当前 revision”与“非法值”；不改 CAS 语义 |
| A03 | 部分真实/旧门禁已修 | 旧“未解决失败连坐无关 effectful 工具”已由 `runner.py::_dispatch_gate` 收窄，`test_unresolved_failure_no_longer_blocks_another_effectful_tool` 锁定（提交 `895a761c`）。现行缺失契约经 `skill_invocation_guard.py`/`skill_tools.py::_guard_invocation` 返回 `SKILL_INVOCATION_INVALID`，detail 有 `reason`/`repair`；但 `packages/agent-core/src/muad_agent_core/failures.py::failure_hint` 未按 `CONTRACT_MISSING`/`REIMPORT_SKILL` 特判，最终提示仍偏“修正输入”且无 `action_owner=ADMIN` | 修复 `SKILL_INVOCATION_INVALID` 的提示/责任归属（包/契约问题 vs 可修正入参）；保持现有安全门禁，不恢复全局 effectful 阻断 |
| A04 | 非当前代码缺陷 | `packages/agent-core/src/muad_agent_core/agent/failure.py::_review_progress` 已使用 `ReviewState(last, best)` + findings digest，同摘要第二次 `force_no_progress=True`；`termination.py` 支持检查点恢复。该旧停止逻辑已由归档 `agent-run-efficiency` TASK-003 修复 | 保留回归；剩余是真实任务中自动修复效果、错误定位/版本跨轮保留的验收，不作为新代码缺陷重复实现 |
| A05 | 真实运行风险，非确定性平台缺陷 | 代码没有同参数工具读取短路（归档需求明确 Non-goal），`context_builder`/分页/提示只能减少上下文丢失；生产 `ad178d17`/`63a9f076` 曾出现大量模型循环，当前无法靠单点平台分支消除 | 先统计内容/版本变化、轮询/重复探测与无效逐行编辑；用提示词/工具描述/引导效果做真实模型 A/B，不新增硬阻断猜测 |
| A06 | 真实行为缺口，属产品规则变更 | `packages/agent-core/src/muad_agent_core/agent/runner.py::_prepare_context`/`_route_after_model`/`_finalize`：达到 `max_turns` 直接 `BUDGET_EXCEEDED`，不执行末轮工具、不追加总结模型调用；基线 A06 与 `test_max_turns_budget_finalizes_without_extra_model_call` 复现/锁定空 `final_text` | 需产品确认是否预留预算做确定性汇总或允许总结回合；明确不得伪报完成、保留未执行调用与继续入口 |
| A07 | 当前代码已有区分，未证实缺陷 | `run_deadline.py::_close_waits` + `human_input_resolution.py` 写 `HUMAN_INPUT_RESOLVED outcome=EXPIRED`；`run_service._human_input_closed_outcome` 区分 `EXPIRED/ANSWERED/CANCELLED`，网关按 reason 渲染不同文案；Worker `human_timeouts.py` 有 `HUMAN_INTERACTION_EXPIRED`/`HUMAN_TIMEOUT`；权限缺口走 `PLATFORM_SESSION_REQUIRED` 等独立错误 | 用 `97a611f0` 生产导出/日志核对提问送达、过期提示、迟到回答与恢复；先补证据，不先改等待期限/计费 |
| A08 | 部分真实 | 导出侧 `execution_export_service.py::export_filename_status` 保留 `partial` 有意命名并有测试；`execution_export_view.py` 已提供模型 scope、压缩统计、冻结预算（P-22 大部分已改善）。剩余真实小缺口：`platform_settings_catalog.py` 的 `NEW_RUN` 与 zh-CN `settings.appliesTo.new_run` 仍写“新会话生效”；`AgentDetailSideSheet.tsx` 只展示 model/instructions，不展示 `runtime_config`/覆盖来源；12 个 partial 需生产导出复核 | 修正 zh 文案为“新运行/新 Run 生效”，评估 Agent 详情只读展示有效预算/覆盖来源（配置编辑单列）；保留 `partial` 不改名 |
| A09 | 确认真问题 | Runtime `apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py` 与 Worker 共用的 `packages/agent-core/src/muad_agent_core/tools/attachments.py` 各有一套 `read_attachment`/`view_image`：描述、图片误读文本/异常、DOCX/PDF 抽取、`limit` 直达 handler 行为均漂移（基线 A09 表） | 按 PRD 收敛到共享 tools 实现与单一窄端口；保留 Runtime 文档抽取/实例缓存与 Worker 存储解析，差异清单先评审 |
| A10 | 确认真问题（A/B 复现） | `packages/skill-sdk/src/muad_skill_sdk/skill_resources.py` `RESOURCE_PAGE_LINES = 200`；`draft_tools.py::read` 默认取该值并按 `RESOURCE_PAGE_BYTES` 截断，281 行文件拆成 200+81 页；E2 轻压力工具 7→11、input 244,650→348,551 | 按内容规模/有效上下文预算选择默认分页与续读策略；保留超长文件分页、offset/limit/truncated/total_lines/revision/read_hint 边界 |
| A11 | 确认真问题（行为扩展，产品确认） | `packages/agent-core/src/muad_agent_core/context/layers.py::compact_plan_layered`：`should_summarize = plan.earlier_records != 0 or older_tokens > budget_tokens`，材料包含历史，不区分当前 Run 零工具/无新增材料；E7 复现 1 次 summary + 15 degraded groups、约 8.9 万 input tokens | 对零工具且无新增工具材料的长会话跳过/收紧无收益摘要，保留完整历史可按需读取与普通长会话摘要；按 OQ-06 确认门槛，不改默认预算冒充优化 |
| A12 | 真实模型行为风险，非确定性缺陷 | 取消/中断的未配对工具调用会由 `context_builder.py::_terminal_tool_fact` 合成“用户已停止，未再次明确要求不得自动恢复全量执行”；但完成后追问没有对应护栏，`execute(target=workspace)` 描述允许工作区命令，L2d A/B 出现 2 次 HTTP 探测（工具 1→3、tokens 31,932→70,294） | 优先在提示/上下文/工具描述加解释类回合护栏并保留明确继续能力；用多样本 A/B + 工具事件观测验收，不全局禁 workspace/execute |

## B. 输出与共享存储

| ID | 判定 | 代码/基线证据 | 处置建议 |
|---|---|---|---|
| I01 | 真实测量缺口（非正确性缺陷） | `output_service.py` 负责 precheck/stage/publish/commit，`skill_tools._register_outputs` 顺序登记；没有生成→扫描→信任→预查重→暂存→发布→提交分段指标/排队统计；现有性能测试仅本地函数片段 | 先建 I01 分段基线（Runtime/Worker 分开、逻辑读/网络/缓存/实际哈希字节分开），再据此优化，不加无依据指标/上限 |
| I02 | 确认真问题 | `contracts.py::collect_outputs` 调 `checksum_file` 完整哈希；`output_service.py::_stage_output_file` 再经 `stage_stream` → `immutable.copy_stream_to_temp` 完整读盘并重算 SHA-256；本地基线 16 MiB 合计 2.0× 哈希。现有 `test_16mib_streaming_registration...` 只统计 stage 侧一次哈希，未覆盖 collect 侧 | 只有同时证明内容一致、收集后同大小改写仍拒绝、重复命中无新复制时合并为单遍；否则保留双检并记录限制/指标 |
| I03 | 真实优化机会，非正确性缺陷 | `immutable.py::copy_stream_to_temp` 采用 1 MiB Python 分块循环；基线 16 MiB 本机 `shutil.copyfile` 更快，macOS `os.sendfile` 文件→文件不支持、无 `os.copy_file_range`；还需保持 checksum/no-follow/跨卷/不可变语义 | 记录跨平台与跨卷净收益；无证据不改复制实现，禁止硬链接可写源或移动用户文件 |
| I04 | 真实并发/观测风险，未证实已竞争 | `_register_outputs` 单 Run 内顺序登记；`asyncio.to_thread` 使用默认事件循环线程池，没有 artifact 级并发上限、排队/背压指标；暂存阶段不持有 DB 连接 | 按 I04 做多 Run/Worker/慢盘/大小文件混合实测；仅实测争抢才加可配置限流/背压，不在排队/搬运期间持锁占连接 |
| I05 | 确认真问题 | `sandboxed.py::_publish_offline` 对 `output.path.read_bytes()` 整文件读入后 `write_bytes_at`；基线 16 MiB 峰值 1.0× 文件大小；影响非 `.py` 离线发布/审查报告等路径 | 改为有界流式复制，保持隔离、no-follow、配额、取消清理；正式 Python 不增加额外复制 |
| I06 | 确认真问题 | `output_service.py::_prepare_append_row` 用 `resolve(...).read_bytes()` 读旧全文，再拼 `existing + content` 后 `stage_bytes`；基线 16 MiB 峰值 2.0×；其他 bytes/归档/媒体入口需分别测 | 评估流式拼接/分段不可变版本方案，保持版本 CAS、旧版下载、重试复用、批量顺序和错误语义 |
| I07 | 行为事实/评估项，非已证实缺陷 | `WorkspaceLayout` 保留同 tenant/user/agent 共享 `data/`，`workspace_maintenance.py` 按 `data_ttl_seconds` 清理，`scan_workspace_usage` 单树扫描；共享/用户凭据按既有解析口径；没有证据表明 TTL 未生效或需迁移 | 按 PRD 只量化共享单树扫描、租约往返、并发覆盖与凭据可见性；不改共享策略/TTL/凭据范围 |

## C. 系统 Skill（保留在本需求）

| ID | 判定 | 代码/基线证据 | 处置建议 |
|---|---|---|---|
| C01 | 确认真问题 | `skills/self-skill-creator/SKILL.md` Step 5/6 只写“stderr + 非 0/成功 stdout”；`references/session-manager.md` 和 `skills/_templates/business-skill-python/scripts/run.py` 虽有 `{"ok":false,"error":{code,message,retryable}}` 示例，主流程/自检清单未要求；基线 C01 显示 `{"ok": false}` 无 `error/code` 时 Runtime `_failure_envelope` 取不到码 | 统一 Creator 主流程、参考资料、自检清单与模板的错误信封示例，覆盖参数/鉴权/业务失败；明确 `invocation_contract`、模板与结果.query |
| C02 | 确认真问题 | `skills/self-skill-review/scripts/check.py::_check_fail_loud` 只检查 except 内 `print` 到 stdout 与 `exit(0)`，不检查 stderr JSON 是否有可解析 `error.code`；基线 C02 对 `rules.md` 正例 `{"ok":false}` 运行 exit 0、无 SS-R009；`outcome._failure_envelope` 要求 `error` 对象或 `code` | 更新 SS-R009/规则与测试，检查最后一条 stderr JSON 的 `ok=false + error{code,message,retryable}`；给文件/行/原因/修复动作，保留合法包装与受信 profile 边界 |
| C03 | 确认真问题（对齐项） | 模板 `business-skill-python/SKILL.md` 已描述结构化错误信封，模板 `scripts/run.py` 已输出 `code/message/retryable`；Creator 主 `SKILL.md` 未同步；`skill_validator.py` 强制 `invocation_contract`/可选 `result_contract`，`outcome.skill_result_outcome` 只取最后 stderr JSON 的信封；Review/导入/Runtime/Worker 示例不一致 | 用同一组脱敏示例贯通创建/Review/导入/隔离草稿执行，区分 `invocation_contract`、`result_contract` 与通用失败信封；不执行生产包、不复制生产凭据 |
| C04 | 确认真问题 | 已发布 ZIP 与工作树不一致：`self-skill-creator.zip` 的 `SKILL.md`、`references/http-headers.md`、`references/skill-manifest.md`、`references/skill-output-dir.md` 与目录不同；`self-skill-review.zip` 的 `SKILL.md`、`references/rules.md`、`scripts/check.py` 不同；两者 manifest 同为 0.1.7。`skills/package.sh` 已支持确定性重打包 | 修复源码后分别升版，用 `skills/package.sh self-skill-creator self-skill-review` 重建并核对字节摘要；不重打/发布 `self-skill-upload` 与业务包 |

## D. Runtime 长程 IO（FEAT-15～22）

| 功能 | 判定 | 代码证据 | 处置建议 |
|---|---|---|---|
| FEAT-15 | 确认真问题 | `skill_tools.py::execute_skill` 对 SYNC 直接 `await _execute`；`ExecutionSupervisor` 槽跟 Run 片段绑定，`run_service._finish_segment` 仅在终态或 `WAITING_TOOL/WAITING_INPUT` 结束释放；同步 Skill 执行期间一直占槽 | 保留 FEAT-15 等待释槽/同轮续跑目标，注意 `_TRUST_REGISTRY` 跨 Pod 重建 |
| FEAT-16 | 确认真问题 | `SkillArtifactCache._prepare` 只解包 ZIP/写 READY，未做 pyc 预编译；`sandboxed.py`/`runner.py` 每次 `create_subprocess_exec` 启动新解释器；可加只读启动优化 | 保留预编译/缓存安全验收，不引入跨租户进程池；量化 1C/2Gi 启动峰值 |
| FEAT-17/18 | 部分真实/部分已有修复 | 普通输出登记已由归档需求改为 `save_registered_file` + `stage_stream` 有界流式；仍存在 I02 双读哈希、I05 `_publish_offline` 与 I06 append 整文件 `read_bytes`、I04 无显式线程池/背压；无额外整文件内存结论已按 v0.5 修正 | 以 I01–I07 为主验收，FEAT-17/18 只补长 IO 特定流式/拷贝/字节测量要求，不重复计数 |
| FEAT-19 | 部分真实/已有批处理 | 已有 `CancelProbeCoordinator` 把同进程 PG 兜底合并为 `IN (...)` 查询；但 `_CancelProbe` 仍每 Run 250ms 查 Redis hint，`_renew_lease_loop` 仍每 Run 独立续租；Worker `_heartbeat` 仍每任务 2s hint + PG 续租 | 只优化剩余 Redis hint/续租/Worker 心跳批量化，保持逐执行 owner/epoch/lease/deadline 权威判定与 Redis 故障回退 |
| FEAT-20 | 现有路径已存在/验证项 | `skill_tools._submit_background` 走 Worker Task/DETACH，`WAITING_TOOL/WAITING_EXTERNAL` 路径已有；Worker 有 `TaskSlotSupervisor` 与 `worker_execution_concurrency` 配置 | 不新增第二套任务框架；验证共享优化/SYNC vs ASYNC 语义边界，Worker 容量另立结论 |
| FEAT-21 | 真实观测/基线缺口 | 仓库没有 Runtime 长 IO Skill 容量 harness/profile；`tests/...capacity` 主要是 WebChat/Gateway 容量测试；Phase A 原始采样未入库（PRD §2.3 已标注背景参照） | 先按 FEAT-21 重建可复跑 1C/2Gi 混合 profile 与分段指标，再定目标 N/SLO |
| FEAT-22 | 非缺陷/回归约束 | 现有沙箱/egress/offline JS 隔离、不可变 artifact、trust/path 校验均有实现与测试；本次无证据表明现有安全约束失效 | 作为所有改动的回归门禁，尤其释槽后跨 Pod 输出信任与流式失败降级 |

## 结论

1. **真实且应在本需求处理的代码问题**：A02、A08（zh 文案与 runtime_config 可见性小缺口）、A09、A10、A11、A12（模型护栏需验证）、I01–I06（按各自边界）、C01–C04、FEAT-15/16/19（残余部分）/21。
2. **旧问题已修复或非缺陷，避免重复实现**：A03 的全局 effectful 连坐已修（残余仅提示/owner 分类）、A04 已由归档 TASK-003 修复、A06 是既有有意行为需产品确认、A07 已有独立状态/文案但缺生产轨迹、A08 `partial` 保留、I03/I04/I07 是优化/评估项，FEAT-17/18/20/22 以 I 项和回归约束为准。
3. **范围调整**：业务 Skill S01–S03 不在本需求处理，统一由 [8 个业务 Skill 整改计划](../../../../docs/规划/20-生产业务Skill整改计划.md) 独立跟进；self-skill C01–C04 保留在本需求中一起修复。
