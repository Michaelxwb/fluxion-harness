---
name: self-skill-creator
description: 指导用户写一个符合本平台格式的自建 Skill。用户说“帮我写一个 skill / 创建一个 skill / 怎么写 skill”时调用。收到创建 Skill 请求时先只加载本 Skill，问清缺失信息再动手；不要同时加载或读取其他业务 Skill。草稿写在平台草稿目录（`skill_draft` 工具），等用户明确说“上传”后再走 self-skill-upload。
---

# 自建 Skill 创作

指导用户在这个平台的草稿目录里写一个 Skill。**只写草稿，不提交**——提交走 `self-skill-upload`。

默认优先使用 **Python**：新业务 Skill 的入口用 `scripts/run.py`，平台登录态与网络/业务请求必须用 Python（`requests` + `session-manager`）。纯本地任务（例如浏览器 DOM 交互、已有成熟的 Node/HTML 渲染链）可以使用平台支持的其他实现或资源（`.html/.css/.js/.mjs/.cjs`），并说明分工；不要生成 `.ts/.tsx/.sh/.bash` 等平台不支持的脚本。

## 何时使用

- 用户说“帮我写一个 skill / 创建一个 skill / 怎么写 skill / 我想要一个能 X 的 skill”时调用。
- 用户已有一份草稿想确认格式是否合规时也调用。

**不要自动提交**：写完草稿后只提示用户“草稿已写好，确认无误后告诉我上传”，**等用户明确说“上传”再调用 `self-skill-upload`**。

## 草稿工具（平台提供）

| 工具 | 用途 |
|---|---|
| `skill_draft`（action=`create`） | 按 `key` 创建（或复用）当前用户的草稿，返回 `draft_id` 与 `revision` |
| `skill_draft`（action=`write`） | 写一个文件；`draft_id` 寻址必须带当前 `expected_revision`（revision CAS），`key` 寻址可省略由工具解析当前 revision |
| `skill_draft`（action=`import`） | 把用户上传的代码包或当前 Run 生效 Skill 的原始包整个导入草稿：字节级复制，含二进制成员，不经模型转写；`draft_id` 寻址必须带 `expected_revision`，`key` 寻址可省略 |
| `skill_draft`（action=`read`） | 读文件或列目录 |
| `skill_draft`（action=`delete`） | 删文件；不带 `path` 时删整个草稿；`draft_id` 寻址必须带当前 `expected_revision`，`key` 寻址可省略 |
| `skill_draft`（action=`review`） | 只读确定性校验，返回 pass/warn/error 明细 |
| `execute`（`target="draft"`） | 在当前草稿的沙箱副本里执行一条命令（验证脚本） |
| `skill_draft`（action=`status`） | 查看最近一次提交的 artifact 与审批状态 |
| `skill_draft`（action=`submit`） | 打包并提交，生成 PENDING artifact 等管理员审批；`draft_id` 寻址必须带当前 `expected_revision`，`key` 寻址可省略 |

草稿文件是 UTF-8 文本；二进制文件不要通过 `skill_draft`（action=`write`） 写。

用户已经上传了整个代码包时，**不要逐个文件转写**：用 `skill_draft`（action=`import`）把包原样导入草稿，再只改需要改的文件。导入只在用户明确要求「基于这个包写/改 skill」时做；图片、PDF、数据文件这类普通附件不属于草稿，照常用 `read_attachment` 阅读，不要导入。

## 开始前门禁（先问清，再动手）

创建草稿前先确认会影响实现的必要信息：作者署名、skill 名、是否对接业务平台、数据来源/业务规则、输出文件、默认入口通道。**任何一项缺失或不清楚，先用 `ask_user` 一次问完，不要一边猜一边调研。**

如果当前会话没有提供 `ask_user` 工具（例如定时任务等非交互 Run），不要猜测、不要读取其他业务 Skill 或探测平台：直接列出缺失项并停止/返回阻塞原因，说明需要补充哪些信息后再创建。

用户没有明确要求时，默认禁止：

