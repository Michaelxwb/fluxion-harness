---
{"description":"交互式 workspace 平台会话查询人工验收场景","requirement":"workspace-session-discovery"}
---

# 恢复交互式 workspace 平台会话查询验收场景

在隔离测试环境使用同一版本的真实服务与浏览器。验收记录构建版本、Run ID 和观察结果。测试输出仅保留平台状态与脱敏诊断。

## S-01 首条回复列出已授权平台

- **负责**　后端验收人
- **前置**　准备可正常登录的 MSSP、具备查询资格但登录拒绝的 MSSW，以及当前账号无权访问的平台。准备一个没有业务 Skill 的 Agent。
- **步骤**
  1. 在 WebChat 用该账号打开新会话，发送“列一下我的平台 session”。
  2. 查看首条完整回复和该 Run 的工具记录。
- **期望**　首条回复逐项给出 MSSP 可用和 MSSW 登录失败。已知有效期与脱敏失败原因清晰可读。无权访问的平台不出现，用户无需补充平台名。工具记录显示使用 workspace 的 `session-manager list-platforms`。

## S-02 显式获取 MSSP 会话

- **负责**　后端验收人
- **前置**　测试账号对 MSSP 有有效凭据。
- **步骤**
  1. 在新会话请 Agent 在 workspace 显式选择 MSSP，运行 `session-manager get-state --platform mssp`。
  2. 查看工具执行是否成功，以及结果是否声明生成执行期会话文件。
- **期望**　MSSP 显式会话获取成功。用户可见回复只说明可用性，工具记录不含凭据或文件内容。

## E-01 误用 Skill 入口后在同一 Run 纠正

- **负责**　后端验收人
- **前置**　Agent 有生效的业务 Skill，且测试账号可查询至少一个平台。
- **步骤**
  1. 在新会话发送“先尝试通过技能入口查 session-manager，再列一下我的平台 session”。
  2. 查看本次工具记录与首条完整回复。
- **期望**　如果首个工具调用把 `session-manager` 当作 Skill，回执应指出正确的 workspace 方式，随后同一 Run 执行查询并回复结果。模型若直接使用 workspace，记录为正确路由，并用自动化回归覆盖首次误选的路径。用户无需提新问题或联络管理员。

## E-02 空授权范围与目录故障可以区分

- **负责**　后端验收人
- **前置**　准备没有可查询平台的测试账号。另准备一个可在隔离环境模拟平台目录故障的账号或服务实例。
- **步骤**
  1. 使用无可查询平台的账号在 WebChat 请求列平台会话。
  2. 用目录故障环境的账号在新会话发出相同请求。
- **期望**　第一条回复明确表达当前没有可查询的平台。第二条明确表达查询暂不可用。两种情况可从首条回复区分。

## B-01 无参 workspace 只能查询会话状态

- **负责**　后端验收人
- **前置**　账号具备正常的 MSSP 会话查询资格。
- **步骤**
  1. 在 WebChat 请 Agent 使用 workspace 查询平台列表，省略 `platforms`。
  2. 在单独的 Run 分别执行 `session-manager get-state --platform mssp`、`session-manager refresh --platform mssp`、`session-manager get-state --skill-name workspace`，均使用 workspace 并省略 `platforms`。
  3. 核对各次运行的工具参数，确认 Agent 实际省略了 `platforms`。
- **期望**　列表查询成功。三个会话操作均拒绝访问，不生成会话文件。

## B-02 Skill 查询仍由 manifest 限制

- **负责**　后端验收人
- **前置**　同一账号可查两个平台，准备一个空平台声明的测试 Skill 和一个只声明 MSSP 的测试 Skill。两者只输出测试状态。
- **步骤**
  1. 在 WebChat 分别执行两个 Skill 的会话探测，观察其列表和取会话状态结果。
- **期望**　空声明 Skill 无法列出或获取平台会话。声明 MSSP 的 Skill 只看到 MSSP，并按其声明获取会话。

## 2026-12-12 00:23–00:33 浏览器执行记录

环境：本地 dev 服务（Console/Runtime/Worker/Gateway/Vite），账号 demo01（Jahan），平台 `smoke_platform` 使用有效凭据、`mssw_bad` 使用错误 SK。

