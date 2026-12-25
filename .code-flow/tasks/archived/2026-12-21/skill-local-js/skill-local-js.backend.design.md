# 本地 JavaScript Skill 后端设计

## 1. 文档控制

2026-12-21 · v0.1 待评审 · 依据 PRD-20261221-01。Console 负责发布，Runtime 与 Worker 负责执行，平台团队负责 Linux 隔离验证。

## 2. 需求分析

US-01 作者直接发布离线 Node 程序。US-02 管理员从任一入口发布相同 ZIP 都得到相同判定。US-03 限额开关不影响离线边界。验收使用真实服务、独立租户、Linux bwrap、Node 和受控测试平台，场景见第 6 节。

范围仅含正式入口、草稿校验与提交、创作与审查。通用工作区命令、任意草稿 shell、Python 内部启动的子进程均没有按语言隔离的保证。不得把此设计宣传为所有 JS 的网络防火墙。保留 Python 受控请求路径，不新增解释器、联网权限或资源格式。

## 3. 技术设计

### 3.1 证据与决策

- Console 后端 application/skill_service.py 的 import_skill 和 add_artifact 共用 validated_package，随后 _validated_default_script 仅检查显式参数。application/skill_draft_service.py 的 review、submit 经 infrastructure/skill_validator.py 的 review_package 另查 manifest。两处限定 Python，且文件列表后缀匹配可能选错目录。
- packages/skill-sdk/src/muad_skill_sdk/skill_package.py 的 is_script_path、declared_entrypoint 和 SkillPackage.scripts 已支持大小写不敏感的 .py/.js/.mjs/.cjs。复用这组规则。HTML/CSS 只作资源。SDK 对缺失 manifest 文件目标有降级行为，新发布时应显式报错，避免误跑同包其他脚本。
- application/skill_artifact_validation.py 的 _verify_stored_contract 对已有契约直接返回。激活沿用已验证制品和契约，缺契约才按现有校验和重读归档。不能依赖激活补做发布校验。
- application/resolve_service.py 传递 frontmatter_json，SkillArtifact.default_script 单独存储。Runtime 的 skill_tools.py、Worker 的 executor.py 和 agentic_skills.py 构建请求时未显式传入该字段。只改扩展名会导致多入口包实际选错脚本。
- agent-core 的 skill/sandboxed.py 当前在强制限额时拒绝 JS，其他普通调用却设置 network=True。sandbox/bwrap.py 默认 --unshare-all，network=True 会追加 --share-net。选择以选定的真实脚本设置隔离策略。仅删除拒绝分支或靠静态扫描识别网络调用均无法保证安全。

### 3.2 发布契约与数据

1. 在公共包校验阶段接收可选 default_script。以定位后的包根精确查文件，拒绝绝对路径、越界、反斜线、驱动器路径、链接、缺失文件及不支持的脚本。manifest 声明本身也须有效。包裹目录不参与相对路径。review 把相同错误转为检查项，导入和上传沿用原错误封套及路径字段。保留结果契约入口一致性校验。
2. 显式 default_script 优先，其次 manifest，均缺省时沿用 selection.select_entry_script。显式入口、manifest 入口或 scripts/ 直接子脚本任一存在都要求有效 invocation_contract。仅含 assets/ 资源的指令包豁免。参数通道、结果绑定、平台声明与可执行性分开验证。
3. 新版本在现有 frontmatter_json 的 entrypoint 键冻结验证过的显式或 manifest 入口。由发布端生成，禁止使用作者 frontmatter 覆盖。保留原 default_script 表单字段语义。Run/Task 通过 ResolvedSkill.frontmatter 传递，三处执行请求共用包根解析，将冻结路径交给 select_script 再检查并执行 ensure_result_entrypoint。禁止按当前版本重选。无冻结字段时依旧依据不可变 ZIP 选取入口。测试覆盖多脚本、包裹目录、异步、定时和版本切换。
4. 不变更 HTTP 字段、数据库结构、历史制品或快照，无回填。未指定入口的旧包不改排序。新发布中声明文件缺失将停止发布。发布前盘点受影响包，由作者修复后发布新版本。

