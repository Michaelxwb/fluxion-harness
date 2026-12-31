---
{
  "description": "Skill 产物、缓存与子进程",
  "next_rule": 23
}
---

# harness-skill

## Rules

- [RULE-skill-001] Artifact Store 为 **RWX PVC**（硬事实是 `accessModes: ReadWriteMany`，`deploy/k8s/base/pvc-artifacts.yaml`；是否落在 NFS 由部署侧 StorageClass 决定，清单里 `storageClassName` 并未固定；V1 不建 MinIO/S3）；数据库只保存相对 `storage_key`；Runtime/Worker 使用 emptyDir 本地缓存并在校验 checksum 后原子切换 READY；禁止直接从 NFS 目录执行 Python Skill；同一 checksum 并发首次加载必须 singleflight（**限每进程内**：跨 Pod 的正确性由 `os.replace` 幂等与 DB CAS 承载，不得当作跨进程互斥）；Artifact 写入不可变（**目标不存在才发布**：临时文件 + `os.link`，同 `storage_key` 二次写入抛 `FileExistsError`）；导入 DB 事务失败同步删除已写文件，进程级孤儿由 `cleanup-skill-orphans` CLI 宽限期扫描清理（宽限期保护进行中事务）。

- [RULE-001] 技能目录按 `MAX_CATALOG_ENTRIES`/`MAX_CATALOG_BYTES` 取前缀，超限整条丢弃并停止；确实丢弃时必须留 warning 与目录截断指标，并在目录尾部追加 `CATALOG_TRUNCATED_NOTE`；未丢弃时不得出现该提示。

- [RULE-002] 非 Skill 产物必须使用 `skills/` 之外的前缀（导出用 `exports/{tenant}/{export_id}/...`，工具大结果用 `tools/{tenant}/{run_id}/{artifact_id}/result.bin`，Skill 输出登记使用 `outbound/`）；孤儿清理只扫 `skills/**` 与 `outbound/**`，禁止复用 `skills/` 前缀；`outbound/**` 清理只在独立低频率 leader-only 维护节拍中单轮有界扫描（文件数/时间预算与游标），批量查询 Artifact 行（禁止逐文件查询），仅对疑似孤儿按 `(tenant_id, storage_key)` 持 advisory lock 并二次核实无行后删除；锁忙、数据库查询失败或提交状态无法确认时跳过，不得删除在途登记文件，不得新增表/配置/连接池。

- [RULE-003] `NfsArtifactStore.resolve` 必须校验解析路径落在 `root` 内且不等于 `root`，否则抛 `ValueError(invalid storage_key)`；禁止用 `root / storage_key` 直接拼接。

- [RULE-004] 可执行 Skill 必须在 SKILL.md frontmatter 声明 invocation_contract（version、invocation=argv|stdin、参数 schema）；定时任务新 Draft 和对话直接调用（含 ASYNC）都必须声明并校验；契约随不可变 artifact 版本冻结，导入链路必须保留；缺失或非法时不得进入可执行目录或调度。纯指令/MCP-only Skill 不执行，不需要契约。

- [RULE-005] 对话直接调用 Skill 时，必须在启动子进程或提交异步操作前按同一通道/参数 schema 校验；失败返回 SKILL_INVOCATION_INVALID（retryable=true）且不启动执行；load_skill.manifest 返回 entrypoint 与 invocation_contract；可执行 Skill 无契约或契约非法时一律失败，不再保持无契约行为。不存在辅助脚本绕过入口。

- [RULE-006] 可执行 Skill 的结果契约绑定不可变 artifact 及确定的默认入口，在导入时校验并随执行冻结。共享执行器独立记录真实退出事实、执行判定与业务结论。仅当受信 profile 允许且本次结果通过校验，才能将非零退出判为已完成的业务结果。宿主停止事实优先，结果声明不授予工具权限或重试安全性。

- [RULE-007] 模型侧执行入口只声明目标对应的受支持能力与参数。正式 Skill 通过冻结的默认入口执行，草稿通过受权的独立试跑能力执行。未在冻结集合中生效的 Skill 须以可解释的错误反馈指引发现可用能力。`execute_skill` / `run_skill_script` 不是可执行别名，`target=skill` 不接受 `script`。

- [RULE-008] Agent 根据用户指定的类型、数据性质和用途准备产物，按类型核验成品及其覆盖范围。仅有截断预览时不得推断缺失内容。程序产物通过既有工作区或产物入口登记，沿用其归属和不可变版本。

- [RULE-009] 模型唯一执行入口是 execute(target=...)；删除 ToolRegistry 兼容命名空间与 execute_skill/run_skill_script/workspace_shell/skill_draft_shell 隐藏别名；能力声明与注册在装配期校验，提示词承诺不得无工具。仅启用安全只读输入的交互式普通工作区允许 attachment_ids。宿主逐次校验当前会话入站原件归属，按序只读挂载并回收。批准绑定完整带件参数。

