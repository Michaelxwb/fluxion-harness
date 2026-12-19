# 真实端到端补充验收汇总（2026-12-19）

运行环境：真实本地 dev 服务栈（Console 8000 / Runtime 8001 / Worker 8002 / Gateway 8003 / Connector 8004 / Vite 5173 / 真实 PostgreSQL / 真实 Redis）+ 真实企微（可用窗口期间）+ 临时第二 Worker 副本 8011 + 真实 DeepSeek 模型（E-02 恢复执行）。

## 本轮结果

- **S-03**: `PASS` — real Console settings API + Worker internal Draft/Confirm HTTP + real PostgreSQL
- **S-04**: `PASS` — real Worker internal Draft HTTP + real PostgreSQL; 9 invalid + 1 valid CRON; phase1 real WeCom 6-field invalid via model tool
- **S-05**: `PASS_PARTIAL_LIVE` — real Worker scheduler + real PostgreSQL; multi-slot misfire + weekend workday_only; calendar-unavailable not run live
- **S-07**: `PASS_PARTIAL_LIVE` — 2 real Worker replicas (8002 + 8011) + real PostgreSQL/Redis/Console; 30-schedule burst split 22/8, quota skip 3 created/2 skipped; precheck race not live, Console parse count not directly instrumented
- **S-10**: `PASS` — real Console API + Worker read API + PostgreSQL; 100->5100 Fire history; latencies bounded and latest fire consistent (Console display truncates microseconds to seconds)
- **E-02**: `PASS` — real Console API + Worker Draft/Confirm + Worker scheduler + PostgreSQL + real DeepSeek recovery execution; old-snapshot/runtime-degrade subcases automated only
- **E-03**: `PASS` — real Worker scheduler + Graph/Console resume HTTP + PostgreSQL; all bad-row types + normal control + repair/resume/fire
- **E-04**: `PASS_PARTIAL_LIVE` — two real Worker replicas dedup demonstrated in same 30-schedule burst; crash/lease/lock-wait fencing automated only
- **E-07**: `PASS_PARTIAL_LIVE` — real WeCom phase2: dir-limit, stdout forced-termination; path-invalid natural prompt rerun PASS after fixture fix; combination matrix remains automated
- **B-02**: `PASS` — real Console/Worker API + PostgreSQL + logs + /metrics; secret scan, preview business labels, closed metric labels, admission latency le_/sum/count histogram verified after real fires
- **S-12**: `PARTIAL` — phase1 real WeCom stdout-a (forced-arg prompt) + phase2 real WeCom dir-limit/stdout-b (forced-arg) + natural prompted path-invalid real WeCom; natural prompted rerun of other skills not completed because WeCom window became unavailable
- **S-01**: `PASS_PHASE1_REAL_WECOM` — real WeCom natural prompt, natural triggers, PUSH delivered, key rotation/weight change, summary model
- **S-13**: `PASS_PHASE1_REAL_WECOM` — real WeCom natural prompt, natural triggers, PUSH delivered, key rotation/weight change, no summary model
- **S-02**: `PASS_PHASE1_REAL_WECOM_PARTIAL` — real WeCom PUSH + Worker SKILL_PLAN with disabled model; authoring/skill prompt not natural user wording
- **S-06**: `PASS_PHASE1_REAL_WECOM` — real WeCom route invalid before fire; FAILED_ADMISSION; no execution
- **S-08**: `PASS_PHASE1_REAL_WECOM` — real WeCom preview card
- **S-09**: `PASS_PHASE1_REAL_WECOM` — real WeCom reject/expire/confirm receipts; TTL restored
- **S-11**: `NOT_RERUN_THIS_TURN` — TASK-017 11 gates previously PASS at 939f7efc; not rerun on current dirty working tree
- **E-01**: `AUTOMATED_ONLY_FOR_RACE` — real rotation between fires verified in S-01/S-13; freeze-to-resolve race seam automated tests only
- **E-05**: `NOT_RUN_LIVE` — Redis/leader failure/partition injection not run live; automated tests only
- **E-06**: `AUTOMATED_ONLY_FOR_RACE` — real quota skip verified in S-07; zero-parse instrumentation/precheck race reuse-claim automated tests only
- **B-01**: `PASS_PARTIAL_LIVE` — real Worker scheduler + PostgreSQL: ONCE within/missed grace, max_occurrences, until, DST gap/fold, resume rejection; calendar-unavailable/controlled-clock exact edge automated only

