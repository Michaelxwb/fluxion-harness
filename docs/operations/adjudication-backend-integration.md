# 审核后端接入指南

> **适用对象**：要把一个"命令审核能力"接入 fluxion 的开发者 / 集成方 / 运维（MCP 工具、内置函数、so 动态库等任意形态）。
> **更新日期**：2026-12-23
> **文档修订**：v1.3，以当前代码事实为准（新增高危 skill 沙箱自检 §6.4.1、模型复核凭据写入 Secret §6.4.2；v1.2 起含任务通道审核开关 §6.7）。

本文回答三件事：命令执行前**怎么过审核**、审核后端**怎么接**、审核配置**怎么在 docker / k8s 落地并验证**。

阅读路径：

- 只想接一个现成 MCP 审核工具：看 §1 → §2 → §6.5 → §6.3 / §6.4；
- 想自研非 MCP 后端（内置 / so / 外部进程）：看 §3 → §4 → §6 → §7 → §8；
- 只想部署与排查：直接看 §6（配置全景 + docker / k8s）与 §8（验证）。

---

## 1. 概览：审核在哪发生、审什么

审核发生在**命令真正执行之前**，由工具执行管线经由 `AdjudicationPolicy` 卡点完成。触发条件是：

- 工具调用 `effect = EXTERNAL`（远程副作用）**且** `retry_safety != READ_ONLY`；
- 审核官**自身发起的调用**会被自适应排除（不会自己审自己）；
- 如果没有任何后端 / 能力声明，则不审核，直接走原策略。

> **任务通道**：worker 的定时任务 / 后台（即时）任务按冻结的 `MODE_TASK`（或全局 `MODE`）域档位执行审核，固定无人值守收敛；关闭任务通道用 `MUAD_ADJUDICATION_MODE_TASK=OFF`，不再有独立 kill-switch（见 §6.7）。

判定为"要审核"的命令，会被冻结成一份**送审命令文本**送交后端；后端返回一个裁决。裁决只有四种：

| 裁决 | 含义 |
|---|---|
| `allow` | 放行执行 |
| `block` | 拒绝执行（原因回给模型） |
| `review` | 转人工确认（不直接执行） |
| `unavailable` | 后端不可用 / 超时 / 返回值非法；按 `on_unavailable` 策略收敛 |

> 审核工具自己产出的附加信息（分数、命中规则、findings、trace 等）**不进入 fluxion 契约、不透传、不解释**。fluxion 只认上面这四种裁决。需要留痕的附加信息由审核工具自己负责。

---

## 2. 后端的唯一契约

所有后端形态共享一个最小接口（`AdjudicationBackend` Protocol，见 `packages/agent-core/src/muad_agent_core/adjudication/backend.py`）：

```python
class AdjudicationBackend(Protocol):
    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict: ...
```

两个冻结 dataclass（`packages/agent-core/src/muad_agent_core/adjudication/contracts.py`）：

```python
@dataclass(frozen=True)
class AdjudicationRequest:
    command_id: str      # 即 tool_call_id，用于"审了哪条、跑了哪条"关联
    command_text: str    # 最终下发文本，必须与执行文本同一份（审跑一致）
    tool_name: str
    source: str
    effect: str

@dataclass(frozen=True)
class AdjudicationVerdict:
    decision: str        # allow / block / review / unavailable
    reason: str = ""     # block/review 回给模型的受控可见原因
    raw_ref: str = ""    # 后端自填的审核方标识，见 §5
    source: str = ""     # 可选：裁决来源（rule / llm / unavailable / builtin / mcp / policy），仅供审计展示
```

**实现要点**：

- 只要实现 `adjudicate` 一个方法，就算一个合法后端。上层 `AdjudicationPolicy` + `ToolExecutionPipeline` 完全**不感知后端来源**——这是"可插拔"的全部含义。
- `decision` 必须是上面四种之一；构造 `AdjudicationVerdict` 时非法值会抛 `ValueError`。
- 后端异常**不要**直接抛到执行层：抛了也会被 policy 兜底成 `unavailable`，但更推荐你自己 try/except 后返回 `unavailable_verdict(ref, reason)`，让原因更明确。
- `command_text` 必须是最终要执行的同一份字符串——审的文本和跑的文本不一致会被审计层判 fail-closed。
- **已知限制（F1）**：`command_text` 目前只覆盖 `skill`（argv 拼串）与 `script`/`command`（命令工具取 `arguments.command`）两条路径；MCP / 其它以结构化参数为输入的工具**不把其余参数序列化进 `command_text`**，后端看不到这些参数内容。影响面：仅"参数里藏敏感语义"的自定义工具；对高危 skill 与命令工具不构成静默放行（argv/command 完整可见）。**当前实现不支持这种覆盖**：`skill_command.command_text_for` 的非 skill 分支只读 `arguments["command"]`、忽略 `command_field`；`PreparedToolCall.command_field` 也仅对 skill 由 `_skill_command_field` 填充，`ToolDefinition.command_field` 尚未被任何代码消费。要覆盖需先接通「`ToolDefinition.command_field` → `PreparedToolCall.command_field` → `command_text_for` 非 skill 分支」这条链路（属后续改动），在此之前请勿寄望于在工具契约里声明字段生效。
- `source` 是**可选**字段，后端可上报裁决来源（`rule` / `llm` / `unavailable` 等）；缺省为空，**不参与任何判定**，只落进审计（`diagnostic_json.adjudication.source`），用于排查"这条是规则判的还是模型判的"。

---

## 3. 后端形态与单一装配

### 3.1 三种形态，互斥单选

装配由 `AdjudicationSettings.backend`（枚举 `AdjudicationBackendKind`）决定，**恰好装配一种，互斥、不回落**：

| 形态 | 后端实现 | 适用 | 需要的配置 |
|---|---|---|---|
| `mcp`（默认） | `McpAdjudicationBackend` | 现成审核工具以 MCP 工具提供 | MCP server 的能力声明（§6.5） |
| `builtin` | `BuiltinVerifyAdjudicationBackend` | 联调 / 兜底验证 | 无 |
| `so` | `SoAdjudicationBackend`（ctypes 加载） | 原生动态库 | `SO_PATH` 指向 `.so`（§7） |

### 3.2 装配点与"只走一种"的保证

装配在 `apps/agent-runtime/src/muad_agent_runtime/application/executor.py` 的 `_adjudication_policy` 完成，按 `backend` 枚举分支：

- `mcp`：解析 `role=COMMAND_ADJUDICATOR` 的 MCP 服务器；**无适配器 / 无声明 → 不启用审核（仅原策略）**；
- `builtin`：直接构造进程内后端，不解析 MCP；
- `so`：直接构造 `SoAdjudicationBackend(so_path)`，不解析 MCP。

"只走一种"是这样保证的：选 `so`/`builtin` 后**根本不进 MCP 分支**；库缺失 / 路径未设 / 调用异常只会让该条命令 `unavailable`，交由 `settle(on_unavailable)` 收敛，**绝不静默回落到其它后端**。

---

## 4. 接入一个新后端（扩展点在哪）

**插拔扩展点只有一个**：给 `AdjudicationPolicy(backend=...)` 传你的实现对象。上层完全不感知来源。

### 4.1 走 MCP

审核能力以 MCP 工具形态提供，通过 catalog 的能力声明发现：