- [RULE-010] read_attachment/view_image 由共享工具实现；文本/图片读取按 tenant + task execution 限定；跨 Task/租户 404；非文本明确不支持；不得用租户级引用端点替代 owner scope。

- [RULE-011] 生效版本在导入或审批时验证调用契约。存量版本发版前重验并记录版本校验结果，目录和执行材料只读取通过验证的版本，修复时按不可变制品流程导入新版本。

- [RULE-012] Skill 过程状态、缓存、原始响应和临时文件不得写入 SKILL_OUTPUT_DIR；输出目录只放本次交付物。导出 Skill 包必须读取原始 artifact/草稿 archive 字节，禁止经文本读取或模型转写。

- [RULE-013] 执行记录和用量数据导出须分别通过正式 ADMIN Skill、指定用户范围、当前 Agent 绑定和显式用户授权，按冻结能力独立开放。管理端导入和范围修改须拒绝无效配置。存量全员配置不得自动转换，管理员可核对并撤销已有授权。

- [RULE-014] Skill 输出与草稿路径必须从受信 workspace 根逐级校验，拒绝任何 symlink 组件；输出登记复用已校验路径，不重新解析根；草稿读写/导出必须使用不跟随 symlink 的安全打开。

- [RULE-015] Skill 内容读取必须有界：SKILL.md 有硬上限与告警线；load_skill 返回有界资源索引；read_skill_resource 与 `skill_draft read` 文本文件按行分页（共用 `muad_skill_sdk.skill_resources` 行分页语义，越界 `offset_line` 返回空页且 `truncated=false`）；search_skill_resource 只做字面量搜索；二进制资源不得按文本读取；外置工具结果 `reference_payload` 保持 artifact 四键并附确定性的 `read_attachment(artifact_id, offset, limit)` 续读提示（写入侧与重建侧共用同一实现）。

- [RULE-016] 各 Skill 沙箱入口使用部署侧 SharedSettings 提供的临时空间上限，编译实际命令时使用该生效值。

- [RULE-017] 只有识别到沙箱进程未启动（父进程 spawn 失败，或 bwrap 在创建/派生命令前的 fork/clone/namespace 失败；bwrap 按 stderr 前缀识别，子进程可伪造，产品接受该风险）才可以记 execution_started=False；bwrap 的其他退出、stderr 和退出码不能单独证明脚本未执行。其余启动失败保持未知并沿用既有副作用和重试约束。

- [RULE-018] 登记共享工作区输出时，宿主基于可信执行归属、当前尝试和有效租约定位相对输出文件，经受控读取发布为独立不可变版本；只有版本提交后才产生可下载引用。续接使用同一次尝试的目录和已登记版本。任务交付和交付列表只读取各产物所有者当前尝试的交付产物。

- [RULE-019] Skill 输出流超限（stdout/stderr 合并口径）、输出目录限额与路径/符号链接安全拒绝必须分别识别且目录安全拒绝优先。结果契约必须区分已验证通过、已验证失败、因输出截断无法验证；截断无法验证时可准确归因输出流超限，但不得视为契约通过，要求显式结果契约时保守不可登记/不可补救。仅当正常退出且输出完整，或输出流超限但可信完成事实（进程未被宿主强制终止、正常退出成功）证明输出目录文件完整、契约已验证通过或无显式契约且无目录/路径错误时，才可将输出登记为正常交付物并作为失败补救证据；进程被强制终止/完整性无法证明、目录限额、路径违规或契约失败时不得登记或补救，不解析业务文件猜测完整性；强制终止留下的不完整文件不得经受控 workspace 路径重新登记绕过资格判定。输出边界失败解除 pending 必须满足产物完整性可证明、必需产物集合非空且全部必需产物登记成功、交付已确认且全部对应不可变版本匹配（重复交付去重）；关联判定优先于同工具无关成功，登记失败/新失败替换/缺证据保守保留，失败产物引用与已确认交付集合随现有序列化、Checkpoint 与事件重放保留，并保留安全 gate/未验证写等技术证据。导出 Run 汇总仅统计 Run 执行期模型调用（BACKGROUND 仅表示资源调度类别不得单独判定 POST_RUN），保留后置调用明细与分类限制，成功 Run 的 failure_evidence 不虚构 decisive_failure。

- [RULE-020] 正式 JavaScript 入口必须在宿主强制隔离的环境执行，子进程继承断网边界，不得获得平台会话、出口通道或共享工作区数据。无法保障隔离时拒绝执行。✅ 在隔离目录生成并登记本次产物。❌ 关闭计量后共享宿主网络。

- [RULE-021] 正式 Python Skill 保留现有 `<tenant>/<user>/<agent>/data` 共享（同 Agent 所有正式 Skill、会话与定时任务共享，跨 Agent 隔离）；草稿 `draft-tests/<draft_id>/data`、`skill-drafts/`、`.draft-activity` 原位隔离；workspace shell、正式 Python Skill 与宿主工具不得暴露 `skill-drafts`/`draft-tests`（拒绝前缀及 canonical symlink 解析目标），同时共享 `data/` 保持可访问；正式 JavaScript/offline 入口保持断网隔离且不挂共享工作区数据（RULE-020）；共享业务数据可跨 Skill 读写，Skill 自身缓存/临时状态建议独立子目录，文件完整写用同目录临时文件+`os.replace`，并发读改写按需版本检查/互斥，平台不按 Skill 限制目录/不加分布式锁；`outputs/` 与 `deliverables/` 按执行隔离不变。

