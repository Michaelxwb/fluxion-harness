---
{"version":1,"requirement":"skill-local-js"}
---
# Tasks: skill-local-js

依据同目录 PRD、前后端设计和人工验收场景。全部任务遵循 AGENTS.md，单函数不超过 50 行，严格类型，错误显式处理，修改必须有回归。禁止明文凭据、未参数化 SQL、紧密循环网络调用和跨租户存在性判断。

开发依赖与上线顺序分开。001 与 003 可独立开始。002 依赖 001，005、006 依赖 003，004 汇合 002 与 003。先验证执行端，再发布 Console 和内置 Skill。每项完成以声明测试和检查项为据，真实浏览器验收按 skill-local-js.scenarios.md 单独记录。002 使用新增的定向集成测试文件，必须在具备真实隔离条件的环境执行。

## TASK-001: 按实际入口隔离正式 JS 执行

- **Status**: done
- **Depends**:
- **Source**: skill-local-js.backend.design.md#3.3、3.5–3.6、5
- **Scenarios**: S-02, S-03, E-02, E-03
- **Spec-Refs**: artifact/harness-skill, secret/harness-secret, i18n/harness-i18n, test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/skill/**, packages/agent-core/src/muad_agent_core/sandbox/**, config/*messages.yaml, tests/agent_core/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"regression","argv":["uv","run","python","-m","pytest","-q","tests/agent_core/test_skill_egress_binding.py","tests/agent_core/test_sandboxed_skill_executor.py","tests/agent_core/test_sandbox_runner.py","tests/agent_core/test_skill_output_path.py"],"timeout":300,"parallel":false}]
```

### Description

在 select_script 和结果绑定之后、注入登录态之前按真实脚本分流。正式 JS 强制 bwrap 断网，独立临时工作区仅映射本次安全交付目录。Python 请求和只读审查保持原策略。

- **Invariants / Failure cases**: 限额、仅追踪及无 broker 三种模式均不得共享网络、宿主套接字、登录态或出口 IPC。保留宿主预算停止、取消和资源限制。缺 Node、隔离不可用或 dev-unsafe 拒绝执行，错误可解释且脱敏，不回退原生执行。
- **Verification**: 断言实际编译参数、挂载与环境。交叉运行 Python/JS 检查策略不串用。覆盖启动未知、超时、进程组回收、链接、超额输出及尝试失效，失败无下载引用，未知副作用不重放。
- **Non-goals / Compatibility**: 不改变通用 Shell、Python 子进程或持久化结构。JS 跨次缓存不再可见，真实隔离证据归 TASK-002。

### Checklist

- [x] 复用原租约、输出登记与清理流程，验证失败也释放临时资源
- [x] 更新原先一律拒绝限额 JS 的测试，保留 Python 限额、审计、停止与错误回归

### Spec Delta

```json
[{"id":"DELTA-001","op":"add","target":"artifact/harness-skill","rule":"正式 JavaScript 入口必须在宿主强制隔离的环境执行，子进程继承断网边界，不得获得平台会话、出口通道或共享工作区数据。无法保障隔离时拒绝执行。✅ 在隔离目录生成并登记本次产物。❌ 关闭计量后共享宿主网络。","evidence":"skill-local-js.backend.design.md §3.3，S-02、E-02 与 TASK-002 真实隔离回归"}]
```

### Log

- [2026-12-21] created
- [2026-12-21T05:08:45.971Z] started tests=b0dddebfcd72
- [2026-12-21T05:22:35.464Z] reopen: 复核隔离输出发布及清理边界

### Verification

- 99 项通过，含拒绝非隔离运行、预算耗尽、符号链接及临时目录清理。
- 2026-12-21T05:09:48.964Z PASS commands=1/1 executed=1 deduped=0 elapsed=8862ms tests=b0dddebfcd72 head=092606a1f2ad dirty=1
  - regression PASS exit=0
- 2026-12-21T05:23:05.848Z PASS commands=1/1 executed=1 deduped=0 elapsed=9141ms tests=b0dddebfcd72 head=092606a1f2ad dirty=1
  - regression PASS exit=0
## TASK-002: 在真实 Linux 沙箱验证离线执行与交付

- **Status**: done
- **Depends**: TASK-001
- **Source**: skill-local-js.backend.design.md#3.3、3.5–3.6、4–5
- **Scenarios**: S-02, S-03, E-02, E-03
- **Spec-Refs**: artifact/harness-skill, secret/harness-secret, test/harness-test
- **Paths**: tests/acceptance/user_skill_sandbox/**, apps/agent-runtime/Dockerfile, apps/agent-worker/Dockerfile, build/docker-build/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"regression","argv":["uv","run","python","-m","pytest","-q","tests/acceptance/user_skill_sandbox/test_local_js_isolation.py"],"timeout":900,"parallel":false}]
```

### Description

新增 tests/acceptance/user_skill_sandbox/test_local_js_isolation.py，复用沙箱域真实镜像与隔离夹具，分别验证 Runtime、Worker 的正式执行装配。这是开放 JS 前的技术验证。

- **Invariants / Failure cases**: 先验证对照服务可达、Node 能运行，再验证直接请求、子进程请求均未到达，凭据与跨次标记不可见。无镜像、跳过、解释器缺失和未启动都不能证明断网。仅在具备实际环境时记录通过。
- **Verification**: 限额开关各测本地交付、拒绝外连、重复执行与并发隔离。实测 Python 授权请求、超额拒绝与审计。验证无隔离时零启动，超额无交付，记录镜像、脱敏结果、启动及总耗时和临时空间峰值。
- **Non-goals / Compatibility**: 不新增网络服务或替换生产沙箱。仅在发现镜像装配缺口时修正构建输入。使用独立验收库与 Redis，先停 dev 并查残留，禁止调用真实业务平台。

### Checklist

- [x] 确认两类镜像的真实 bwrap 用例均执行，缺少前置条件则阻塞此项，禁止凭退出码或 skip 认定通过
- [x] 复核旧 JS 的缓存依赖，记录发布顺序和回退演练要点，回退前停用受影响版本并排空任务

### Spec Delta

```json
[]
```

### Log

- [2026-12-21] created
- [2026-12-21T05:16:10.640Z] started tests=24b906d8fe1a
- [2026-12-21T05:24:18.751Z] reopen: 复核边界与回归覆盖

### Verification

- 真实 linux/amd64 bwrap 运行通过。使用 MUAD_LOCAL_JS_IMAGES 指定两个本地构建镜像 muad-local-js-agent-runtime:test（e045a5229fc3）和 muad-local-js-agent-worker:test（fe0657a27d35），使用镜像内已安装的执行器。两者仅收到一次探针对照连接，主进程与子进程均被阻断。并发、复跑和超限输出检查通过。单次复测启动 309–328 ms，总耗时 749–814 ms，结束时 /tmp 采样均为 0 字节，未测连续峰值。仓库 skills/ 未发现 JS 脚本，部署中的私有包未盘点。Python 出口与审计另跑 30 项通过。先升级执行端，回滚前停用相关版本并排空任务。
- 2026-12-21T05:17:41.700Z PASS commands=1/1 executed=1 deduped=0 elapsed=10436ms tests=24b906d8fe1a head=092606a1f2ad dirty=1
  - regression PASS exit=0
- 2026-12-21T05:26:03.924Z PASS commands=1/1 executed=1 deduped=0 elapsed=14875ms tests=24b906d8fe1a head=092606a1f2ad dirty=1
  - regression PASS exit=0
## TASK-003: 统一发布入口和调用契约判定

- **Status**: done
- **Depends**:
- **Source**: skill-local-js.backend.design.md#3.1–3.2、3.5
- **Scenarios**: S-01, E-01, B-01, B-02
- **Spec-Refs**: artifact/harness-skill, api/harness-api, secret/harness-secret, i18n/harness-i18n, test/harness-test
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/**, apps/console-platform/backend/src/muad_console_platform/**, tests/sdk/**, tests/console_skill/**, tests/console_platform/**, config/api-messages.yaml
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"regression","argv":["uv","run","python","-m","pytest","-q","tests/sdk/test_skill_package.py","tests/console_skill/test_validator_boundaries.py","tests/console_skill/test_import_api.py","tests/console_skill/test_artifacts_api.py","tests/console_skill/test_import_idempotency.py","tests/console_skill/test_resolve_skills.py","tests/console_skill/test_javascript_package.py"],"timeout":300,"parallel":false}]
```

### Description

让导入、版本上传、草稿审查与提交共用包根精确校验。复用 is_script_path，显式 default_script 优先于 manifest，两者分别校验，均缺省沿用原选择。将服务端验证的声明入口写入新制品 frontmatter_json.entrypoint。

- **Invariants / Failure cases**: 禁止文件名尾部匹配、越界、缺失、链接和不支持的类型。显式入口也要契约。结果契约绑定不得被覆盖。保留错误封套、激活快路径、租户隔离、expected_revision 和幂等键。
- **Verification**: 真实 ZIP 覆盖带外目录、同名嵌套、大小写、HTML/CSS、TS/Shell、缺契约及 assets 豁免。用真实数据库测新版本、审批、损坏归档、竞争提交、写后中断和重放，验证原版本有效且无重复记录。将草稿集成回归加入声明的 Console 套件。
- **Non-goals / Compatibility**: 不改 HTTP 字段、表结构、历史制品或快照。缺失声明入口的新包拒绝发布。开发可独立验证，部署必须晚于 TASK-002、004。

### Checklist

- [x] 验证伪造 frontmatter 不能覆盖服务端选定入口，结果契约冲突拒绝
- [x] 覆盖草稿与直接导入的同包判定和错误路径，保留密钥扫描、孤儿清理和激活契约回归

### Spec Delta

```json
[]
```

### Log

- [2026-12-21] created
- [2026-12-21T05:09:56.577Z] started tests=063e55a284a9
- [2026-12-21T05:23:20.857Z] reopen: 复核边界与回归覆盖

### Verification

- 114 项通过，含导入及版本上传的显式 JS 入口、错误相对路径拒绝。
- 2026-12-21T05:11:49.713Z PASS commands=1/1 executed=1 deduped=0 elapsed=78398ms tests=063e55a284a9 head=092606a1f2ad dirty=1
  - regression PASS exit=0
- 2026-12-21T05:24:34.633Z PASS commands=1/1 executed=1 deduped=0 elapsed=73440ms tests=063e55a284a9 head=092606a1f2ad dirty=1
  - regression PASS exit=0
## TASK-004: 让对话、后台与定时任务执行同一冻结入口

- **Status**: done
- **Depends**: TASK-002, TASK-003
- **Source**: skill-local-js.backend.design.md#3.2–3.3、3.5–3.6、4
- **Scenarios**: S-01, S-02, E-01, B-02
- **Spec-Refs**: artifact/harness-skill, snapshot/harness-snapshot, worker/harness-worker, test/harness-test
- **Paths**: packages/contracts/src/muad_contracts/snapshot.py, packages/agent-core/src/muad_agent_core/skill/**, apps/agent-runtime/src/muad_agent_runtime/application/**, apps/agent-worker/src/muad_agent_worker/worker/**, apps/console-platform/backend/src/muad_console_platform/application/resolve_service.py, tests/agent_runtime/**, tests/agent_worker/**, tests/console_skill/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"regression","argv":["uv","run","python","-m","pytest","-q","tests/console_skill/test_snapshot_freeze.py","tests/agent_runtime/test_snapshot_freeze.py","tests/agent_runtime/test_skill_tools.py","tests/agent_worker/test_agentic_skill_argv.py","tests/agent_worker/test_skill_argv.py","tests/agent_worker/test_scheduled_skill_plan.py"],"timeout":300,"parallel":false}]
```

### Description

沿 ResolvedSkill.frontmatter 和冻结 Task 材料传递 entrypoint。在 skill_tools、agentic_skills 和 executor 的请求构造点共用包根解析，交由 select_script 与 ensure_result_entrypoint 复核。

- **Invariants / Failure cases**: 冻结入口缺失文件或路径非法时显式失败，不选备用脚本。无冻结字段的历史快照从原不可变包选择。恢复和重试不读取当前版本，参数错误零启动，结果契约与预算限制保持。
- **Verification**: 双入口输出不同标记，覆盖显式优先、manifest、缺省、包裹目录、同步、后台及定时。验证旧快照、切版后重启、并发调用、租约失效和错误参数。真实制品缓存与快照往返，不用模拟选择器替代。
- **Non-goals / Compatibility**: 不改变调度协议、重试策略或历史数据。先升级两个执行端，确认隔离和入口选择后才开放发布。

### Checklist

- [x] 三个构造点均验证冻结路径、输入和执行来源，禁止请求参数改写入口
- [x] 验证版本切换前后各自执行正确脚本，未核实副作用不会自动重放

### Spec Delta

```json
[]
```

### Log

- [2026-12-21] created
- [2026-12-21T05:17:50.954Z] started tests=4c2ffa7d60b5
- [2026-12-21T05:26:20.089Z] reopen: 复核边界与回归覆盖

### Verification

- 92 项通过。新增后台快照冻结测试文件到声明，保留最初 dev-unsafe 旧断言失败记录。正式 JS 成功路径由 TASK-002 验证。
- 2026-12-21T05:19:43.300Z FAIL commands=0/1 executed=1 deduped=0 elapsed=49732ms tests=2d413e840368 head=092606a1f2ad dirty=1 tests-changed
  - regression FAIL exit=1
- 2026-12-21T05:21:06.727Z PASS commands=1/1 executed=1 deduped=0 elapsed=50903ms tests=2d413e840368 head=092606a1f2ad dirty=1 tests-changed
  - regression PASS exit=0
- 2026-12-21T05:27:10.875Z PASS commands=1/1 executed=1 deduped=0 elapsed=50504ms tests=2d413e840368 head=092606a1f2ad dirty=1 tests-changed
  - regression PASS exit=0
## TASK-005: 统一 Creator、Review 与平台规则

- **Status**: done
- **Depends**: TASK-003
- **Source**: skill-local-js.backend.design.md#3.4、3.6
- **Scenarios**: B-01, E-01, S-01
- **Spec-Refs**: artifact/harness-skill, secret/harness-secret, test/harness-test
- **Paths**: skills/self-skill-creator/**, skills/self-skill-review/**, tests/skills/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"regression","argv":["uv","run","python","-m","pytest","-q","tests/skills/self_skill_review","tests/skills/test_self_skill_creator_guidance.py"],"timeout":300,"parallel":false}]
```

### Description

在现有未提交修改上完善两个内置 Skill 的正文、示例、版本及 SS-R001/004。明确本地 JS 可独立执行，平台登录与网络请求使用 Python，草稿 shell 不提供正式隔离证明。

- **Invariants / Failure cases**: 独立检查器不执行目标、不依赖服务端，区分静态资源与可执行入口，检查契约存在，完整 schema 归平台。保留文本密钥扫描和既有报告目录限制。
- **Verification**: 共享样例覆盖支持类型及平台不支持的资源、显式越界入口、无契约 render.mjs、纯 assets、密钥、重复审查和目标零执行。验证建议与平台结果一致。
- **Non-goals / Compatibility**: 不增加 JS 联网能力、资源格式或自动修包。语义审查不能代替沙箱，不覆盖用户原有改动。

### Checklist

- [x] 核对指引及引用文档无仅限 Python 入口的残留，保留版本更新
- [x] 用真实子进程验证错误级别、报告路径、成功输出和失败退出码

### Spec Delta

```json
[]
```

### Log

- [2026-12-21] created
- [2026-12-21T05:19:19.946Z] started tests=a79f5a15b226
- [2026-12-21T07:15:22.726Z] reopen: 复核边界与回归覆盖

### Verification

- 24 项通过，覆盖资源、契约、脚本路径和密钥扫描。
- 2026-12-21T05:20:07.535Z PASS commands=1/1 executed=1 deduped=0 elapsed=16835ms tests=a79f5a15b226 head=092606a1f2ad dirty=1
  - regression PASS exit=0
- 2026-12-21T07:15:38.939Z PASS commands=1/1 executed=1 deduped=0 elapsed=15912ms tests=a79f5a15b226 head=092606a1f2ad dirty=1
  - regression PASS exit=0
## TASK-006: 修正 Console 双语入口错误提示

- **Status**: done
- **Depends**: TASK-003
- **Source**: skill-local-js.frontend.design.md#3.1–3.2、4
- **Scenarios**: E-01, S-01, B-02
- **Spec-Refs**: frontend/harness-frontend, i18n/harness-i18n, test/harness-test
- **Paths**: apps/console-platform/frontend/src/locales/**, tests/frontend/test_skill_management_ui.py, e2e/tests/skill-management-ui.spec.ts
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"regression","argv":["uv","run","python","-m","pytest","-q","tests/frontend/test_skill_management_ui.py"],"timeout":300,"parallel":false}]
```

### Description

更新 skill.import.error.defaultScriptInvalid 中英文词条，保留路径插值。沿用 SkillImportModal、已有服务和错误分支，真实无显式入口输入时通过现有 mock API 组件套件验证。

- **Invariants / Failure cases**: 未知错误保留回退，缺路径显示占位，路径按文本显示。保存中避免重复提交，响应未知先查询版本，刷新失败不重传。
- **Verification**: 在 pytest 前端契约测试核对双语键、占位和无 Python 限定。现有 skill-management-ui 组件套件覆盖语言切换、失败修正、缺路径、未知错误、键盘重试和刷新失败。真实浏览器见 E-01、B-02。
- **Non-goals / Compatibility**: 不增加选择器、客户端白名单、请求、依赖或新页面。无存储迁移，回退词条不影响版本。

### Checklist

- [x] 新增双语契约回归并扩展已有组件测试，保留服务层与原样式
- [x] 核对前端提示和后端错误语义，组件回归与人工验收分开记录

### Spec Delta

```json
[]
```

### Log

- [2026-12-21] created
- [2026-12-21T05:20:23.088Z] started tests=fe0d1eace04e

### Verification

- 21 项通过。另跑 skill-management-ui 组件套件 10 项通过，真实构建与浏览器，API 为模拟响应。
- 2026-12-21T05:21:34.654Z PASS commands=1/1 executed=1 deduped=0 elapsed=13747ms tests=fe0d1eace04e head=092606a1f2ad dirty=1
  - regression PASS exit=0