- MCP server 声明一条 `role=COMMAND_ADJUDICATOR` 的 capability（含 `tool` 名、`request_map`、`verdict_paths`）；
- 运行时 `find_role()` 扫描 server 能力，找到就构造 `McpAdjudicationBackend`，按 `request_map` 组装入参、按 `verdict_paths.decision` 取裁决；
- Console 侧保证**同租户至多一个** `COMMAND_ADJUDICATOR`、每个 server 至多一条该能力。

这是"配置驱动"的接入，不需要改代码。字段与约束见 §6.5。

### 4.2 非 MCP（内置函数 / so 动态库 / 外部进程）

这些形态**不必走 MCP**：只要你的类实现了 `adjudicate`，`AdjudicationPolicy` 直接 `await backend.adjudicate(request)`，完全不经 catalog / 适配器。

**现状与边界**：

- 接口层已支持任意形态可插拔；装配层现已内置 `builtin` 与 `so` 两种非 MCP 形态（见 §3）。
- 要接**新的第三种形态**（如独立外部进程），扩展 `AdjudicationBackendKind` 枚举 + `_adjudication_policy` 的一个分支即可，上层无需改。
- 后端装配统一在 `executor.py` 的 `_adjudication_policy` 里完成；共享包只保留 `AdjudicationBackend` Protocol 与引用串辅助，不再提供独立工厂。

### 4.3 验证专用内置后端（仅验证，默认关闭）

为验证"换后端上层零改动"，仓库内置了一个**仅用于验证**的进程内后端（`packages/agent-core/src/muad_agent_core/adjudication/builtin_backend.py`）：

- 开关：环境变量 `MUAD_ADJUDICATION_VERIFY_BUILTIN`，取 `1/true/yes/on` 视为开启（仅当 `MUAD_ADJUDICATION_BACKEND` 未显式设置时等价 `builtin`）；
- 默认关闭：未设置时该形态不生效，装配点走默认 `mcp`，**零生产影响**；
- 开启时：裁决由保守启发式给出，不依赖网络 / MCP，用于联调；
- 验证完**取消该环境变量即关闭**，无需改代码或改库。

> 它**不代表内建 core/so 审核能力就绪**——它只是"换后端行为一致"的验证载体。

---

## 5. 审核方标识（adjudicator_ref）规范

后端填进 `AdjudicationVerdict.raw_ref` 的字符串，用于审计与自适应自审排除，格式约定为 `<后端类型>:<标识>@<版本/hash>`：

| 形态 | 示例 |
|---|---|
| MCP | `mcp:<server>@<rev>` |
| 内置 core 包 | `core:<pkg>@<ver>` |
| so 动态库 | `so:<basename>@<sha256前12位>` |

要求：

- `raw_ref` 由**后端自己填**，不是审核工具提供；
- **不得包含任何密钥**；
- policy 会按前缀识别"非 MCP 来源"，用于自适应排除自审。

---

## 6. 审核配置总览（部署视角）

### 6.1 配置分四类

审核相关配置只有下面四类，部署时只需关心第 1、2 类；第 3 类由第 1 类在运行时冻结、无独立部署入口；第 4 类不可配：

| 类别 | 载体 | 是否生效 | 部署时改哪里 |
|---|---|---|---|
| ① 环境变量（形态 + 降级矩阵 + so 路径） | 进程环境 | **创建 Run/Task 时冻结进快照的输入源** | docker `.env` / k8s ConfigMap |
| ② MCP 能力声明 | 数据库（Console 配置） | `backend=mcp` 时生效 | Console UI |
| ③ Run/Task 级冻结策略 | 快照 `policy_json["adjudication"]` | **已接线**：创建时由类别①冷冻进快照，只影响新 Run/新 Task | 改类别①（影响新建）；旧对象无该键时回退 `from_env()` |
| ④ 代码内固定 | 源码常量 / 请求属性 | 固定行为 | 不可配 |

> **重要**：类别①的 `MUAD_ADJUDICATION_*`（后端形态、降级矩阵、全局模式与四个域档位 `MODE_SKILL/CHAT/TASK/EGRESS`）决定 fluxion 侧"装哪种后端 + 各域按什么档位审核"，`backend=so` 时另有 `CMDINSPECT_*` 决定内核判定行为（见下）。这些值在**创建 Run/Task 时被冻结进快照**：
> - Run：创建时写入 `RuntimeSnapshot.policy_json["adjudication"]`，执行时经 `run.snapshot_id` 读回、透传 `ExecutorRequest.adjudication`；
> - Task：写入 `TaskExecutionSnapshotV4.policy["adjudication"]`，执行时读回；
> - 快照里**没有**该段（改动前的旧 Run/旧 Task）时回退 `AdjudicationSettings.from_env()`——语义等同"该对象创建时审核未配置"。
>
> 因此改环境变量**只影响此后新建的 Run/Task**，在飞对象继续用各自冻结的那份（RULE-08）。没有即时 kill-switch：任务通道关闭用域档位 `MUAD_ADJUDICATION_MODE_TASK=OFF`（随快照冻结，旧对象仍按各自冻结值执行；需立即停用某域时通过新对象/回滚部署控制）。

### 6.2 环境变量全表

| 环境变量 | 作用 | 取值（默认加粗） |
|---|---|---|
| `MUAD_ADJUDICATION_BACKEND` | 后端形态（互斥单选） | **mcp** / builtin / so |
| `MUAD_ADJUDICATION_SO_PATH` | `backend=so` 时 `.so` 的**容器内**绝对路径 | 空串（so 形态必设） |
| `MUAD_ADJUDICATION_SO_TIMEOUT_SECONDS` | 外层调用 so 的超时（秒）；**须大于 `CMDINSPECT_LLM_TIMEOUT` 并留 5~10s 缓冲**，否则外层先截断为 `so_timeout`/`unavailable` | **20** |
| `MUAD_ADJUDICATION_MODE` | 全局审核档位（兜底）；不写任何档位键时取 **OFF** | **OFF**（无档位键）/ **OBSERVE**（配了域档位键但没写它）/ ENFORCE |
| `MUAD_ADJUDICATION_MODE_SKILL` | skill 域档位（未配继承全局） | ENFORCE / HIGH_RISK_ONLY / OBSERVE / OFF |
| `MUAD_ADJUDICATION_MODE_CHAT` | chat 域档位（未配继承全局） | ENFORCE / OBSERVE / OFF |
| `MUAD_ADJUDICATION_MODE_TASK` | task 域档位（未配继承全局即可；关闭任务通道用 `OFF`） | ENFORCE / OBSERVE / OFF |
| `MUAD_ADJUDICATION_MODE_EGRESS` | egress 域档位（本期仅配置位，未接线） | ENFORCE / OBSERVE / OFF |
| `MUAD_ADJUDICATION_ON_UNAVAILABLE` | 后端不可用处置 | **FAIL_CLOSED** / REQUIRE_HUMAN / FAIL_OPEN |
| `MUAD_ADJUDICATION_VERIFY_BUILTIN` | 旧兼容开关（仅当 `BACKEND` 未设时等价 builtin） | `1` |

> 生效优先级（RULE-D1）：全局 `MODE=OFF` 总闸 ＞ Run `effective_risk=high` 强制送审（域 OFF 跳过不了，仍按 ENFORCE；OBSERVE 只记录不拦）＞ 域档位 ＞ 全局兜底。`HIGH_RISK_ONLY` 仅 skill 域合法。