- [RULE-022] Skill 包导入、草稿 review/submit 的失败原因不得包含“命中密钥扫描”，也不得因 Skill 自带业务配置/密钥拒绝合法包；其余稳定失败原因（缺 SKILL.md、非法路径、不支持的文件类型、嵌套压缩包、大小或文件数、manifest 不合法等）继续显式返回并可定位。

## Conventions

- **分别授权执行记录导出和用量数据导出**（RULE-013）
  - ✅ 对每个导出 Skill 分别核对管理员来源、指定用户范围、Agent 绑定和用户授权。修正存量全员配置前允许核对和撤销旧授权。
  - ❌ 依据全员可见性开放导出，或用执行记录导出授权代替用量数据导出授权。

- **工作区附件输入**（RULE-009）　✅ 同会话历史原件复核后供本次脚本使用。❌ 将整个制品卷、其他会话文件或压缩包提供给命令。

- **区分进程退出与业务结论**（RULE-006）：✅ 审查入口的非零退出按调用失败记录，草稿版本匹配的有效报告随调用结果交给 Agent；❌ 按发布包白名单把审查工具的非零退出改判为执行完成。

**Skill 包、目录与发现**：

- **SKILL.md 里进目录的字段必须单行且有界**：`name` / `description` / `platform_label` 会被逐字插进系统提示目录行，多行等于让上传者往受保护前缀里写段落。长度按 UTF-8 字节、边界严格大于；具体边界由 `MAX_*` 常量定义（`muad_skill_sdk.skill_package._catalog_field`，导入与加载共用）。✅ `_catalog_field(description, "description", MAX_DESCRIPTION_BYTES)`；❌ 只判非空。机检：`tests/agent_core/test_skill_package.py`。
- **包根定位只有一处**：缓存按 ZIP 原样解包，`SKILL.md` 可能在 `<checksum>/<folder>/`；导入校验、Runtime 与 Agentic Worker 的 `load_skill` / `read_skill_resource` / 资源索引必须统一调用 `muad_skill_sdk.locate_package_root`，不得直接读 `<checksum>/SKILL.md`。✅ `locate_package_root(ready_dir)`；❌ `(ready_dir / "SKILL.md").read_text()`。机检：`tests/agent_worker/test_agentic_skill_package.py`、`tests/agent_runtime/test_skill_tools.py::test_wrapped_package_loads_from_runtime_cache`。
- **目录是索引，不是清单**：目录项只有 key/name/description（+ `platform_label`），正文只在 `load_skill` 后进上下文。`description` 是**路由条件**（`Use when` 正例 + `Don't use for` 反例），不是功能简介；反例缺失是误触发主因。❌ 目录里出现正文/checksum/storage_key。机检：`test_prompt_builder.py`。
- **目录有界，且丢了要说出来**：`DefaultPromptBuilder.build` 按 `MAX_CATALOG_ENTRIES` / `MAX_CATALOG_BYTES` 取前缀，**超限整条丢弃并停止**（不挑小的凑、不截半行），丢弃顺序即 `sort_order`。被丢弃的技能模型看不见 key，因此必须：① 投影点留痕（warning + 目录截断指标）；② 目录尾部补 `CATALOG_TRUNCATED_NOTE`，**只在真的丢了条目时出现**。✅ `bounded_catalog(skills) -> (kept, dropped)`；❌ 无上限或静默丢弃。
- **被预算挡在目录外的技能要有第二条发现路径**：`search_skills(query)` 在本次 Run 的全部生效技能上按 key/name/description 做空白切词 **AND** 子串匹配，返回与目录同一行格式的条目，结果用**同一个 `bounded_catalog`** 收口；不查库、不加端点。**省略/空 `query` 时列出同一预算内的全部技能**（用户问「我有哪些技能」时没有关键词可给）；参数非法时**返回** `COMMON_VALIDATION_ERROR` 错误体（可纠正），不得抛异常把 Run 判成确定性失败。✅ 命中数 + 条目 + 截断时才带 `truncated`/`hint`，`externalizable_result=False`；❌ 返回自由格式文本、结果无上限、用 OR 匹配、拒绝空查询。机检：`tests/agent_runtime/test_skill_tools.py`。
- **一个生效技能都没有时，技能工具一个都不注册**（`SkillToolSet.registry` 早返回）：key 从哪来？注册只会让模型猜 key、白跑一轮换回 `SKILL_NOT_EFFECTIVE`。机检：`test_skill_tools.py::test_skill_tools_are_not_registered_without_effective_skills`。
- **导入拒绝必须给出可定位的原因，不能只回 generic 文案**：`SKILL_PACKAGE_INVALID` 的 `data` 携带稳定 `reason`（缺 SKILL.md / 非法路径 / 不支持的文件类型 / 嵌套压缩包 / 超大小或文件数 / manifest 不合法）；Skill 自带业务配置/密钥不属于拒绝原因，并尽量带出 `path`、`limit`、`detail`；Console 在导入 Modal 内以常驻 Banner 展示本地化原因。✅ `{"reason":"FILE_TYPE_UNSUPPORTED","path":"run.sh"}` + 前端映射；❌ 只回「Skill 包结构或文件类型不合法」。机检：`tests/console_skill/test_import_api.py`、`tests/frontend/test_skill_module_contract.py`。
- **Skill 删除是软删除，且不得静默破坏已绑定 Agent**：仍有活跃 `AgentSkillBinding` 时返回 `SKILL_IN_USE`（带 key 与绑定数），要求先解绑；删除保留 `skill_artifact` 行与文件供审计/版本追溯，partial unique 允许同 key 重新导入。机检：`tests/console_skill/test_skill_delete.py`。