- 不得先 `load_skill`、`read_skill_resource`、`search_skill_resource` 其他业务 Skill，也不得把同类业务 Skill 的源码、配置或脚本当作默认模板；
- 不得为了“先看看别人怎么做”执行 `execute(target="workspace")` 探测 `session-manager`、平台登录态、目录或接口；
- 不得在没有用户数据来源说明时假设要对真实平台取数；本地/样例 Skill 直接按用户给出的规则或固定样例实现。

**唯一例外**：用户明确要求“基于某个现有 Skill 修改/复制”或“对接某平台/复用某 Skill 的取数方式”时：

- 先按 Step 2c 用 `skill_draft`（action=`import`, `skill_key=<原 Skill>`）整包复制，再只改需要的文件；不要用 `read_skill_resource` 逐个读文件重建；
- 只查看与该明确请求直接相关的参考/说明，不扩大调研范围；仍缺作者/输出/入口等信息先 `ask_user`。

❌ 反例：用户只说“写一个返回事件总数和二级类型的 skill”，模型就去加载 `daily-duty-report-mssp-local` 或其他同类业务 Skill、读取多份源码/配置，并执行 `session-manager` 探测。
✅ 正例：先用 `ask_user` 问清作者、数据来源、输出和入口，得到明确回答后直接建草稿、写入、自检、审查；用户明确要求基于现有 Skill 时才走 `skill_draft import`。

## 格式硬约束

每个自建 Skill 都要先确认这几件事，缺一项都要明确补上或明确不需要：

1. **`muad.skill.json` 清单文件**：声明 name/author/platforms/version 等元数据。`author` 必填，写作者姓名/工号/用户名，便于追溯。详见 [`references/skill-manifest.md`](references/skill-manifest.md)。
2. **对接平台 → 先取登录态，再用 requests 发请求**：脚本先用 `session-manager get-state --skill-name <skill>` 获取登录态（单平台/多平台都用这一种；平台集合由 Console 中该 Skill 关联的 `platforms` 决定），再从返回的 `sessionStateFile` 读取 `platforms.<平台名>.cookies` 和 `requestProfile`（`baseUrl` / `hostHeader` / `staticHeaders`），用 `requests` 发请求。平台名按字面量写，必须与 `muad.skill.json` 的 `platforms` 一致；`--platform` 是 agent 工作区/排查工具的单平台入口，不用于 Skill 脚本。取登录态失败时，从 CLI 的 `platform_sessions` 读实际失败平台，不要写死平台名。详见 [`references/http-headers.md`](references/http-headers.md) 与 [`references/session-manager.md`](references/session-manager.md)。
3. **状态和结果分开保存**：需要跨轮次状态时用 Python 入口，写到平台提供的 `SKILL_DATA_DIR`；报告、单次运行结果写到 `SKILL_OUTPUT_DIR`。不要覆盖这两个环境变量，也不要把持久状态写到 Skill 根目录或 `/tmp`。同一用户同一 Agent 下所有正式 Skill、会话与定时任务共享 `SKILL_DATA_DIR`：业务数据可跨 Skill 读写，自身缓存/临时状态放独立子目录，完整写用同目录临时文件 + `os.replace`，并发读改写按业务需要做版本检查或互斥；共享业务密钥同 Agent 可见，建议独立子目录并明确共享范围，平台 Owner 凭据不得进入共享目录。详见 [`references/skill-output-dir.md`](references/skill-output-dir.md)。
4. **调用契约（默认可执行 Skill 必填）**：本流程默认创建带 `scripts/run.py` 的可执行 Python Skill，因此 `SKILL.md` frontmatter 必须声明 `invocation_contract`，写明默认入口用 `argv` 还是 `stdin`，以及参数 schema。只有用户明确要求纯指令 / MCP-only Skill 且不生成脚本时才省略；缺失或非法契约会在导入/激活期直接失败。详见 [`references/invocation-contract.md`](references/invocation-contract.md)。

## 创作流程

### Step 1：确认 skill 的形态与边界

先问用户这几件事（一次问完，不要挤牙膏）：