> 缺省别混用：**完全未配置任何档位键**（`MODE` / `MODE_SKILL/CHAT/TASK/EGRESS`）时，`from_env()` 取全局 **`OFF`**——升级到带审核能力的版本但还没做配置的环境，必须保持「接入前不审核」的行为，所有域都不送审、不拦截。只设 `BACKEND` / `SO_PATH` / `CMDINSPECT_*` 等通路键**不算开启审核**。
>
> 开启方式是**显式配置域开关**：写了任一域档位键（但没写 `MODE`）时全局兜底 `OBSERVE`，未显式配置的域继承它；例如只写 `MODE_SKILL=HIGH_RISK_ONLY` 就是「skill 只审高危，其余域观察档（送审但只记录、不拦截）」。显式写 `MODE=OFF` 则是**总闸**，压过一切域档位。**档位键非法值**（大小写/拼写错误）按最严 `ENFORCE` 处理并打 WARNING，不静默回落到 `OBSERVE`。快照/设置段解析（`parse`）与 dataclass 裸构造回落到最严 `ENFORCE`，用于内部基线与非法值兜底。

审核是**进程级**配置：`agent-runtime` 与 `agent-worker` 都执行命令工具，**二者必须设同一组**；只配一个会出现"有的 Run 审核、有的不审核"。`console-platform` 不执行命令，配了也不起作用（无害）。改完这组变量（含 `MODE` / `ON_UNAVAILABLE` / `*_MODE`）**必须重启 agent-runtime 与 agent-worker**；新值只影响重启后新开始的 Run（闸门在 Run 开始时冻结进快照），进行中的 Run 沿用旧值。

> 任务通道不再有独立开关：worker 的定时任务、后台/即时任务沿用同一组变量与冻结设置，由 `MODE_TASK` 域档位控制（未配继承全局 `MODE`，关闭用 `OFF`），**任务一律按无人值守收敛**；高危 skill 无论域档位如何都会强制送审与强制沙箱（见 §6.7）。注意：`MODE_TASK=OFF` 是**任务通道总开关**——`SKILL`/`BATCH` 也在 `_run_skill` 里走任务通道，因此 `OFF` 会连同它们的非高危审核一并放行（高危始终强制送审，不受影响）。只想关 task 域命令而保留 skill 域审核时，不要用 `MODE_TASK=OFF`，而应改用 skill 域自身档位控制。

> 定时任务预扫（`task_command_preflight`）与运行期同口径：有 `argv` 用 argv，契约声明了 `command_field` 时还会扫该字段的参数值；预扫只在明确高风险时提前失败，**不因预扫不确定就拦截**，最终是否送审以运行期判定为准。

**`backend=so` 时还有第二组变量**：它们不是 fluxion 读的，而是 **so 库自身**（`cmdinspect-core` 内核）在初始化时读的。两组都要设，缺一不可：

| 环境变量 | 作用 | 取值（默认加粗） |
|---|---|---|
| `CMDINSPECT_LLM_URL` | 模型复核端点（chat/completions 完整 URL）；**留空 = 纯规则模式**（规则无结论即 `unavailable`） | 空 |
| `CMDINSPECT_LLM_KEY` | Bearer Key（自建内网网关可空）；**只放 Secret，k8s 写法见 §6.4.2** | 空 |
| `CMDINSPECT_LLM_MODEL` | 模型名 | 空 |
| `CMDINSPECT_LLM_TIMEOUT` | 单次复核总超时（Go duration，如 `40s` / `2m`）；**须小于外层 `MUAD_ADJUDICATION_SO_TIMEOUT_SECONDS`** | `40s` |
| `CMDINSPECT_LLM_REASONING_EFFORT` | 推理强度 `low` / `medium` / `high` | 空（按 low） |
| `CMDINSPECT_LLM_CATALOG` | 操作目录**内联文本**（**推荐**，优先于 `_FILE`），追加进 system 提示词 | 空 |
| `CMDINSPECT_LLM_SCENE` | 业务场景说明**内联文本**（**推荐**，优先于 `_FILE`） | 空 |
| `CMDINSPECT_RULES_YAML` | 外部规则**内联 YAML 文本**（优先于 `_DIR`） | 空（用内置） |
| `CMDINSPECT_LLM_CATALOG_FILE` | 操作意图目录文件（`CATALOG` 为空时生效），**risk-scan 的 prompt 核心** | 空 |
| `CMDINSPECT_LLM_SCENE_FILE` | 业务场景说明文件（`SCENE` 为空时生效） | 空 |
| `CMDINSPECT_RULES_DIR` | 外部规则 YAML 目录（`RULES_YAML` 为空时生效） | 空（用内置） |
| `CMDINSPECT_MAX_SCORE` | 允许放行的最高分档（超过转 block/review） | `2` |
| `CMDINSPECT_DENIED_OPS` | 操作意图黑名单（逗号分隔，命中即 block） | 空 |

> 通用审核与风险排查的差别，**只在这两段 prompt**（`CATALOG` / `SCENE`，或各自对应的 `_FILE`）：配了就是"风险排查口径"，不配就是通用口径。**不需要两个后端**，改内容即可切换，且**不需要重编 `.so`**。
>
> **内联优先**：`CATALOG` / `SCENE` / `RULES_YAML` 直接放文本，优先于 `_FILE` / `_DIR`，且**都不是必填**（不配回落内置规则 / 通用口径）。这样 docker 与 k8s 都**不需要挂任何卷**。多行文本的写法：docker 可直接写在 `.env` 的**双引号**里（`K="a\nb"` 会被 Docker Compose 解码为换行，也可直接跨行书写；v2 实测支持），也可用 compose `environment` 的块标量（`|`）；k8s 直接放 ConfigMap `data` 的块标量。**不要用 JSON 序列化**——so 读取的是原始文本，JSON 的引号与 `\n` 会原样进入提示词。注意 `.env` 里若值含 `$`，Compose 会做变量替换，需写成 `$$`（当前 catalog/scene 无 `$`，不受影响）。

### 6.3 docker 环境配置（`devops/docker`）

> **内网 LLM 域名注意**：容器用 Docker 内嵌 DNS（`127.0.0.11`）转发公网 DNS，**不继承宿主机 `/etc/hosts`**。若 `CMDINSPECT_LLM_URL` 用内网域名（如 `newapi-ai.sangfor.com`），必须给 `agent-runtime` / `agent-worker` 加 `extra_hosts`（或改配可达的内网 `dns`），否则容器内解析失败、so 记为 `unavailable`：
>
> ```yaml
> services:
>   agent-runtime:
>     extra_hosts: ["newapi-ai.sangfor.com:10.72.1.94"]
>   agent-worker:
>     extra_hosts: ["newapi-ai.sangfor.com:10.72.1.94"]
> ```

| 配置 | 落在哪 | 做法 |
|---|---|---|
| 环境变量（类别①） | 仓库根 `.env` | compose 的 `env_file: ../../.env` 注入容器环境 |
| MCP 能力声明（类别②） | Console UI（PG） | 在 MCP 编辑页高级设置里填，与部署形态无关 |
| so 文件 | `/opt/muad/lib/`（`compose.mount.yaml` 把 `/opt/muad` 挂到 `/app`） | 或直接打进镜像 |
| 审计 | PG | 无需配置（写 `tool_call_audit` 列） |