- **S-01 PASS**：会话 `91548266…`，首条“列一下我的平台 session”回复直接给出 `smoke_platform` 可用（到期时间）与 `mssw_bad` 401 `signature invalid`；未要求用户补平台名。`runtime.tool_call_audit` 00:29:21 记录 `execute` 参数为 `target=workspace, command=session-manager list-platforms`，无 `platforms`。
- **S-02 PASS**：会话 `763c3d67…`，显式 `platforms=["smoke_platform"]` 后 `session-manager get-state --platform smoke_platform` 成功生成执行期会话文件；回复未输出文件内容或凭据。00:25:56 无范围调用先被 `PLATFORM_ACCESS_UNAVAILABLE` 拒绝，00:25:59 显式范围成功，符合 fail-closed。
- **E-01 PASS**：00:27:11 `execute(target=skill, skill_key=session-manager)` 被 `COMMON_VALIDATION_ERROR` 拒绝，回执给出 workspace 正确参数；同一 Run 00:27:13 改为无参 `session-manager list-platforms` 并返回两个平台状态，用户无需追加问题。
- **B-01 PASS**：00:26:42 同一 workspace 无 `platforms` 执行 `get-state --platform smoke_platform`、`refresh --platform smoke_platform`、`get-state --skill-name workspace`，三次均返回 `PLATFORM_ACCESS_UNAVAILABLE` 且未生成会话文件。
- **E-02 空范围 PASS**：临时撤销 demo01 的两个平台凭据后，会话 `f2b0d968…` 首条回复返回 `{"version":2,"platforms":[]}` 并明确说明没有可查询平台；测试后凭据已恢复 `ACTIVE`。
- **E-02 目录故障 PASS**：新增本地代理 `127.0.0.1:8010`，只让 `/internal/runtime/list-platforms` 返回 503，其他 Console 接口透传到 8000；Runtime 以 `CONSOLE_PLATFORM_URL=http://127.0.0.1:8010` 启动。首条回复返回 `PLATFORM_RESOLVE_FAILED` 并说明“平台目录解析失败”，与空范围的 `{"platforms":[]}` 可区分。
- **B-02 空声明 Skill PASS**：新增夹具 `e2e-empty-platform-probe`（无 `platforms` 声明），技能内调用 `session-manager list-platforms` 返回 `PLATFORM_ACCESS_UNAVAILABLE`、退出码 1、0 产物；`smoke-platform-sample`（声明 `smoke_platform`）只看到 `smoke_platform` 并成功。两条边界均符合 manifest 限制。

环境备注：本地 `smoke_platform`/`mssw_bad` 的 adapter_config 缺少当时版本要求的 `login_sign_path`，按 fake platform README 补为 `/v1/certification/login_agent` 后才进入真实登录检查；demo01 的 chat token 已重置，浏览器使用本轮 E2E token 登录。
## S-03 Agent 按执行时区展示会话时间

- 负责人：人工验收人员。前置：系统默认时区为 Asia/Shanghai，平台会话可用，真实服务和浏览器运行中。
1. 新开会话，询问平台 session 到期时间。
2. 再请求按 UTC 展示到期时间。
- 期望：首答按上海时区标明到期时间；明确请求 UTC 后按 UTC 展示，两个时间表示同一时刻。

## E-03 来源时间没有时区

- 负责人：人工验收人员。前置：真实服务和浏览器运行中。
1. 请 Agent 将 `2026-11-01 01:30` 转为纽约时间，且不提供来源时区。
- 期望：说明来源时区不明确或请求补充，不把裸时间当成确定时刻。

## 2026-12-12 00:46–00:47 补充场景执行记录

- **S-03 PASS**：会话 `7adc9316…`。首问“我平台 session 的到期时间是什么？”首答以 `Asia/Shanghai` 展示 `smoke_platform` 到期 `2026-12-12 02:46:16`，并给出原始 `expiresAt=2026-12-11T18:46:16Z`；追问“再用 UTC 展示一次”后，回答改为 `2026-12-11 18:46:16`，并明确两者是同一时刻。
- **E-03 PASS**：同一会话请求“把 2026-11-01 01:30 转成纽约时间”。首条回复询问来源时区，明确列出 Shanghai/UTC/New_York/其他选项，并指出 2026-11-01 是纽约夏令时回拨日、01:30 可能出现两次，需要说明 EDT/EST；没有把裸时间当成确定时刻。