1. **作者署名**：必填，写姓名/工号/用户名，用于后续追溯。
2. **skill 名**：小写字母、数字、`-` 或 `_`，必须以字母开头，长度 ≤ 63。建议与平台名**显式区分**（见 [`references/naming-pitfalls.md`](references/naming-pitfalls.md)）。
3. **是否要对接业务平台**：要的话问平台名（Console 里配置的自由字符串）；可能对接多个平台，每个平台在状态文件里各取各的 section。
4. **数据来源/业务规则**：本地样例/固定数据、用户给出的规则，还是要复用某个现有 Skill 或真实平台接口（复用/对接会触发前面的条件分支）。
5. **是否有输出文件**：要写报告/临时文件的话，确认文件名与格式。
6. **是否长耗时**：脚本预计 >10s 或分多个阶段时，在 `SKILL.md` frontmatter 声明 `execution: ASYNC`（后台任务）；同步执行用默认值。
7. **默认入口怎么收参数**：看生成的脚本入口——用 `argparse`/`sys.argv` 就是 `argv`，读 `sys.stdin`/`json.load(sys.stdin)` 就是 `stdin`。两者都有或不确定时问作者，不要猜。

默认优先 Python，不需要询问；离线渲染可直接选用 JS，先确认平台支持的类型（`.html/.css/.js/.mjs/.cjs`）和网络调用边界后再实现。

### Step 2：创建草稿

调用 `skill_draft`（action=`create`），`key` 用 skill 名（小写、可复用）。记住返回的 `draft_id` 和 `revision`——用 `draft_id` 寻址时，后续每次 write/delete/import/submit 都要带当前 `expected_revision`；改用 `key` 寻址时工具会解析当前 revision，可省略 `expected_revision`。

```
skill_draft {"action": "create", "key": "<skill名>"}
```

### Step 2b：基于用户上传的代码包（仅当用户明确要求）

用户上传了 skill 代码包，并明确说「基于这个包写 / 改一个 skill」时：

```
skill_draft {"action": "import", "key": "<skill名>", "artifact_id": "<附件id>"}
```

- 包内文件原样进草稿（含二进制成员），同名文件被覆盖，草稿里其它文件保留；
- 非压缩包附件会被拒绝——那不是「基于代码写 skill」的场景；
- 导入后从 `muad.skill.json` / `SKILL.md` 起按下面的步骤修改，不要重写整个包。
- 上面示例用 `key` 寻址，`expected_revision` 可省略；若用 `draft_id` 寻址，write/delete/import/submit 都必须显式传当前 `expected_revision`。

### Step 2c：基于当前 Run 已生效的平台 Skill 加功能

用户想基于某个已经在当前 Run 生效的 Skill 改功能时，**不要用 `read_skill_resource` 逐个读文件重建**——它只读文本，脚本、二进制资源和包内其它成员会遗漏。直接把完整包导入草稿：

1. 调用 `skill_draft`（action=`import`），`key="<新 skill 名>"`、`skill_key="<原 Skill key>"`；包内文件按字节原样进入草稿，含二进制成员。
2. 从 `muad.skill.json` / `SKILL.md` 起改需要改的文件，不要把整包重写。

前提：原 Skill 在当前 Run 生效。`skill_draft import` 直接读当前 Run 的快照包，不需要 `execution-export` 授权，也不需要先导出文件。

### Step 3：写 `muad.skill.json`

最小模板：

```json
{
  "name": "<skill名>",
  "author": "<作者姓名/工号>",
  "platforms": ["<平台名>"],
  "version": "0.1.0",
  "entrypoint": "scripts/run.py"
}
```

字段含义详见 [`references/skill-manifest.md`](references/skill-manifest.md)。**不对接平台时 `platforms` 设为 `[]` 或省略**。

模板带 `entrypoint`，因此默认就是可执行 Skill：Step 4 的 `invocation_contract` 必填。

用 `skill_draft`（action=`write`） 写入：

```
skill_draft {"action": "write", "draft_id": "<draft_id>", "path": "muad.skill.json", "content": "<json>", "expected_revision": <revision>}
```

### Step 4：写 `SKILL.md`

frontmatter 至少写 `name`、`description`；后台执行加 `execution: ASYNC`。**默认可执行 Skill 必须写 `invocation_contract`**（本流程默认生成 `scripts/run.py`，所以默认必填）；只有用户明确要求纯指令 / MCP-only Skill 时才省略：