**产物写入与缓存**：

- **非 Skill 产物必须用 `skills/` 之外的前缀**：孤儿清理只扫 `skills/**`；审计导出用 `exports/{tenant_id}/{export_id}/...`，Runtime Tool 大结果用 `tools/{tenant_id}/{run_id}/{artifact_id}/result.bin`。新产物类型必须显式声明前缀，❌ 复用 `skills/`（会被 `cleanup_orphan_files` 回收）。
- **不可变写入只有一份实现**：`muad_artifact_store.publish_if_absent`（临时文件 + `os.link`：目标已存在即失败，原子判定交给内核）。`NfsArtifactStore.write`、Runtime `write_immutable`、网关入站附件落盘都走它；DB 失败即删文件不留孤儿。❌ 任何地方再抄一份「临时文件 + `os.replace`」（两个写者都能"成功"）。机检：`tests/test_artifact_store_immutable.py`、`tests/agent_runtime/test_artifact_round_budget.py`、`tests/gateway/test_inbound_attachment_store.py`。
- **定时 AGENT_TURN 与交互式执行共用产物读写与交付事实**：Skill 产物登记为 Task-owned `TOOL_RESULT` 并把 `artifact_id` 回投给模型（可读、不默认投递）；模型在 workspace 生成的交付物写入 `$SKILL_OUTPUT_DIR`，由宿主登记为 `OUTPUT`；成功终态统一由 `task_message_outbox` 投递所有 `OUTPUT`，不新增中途交付通道。workspace 路径只接受受信执行归属下的相对路径，禁止宿主路径和跨租户读取。机检：`tests/agent_worker/test_agentic_artifact_parity.py`。
- **任务 workspace 交付与 Skill 输出使用独立根，各自按 execution 和 attempt 定位**。workspace shell 的 `SKILL_OUTPUT_DIR` 指向交付目录，Agentic 的同步与异步 Skill 源文件登记为 `TOOL_RESULT`。Runtime 从可信根以 `origin` 区分来源，并按当前尝试维护不可变版本。✅ 续接共享当前尝试的交付目录，只展示和投递文件所有者当前尝试的 `OUTPUT`。❌ 重试扫描上一尝试的目录，或把异步 Skill 的中间文件计入交付。
- **singleflight 的作用域是「每进程」**：`SkillArtifactCache` 的锁是进程内 `asyncio.Lock` + 内存索引，对跨 Pod 并发首次加载没有互斥力；跨进程正确性依赖 `os.replace` 幂等与 DB CAS。✅ 依靠 READY 标记与 checksum 判等；❌ 假设内存索引跨副本去重。
  - **唯一未收敛处**：`SkillArtifactCache._prepare` 是目录级的「检查再替换」——共享同一 `SKILL_CACHE_ROOT` 时后到者会删掉别人正在读的目录。键是内容寻址（不会发错字节），但跨进程不安全；收敛方向要先定「cache root 是否允许跨进程共享」：允许就改成「存在即用、不存在才发布」。
- **`NfsArtifactStore.resolve` 必须做越界防护**：解析路径必须落在 `root` 内且不等于 `root`，否则 `ValueError("invalid storage_key")`。✅ 一律经 `resolve()`；❌ `root / storage_key` 直接拼（`../` 可越界）。

**执行与结果**：