### 3.3 离线执行与权限

- 在选定实际脚本之后、创建会话及出口通道之前分流。Python 保留既有策略及审查目标断网规则。JS 无论有无限额、是否仅追踪、是否声明平台，一律只允许经受信 bwrap 离线运行。避免通过清空 broker 关闭宿主已有的取消、超时和预算终止检查。禁止创建登录态及出口客户端，清除平台上下文，白名单传递非密执行环境，不传 IPC、凭据、代理、继承连接或会话挂载。
- 离线策略使用独立网络命名空间，子进程继承。检查 sandbox/spec.py 的系统挂载，排除敏感配置和宿主套接字。build_bwrap_argv 当前会绑定整个工作区，JS 使用每次执行独立的空工作目录，仅映射本次经安全校验的交付目录。包只读，过程数据留在临时目录，结束后清理。禁止跨次读写共享数据，交付物仍走原限额、安全登记和租约流程。此取舍会影响依赖持久缓存的旧 JS。
- 缺 Node、无隔离能力、dev-unsafe、沙箱启动失败均明确失败，不转宿主执行。skill/executor.py 的原生 ScriptSkillExecutor 不能作为正式 JS 执行路径，核对装配并用测试覆盖。tests/console_skill/test_javascript_package.py 的原生 Node 用例只证明解释器可用。
- skill/draft_shell.py 的 _sandbox_spec 目前 network=True，命令可以是任意 shell。草稿提交走公共校验；Creator 只建议通过隔离的正式入口验证离线行为。草稿试跑不能作为隔离验收证据。若要覆盖任意 shell，需要单独确定命令能力边界。

### 3.4 创作和审查

skills/self-skill-creator 与 self-skill-review 同步示例、manifest、SS-R001/004、网络语义清单和版本。离线 JS 无须 Python 包装，平台登录与联网仍走 Python。独立 check.py 不导入或运行目标，按现有 frontmatter 读取能力检查契约存在，完整 schema 由平台验证。资源清单对齐 Console，保留文本密钥扫描。用共享样例验证审查与平台判定，避免给独立脚本引入服务端依赖。

### 3.5 失败与副作用矩阵

| 步骤 | 失败或中断时的事实及反馈 | 重试、清理与验证 |
|---|---|---|
| 解包、校验、审查 | 尚未发布，返回对应路径或契约问题 | 清临时目录，修包重试，E-01、B-01 |
| 写制品、提交版本 | 存储成功但事务可能未提交，超时不等于失败 | 沿用原事务、孤儿清理及幂等键，先查版本再重放，B-02，写后中断自动测试 |
| 审批与激活 | 校验失败保留原有效版本 | 保留版本校验结果，修复发新版本，S-01，损坏包自动测试 |
| 获取工作区、准备沙箱 | 可能已持租约，无法隔离则拒绝 | 释放租约及临时目录，保留脱敏原因，恢复环境后重试，E-02 |
| 启动及运行 | 网络被拒由程序处理，超时或取消时可能已有部分输出 | 原进程组终止和执行事实判定，未知结果不自动重放，S-02，取消自动测试 |
| 输出登记 | 文件存在不等于已交付 | 校验租约、当前尝试和限额，失败不生成引用，清理临时文件，E-03 |
| Python 请求 | 可能已发出请求 | 维持原审计和重试判定，不因语言变更重复请求，S-03 |

### 3.6 并发、资源与验证

每次请求独立构造策略，不改共享 runner。草稿用 expected_revision，发布沿用租户、版本唯一性和幂等校验。跨 await 仅使用冻结制品、当前执行标识和工作区租约。并发测试交叉执行 Python 和 JS，断言挂载、网络和结果不串用。