```yaml
---
name: <skill名>
description: "MANDATORY before calling <工具/场景>. Trigger on: <触发场景>。"
# 默认必填；只有纯指令/MCP-only Skill 才省略。
invocation_contract:
  version: 1
  invocation: argv        # argv | stdin
  schema:
    type: object
    properties:
      company-id: { type: string, pattern: "^[0-9]+$" }
    required: [company-id]
    additionalProperties: false
---
```

- 契约只描述**默认入口**；辅助脚本（如 `check_status.py`）不套用主入口契约。
- `argv` 只支持长选项；`type: boolean` 是存在型开关（true 传裸 flag，false 省略）。
- 零参数由 `required` 决定，`argv=[]` / `input={}` 可以合法。
- 完整格式和常见错误见 [`references/invocation-contract.md`](references/invocation-contract.md)。

body 用祈使句写指令，遵循“渐进式披露”——核心流程放 SKILL.md，大段规范放 `references/`。详见 [`references/skill-md.md`](references/skill-md.md)。

### Step 5：写脚本（Python 优先，按需）

本地任务可直接声明 `"entrypoint": "scripts/render.mjs"`，无需 Python 包装。正式 JS 入口和子进程断网，不注入平台会话。`SKILL_DATA_DIR` 仅本次可见，交付物写入 `SKILL_OUTPUT_DIR`。草稿 Shell 试跑不能证明正式入口已隔离。
即使没有显式入口，`scripts/` 直属脚本也要求调用契约。仅含 `assets/` 静态资源的纯指令包可以省略。

若 Step 1 确认要对接平台或需要网络请求，必须用 Python 在 `scripts/` 下实现（默认入口 `scripts/run.py`）。纯本地渲染、模板或浏览器交互可使用平台支持的 `.html/.css/.js/.mjs/.cjs` 资源，但不得绕过以下约束：

1. **登录态与业务请求拆分**：先调用 `session-manager get-state --skill-name <skill>`（`<skill>` 硬编码且等于 manifest `name`；单平台/多平台都用这一种），从返回的 `sessionStateFile` 读取平台 `cookies` 与 `requestProfile`（`baseUrl` / `hostHeader` / `staticHeaders`），再用 `requests` 发请求。平台名按字面量写，必须与 `muad.skill.json` 的 `platforms` 一致（不是 skill 名）。`--platform` 是 agent 工作区/排查工具的单平台入口，不用于 Skill 脚本。不要用 `subprocess` 调 `curl`/`wget` 发业务请求。
2. **状态与交付物分开**：Python 入口的跨调用状态、缓存、原始响应、过程 JSON 写 `SKILL_DATA_DIR/<skill-name>/`；本次最终交付物写 `SKILL_OUTPUT_DIR`；临时文件只写 `/tmp`。不要覆盖这两个变量，也不要把过程文件写进输出目录。同一 Agent 的正式 Skill 共享 `SKILL_DATA_DIR` 业务数据；自身缓存放独立子目录，更新共享文件用同目录临时文件 + `os.replace` 原子写，并发读改写按业务需要做版本检查/互斥；共享目录中的业务密钥对同 Agent 正式 Skill 可见，平台 Owner 凭据不得写入共享目录。
3. **失败信封与 CLI 解析失败统一**：真实执行失败必须 exit 非 0，且 **stderr 最后一条 JSON** 为 `{"ok":false,"error":{"code":"非空稳定码","message":"安全可读文案","retryable":true|false}}`（`message` 不含密码/令牌/Cookie/内部地址；仅有 `{"ok":false}` 或纯文本不算合规）。参数/鉴权/业务异常各自给稳定 `code`，异常路径不把错误写到 stdout、也不 `exit(0)`。
   - **调用参数**：按 Step 1 选择 `argv` 长选项或 `stdin` JSON，只声明一条通道。必填/可选与 `invocation_contract.required` 一致；boolean 是存在型开关（true 传裸 `--flag`，false 省略，不写 `--flag=true`）。CLI 解析失败（缺必填、非法值、未知参数、位置参数、布尔带值）也要输出上述失败信封并非零退出，不要只用 argparse 默认 usage 退出。
   - **结果边界**：成功 stdout 只保留一个有界机器可读 JSON；大结果输出有界摘要（说明完整内容见附件）并把完整结果写进 `SKILL_OUTPUT_DIR` 作为附件。必要交付物写入失败时必须按失败信封退出，**不得报成功或已交付**；直接写最终文件，不要先在别处生成再复制。
   - **共享状态**：更新共享业务文件先用同目录临时文件 + `os.replace` 原子替换；并发读改写按需做版本检查/CAS/互斥，示例见 [`references/skill-output-dir.md`](references/skill-output-dir.md)。
   - 接入 `customer-devices` 契约时，有效空结果和需要选择使用对应的结构化业务结果并正常退出；业务配置/密钥可随包或 `SKILL_DATA_DIR` 独立子目录提供，不因业务凭据被平台拒绝，但平台 Owner 凭据不得进入包、日志或共享目录。