- **Skill 工具没有服务端 input schema 时按自由 JSON 注册**：allowlist 里的 Skill 工具入参是任意 JSON，不能注册成 `additionalProperties:false`（会把模型参数挡成 `{}`）；MCP 工具仍按目录 schema 校验。✅ Skill 工具 `{"type":"object","additionalProperties":true}`；❌ 把未知 schema 当成禁止参数。
- **草稿测试必须使用真实草稿和独立持久测试数据**：源码在临时副本执行，只有合法源码变更按 revision CAS 回写；测试数据按受信租户、owner、草稿及其所属 Agent 隔离，跨工具调用和 Run 保留，与正式数据分离。测试数据不进入提交包，审批不迁移测试数据；源码修改、失败、超时或 CAS 冲突不隐式重置数据，显式重置只影响当前草稿。测试和删除必须跨实例互斥；测试访问接入 workspace 租约、用量、配额和 TTL，超配额仍可通过显式重置释放本草稿测试数据后重新校验配额。✅ 同一草稿分次调用真实 `start` / `status`，状态保留且草稿 revision 不因数据写入而变化；❌ 用 workspace 探针或另一份试玩脚本宣称原草稿验证通过。机检：`tests/acceptance/user_skill_sandbox/test_s_02.py`。

- **统一执行入口的键按 target 分组**：`execute(target=skill|draft|workspace)` 是模型的唯一执行入口，不存在 `execute_skill` / `run_skill_script` / `workspace_shell` / `skill_draft_shell` 可执行别名。每个 target 只接受自己那组键（skill：`skill_key`/`input`/`argv`/`completion_mode`/`timeout_sec`；workspace：`command`/`cwd`/`timeout_sec`/`platforms`；draft：`draft_id`/`command`/`cwd`/`timeout_sec`/`reset_data`），多带跨 target 的键必须显式拒绝，且报错要写出**多带的键与允许的键**——只说"参数不匹配"会让模型挨个换调用形状重试。✅ `execute(target=skill, …, timeout_sec=300)` 正常执行；❌ 静默忽略跨 target 的键，或给出没有键名的通用报错。
- **Skill 调用的超时只能收紧，ASYNC 不接受**：`timeout_sec` 缺省取本次 Run 冻结的策略预算，给了就与预算取小值（只能缩短）；ASYNC Skill 的执行时间由 Task deadline 管，带 `timeout_sec` 显式拒绝而不是忽略。✅ 同步 Skill 带更短超时按它掐断并回收整棵进程组；❌ 允许调用方把超时延长到 Run 预算之外，或对 ASYNC 静默丢弃该参数。
- **旧 CLI Skill 的业务参数由执行工具传递**：`execute(target=skill)` 接受独立的字符串数组 `argv`，按原顺序直接追加在受校验的脚本路径后，JSON `input` 仍仅进入 stdin。共用 `validate_skill_argv` 的类型、编码和容量校验，拒绝非法参数后再执行。工具描述解释如何从旧 SKILL.md 的命令提取参数，无需改写 Skill 为 JSON 入口。✅ 重复参数、含空格时间和布尔开关逐项传递；❌ 拼接 shell 命令、猜测 JSON→CLI 映射、把解释器参数交给模型选择。
- **argv 的值校验按声明类型归一，归一不回写执行入参**：argv 的每个 token 都只能是字符串，契约却可以声明 `integer`/`number`；不在校验前归一，这类选项在 argv 通道下无解（模型只能给字符串，字符串必然对不上类型声明，必然被反复打回直到无进展终止）。归一规则：`integer`/`number` 把十进制文本转成标量，`boolean` 只接受裸 flag，其余类型保持原字符串。归一**只用于校验**：执行时仍原样传递 token，子进程收到的命令行字节不变；`minimum`/`maximum`/`enum` 因此对 argv 通道真实生效。形状阶段（定时任务模板）允许模板值，不做归一等值校验。属性类型本身在导入期就要收口：`argv` 只接受 `string`/`integer`/`number`/`boolean`（缺省 `type` 视为不限定），`array`/`object`/`null`/多类型数组一律拒绝导入——命令行无法表达结构化值，放进契约只会让调用永远无法满足。✅ `--days 30` 命中 `type: integer`，`--days abc` 仍 `INVALID_VALUE`，shape 阶段接受 `--days {{days}}`，stdin 契约可声明 `array`；❌ 让声明 `integer` 的选项只能接受字符串（无解），把归一后的标量写回 argv，或允许 `argv` 契约声明结构化类型。机检：`tests/agent_core/test_agent_skill_invocation.py`、`tests/agent_runtime/test_skill_tools.py`。