**完整 `.env` 示例**（`backend=so`，含 so 库自身那组；按需改值）：

```bash
# ===== fluxion 侧：选后端与降级矩阵 =====
MUAD_ADJUDICATION_BACKEND=so
MUAD_ADJUDICATION_SO_PATH=/app/lib/libmuad_adjudicate.so
# 外层调用 so 的超时（秒）：须 > CMDINSPECT_LLM_TIMEOUT + 5~10s 缓冲
MUAD_ADJUDICATION_SO_TIMEOUT_SECONDS=20
MUAD_ADJUDICATION_ON_UNAVAILABLE=FAIL_CLOSED
# 档位：不配任何档位键时全局 OFF（升级上来保持不审核）。显式开启的方式——
# 只审高危 skill：写下面一行即可，其余域继承全局兜底 OBSERVE（送审、只记录不拦截）。
MUAD_ADJUDICATION_MODE_SKILL=HIGH_RISK_ONLY
# 要全量拦截：显式设 MODE=ENFORCE，并把想放行的域显式写 OFF/OBSERVE。
# MUAD_ADJUDICATION_MODE=ENFORCE
# MUAD_ADJUDICATION_MODE_TASK=OFF

# ===== so 库侧（cmdinspect-core 内核读取）=====
# 模型复核：URL 留空 = 纯规则模式（规则无结论即 unavailable，交由上面的 ON_UNAVAILABLE 收敛）
CMDINSPECT_LLM_URL=
CMDINSPECT_LLM_KEY=
CMDINSPECT_LLM_MODEL=
CMDINSPECT_LLM_TIMEOUT=40s
CMDINSPECT_LLM_REASONING_EFFORT=low
# 风险排查口径的 prompt 文件（容器内路径，建议放 /app/configs 并挂载；留空=通用口径）
CMDINSPECT_LLM_CATALOG_FILE=
CMDINSPECT_LLM_SCENE_FILE=
# 可选：外置规则 / 阈值 / 黑名单
CMDINSPECT_RULES_DIR=
CMDINSPECT_MAX_SCORE=2
CMDINSPECT_DENIED_OPS=
```

配套操作：

```bash
# 1) 放 so 到挂载目录（compose.mount.yaml 把宿主 /opt/muad 挂到容器 /app）
mkdir -p /opt/muad/lib
cp <编译产物>/libmuad_adjudicate.so /opt/muad/lib/
chmod 755 /opt/muad/lib/libmuad_adjudicate.so      # 缺执行位会 Permission denied

# 2) 把 .env 改好（上面的内容追加/替换）

# 3) 重启两个执行进程（SO_PATH 与 CMDINSPECT_* 均启动期读取，热重载不会重载 .so）
cd /opt/muad
docker compose -f devops/docker/compose.dev.yaml -f devops/docker/compose.mount.yaml \
  --env-file .env up -d --force-recreate agent-runtime agent-worker
```

> 若把 catalog/scene 文件放宿主机，需在 compose 里额外挂到容器（如 `/opt/muad/configs:/app/configs`），并让 `CMDINSPECT_LLM_CATALOG_FILE=/app/configs/catalog.md`。文件内容首次调用读取一次，改完需重启。

> 若保持 MCP 形态：`.env` 里**不要**设 `MUAD_ADJUDICATION_BACKEND`（默认 `mcp`），只在 Console 配好类别②即可；降级矩阵仍可用类别①的 `MODE` / `ON_UNAVAILABLE` / 域档位调整。

### 6.4 k8s 环境配置（`deploy/k8s` 或 helm）

`muad-common` ConfigMap 被各 Deployment 通过 `envFrom.configMapRef` 注入，审核键均**不含凭据**（全部是形态/枚举/路径），因此放 ConfigMap 即可，不必进 Secret：

```bash
kubectl -n muad patch configmap muad-common --type merge -p '{"data":{
  "MUAD_ADJUDICATION_BACKEND":"so",
  "MUAD_ADJUDICATION_SO_PATH":"/app/lib/libmuad_adjudicate.so",
  "MUAD_ADJUDICATION_MODE":"ENFORCE",
  "MUAD_ADJUDICATION_MODE_SKILL":"HIGH_RISK_ONLY",
  "MUAD_ADJUDICATION_MODE_CHAT":"OBSERVE",
  "MUAD_ADJUDICATION_MODE_TASK":"OBSERVE",
  "MUAD_ADJUDICATION_MODE_EGRESS":"OBSERVE",
  "MUAD_ADJUDICATION_SO_TIMEOUT_SECONDS":"70",
  "MUAD_ADJUDICATION_ON_UNAVAILABLE":"FAIL_CLOSED",
  "CMDINSPECT_LLM_URL":"",
  "CMDINSPECT_LLM_MODEL":"",
  "CMDINSPECT_LLM_TIMEOUT":"40s",
  "CMDINSPECT_LLM_CATALOG_FILE":"/app/configs/catalog.md",
  "CMDINSPECT_LLM_SCENE_FILE":"/app/configs/scene.md",
  "CMDINSPECT_MAX_SCORE":"2"
}}'
kubectl -n muad rollout restart deploy/muad-agent-runtime deploy/muad-agent-worker
```

> 高危 skill 审核的档位组合：`MODE_SKILL=HIGH_RISK_ONLY`（只强制高危技能，normal 只记录）+ 其余域按需 `MODE_CHAT/TASK/EGRESS=OBSERVE`。**这些档位键必须显式写**——一个档位键都不写时全局 `OFF`，不送审也不拦截（等价未接入审核）。`MODE=OFF` 是总闸，`MODE_TASK=OFF` 会连任务通道里的技能一起关掉，不要当降噪开关用。`SO_TIMEOUT` 必须大于 `CMDINSPECT_LLM_TIMEOUT` 并留缓冲，否则意图分类会被外层先截断。`MODE_*` 在 Run 启动时冻结，改完必须重启两个 Deployment。

### 6.4.1 高危 skill 沙箱（bwrap）与上线自检

**沙箱**：高危 skill 在 bwrap 里执行。ConfigMap 已有 `SANDBOX_MODE=bwrap`；`agent-runtime`/`agent-worker` 的 pod 还需放开 seccomp（仓库 `deploy/k8s/base` 已加 `seccompProfile: Unconfined`），并保证节点允许非特权 user namespace（`kernel.unprivileged_userns_clone=1` / `user.max_user_namespaces>0`）。否则高危调用会被 `SANDBOX_UNAVAILABLE` 拦下。若集群 PodSecurity 不允许 `Unconfined`，改用允许 `unshare`/`mount` 的自定义 seccomp profile。

**上线前自检**（集成环境）：

1. 镜像内 so 有效：`ls -l /app/lib/libmuad_adjudicate.so` 约 7.3MB、前 4 字节 `7f 45 4c 46`（ELF）、`sha256sum` 与发布值一致（当前 `340431ef…` 前缀）。
2. 构建日志里 so 阶段是"staged N bytes"，不是 0 字节占位（拉包失败会静默降级、构建仍成功）。
3. 配好 `MUAD_ADJUDICATION_BACKEND=so` **并显式写档位**（如 `MUAD_ADJUDICATION_MODE_SKILL=HIGH_RISK_ONLY`；不写档位键则全局 `OFF`、不送审）后跑一次高危技能调用，审计 `adjudicator_ref=so:libmuad_adjudicate.so@<sha8>`。
4. 取判定 smoke：benign 命令 `allow`、`rm -rf /` 类 `block`、模糊命令 `review`。
5. 迁移顺序：`migrate-job` 执行 `alembic upgrade head`，审核相关迁移在链尾（`0070 → 0071 → 0072`，单头 0072，见 §11）；两个需求同批上线时按此顺序最后应用。