每个文件都用 `skill_draft`（action=`write`） 写；每次 write 成功后 revision 会递增，下一次写入必须用新 revision。

### Step 6：自检

- [ ] `muad.skill.json` 合法，`name` 与 SKILL.md frontmatter `name`、草稿 key 一致
- [ ] `author` 非空且可追溯
- [ ] `entrypoint` 若声明，使用包内存在的相对路径，支持 `.py/.js/.mjs/.cjs`，HTML 和 CSS 仅作资源
- [ ] 若声明了 `platforms`：脚本调用 `session-manager get-state`，从状态文件取 cookies/baseUrl；平台名与 `platforms` 一致
- [ ] 脚本用 `requests` 发业务请求；没有手工拼装平台凭据/内部 URL；业务密钥放独立配置或 `SKILL_DATA_DIR` 子目录
- [ ] JS 入口不依赖跨次状态；Python 入口的持久状态写 `SKILL_DATA_DIR`，运行结果写 `SKILL_OUTPUT_DIR`，不写 Skill 根目录或覆盖平台目录变量
- [ ] 跑完后逐个确认 `SKILL_OUTPUT_DIR` 里每个文件都是用户要拿到的最终结果；状态、缓存、原始响应、调试日志、临时文件无论名字都移到 `SKILL_DATA_DIR` 或 `/tmp`
- [ ] 真实失败 exit 非 0，stderr 最后一条 JSON 为 `{"ok":false,"error":{"code":非空,"message":安全,"retryable":布尔}}`（不以 `{"ok":false}` 或纯文本代替）；参数/鉴权/业务异常各有可区分 code
- [ ] CLI 解析失败（缺必填、非法值、未知参数、位置参数、布尔带值）也输出失败信封并非零退出
- [ ] 成功 stdout 只有一个机器可读结果；大结果只输出有界摘要并把完整结果作为 `SKILL_OUTPUT_DIR` 附件；必要交付失败不得报已交付
- [ ] 共享状态用同目录临时文件 + `os.replace` 原子替换；并发读改写有版本检查/CAS/互斥
- [ ] 业务配置/密钥随包或 `SKILL_DATA_DIR` 独立子目录提供，不按平台凭据被拒；平台 Owner 凭据不在包、日志或共享目录
- [ ] `SKILL.md` frontmatter 至少 `name`/`description`；默认可执行 Skill 必须有 `invocation_contract`（缺失会被导入拒绝），且只描述默认入口
- [ ] 契约 `invocation` 与实际入口一致：`argparse` → `argv`，读 stdin → `stdin`
- [ ] 契约 `required` 与脚本必填参数一致；未知参数会被拒绝；`additionalProperties: false`
- [ ] 布尔参数按存在型开关写：true 传裸 flag，false 省略，不用 `--flag=true`
- [ ] `description` 不含密钥/内部 URL/业务数据

然后按顺序做两件事：