- **解包与执行的逃逸防护**：zip 解包做 zip-slip 校验，越界成员按 `SKILL_ARTIFACT_UNAVAILABLE` 拒绝；脚本路径必须落在 READY 目录内，越界抛 `SkillExecutionError("script path escapes the skill package")`；子进程环境只透传 `PATH/HOME/LANG`（`packages/agent-core/src/muad_agent_core/skill/executor.py` 的 `ENV_ALLOWLIST`）。
- **Skill 子进程必须自成进程组，超时/取消回收整棵树**：`start_new_session=True` 启动，终止时给整个进程组发信号（`os.killpg`），不是只 `terminate()` 直接子进程。三个细节：组 id 直接用 `process.pid`（不要 `os.getpgid`，子进程被回收后查不到）；`_terminate` 不得按 `returncode` 早返回（孙进程仍持 stdout 管道时会让 worker 永久挂死）；终止后 `_drain_output` 有界等待。机检：`tests/agent_core/test_skill_executor.py::test_timeout_terminates_the_whole_process_group` 与 `::test_timeout_survives_a_child_that_exits_leaving_a_pipe_holder`。
- **Skill stdout 两种合法写法，整段优先**：先尝试把整个 stdout 解析为单个 JSON 对象（`json.dumps(payload, indent=2)` 这类多行缩进 JSON 的每一行都不是完整对象，只按行扫会判成无结果）；整段解析失败再回退到「从末尾往前找第一个 JSON 对象行」，跳过非 JSON 行。两条路径都只接受对象，不接受数组或标量；整段命中时不得再用逐行结果覆盖。只看最后一行会把「结果 + 日志」的常见形状判成无结果，`interpret_execution` 的兜底随即把整坨 stdout 当 `{"text": ...}`。机检：`test_parse_result_accepts_whole_document_and_single_line`、`test_result_json_survives_trailing_log_line`。

**工具结果外置（Runtime）**：

- **内容投递类工具不得按通用阈值外置**（`load_skill` / `read_skill_resource` / `search_skills` / `recall`）：这类返回就是给模型读的正文，换成 Artifact 预览等于废掉工具（事故：`load_skill` 返回被外置成极短预览且无报错）。工具以 `externalizable_result=False` 声明，Runtime 改按 `MAX_INLINE_RESULT_BYTES`（与 `MAX_RESOURCE_BYTES` 取齐）判定；超过内联上限仍外置，否则超大 SKILL.md 会打爆上下文——正文放 `SKILL.md`，大段规范放 `references/`。机检：`tests/agent_runtime/test_skill_tools.py`、`test_execution_audit.py`、`test_memory_tools.py`。
- **外置阈值与「回执裁剪」必须同源，唯一可配置来源是 contracts 的 `ToolResultSettings.persist_threshold_bytes`**：该叶子随平台设置快照冻进本次 Run；整轮预算与预览头尾由共享 `derive_tool_result_budget` 从冻结的 `history_budget_tokens`/阈值/代码常量派生，Runtime 与 Worker 共用同一实现，不再作为设置叶子下发。`tool_results.py` 明确不再定义第二套模块常量（`tests/test_configuration_convergence.py` 断言旧模块常量已移除）。executor 的外置判定与 `ArchiveToolSet` 的回执裁剪都读同一个冻结值。❌ 任一侧写死字节数、复活旧模块常量，或重新引入 `round_budget_bytes`/`preview_*_bytes` 配置。机检：`test_archive_tools.py::test_receipt_is_not_externalized_by_the_tool_result_wrapper`、`tests/agent_core/test_tool_result_budget.py`。
- **外置判定单元是「回合」而不是「单条调用」**：单条超阈值要外置，多条合计超整轮预算也要外置。执行顺序：**整批判定 → 批量落盘（失败整批回滚）→ 换成引用 → 逐条写审计行 / 发 `tool.completed`**；产物 id 必须赶在 `tool.completed` 之前定下（该事件进 canonical `TOOL_CALL` 行，历史重建靠它找回产物）。✅ `ToolCallRecorder.finish_round` 一次 `_select`+`_persist`+`_flush_audit`；❌ 单条返回时立即外置并上报。
- **外置结果的写入侧与重建侧必须共用 `reference_payload()`**：模型可见形态恒为 `{"artifact": {artifact_id, size, checksum, preview}}` 四键、不二次截断；canonical `TOOL_CALL` 行的 `artifact_id` **列**必须写入（重建读列，不读 `payload_json`）。❌ 重建侧自己拼 JSON，或只把 id 留在 payload（跨 Run 重建退化成 `[tool:名称]`）。
- **工具结果阈值一律按 UTF-8 字节判定，边界是「严格大于」**：`len(str)` 会把汉字算成 1；尺寸恰等于阈值不得触发（用 `>`）。单条外置、整轮预算、memory 注入预算同此口径；历史裁剪则按冻结的 `history_budget_tokens` 与保守 token 估算判定，预算内尽量保留、不得按条数或回合数截断。✅ `message_bytes`/`history_bytes` 按 `encode("utf-8")`；memory 注入按 UTF-8 字节判整块预算（`memory/memory_render.py` 的 `render_memory`）；`select_round_persists` 用 `size_bytes > persist_threshold_bytes` 判单条外置。❌ 字符数口径、`>= threshold`，或复活 `snip`/条数兜底。

## Avoid

- 违反上述任一规则的实现必须修复；与此 Spec 冲突的文档以本 Spec 与 `docs/` V1.4 为准。

## Applied Deltas

- {"source":"2026-11-18/spec-rule-promotion/spec-rule-promotion.md#TASK-001#DELTA-003","op":"add","rule":"RULE-001","payload_sha256":"0b6fd9c34651601c72166936f4ebcd20f239db25a3e16217b1971530d0f671a3","at":"2026-11-18T14:06:44.261Z"}