**凭据**：`CMDINSPECT_LLM_KEY` 只放 Secret，不要放 ConfigMap；具体写法见 §6.4.2。

| 配置 | 落在哪 | 做法 |
|---|---|---|
| 环境变量（类别①） | ConfigMap `muad-common` | 上面的 patch；helm 用 `muad-agent-runtime` / `muad-agent-worker` 的 `service.extraEnv` 列表 |
| so 库依赖（`CMDINSPECT_*`） | ConfigMap `muad-common` | 与 `MUAD_ADJUDICATION_*` 一并注入，键见上 |
| prompt / 规则文件（catalog、scene、外部规则） | ConfigMap volume 或镜像内文件 | 内容放 ConfigMap，挂到 runtime/worker 的 `/app/configs`，`CMDINSPECT_LLM_CATALOG_FILE` 等指向它 |
| MCP 能力声明（类别②） | Console UI（同一 PG） | k8s 与 docker 共用同库，配一次即可 |
| so 文件 | **推荐打进 runtime/worker 镜像**（`COPY → /app/lib/`） | 或走共享卷，但需给两个 Deployment 都加 `volumeMounts` |
| 审计 | PG | 无需配置 |

ConfigMap **不适合**承载 `.so`：它是二进制的，且单键有大小限制。so 走镜像最稳；若走共享卷（见下），需给 `muad-agent-runtime` 与 `muad-agent-worker` **两个** Deployment 都挂同一个卷。

**k8s 现有共享卷**（`deploy/k8s/base`）：

| 卷 | 类型 / 访问模式 | 容量 | 挂载点 | 用途 |
|---|---|---|---|---|
| `muad-artifacts-rwx` | PVC，**ReadWriteMany** | 100Gi | `/mnt/muad-artifacts` | 跨 Runtime/Worker/Gateway 按 `storage_key` 互读制品 |
| `muad-workspaces-rwx` | PVC，**ReadWriteMany** | 100Gi | `/mnt/muad-workspaces` | 用户 Skill 执行数据/输出，按 tenant+user+Agent 隔离 |
| `skill-cache` | emptyDir | — | `/var/cache/muad/skills` | **每 Pod 独立，不共享**（RULE-skill-001 明确禁止改共享） |

要点：两个 RWX PVC 的 `storageClassName` 在清单里是**注释状态**，需按环境填（如 `nfs-rwx` / `muad-nfs-public-provisoner`），否则 PVC 无法绑定；二者语义上是**数据卷**，把 so 塞进去虽可共享，但版本/可执行权限不好管，生产建议仍把 so 打进镜像。

### 6.4.2 模型复核凭据（`CMDINSPECT_LLM_KEY`）写入 Secret

`CMDINSPECT_LLM_KEY` 是 LLM 网关的 Bearer Key，只进 Secret，不进 ConfigMap。基础三键（`DATABASE_URL` / `REDIS_URL` / `INTERNAL_SERVICE_TOKEN`）仍由 README 第 2 步的 `create` 建，这个键对已有 Secret patch 追加就行——`stringData` 由 k8s 自动转 base64，`--type merge` 不动其它键：

```bash
kubectl -n muad patch secret muad-external --type merge \
  -p '{"stringData":{"CMDINSPECT_LLM_KEY":"<LLM 网关签发的 Key>"}}'

# 可选：解出来长度非 0 即可，不要打印值
kubectl -n muad get secret muad-external \
  -o jsonpath='{.data.CMDINSPECT_LLM_KEY}' | base64 -d | wc -c

kubectl -n muad rollout restart deploy/muad-agent-runtime deploy/muad-agent-worker
```

两个 Deployment 已声明该键的 `secretKeyRef`（`optional: true`），重启后生效。不配也能启动：so 回落纯规则模式（规则无结论即 `unavailable`，再按 `MUAD_ADJUDICATION_ON_UNAVAILABLE` 收敛），症状是模糊命令拿不到模型结论，不是 CrashLoop。轮换同理：patch 新值 → 重启 → 再吊销旧 Key。外部平台因子 `EXTERNAL_ASSERTION_PLATFORMS_JSON` 是多行 JSON，才需要用 `build/INTRANET-K8S-DEPLOY.md` §1.2 的「写文件 + base64」方式（详见 `mssw-channel-deploy.md` §4.3）。

### 6.5 MCP 能力声明（Console 配置，非环境变量）

只有 `backend=mcp`（默认）才需要。声明落在 `control.mcp_server.capabilities`（运行时读冻结快照），在 Console 的 MCP 编辑页"高级设置 → 能力声明"里填写：

```json
{"role": "COMMAND_ADJUDICATOR",
 "tool": "<该 server catalog 内的工具名>",
 "request_map": {"<工具入参字段>": "command|command_id|target"},
 "verdict_paths": {"decision": "data.decision", "reason": "data.reason"}}
```

- `role`：固定 `COMMAND_ADJUDICATOR`；
- `tool`：该 server catalog 里**真实存在**的工具名（准入期校验，缺失则 `ADJUDICATOR_TOOL_MISSING` fail-closed）；
- `request_map`：把送审信息映射到工具入参，源值只允许 `command` / `command_id` / `target`；
- `verdict_paths`：`decision` 必填（从工具返回 JSON 里取点路径，支持一层 `a.b`），`reason` 可选。

约束：同租户**至多一个** `COMMAND_ADJUDICATOR`，每个 server **至多一条**该能力（Console 后端强制校验）。

> 声明了 `role` 的工具属于"运行时直接调用的能力"，**不会暴露给模型**，防止模型自行发现并调用。

### 6.6 Run/Task 级冻结策略（已接线）

`AdjudicationSettings.parse()` 解析一份 `policy_json["adjudication"]`（`frozen_payload()` 生成，`schema_version=2`），键名与环境变量不同：`schema_version`、`adjudication_mode`、`mode_skill`、`mode_chat`、`mode_task`、`mode_egress`、`on_unavailable`、`adjudication_backend`、`adjudication_so_path`（已删除旧的 `enabled` 键）。**已接线**：

- **Run**：`_create_run` 以 `AdjudicationSettings.from_env()` 冻结写入 `RuntimeSnapshot.policy_json["adjudication"]`；执行时 `_stream_run` 经 `run.snapshot_id` 读回、`adjudication_settings_of` 解析后透传 `ExecutorRequest.adjudication`（新建 / 续跑 / 队列续跑三条路径一致）。
- **Task**：`schedule_admission` 冻结写入 `TaskExecutionSnapshotV4.policy["adjudication"]`，执行时 `_task_adjudication_settings` 读回。
- **旧对象回退**：快照缺该段时回退 `AdjudicationSettings.from_env()`。

因此改环境变量只影响此后新建的 Run/Task；在飞对象按各自冻结值执行（RULE-08）。

另外两类"看似配置、实则不可配"：