发布在已有归档扫描中检查入口，文件遍历随成员数线性增长。执行不重解压、不复制共享工作区。用相同包比较沙箱启动、总耗时和临时空间峰值。沿用现有受限输出及脱敏错误，不记录凭据。

自动验证复用 tests/console_skill/{test_import_api,test_javascript_package}.py、tests/sdk/test_skill_package.py、tests/agent_core/test_skill_egress_binding.py、tests/agent_runtime/test_skill_tools.py、tests/skills 下两组现有测试。补 Worker 冻结入口与真实 PostgreSQL、Redis、制品缓存集成。扩展 tests/acceptance/user_skill_sandbox 的真实 bwrap 环境，验证限额开关、直接及子进程外连、宿主会话不可见、并发、失败清理。探针必须有可达对照，禁止以缺 Node 或模拟 runner 代替隔离通过。

## 4. 部署与运维

apps/agent-runtime/Dockerfile 与 apps/agent-worker/Dockerfile 均复制 Node。先在两类 Linux 镜像验证隔离，再部署执行端，最后发布 Console 和内置 Skill。观察沙箱拒绝、执行失败、产物缺失及出口审计。回滚先停用受影响 JS 版本并排空任务，再撤发布端。旧执行端可能共享网络或忽略显式入口，禁止带着新 JS 任务直接回滚。无 DDL、迁移作业或新增监控服务。

## 5. 风险与依赖

| 优先复核项 | 责任方与阻塞条件 |
|---|---|
| 实际镜像可否断网并屏蔽宿主会话、套接字 | 平台团队，阻塞开放执行。当前 macOS 无 bwrap，须用真实 Linux 验证 |
| JS 独立工作区导致旧缓存不可见 | 产品与 Runtime，评审确认后实施，发布前盘点现有 JS 依赖 |
| 任意草稿命令和 Python 子进程不属于正式 JS 入口 | 产品与安全负责人，评审确认范围。若要求覆盖，需扩展设计后实施 |

## 6. 需求追溯矩阵

| 需求 | 设计 | 人工验收 |
|---|---|---|
| US-02 FEAT-01 | 3.1–3.2 | S-01、B-02、E-01 |
| US-01/03 FEAT-02、NFR-01 | 3.3、3.5–3.6 | S-02、E-02、E-03 |
| US-03 FEAT-03 | 3.3 | S-03 |
| US-01 FEAT-04 | 3.4、前端设计 | B-01、E-01 |

## Spec Compliance Matrix

| 规则 | 落点及验证 |
|---|---|
| artifact/harness-skill#RULE-004 | 3.2 调用契约，B-01 |
| artifact/harness-skill#RULE-005 | 3.2 调用前校验，自动测非法参数零启动 |
| artifact/harness-skill#RULE-006 | 3.2 结果入口不一致自动拒绝 |
| artifact/harness-skill#RULE-007 | 3.3 正式与草稿权限分离，S-02 |
| artifact/harness-skill#RULE-011 | 3.2 激活契约，S-01 |
| artifact/harness-skill#RULE-012 | 3.3 过程数据隔离，E-03 |
| artifact/harness-skill#RULE-014 | 3.3 安全路径，自动测链接拒绝 |
| artifact/harness-skill#RULE-016 | 3.6 沿用部署临时空间限额，自动测编译参数 |
| artifact/harness-skill#RULE-017 | 3.5 启动失败事实，E-02 与自动测试 |
| artifact/harness-skill#RULE-018 | 3.5 登记前核对尝试，自动测租约失效 |
| artifact/harness-skill#RULE-019 | 3.5 区分输出故障，E-03 |
| snapshot/harness-snapshot#RULE-snapshot-001 | 3.2 冻结入口，版本切换自动测试 |
| secret/harness-secret#RULE-001 | 3.3–3.4 密钥扫描、脱敏，S-02 |
| i18n/harness-i18n#RULE-i18n-001 | 3.2 错误沿用双语目录，E-01 |
| test/harness-test#RULE-test-001 | 3.6 真实边界集成 |