- {"source":"2026-11-18/spec-rule-promotion/spec-rule-promotion.md#TASK-001#DELTA-004","op":"add","rule":"RULE-002","payload_sha256":"9e706d1fbd1842dad69a605d1d1904f54c571fd5a2fc28b9c3037a6266fd16dc","at":"2026-11-18T14:06:44.261Z"}

- {"source":"2026-11-18/spec-rule-promotion/spec-rule-promotion.md#TASK-001#DELTA-005","op":"add","rule":"RULE-003","payload_sha256":"36cc951d588e314846b1cc5f21426ac786f18935f1a6ec46471da1d51a66a322","at":"2026-11-18T14:06:44.261Z"}

- {"source":"2026-11-20/scheduled-skill-invocation/scheduled-skill-invocation.md#TASK-001#DELTA-001","op":"add","rule":"RULE-004","payload_sha256":"6b4dcbe5db91886efd30ba011070d13461ca198c362761212e37c041e69b0aba","at":"2026-11-20T13:18:06.406Z"}

- {"source":"2026-11-20/scheduled-skill-invocation/scheduled-skill-invocation.md#TASK-008#DELTA-008","op":"add","rule":"RULE-005","payload_sha256":"a9d34e87b9b7b63a8a8b049a252acc36a1bd71dd7b4a0f3e5efa3f0d8a21c264","at":"2026-11-20T13:18:06.408Z"}

- {"source":"2026-11-24/skill-results-conversation-finalization/skill-results-conversation-finalization.md#TASK-001#DELTA-001","op":"add","rule":"RULE-006","payload_sha256":"b9d4c970fc8acd873dcd66e082c851e155c05d6a1852ce100cd4f89c4f2dae54","at":"2026-11-24T09:27:16.301Z"}

- {"source":"2026-11-27/agent-tool-failure-chain/agent-tool-failure-chain.md#TASK-003#DELTA-001","op":"update","rule":"RULE-005","payload_sha256":"c2e2170887353d2517a99cba8dad2cf2bd34fd67ac5885a9f7d21606fa6df310","at":"2026-11-28T00:53:13.870Z"}

- {"source":"2026-11-27/agent-tool-failure-chain/agent-tool-failure-chain.md#TASK-003#DELTA-002","op":"add","rule":"RULE-007","payload_sha256":"5d90f949a7d7283a92d81adb4d90b18468964c723f098e3c8b1411145344d6f3","at":"2026-11-28T00:53:13.871Z"}

- {"source":"2026-11-27/agent-tool-failure-chain/agent-tool-failure-chain.md#TASK-007#DELTA-001","op":"add","rule":"RULE-008","payload_sha256":"68e9e1b4e5d444a0c281f8531e05467ae5e71f1a1821dd8aa2d1714c55cbb68e","at":"2026-11-28T00:53:13.871Z"}

- {"source":"2026-11-21/agent-execution-contracts/agent-execution-contracts.md#TASK-007#DELTA-001","op":"add","rule":"RULE-009","payload_sha256":"9da849aa2e477595b51b404faec388cfc8a727f18a5ec24d3b235f19cf271f5b","at":"2026-11-28T01:04:28.948Z"}

- {"source":"2026-11-21/agent-execution-contracts/agent-execution-contracts.md#TASK-010#DELTA-001","op":"add","rule":"RULE-010","payload_sha256":"3ec257d164edf7ab679c63ea4b5bcfa786b45ba76f03bf17f31f328ad4426c8e","at":"2026-11-28T01:04:28.948Z"}

- {"source":"2026-12-03/wecom-run-human-input/wecom-run-human-input.md#TASK-004#DELTA-001","op":"update","rule":"RULE-004","payload_sha256":"d6d0f4b9a1626f7578c8b66c54f50d86a9aef94ec0a2f06f46aea6336f7b882b","at":"2026-12-05T13:09:14.715Z"}

- {"source":"2026-12-03/wecom-run-human-input/wecom-run-human-input.md#TASK-004#DELTA-002","op":"update","rule":"RULE-005","payload_sha256":"f198b2ccd21cb497260fe1dad81735dc9b4a365aaf42d4ef0bae889051414f40","at":"2026-12-05T13:09:14.715Z"}

- {"source":"2026-12-03/wecom-run-human-input/wecom-run-human-input.md#TASK-010#DELTA-003","op":"add","rule":"RULE-011","payload_sha256":"6fcd89538dce68824912de5a66746796d3e57fd27a5ad899b3dda86cc43e9664","at":"2026-12-05T13:09:14.716Z"}

- {"source":"2026-12-07/chat-export-and-skill-files/chat-export-and-skill-files.md#TASK-006#DELTA-001","op":"add","rule":"RULE-012","payload_sha256":"2d72862c47ce223603834303313ea3ccbb01902a99d2cce77e051ae7ceabca3a","at":"2026-12-08T13:14:28.201Z"}