- **触发条件**：`effect=EXTERNAL` 且非 READ_ONLY，由工具定义元数据决定；
- **无人值守**：由调用方在构造策略时决定。运行时（chat/Run）走 `RunRequest.unattended`（默认 `False`，经 DB 列 `run_record.unattended` 贯通到 `ExecutorRequest`）；worker 任务通道**固定按 `unattended=True`** 构造 `AdjudicationPolicy`（见 §6.7）。`unattended=True` 时 `review` 不再挂起等人，而是直接拒绝（`COMMAND_BLOCKED`）。

### 6.7 任务通道审核与高危 skill 定向审核

worker 的任务执行（定时任务 `SCHEDULED`、后台/即时任务 `IMMEDIATE`、批量 `BATCH`、技能任务）与 chat/Run 走不同入口：它经过 `AgenticToolRegistry` 与技能执行器，全部按冻结的 `policy["adjudication"]` 与快照 skill 风险标记判定：

- **域与风险判定**：统一走 `RiskDomainResolver`：skill 执行 → skill 域（风险取快照 skill 的 `risk_level`，缺失/非法按 `high` fail-safe）；非 skill 但 Run `effective_risk=high` → 强制按 `high` 且强制送审；其余按通道归 chat/task 域 normal。命令无可审文本（`intent_unknown`）不归 high：chat 转人工挂起，task 无人值守直接 `COMMAND_BLOCKED`；OBSERVE 仅记录并放行（`skip_reason=intent_unknown`）。
- **档位优先级**（RULE-D1）：全局 `MODE=OFF` 总闸 ＞ Run `effective_risk=high` 强制送审（域 OFF/HRO 跳过不了，按 ENFORCE；域 OBSERVE 仍只记录不拦）＞ 域档位（`HIGH_RISK_ONLY` 仅 skill 域合法）＞ 全局兜底。
- **任务通道收敛**：`unattended=True`，`block` → 拒；`review`（含需要人工）→ 直接拒绝 `COMMAND_BLOCKED`，不挂起；`unavailable` 按 `on_unavailable` 收敛（默认 `FAIL_CLOSED` 拒）。
- **两层判定顺序与预扫**：先过冻结白名单（不在白名单的工具直接 `TOOL_NOT_ALLOWED`，绝不触达审核后端）；任务创建期预扫同样按档位收敛（OFF/OBSERVE 放行；ENFORCE 或高危 skill 跑共享 heuristics，命中拒建 `TASK_COMMAND_BLOCKED`）；AGENTIC 建单 skill 未定按 normal。
- **风险状态与快照**：Console 导入/编辑可打标 `risk_level`（`high|normal`，非法值 400，改标落配置审计含操作者/时间/前后值）；快照 v3/v4 携带 skill `risk_level`；Run `effective_risk` 只升不降（`high` 前向生效，崩溃恢复读 `run_record.effective_risk`），子任务快照继承父 `effective_risk`。
- **高危强制沙箱**（RULE-D7）：`risk_level=high` 的 skill 只允许 `bwrap` 隔离执行；`dev-unsafe` / `disabled` / 无 bwrap 探针直接失败 `SANDBOX_UNAVAILABLE`，不回落宿主。
- **后端可用性**：`so` / `builtin` 形态直接构造；`mcp` 形态缺审核官时 normal 走内置基线不送审，high 仍 fail-closed。
- **指标**：`adjudication_decisions_total{risk_level,decision,skip_reason}`（worker 在 `worker/service.py` 装配处安装 recorder，runtime 在 `application/adjudication/__init__.py` 安装；`skip_reason ∈ {not_high_risk_skill, mode_off, mode_observe, intent_unknown, ""}`）。
- **开关**：不再有 `TASKS_ENABLED` kill-switch（已删除 `MUAD_ADJUDICATION_ENABLED` / `MUAD_ADJUDICATION_TASKS_ENABLED`）；关闭任务通道用域档位 `MUAD_ADJUDICATION_MODE_TASK=OFF`，随快照冻结，只影响新建对象（RULE-08）。

> 阶段 2（未实现）：任务审计落库到时间线/事件、即时任务人工挂起与批准回写。这些需要新造一套任务侧的挂起/回放语义，不在本期范围。

---

## 7. so 库接入（ctypes）

### 7.1 C ABI（JSON-in / JSON-out）

```c
const char* muad_adjudicate(const char* req_json);
void        muad_free(const char* p);   /* 释放返回串 */
/* req:  {"command_id","command_text","tool_name","source","effect"}（兼容旧 {"command","max_score"}）
   返回: {"decision":"allow|block|review|unavailable","reason","score","source","command_id","operations"} */
```

- 入参 UTF-8 JSON；返回 `malloc` 的 NUL 结尾 UTF-8 串，调用方用 `muad_free` 释放；
- **长度契约**：返回串总长必须 ≤ 64 KiB（`_MAX_RESULT_BYTES`）；调用方读到 NUL 为止、超长按 `result_too_large` 拒绝。提供方不得返回未 NUL 结尾或超大缓冲区；
- 模型不可用时内核置 `source=unavailable`，壳映射为 `decision=unavailable`，**绝不让执行层崩**；
- 路径未配置 / 加载失败 / 调用异常 / 返回非法 → 一律 `unavailable`；
- 同时导出旧符号 `cmdinspect_adjudicate` / `cmdinspect_free` 作为别名，便于既有调用方迁移；
- `adjudicator_ref = so:<basename>@<sha256前12位>`。

### 7.2 两种来源

**A. 真实生产后端：`cmdinspect-core`（Go）编译**

生产审核逻辑在独立 Go 仓库 `cmdinspect-core`，由 `cmd/cshared` 壳用 `go build -buildmode=c-shared` 导出上面这套 C ABI。壳只装"机制"，LLM / Catalog / Scenario / 规则全部由 `CMDINSPECT_*` 注入（§6.2），**改内容不重编**：

```bash
# 在 cmdinspect-core 仓库根；用与运行镜像 glibc 对齐的 golang 镜像编译
docker run --rm -v "$PWD":/src -w /src \
  -e PATH=/usr/local/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  golang:1.25 bash -c 'command -v gcc >/dev/null || (apt-get update -qq && apt-get install -y -qq gcc); \
  /usr/local/go/bin/go build -mod=vendor -buildmode=c-shared -o libmuad_adjudicate.so ./cmd/cshared'
```

> 注意：`golang` 镜像里不要用 `bash -l`，login shell 会重置 PATH 导致 `go: command not found`；用绝对路径或 `bash -c`。

**B. 参考实现位置**

so 的 ABI 与参考实现由 `cmdinspect-core` 仓库提供（`cmd/cshared`）。本仓不再内置 C 占位实现、构建脚本与 ABI 自检；本地没有 Go 产物时，用 `builtin` 后端验证上层链路。

### 7.3 切换步骤

1. 在 `cmdinspect-core` 编译出 `.so`（§7.2 A），校验架构与运行容器一致（当前 `linux/amd64`）；
2. 放进容器可访问路径：docker 放 `/opt/muad/lib/`（→ 容器 `/app/lib/`），k8s 打进镜像 `/app/lib/`；
3. 设两组环境变量：`MUAD_ADJUDICATION_BACKEND=so` + `MUAD_ADJUDICATION_SO_PATH=<容器内路径>`，以及 `CMDINSPECT_*`（§6.2 / §6.3 / §6.4）。**只设这些通路键不会开启审核**（一个档位键都不写时全局 `OFF`，升级后与接入前一样不送审）；要审高危 skill 必须再显式写 `MUAD_ADJUDICATION_MODE_SKILL=HIGH_RISK_ONLY`，要全量拦截再显式设 `MUAD_ADJUDICATION_MODE=ENFORCE` 并把想放行的域写 `OFF`/`OBSERVE`；
4. 重启 runtime / worker（配置与 so 均启动期读取）；
5. 按 §8 跑回归 + 人工审核 E2E 验证。