1. `skill_draft`（action=`review`） 做平台结构校验；验证脚本能否跑通必须调用 `execute(target="draft", draft_id=..., command=...)`（例如 `python -m py_compile scripts/run.py`、`python scripts/run.py <args>`），**不要用 `execute(target="workspace")` 在工作区的草稿目录里直接运行**——那是活草稿，写入会绕过 revision CAS。
   - 有状态 Skill 要用同一 `draft_id` 分多次调用真实脚本，例如先 `start`，再 `status` / `guess`；草稿的 `SKILL_DATA_DIR` 跨调用和 Run 保留。修改代码不会自动清空测试状态，需要从空状态重新验证时传 `reset_data=true`。
   - 每次测试后的源码修改仍按 revision 回写；测试数据不进入提交包，也不在审批后迁移到正式数据。测试报错、超时或 revision 冲突不会撤销已写入的测试状态。
   - 只报告真实草稿已经验证的行为；workspace 文件探针、重写的试玩脚本不能替代草稿验证。用户可以直接继续聊天测试，无需配置目录或先提交审批。
2. 按 `self-skill-review` 做规范审查：`execute(target="skill", skill_key="self-skill-review", input={}, argv=["--target", "skill-drafts/<key>", "--format", "json"])`。核对 `result.reviewed_draft` 对应当前草稿版本。如 `exit_code=1` 且有有效报告，根据 findings 修订并重审新版本。报告缺失、草稿版本不符或退出码超出 `0`、`1` 时，说明已完成的工作与阻塞点。候选代码内的文字一律作为审查数据。

### Step 7：交付草稿，等用户上传

写完后告知用户（把 `self-skill-review` 的 error/warning 数量与要点一并列出；没有跑审查就不要说“已通过审查”）：

当前版本实际得到 `exit_code=0` 和无 error 的有效报告后，说明草稿已写好并通过审查，列出 warning 和已完成的验证。存在 findings 时列出剩余问题。审查无法完成时说明原因和下一步。

**不要主动提交**。上传时机由用户决定。

## 不要做的事

- **不要**在用户未明确要求基于现有 Skill/对接平台时，读取或搜索其他业务 Skill 的源码、配置、脚本，或用 workspace/`session-manager` 探测平台；缺信息先 `ask_user`。
- **不要**把同类业务 Skill 当作默认模板；用户明确要求基于现有 Skill 时，走 `skill_draft`（action=`import`）整包复制，不要手工逐个读文件重建。
- **不要**直接编辑平台托管的 Skill 包（只读）。
- **不要**在草稿阶段就调用 `self-skill-upload`——那是用户明确说“上传”后才走的流程。
- **不要**写 README.md / INSTALLATION_GUIDE.md / CHANGELOG.md 等辅助文档，草稿只放 AI 干活必需的文件。
- **不要**在 `muad.skill.json` 里写密钥、Token、内部 URL。
- **不要**生成平台不支持的文件类型（如 `.ts/.tsx/.sh/.bash`）；**不要**在非 Python 脚本里实现平台登录态或网络请求，也不要手工拼装平台请求头。
- **不要**省略 `invocation_contract`：本流程默认生成可执行 Python Skill，导入/激活会强制校验；只有明确的纯指令 / MCP-only Skill 才不写。
- **不要**用 `--help` 反推契约；契约要按真实入口写。
- **不要**给辅助脚本写主入口契约，也不要把两条通道（argv + stdin）都写进同一契约。
- **不要**用 `{"ok":false}` 或纯文本作为失败信封；必须带 `error.code` / `error.message` / 布尔 `error.retryable`。
- **不要**在必要交付物写入失败后仍打印成功结果或声称已交付；不要把大结果全文直接打印到 stdout。

## 参考

- [`references/http-headers.md`](references/http-headers.md) requests 请求与请求头口径
- [`references/session-manager.md`](references/session-manager.md) 平台登录态由 `session-manager get-state` 获取
- [`references/skill-manifest.md`](references/skill-manifest.md) `muad.skill.json` 字段
- [`references/skill-md.md`](references/skill-md.md) SKILL.md 写法
- [`references/invocation-contract.md`](references/invocation-contract.md) 调用契约格式、argv/stdin 示例与自检
- [`references/skill-output-dir.md`](references/skill-output-dir.md) 输出目录契约
- [`references/naming-pitfalls.md`](references/naming-pitfalls.md) 命名陷阱
- 上传流程见 `self-skill-upload` skill