- {"source":"2026-12-07/chat-export-and-skill-files/chat-export-and-skill-files.md#TASK-009#execution-export-identity","op":"add","rule":"RULE-013","payload_sha256":"5e8b12ea1c0fbae5c520384e6e334987778dda230cc83ed74d2d3e44d049da13","at":"2026-12-08T13:14:28.201Z"}

- {"source":"2026-12-06/audit-remediation/audit-remediation.md#TASK-001#DELTA-001","op":"add","rule":"RULE-014","payload_sha256":"59ca23fb50e7e4afe58efaa3a695e89bc8c87edd8ef1577e9355e45caeafbd66","at":"2026-12-09T15:44:42.145Z"}

- {"source":"2026-12-06/audit-remediation/audit-remediation.md#TASK-011#DELTA-001","op":"add","rule":"RULE-015","payload_sha256":"2638d19949ada59bb8ceb8c689f43fa23ce42855cfdf98b16cebc8f2fdc3c7e8","at":"2026-12-09T15:44:42.147Z"}

- {"source":"2026-12-06/audit-remediation/audit-remediation.md#TASK-013#DELTA-001","op":"add","rule":"RULE-016","payload_sha256":"25a721d84b4a5d8ee33a78f9841ad1d15918a2eb578fa9d81c9332e6b7dc13a6","at":"2026-12-09T15:44:42.148Z"}

- {"source":"2026-12-06/audit-remediation/audit-remediation.md#TASK-014#DELTA-001","op":"add","rule":"RULE-017","payload_sha256":"b60078756c574e58d11b3d0b8176ddbe196b7f8620eb9710662e810c6ddfece8","at":"2026-12-09T15:44:42.148Z"}

- {"source":"2026-12-06/audit-remediation/audit-remediation.md#TASK-018#DELTA-001","op":"add","rule":"RULE-018","payload_sha256":"c57f366cd772ac54799493ca481d07acfb4af0217340ff0191f5ba7b142725c4","at":"2026-12-09T15:44:42.149Z"}

- {"source":"2026-12-11/schedule-prompt-constraint-regression/schedule-prompt-constraint-regression.md#TASK-027#DELTA-001","op":"update","rule":"RULE-018","payload_sha256":"5ae652add9f52c4e8ea0b233827d1ccf33ff7bca8d3b2426a5edb0e04024c0f6","at":"2026-12-11T10:00:45.020Z"}

- {"source":"2026-12-19/scheduled-task-hardening/scheduled-task-hardening.md#TASK-019#DELTA-002","op":"add","rule":"RULE-019","payload_sha256":"6b731c1faafacf7075a5d0b39b8087f2d185163a1dc83e9b82b25260e11e6d80","at":"2026-12-19T13:15:15.524Z"}

- {"source":"2026-12-21/skill-local-js/skill-local-js.md#TASK-001#DELTA-001","op":"add","rule":"RULE-020","payload_sha256":"700b92ef13cd9c4f4e46492e5a0416d67000a1cd10e22656d3220eece0488f6c","at":"2026-12-21T15:47:03.336Z"}

- {"source":"2026-12-21/agent-run-efficiency/agent-run-efficiency.md#TASK-002#DELTA-001","op":"update","rule":"RULE-015","payload_sha256":"426e31ef19ebeeeedddd12562538ceb2a2d05c48806186941c9dadc6d776f362","at":"2026-12-23T12:56:55.549Z"}

- {"source":"2026-12-21/agent-run-efficiency/agent-run-efficiency.md#TASK-006#DELTA-001","op":"add","rule":"RULE-021","payload_sha256":"2fbcd36b064f1f6895b3504925e4b5a0352a4d13bb5d5a63cb859528b2b75e12","at":"2026-12-23T12:56:55.550Z"}

- {"source":"2026-12-21/agent-run-efficiency/agent-run-efficiency.md#TASK-008#DELTA-001","op":"update","rule":"RULE-002","payload_sha256":"272b53e0052374e28a48e8737ec119c8c64ec3485931b5cfca7daf1a373fdac4","at":"2026-12-23T12:56:55.550Z"}

- {"source":"2026-12-21/agent-run-efficiency/agent-run-efficiency.md#TASK-009#DELTA-003","op":"add","rule":"RULE-022","payload_sha256":"734f2091779c385219f1ba7931318db7aa86ff8742d1b2746bdc2f01a43b15bd","at":"2026-12-23T12:56:55.551Z"}

- {"source":"2026-12-30/workspace-attachment-inputs/workspace-attachment-inputs.md#TASK-005#DELTA-001","op":"update","rule":"RULE-009","payload_sha256":"19888e83fb6a066d299e4f9db8347d31a4656f3d311b6670ff69dfd41b65f4c7","at":"2026-12-30T17:41:50.588Z"}

- {"source":"2026-12-31/restore-tool-dispatch/restore-tool-dispatch.md#TASK-002#DELTA-005","op":"update","rule":"RULE-013","payload_sha256":"21caf1024c93d85e877222103611371ef2006a5ae65eb10160b62367a8909be8","at":"2026-12-31T16:06:05.327Z"}
