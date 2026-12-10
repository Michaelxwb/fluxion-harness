# 审核后端接入指南

> **适用对象**：要把一个"命令审核能力"接入 fluxion 的开发者 / 集成方（MCP 工具、内置函数、so 动态库等任意形态）
> **更新日期**：2026-12-07
> **文档修订**：v1.0，以当前代码事实为准。

这份文档只回答一件事：**怎么让一条命令在执行前"过审核"，以及一个新审核后端该怎么接进来、怎么验证**。

它面向两类读者：

1. 只想接一个现成审核工具（通常是 MCP）——看 §1、§2、§5；
2. 想自己实现一个非 MCP 的审核后端（内置函数 / so 动态库 / 外部进程）——看 §3、§4、§6。

---

## 1. 审核在哪发生、审什么

审核发生在**命令真正执行之前**，由工具执行管线经由 `AdjudicationPolicy` 卡点完成。触发条件是：

- 工具调用 `effect = EXTERNAL`（远程副作用）**且** `retry_safety != READ_ONLY`；
- 审核官**自身发起的调用**会被自适应排除（不会自己审自己）；
- 如果没有任何后端/能力声明，则不审核，直接走原策略。

判定为"要审核"的命令，会被冻结成一份**送审命令文本**送交后端；后端返回一个裁决。裁决只有四种：

| 裁决 | 含义 |
|---|---|
| `allow` | 放行执行 |
| `block` | 拒绝执行（原因回给模型） |
| `review` | 转人工确认（不直接执行） |
| `unavailable` | 后端不可用/超时/返回值非法；按 `on_unavailable` 策略收敛 |

> 审核工具自己产出的附加信息（分数、命中规则、findings、trace 等）**不进入 fluxion 契约、不透传、不解释**。fluxion 只认上面这四种裁决。需要留痕的附加信息由审核工具自己负责。

---

## 2. 后端的唯一契约

所有后端形态共享一个最小接口（`AdjudicationBackend` Protocol，见 `application/adjudication/backend.py`）：

```python
class AdjudicationBackend(Protocol):
    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict: ...
```

两个冻结 dataclass（`application/adjudication/contracts.py`）：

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
    raw_ref: str = ""    # 后端自填的审核方标识，见 §4