## 问题 / 异常 / 风险

- **FIXTURE-1** (test-fixture): uat-path-invalid initial real WeCom run did not produce SKILL_OUTPUT_PATH_INVALID because fixture created a symlink file inside SKILL_OUTPUT_DIR; existing contract intentionally skips symlink files/dirs inside output dir. Corrected fixture to replace output directory itself with symlink; natural-prompt real WeCom rerun produced SKILL_OUTPUT_PATH_INVALID with no OUTPUT artifact. Prior failed evidence kept in wecom_e07_phase2_initial.json.
- **TEST-1** (test-setup): E-02 first attempt disabled only one of two summary model deployments, so summary model stayed resolvable; disabled all enabled summary deployments and reran; final PASS. Not a product defect.
- **TEST-2** (test-harness): Several first-run harness failures were my own script/SQL/endpoint mistakes (wrong internal resume route /actions vs /resume, non-idempotent burst timing before test cleanup, query typo), fixed before final PASS; not product issues.
- **ENV-1** (environment-risk): Dev stack uses uvicorn --reload and a concurrent session edited project files during early attempts, restarting services and causing RUN_ABANDONED; final batches ran after stability. WeCom app window disappeared (0 windows) before natural-prompt rerun of uat-dir-limit/uat-stdout-b/uat-stdout-a, so those reruns could not complete.
- **ENV-2** (environment-risk): Test runs are against dirty working tree (uncommitted changes from concurrent session, including migration 0071/0072 deletion and S-12 manifest NOT_RUN), not pristine HEAD b7656c9c. Evidence files were left uncommitted to avoid interfering with concurrent change set.
- **PROMPT-1** (evidence-quality): Phase1/phase2 S-02/S-12/E-07 initial skill prompts explicitly specified tool arguments (target/skill_key/input); these are not natural user prompts. Path-invalid was rerun with natural language and passed; other skill prompts still rely on forced-arg evidence or environment-blocked rerun.

## 明确未真实执行（仅自动化或未复跑）

- E-05 Redis outage/leader fallback/local partition
- E-04 crash-kill mid-claim / lease expiration / lock-wait fencing / quota advisory lock wait
- E-06 precheck race zero-write/reuse-claim and live Console parse-call counter
- E-01 freeze-to-resolve race seam
- S-05/B-01 workday calendar unavailable and exact controlled-clock grace boundaries
- S-12 export projection/failure_evidence, deliver_artifact remediation pending-clear, explicit result contract failed/unverified combos, Runtime-vs-Worker combination matrix
- S-11 performance gates not rerun this turn
- natural-language real WeCom rerun of uat-dir-limit/uat-stdout-b/uat-stdout-a (WeCom window unavailable)

## 环境恢复

- 平台设置 revision 56：`max_schedules_per_user=50`、`max_fires_per_day_per_user=500`、`confirmation_ttl_sec=900`、compaction summary enabled；UAT Agent revision 9 `runtime_config={}`；摘要模型与两个 deployment 均启用；企微 bot/会话恢复 `demo01`；无活跃 `e2e-*` Schedule；第二 Worker 8011 已停止。
- 本轮证据不含密钥明文（已扫描环境密钥与 `sk-...` 模式，未命中）。
- 证据文件均为本轮新增，未提交 git（工作区存在另一会话未提交改动与 staged deletion，避免干扰）。