### 7.4 把 so 编进镜像并长期维护

生产镜像应**内置** so，不依赖宿主机挂载。维护分四件事：产物归谁、怎么进镜像、怎么升级回滚、内容与机制怎么分离。

> 说明：镜像内建已落地（见本节第 5 点：CI 构建期用 `sfspm` 从制品库拉取并 `COPY` 进镜像，拉取失败自动降级）。dev/本地也可用运行时挂载（§7.3 第 5 点），两者互不冲突。

**1) 产物归属：core 仓库产出，fluxion 消费**

- `cmdinspect-core` 负责编译 `libmuad_adjudicate.so`（`-buildmode=c-shared`）并发布产物 + `sha256`；fluxion 镜像只 `COPY` 产物，**不拉 core 源码编译**（解耦、可复现）。
- 产物按平台（`linux/amd64`，需要时 `arm64`）发布，附 `libmuad_adjudicate.so.sha256` 与版本号（如 `v0.4.2+<commit>`）。
- 版本可追溯：审计里的 `adjudicator_ref = so:<basename>@<sha256前12位>` 就是运行中 so 的指纹。

**2) 进镜像：多阶段 Dockerfile（二选一）**

```dockerfile
# 方式 A：CI 里从 core 源码编（镜像构建链需要 Go 工具链）
FROM golang:1.25 AS sobuild
WORKDIR /src
COPY cmdinspect-core/ ./
RUN command -v gcc >/dev/null || (apt-get update && apt-get install -y gcc) \
 && CGO_ENABLED=1 go build -mod=vendor -buildmode=c-shared \
      -o /out/libmuad_adjudicate.so ./cmd/cshared

# 方式 B（推荐）：从制品库下载已发布产物，镜像不依赖 Go 工具链
# FROM debian:trixie-slim AS soout
# RUN apt-get update && apt-get install -y curl \
#  && curl -fsSL "$SO_URL" -o /out/libmuad_adjudicate.so

FROM muad-base/python:3.12
COPY --from=sobuild /out/libmuad_adjudicate.so /app/lib/libmuad_adjudicate.so
RUN chmod 755 /app/lib/libmuad_adjudicate.so
```

- `chmod 755` 必加：无执行位时容器内加载会 `Permission denied`；
- **glibc 基线**：编译镜像的 glibc 必须 **≤** 运行镜像。当前运行镜像是 Debian trixie（glibc 2.41），`golang:1.25`（bookworm，2.36）编出的 so 可加载；若运行镜像降到更旧 glibc（如 CentOS7 2.17），必须在对应旧环境编译，否则 dlopen 会报 `_dl_debug_initialize ... RT_CONSISTENT` 之类断言失败。

**3) 升级 / 回滚 / 校验**

- 升级：core 发新 so → 更新镜像 tag（或制品 URL + sha256）→ 重建 runtime/worker → 看审计 `adjudicator_ref` 确认新指纹生效；
- 回滚：镜像 tag 回滚即可（so 随镜像走）；
- 校验：发布前跑 ABI 冒烟（`allow/block/unavailable` 三态）；镜像构建时校验 `sha256`。

**4) 内容与机制分离（关键）**

so 只编机制；prompt（Catalog/Scene）、外部规则、模型参数都走配置（§6.2）。因此日常调判定口径**不改镜像、不重编 so**，只改配置/文件并重启进程即可。

**5) 当前落地：CI 构建期从制品库拉取并打入镜像（拉取失败自动降级，不阻断构建）**

发布镜像链（千流 `build/docker-build/task-release-<svc>.sh` → `build-image.sh` → `build/docker-build/Dockerfile.<svc>`）在 `docker build` 前用 `sfspm download` 从内网制品库拉取制品，**解包取出 `libmuad_adjudicate.so`**（制品形态是 `.tar.gz`，内含 `<pkg>-<version>-linux-amd64/libmuad_adjudicate.so`；脚本同时兼容裸 `.so`），暂存到 `build/docker-build/so-vendor/`，再由 Dockerfile `COPY` 到 `/app/lib/libmuad_adjudicate.so` 并 `chmod 755`：

- 坐标/凭据全部走环境变量：`AUTH_TOKEN`（千流已注入）+ `MUAD_SO_REPOSITORY` + `MUAD_SO_PACKAGE`；`MUAD_SO_VERSION`（空=最新）、`MUAD_SO_SHA256`（可选额外校验；sfspm 自带 md5 校验）。
- **失败不阻断构建**：token/坐标缺失、sfspm 安装失败、下载失败、产物为空、或解包后取不到有效 ELF 时，脚本写入 0 字节占位文件，`COPY` 仍成功、镜像照常产出；此时文件非有效 ELF，运行期 so 后端加载失败即返回 `unavailable`，由 `MUAD_ADJUDICATION_ON_UNAVAILABLE` 决定 `FAIL_CLOSED/REQUIRE_HUMAN/FAIL_OPEN`（`so_backend.py` 构造不抛异常）。
- 仅 `agent-runtime` / `agent-worker` 两个镜像打入 so（审核装配点）；`apps/*/Dockerfile`（GitHub Actions 发布链）不带 so，运行时降级。
- dev/本地仍可用"运行时挂载"（把 so 放到宿主机并挂到 `MUAD_ADJUDICATION_SO_PATH`），与镜像内置互不冲突。
- `so-vendor/` 内容被 `.gitignore` 忽略，仅提交 `.gitkeep`，保证目录存在、`COPY` 在未拉取时也能成功。

---

## 8. 验证清单

### 8.1 一键回归（覆盖全部审核行为）

```bash
pytest tests/agent_core/adjudication/ -q
```

覆盖：契约、降级矩阵（ENFORCE/OBSERVE/OFF × FAIL_CLOSED/REQUIRE_HUMAN/FAIL_OPEN）、触发条件、无人值守拒高危、启发式、MCP 后端解析、so 后端与配置选择、审计、review 卡、端到端链路等。

### 8.2 验证"换后端上层零改动"（形态无关契约）

```bash
pytest tests/agent_core/adjudication/test_backend_contract.py -v
```

同一套用例（allow/block/review/unavailable/后端异常）驱动**三种形态后端**——进程内函数（模拟内置）、子进程 JSON（模拟 so/外部进程）、MCP——断言最终行为逐项一致。**新后端接入后，把它的实现喂进这套断言即可复用。**

### 8.3 端到端链路

```bash
pytest tests/agent_core/adjudication/test_e2e_pipeline_chain.py -v
```

真实 `ToolExecutionPipeline → policy → 后端 → 审计` 全链路（仅桩掉最外层 MCP 网络）。换后端后复用全部 e2e 用例。

### 8.4 内置验证后端