```

**实现要点**：

- 只要实现 `adjudicate` 一个方法，就算一个合法后端。上层 `AdjudicationPolicy` + `ToolExecutionPipeline` 完全**不感知后端来源**——这是"可插拔"的全部含义。
- `decision` 必须是上面四种之一；构造 `AdjudicationVerdict` 时非法值会抛 `ValueError`。
- 后端异常**不要**直接抛到执行层：抛了也会被 policy 兜底成 `unavailable`，但更推荐你自己 try/except 后返回 `unavailable_verdict(ref, reason)`，让原因更明确。
- `command_text` 必须是最终要执行的同一份字符串——审的文本和跑的文本不一致会被审计层判 fail-closed。

---

## 3. 怎么接一个新后端（扩展点在哪）

**插拔扩展点只有一个**：给 `AdjudicationPolicy(backend=...)` 传你的实现对象。

当前装配在 `application/executor.py` 的 `_adjudication_policy` 完成。有两条路径：

### 3.1 走 MCP（当前生产默认）

审核能力以 MCP 工具形态提供，通过 catalog 的能力声明发现：

- MCP server 声明一条 `role=COMMAND_ADJUDICATOR` 的 capability（含 `tool` 名、`request_map`、`verdict_paths`）；
- 运行时 `find_role()` 扫描 server 能力，找到就构造 `McpAdjudicationBackend`，按 `request_map` 组装入参、按 `verdict_paths.decision` 取裁决；
- Console 侧保证**同租户至多一个** `COMMAND_ADJUDICATOR`、每个 server 至多一条该能力。

这是"配置驱动"的接入，不需要改代码。详见 §5 的配置要求。

### 3.2 非 MCP（内置函数 / so 动态库 / 外部进程）

这些形态**不必走 MCP**：只要你的类实现了 `adjudicate`，`AdjudicationPolicy` 直接 `await backend.adjudicate(request)`，完全不经 catalog / 适配器。

**现状与边界（重要）**：

- `application/adjudication/backend.py` 里有一个 `build_backend()` 工厂，但目前是**空骨架（`return None`）**，未接线——"未来 core/so"的预留位。
- 生产装配 `_adjudication_policy` **写死为 MCP**。要接真实的非 MCP 后端，当前需要在该装配点（或把 `build_backend` 真正实现）按配置选择后端。
- 因此：**接口层已支持任意形态可插拔，生产装配层尚未提供非 MCP 的发现/选择入口**。接入真实非 MCP 后端时，改动点就是"装配点选后端"，上层无需改。

### 3.3 验证专用内置后端（仅验证，默认关闭）

为验证"换后端上层零改动"，仓库内置了一个**仅用于验证**的进程内后端（`application/adjudication/builtin_backend.py`）：

- 开关：环境变量 `MUAD_ADJUDICATION_VERIFY_BUILTIN`，取 `1/true/yes/on` 视为开启；
- 默认关闭：未设置时 `build_verify_backend()` 返回 `None`，装配点回落原 MCP 逻辑，**零生产影响**；
- 开启时：装配点改用内置后端（裁决由保守启发式给出，不依赖网络/MCP），用于联调；
- 验证完**取消该环境变量即关闭**，无需改代码或改库。

> 它**不代表内建 core/so 审核能力就绪**——后者仍为非范围。它只是"换后端行为一致"的验证载体。

---

## 4. 审核方标识（adjudicator_ref）规范

后端填进 `AdjudicationVerdict.raw_ref` 的字符串，用于审计与自适应自审排除，格式约定为 `<后端类型>:<标识>@<版本/hash>`：

| 形态 | 示例 |
|---|---|
| MCP | `mcp:<server>@<rev>` |
| 内置 core 包 | `core:<pkg>@<ver>` |
| so 动态库 | `so:<path>@<hash>` |

要求：

- `raw_ref` 由**后端自己填**，不是审核工具提供；
- **不得包含任何密钥**；
- policy 会按前缀识别"非 MCP 来源"，用于自适应排除自审。

---

## 5. 走 MCP 时的配置要求

一个 MCP server 要被识别为审核官，需在其能力声明里提供：

- `role`：固定为 `COMMAND_ADJUDICATOR`；
- `tool`：该 server catalog 里真实存在的工具名（准入期会校验，缺失则 `ADJUDICATOR_TOOL_MISSING` fail-closed）；
- `request_map`：把送审信息映射到工具入参，源值只允许 `command` / `command_id` / `target`；
- `verdict_paths`：`decision` 必填（从工具返回 JSON 里取值/点路径），`reason` 可选。

约束：同租户**至多一个** `COMMAND_ADJUDICATOR`，每个 server **至多一条**该能力。

---

## 6. 验证清单

### 6.1 一键回归（覆盖全部审核行为）

```bash
pytest tests/agent_core/adjudication/ -q
```

覆盖：契约、降级矩阵（ENFORCE/OBSERVE/OFF × FAIL_CLOSED/REQUIRE_HUMAN/FAIL_OPEN）、触发条件、无人值守拒高危、启发式、MCP 后端解析、审计、review 卡、端到端链路等。

### 6.2 验证"换后端上层零改动"（形态无关契约）

```bash
pytest tests/agent_core/adjudication/test_backend_contract.py -v
```

同一套用例（allow/block/review/unavailable/后端异常）驱动**三种形态后端**——进程内函数（模拟内置）、子进程 JSON（模拟 so/外部进程）、MCP——断言最终行为逐项一致。**新后端接入后，把它的实现喂进这套断言即可复用。**

### 6.3 端到端链路

```bash
pytest tests/agent_core/adjudication/test_e2e_pipeline_chain.py -v
```

真实 `ToolExecutionPipeline → policy → 后端 → 审计` 全链路（仅桩掉最外层 MCP 网络）。换后端后复用全部 e2e 用例。

### 6.4 内置验证后端

```bash
# 默认关闭：应返回 None / 走原 MCP
pytest tests/agent_core/adjudication/test_builtin_verify_backend.py -v

# 联调时打开（仅验证，验完撤掉）
export MUAD_ADJUDICATION_VERIFY_BUILTIN=1
```

### 6.5 真实 so 后端要额外补的（当前缺口）

现有 `SoLikeAdjudicationBackend` 只是 **Python 子进程桩**，不是真 .so。接入真实 so 时需自行定义并验证：

- C ABI / 符号名 / 入参出参内存布局 / 序列化格式；
- 超时、进程崩溃/段错误的恢复（务必返回 `unavailable` 而非让执行层崩）；
- `adjudicator_ref` 的 `<path>@<hash>` 真实计算。

原生崩溃/超时路径目前无自动化覆盖，需在接入方一侧补。

---

## 7. 多审核接入点（当前不支持，扩展方向留档）

当前是**单后端、单审核工具**：

- `AdjudicationPolicy` 只持有单个 `backend`，无优先级；
- `find_role` 取第一个匹配即止，不聚合；
- Console 强制唯一。

**一个 Run 内多次工具调用 = 逐次独立审核**（每条命令各自 allow/block/review，互不聚合）。

若后续引入多个审核接入点，需扩展：`backend` 改列表 + 聚合器（任一 block 即 block；否则任一 review 即 review；全 allow 才 allow；`unavailable` 按 `on_unavailable` 处理），放开 `find_role` 与 Console 唯一性校验。该扩展不在本指南范围内，详见需求 PRD 的"多审核接入点扩展说明"一节。

---

## 8. 相关位置速查

| 内容 | 位置 |
|---|---|
| 后端 Protocol / 工厂骨架 | `application/adjudication/backend.py` |
| 契约（Request/Verdict/Decision） | `application/adjudication/contracts.py` |
| 策略与卡点、触发判断 | `application/adjudication/policy.py` |
| 降级矩阵 settle | `application/adjudication/settings.py` |
| MCP 后端与能力发现 | `application/adjudication/mcp_backend.py` |
| 保守启发式兜底 | `application/adjudication/heuristics.py` |
| 验证专用内置后端 | `application/adjudication/builtin_backend.py` |
| 生产装配点 | `application/executor.py` 的 `_adjudication_policy` |
| 工具执行管线卡点 | `packages/agent-core/src/muad_agent_core/tools/pipeline.py` |
| 契约测试（三形态） | `tests/agent_core/adjudication/test_backend_contract.py` |
| so 库后端（ctypes） | `application/adjudication/so_backend.py` |

## 9. 单一装配（so / builtin / mcp 只装一种）与 so 库接入

装配由 `AdjudicationSettings.backend`（枚举 `AdjudicationBackendKind`）决定；`_adjudication_policy`
按该枚举**恰好选择一个后端，互斥、不回落**：

- `mcp`（默认）：解析 `role=COMMAND_ADJUDICATOR` 的 MCP 服务器；无适配器/无声明 → 不启用审核（仅原策略）。
- `builtin`：进程内 `BuiltinVerifyAdjudicationBackend`（验证/兜底）。
- `so`：`SoAdjudicationBackend`（ctypes 加载 `so_path`）。选择 `so`/`builtin` 时**不再**解析 MCP；
  库缺失/路径未设/调用异常 → 该命令 `unavailable`，交由 `settle(on_unavailable)` 收敛，
  **不会静默回落到其它后端**——这就是"只走一种装配"的保证。

配置来源：请求携带的冻结 `AdjudicationSettings`；未携带时用环境变量 `AdjudicationSettings.from_env()`：

| 用途 | 环境变量 | 取值 |
|---|---|---|
| 后端形态 | `MUAD_ADJUDICATION_BACKEND` | `mcp`(默认) / `builtin` / `so` |
| so 库路径 | `MUAD_ADJUDICATION_SO_PATH` | `.so` 绝对路径 |
| 审核模式 | `MUAD_ADJUDICATION_MODE` | `ENFORCE`(默认) / `OBSERVE` / `OFF` |
| 不可用处置 | `MUAD_ADJUDICATION_ON_UNAVAILABLE` | `FAIL_CLOSED`(默认) / `REQUIRE_HUMAN` / `FAIL_OPEN` |
| 总开关 | `MUAD_ADJUDICATION_ENABLED` | `1`(默认) / `0` |

`.so` 的 C ABI（JSON-in/JSON-out）：

```c
const char* muad_adjudicate(const char* req_json);  /* {"command_id","command_text","tool_name","source","effect"} */
void        muad_free(const char* p);               /* 可选 */
/* 返回 {"decision":"allow|block|review|unavailable","reason":"..."} */
```

`adjudicator_ref = so:<basename>@<sha256前12位>`。切换步骤：把 `.so` 打进镜像/挂载到 `SO_PATH`
→ 设 `BACKEND=so` + `SO_PATH` → 重启 runtime/worker → 按 §6 清单 + 人工审核 E2E 验证。