```bash
# 默认关闭：应返回 None / 走原 MCP
pytest tests/agent_core/adjudication/test_builtin_verify_backend.py -v

# 联调时打开（仅验证，验完撤掉）
export MUAD_ADJUDICATION_VERIFY_BUILTIN=1
```

### 8.5 so 后端专项

```bash
# 配置选择 + so 契约（缺库/超时/超长/缺 muad_free 一律收敛为 unavailable）
pytest tests/agent_core/adjudication/test_so_backend_and_selection.py -v
```

**仍需接入方补的**：原生崩溃 / 段错误 / 超时的隔离与恢复目前无自动化覆盖。ctypes 能兜住 Python 侧异常，但进程内段错误无法完全隔离；生产若对稳定性要求高，建议在外部进程里跑审核逻辑再经 `so`/子进程形态调用，并自行补崩溃恢复用例。

### 8.6 任务通道专项（阶段 1）

```bash
# 开关默认值、白名单先于审核、无人值守全拒与放行路径
pytest tests/agent_core/adjudication/test_task_channel_policy.py -v
```

端到端验证任务通道（需在 Linux 上跑 worker；本机 Windows 无法加载 `resource`）：

1. 给 `agent-worker` 设 `MUAD_ADJUDICATION_MODE_TASK=ENFORCE`（或全局 `MODE=ENFORCE`）+ `MUAD_ADJUDICATION_BACKEND=so`（或 `builtin`）+ `MUAD_ADJUDICATION_SO_PATH`，重启 worker；
2. 在 Console 将某 skill 标记为 `high`（导入或详情改标，改标会落审计），下发一个使用该 skill 的**定时任务**或**后台/即时任务**（任务页 `task-schedule` 新建，或 webchat 任务中心触发后台任务）；
3. 期望：任务执行阶段**不挂起等人**，高危命令被送审并按结果拦截（拒绝 `COMMAND_BLOCKED`）；高危 skill 仅允许 bwrap 执行，`dev-unsafe` 下直接 `SANDBOX_UNAVAILABLE`；
4. 期望：`adjudication_decisions_total{risk_level="high",decision="block",...}` 计数在 worker `/metrics` 可见；
5. 将 `MUAD_ADJUDICATION_MODE_TASK=OFF` 后新建任务，任务通道跳过审核（高危 skill 仍需 bwrap 隔离执行）。

---

## 9. 多审核接入点（当前不支持，扩展方向留档）

当前是**单后端、单审核工具**：

- `AdjudicationPolicy` 只持有单个 `backend`，无优先级；
- `find_role` 取第一个匹配即止，不聚合；
- Console 强制唯一。

**一个 Run 内多次工具调用 = 逐次独立审核**（每条命令各自 allow/block/review，互不聚合）。

若后续引入多个审核接入点，需扩展：`backend` 改列表 + 聚合器（任一 block 即 block；否则任一 review 即 review；全 allow 才 allow；`unavailable` 按 `on_unavailable` 处理），放开 `find_role` 与 Console 唯一性校验。该扩展不在本指南范围内，详见需求 PRD 的"多审核接入点扩展说明"一节。

---

## 10. 相关位置速查

| 内容 | 位置 |
|---|---|
> 审核核心已抽成共享包 `packages/agent-core/src/muad_agent_core/adjudication/`，runtime 与 worker 共用；runtime 只保留 `application/adjudication/{card,replay}.py` 与一个导入 facade。

| 后端 Protocol / 工厂骨架 | `packages/agent-core/src/muad_agent_core/adjudication/backend.py` |
| 契约（Request/Verdict/Decision） | `packages/agent-core/src/muad_agent_core/adjudication/contracts.py` |
| 策略与卡点、触发判断 | `packages/agent-core/src/muad_agent_core/adjudication/policy.py` |
| 降级矩阵 settle / 配置枚举 | `packages/agent-core/src/muad_agent_core/adjudication/settings.py` |
| MCP 后端与能力发现 | `packages/agent-core/src/muad_agent_core/adjudication/mcp_backend.py` |
| 保守启发式兜底 | `packages/agent-core/src/muad_agent_core/adjudication/heuristics.py` |
| 验证专用内置后端 | `packages/agent-core/src/muad_agent_core/adjudication/builtin_backend.py` |
| so 库后端（ctypes） | `packages/agent-core/src/muad_agent_core/adjudication/so_backend.py` |
| 未审核指标注入点 | `packages/agent-core/src/muad_agent_core/adjudication/metrics.py`（runtime 注入自建指标） |
| 生产装配点（单一装配选择） | `apps/agent-runtime/src/muad_agent_runtime/application/executor.py` 的 `_adjudication_policy` |
| 工具执行管线卡点 | `packages/agent-core/src/muad_agent_core/tools/pipeline.py` |
| 任务通道审核装配 | `apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py`（`AgenticToolRegistry` / `_build_task_adjudication`） |
| 任务通道专项测试 | `tests/agent_core/adjudication/test_task_channel_policy.py` |
| 真实 so 源码与 C 壳 | `cmdinspect-core` 仓库（`cmd/cshared`，Go `-buildmode=c-shared`）；本仓不再内置占位实现与构建脚本 |
| 契约测试（三形态） | `tests/agent_core/adjudication/test_backend_contract.py` |
| so 后端与选择测试 | `tests/agent_core/adjudication/test_so_backend_and_selection.py` |

---

## 11. 升级已有环境（DB 迁移基线）

审核与无人值守的 DDL 已合并为 `0071_adjudication_consolidated`（`down_revision=0070`），其后是 skill 风险迁移 `0072_skill_risk_and_run_effective_risk`（`down_revision=0071`）。迁移链为 `… → 0069 → 0070(runtime_pg_io_control_schema) → 0071 → 0072`，**单头 `0072`**。

**全新环境（测试/生产新建库）**：直接 `alembic upgrade head`，线性到 `0072`，无需额外操作。

**曾执行过旧 `0067_adjudication_fields` / `0068_run_unattended`（或旧编号 `0069`）的环境**（`alembic_version` 指向已删除的 revision）：升级会报 `Can't locate revision identified by '00xx'`，需先做**无损基线**（先确认列，避免重复加列）：

1. 查缺哪块 schema：`task.task_execution.trace_id`（来自 `0067`）；`runtime.tool_call_audit` 三列 + `runtime.run_record.unattended` + `control.mcp_server.capabilities`（来自 `0071`）；`control.skill.risk_level` + `runtime.run_record.effective_risk` + `runtime.tool_call_audit.risk_level`（来自 `0072`）。
2. 若**只缺 `trace_id`**（审核列已在）：
   ```bash
   alembic stamp --purge 0066     # 清空版本表并置 0066（squash 后标准基线）
   alembic upgrade 0067           # 补 task_execution.trace_id
   alembic stamp 0072             # 审核与 skill 风险列已在，基线到 head
   ```
3. 若审核列与 `trace_id` 都已存在、仅缺 skill 风险列：`alembic stamp --purge 0071 && alembic upgrade 0072`。
4. 若上述列**全部存在**：直接 `alembic stamp --purge 0072`。
5. 校验：`alembic current` = `0072`（head），上述列均存在。

> 注意：直接 `alembic stamp 0067` 会**跳过** `0067` 的 `trace_id` DDL，仅执行过旧审核迁移的环境会缺列；以本节"`stamp --purge 0066 → upgrade 0067 → stamp 0072`"为准（dev 环境已按此验证通过，数据无损）。
