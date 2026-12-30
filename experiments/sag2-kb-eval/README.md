# SAG2 知识库检索评估 Demo

验证 **SAG2-only（不使用向量数据库）** 是否适用于 Fluxion Harness 的两个知识场景：

1. `platform_docs`：平台接口文档 + 自建 Skill 规范，帮助用户通过 Agent 写 Skill
2. `customer_kb`：客户画像/客户证据文档，含频繁更新与跨服务经理共享场景

数据集为小规模 PoC，不是最终验收集；目标是先把「数据集 + SAG2 引擎 + 指标」跑起来，再扩充真实 query。

## 目录

```text
datasets/platform_docs.json       17 篇真实仓库文档快照 + 22 个问题
datasets/customer_kb.json         17 篇合成客户文档 + 20 个问题 + 3 条更新
datasets/platform_docs_hard.json  platform_docs + 30 道 hard query + 旧接口/VMS 干扰文档（52 题）
datasets/customer_kb_hard.json    customer_kb + 20 道 hard query + 新客户/旧版本干扰（40 题）
run_eval.py                       复用 SAG-Benchmark/sag2/scripts/sag2.py 的官方实现
reports/offline_baseline.json     原数据集离线基线
reports/sag2_jev-1.16.json        原数据集真实 SAG2 结果
reports/hard_offline_baseline.json hard 数据集离线基线
reports/hard_sag2_jev-1.16.json   hard 数据集真实 SAG2 结果
```

`platform_docs.json` 的文档来自本仓库真实文件（`source_path` 字段记录来源），例如：

- `skills/mssp-alarm-query/references/{api.json,integration.md,input-schema.json}`
- `skills/self-skill-creator/references/*.md`
- `skills/self-skill-review/references/rules.md`
- `docs/基础模块/12-平台接入与Session.md`
- `docs/核心功能/20-Agent授权与Skill.md`
- `tools/fake-business-platform/README.md`

`customer_kb.json` 为合成数据：风行天下、星河智能、蓝海物流 3 个客户（主档/需求/验收/偏好/工单/变更记录 + 2 篇全局干扰文档），并包含更新阶段：

- 替换 `cust_a_requirements`（日报改推飞书群）
- 新增 `cust_a_update`
- 替换 `cust_c_acceptance`（月度报告截止提前到每月 2 号）

## 运行

使用 SAG-Benchmark 已装好依赖的 Python（首次可执行 `cd /Users/jahan/workspace/SAG-Benchmark/sag2 && uv sync --frozen --no-dev`）：

```bash
cd /Users/jahan/workspace/fluxion-harness/experiments/sag2-kb-eval

# 离线基线：纯 BM25 和无 Jev 的扩展基线
/Users/jahan/workspace/SAG-Benchmark/sag2/.venv/bin/python run_eval.py \
  --modes bm25 expansion --details --output reports/offline_baseline.json

# 真实 SAG2：使用 OpenCode Go 的 jev-1.16（需要 Console API key）
OPENCODE_API_KEY=... \
/Users/jahan/workspace/SAG-Benchmark/sag2/.venv/bin/python run_eval.py \
  --modes sag2 --output reports/sag2.json

# 或显式指定（OpenAI Decisions 兼容端点为 .../openai/v1/decisions；
# 本脚本使用 SAG2 原生 System One payload，所以用 /systemone 端点）
JEV_BASE_URL=https://opencode.ai/inference/go/systemone/v1/systemone \
JEV_MODEL=jev-1.16 \
OPENCODE_API_KEY=... \
/Users/jahan/workspace/SAG-Benchmark/sag2/.venv/bin/python run_eval.py --modes sag2

# 也支持 OpenRouter
JEV_BASE_URL=https://openrouter.ai/api/alpha/decisions \
JEV_MODEL=typesafe/jev-1.16 \
OPENROUTER_API_KEY=... \
/Users/jahan/workspace/SAG-Benchmark/sag2/.venv/bin/python run_eval.py --modes sag2
```

### 用 OpenCode Go 的 `jev-1.16`

1. 登录 https://opencode.ai/console ，确认 **Go subscription** 已生效（Go $10/月、Go Plus $40/月 等）。
2. 在 Console 创建 API key（Go/Go Plus 覆盖订阅者个人 key 和 workspace API key；Go Teams 用成员个人 key）。
3. 设置 `OPENCODE_API_KEY`。`jev-1.16` 是 **decision model（System One）**，不是聊天模型：不要期望在 OpenCode TUI 的 `/models` 里当普通对话模型用；它通过 decision/System One 接口调用，适合 SAG2 这类脚本。
4. 端点：`https://opencode.ai/inference/go/systemone/v1/systemone`，请求头 `Authorization: Bearer $OPENCODE_API_KEY`，模型 ID `jev-1.16`。决策请求不需要 `x-opencode-session`，所以 RAG/脚本可以直接调用。
5. 计费：Jev 1.16 当前 50% off 到 2026-12-31，约 $0.021 / 1M input tokens、output 免费；decision/embedding 模型按原价计入 Go 月度额度（Go 为 $10 额度，Go Plus 为 $40）。本 demo 的 42 道题跑 3 轮大概几十万 input tokens，成本很小。

最小连通性测试（不经过 SAG2）：

```bash
curl https://opencode.ai/inference/go/systemone/v1/systemone \
  -H "Authorization: Bearer $OPENCODE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "jev-1.16",
    "state": "Who is the current service manager for customer Fengxing?",
    "questions": {
      "is_relevant": {
        "type": "noul",
        "instructions": "Does this state mention customer Fengxing?"
      }
    }
  }'
```

注意：`SAG-Benchmark/sag2/run_sag2_benchmark.py` 读取的是 `OPENROUTER_API_KEY` 或 `JEV_API_KEY`；要在那边用 OpenCode Go，设置 `JEV_API_KEY=$OPENCODE_API_KEY` 并传 `JEV_BASE_URL=.../systemone/v1/systemone`、`JEV_MODEL=jev-1.16`。

`bm25` 和 `expansion` 不调用模型；`expansion` 用固定证据分 1.0 跑通 BM25+扩展+DPP 管线，**不是真实 SAG2**。真实 SAG2 需要 `sag2` 模式和 JEV key。`--details` 会把逐题 retrieved_docs/metrics 写入 JSON。

## 指标

- 每个问题有 `gold_docs`（最小证据文档集合）
- `Recall@k`：top-k 唯一文档覆盖的 gold 比例
- `AllEvidence@k`：top-k 是否包含全部 gold
- `FactHit@10`：仅更新类问题使用，检查 top-10 候选片段正文是否包含 `must_include` 新事实词
- 按 `question_phase`（initial / after_update）与 `category`（exact / multi_hop / paraphrase / update）分组

## 实测结果（2026-12-28）

### 真实 SAG2（OpenCode Go / `jev-1.16`，`reports/sag2_jev-1.16.json`）

3 轮检索（Hop 0/1/2），candidate-k=100、seed-k=10；因为 Jev 1.16 在接近 64K 上下文时会返回 `max_tokens_exceeded`，OpenCode Go 端点使用 48K request / 24K candidate 预算分批（结果仍按完整候选池评分，不截断源文）。

| 数据集 | 语料阶段 | Recall@1 | Recall@3 | Recall@5 | Recall@10 | AllEvidence@5 | AllEvidence@10 | FactHit@10 |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| platform_docs | initial | 0.6667 | 0.9015 | 0.9432 | 0.9848 | 0.8636 | 0.9545 | — |
| customer_kb | initial | 0.7750 | 0.9500 | 0.9500 | 0.9500 | 0.9500 | 0.9500 | 0.25 |
| customer_kb | after_update | 0.7250 | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 1.0 |

平均单题耗时：platform_docs 约 3.9 s，customer_kb 约 1.4 s（3 轮 Jev 调用 + 代理网络延迟，不是纯算法耗时）。

### 离线基线（`reports/offline_baseline.json`）

| 数据集 | 模式 | 语料阶段 | Recall@1 | Recall@3 | Recall@5 | Recall@10 | AllEvidence@5 | AllEvidence@10 |
|---|---|---|---:|---:|---:|---:|---:|---:|
| platform_docs | BM25 | initial | 0.4924 | 0.7955 | 0.9167 | 0.9848 | 0.8182 | 0.9545 |
| platform_docs | expansion(无 Jev) | initial | 0.3030 | 0.4735 | 0.6553 | 0.9091 | 0.5455 | 0.7727 |
| customer_kb | BM25 | initial | 0.6500 | 0.9500 | 0.9500 | 0.9500 | 0.9500 | 0.9500 |
| customer_kb | BM25 | after_update | 0.6500 | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 1.0000 |
| customer_kb | expansion(无 Jev) | initial | 0.5000 | 0.6750 | 0.8000 | 0.9500 | 0.7000 | 0.9500 |
| customer_kb | expansion(无 Jev) | after_update | 0.5250 | 0.6750 | 0.7500 | 1.0000 | 0.6500 | 1.0000 |

### SAG2 相对 BM25 的变化

- platform_docs：Recall@1 **0.4924 → 0.6667**，Recall@3 0.7955 → 0.9015，Recall@5 0.9167 → 0.9432，AllEvidence@5 0.8182 → 0.8636；Recall@10 持平 0.9848。
  - multi_hop：Recall@1 0.3125 → 0.5208，Recall@5 0.7708 → **1.0**
  - paraphrase：Recall@5 0.7708 → **0.6875**（仍是最弱项）
  - exact：Recall@1 0.5714 → 0.7857，Recall@5 1.0 → 1.0
- customer_kb：initial Recall@1 0.65 → **0.775**；after_update Recall@1 0.65 → **0.725**，Recall@3/5/10 保持 1.0；exact Recall@1 0.857 → 1.0。
- 更新场景：更新前语料 `FactHit@10 = 0.25`，更新后 `FactHit@10 = 1.0`；SAG2 和 BM25 都能在重建后拿到新事实（真实增量索引将是 SAG-Wiki 式的单文档更新，本 demo 每次 evaluator 重建小库）。

### 结论口径

- 若门槛是 **Recall@5 / Recall@10 ≥ 90%**：当前两类数据 SAG2 分别为 **94.32% / 98.48%**（platform）与 **95% / 100%**（customer after_update），**过线**。
- 若门槛含 **AllEvidence@5**：platform 86.36% 尚未到 90%；**Recall@1**（66.67% / 77.5%）也远未到 90，需要明确“90 分”到底指哪个指标。
- **paraphrase 是短板**：平台文档的 paraphrase Recall@5 反而从 0.7708 掉到 0.6875；先加别名/查询改写，仍不达标再考虑 embedding，不要急着上混合检索。

## Hard 数据集重测（2026-12-28）

针对“原数据集太贴近文档措辞、区分度不够”的问题，新增：

- `platform_docs_hard.json`：在 22 题基础上新增 30 题（口语化 paraphrase、跨文档 multi_hop、旧版本/同名接口干扰、中英混合、跨语言），并加入旧版 `alarm_list_v1`、MSSP-VMS 漏洞接口、旧 Skill 迁移等干扰文档；共 21 篇文档 / 52 题。
- `customer_kb_hard.json`：新增客户北辰能源（与星河智能联系人同叫“刘工”）、风行天下旧会议纪要（已作废）、蓝海物流 V1.0 旧验收标准（已作废）等干扰文档，以及 20 道多客户/冲突/口语化题；共 24 篇文档 / 40 题。

### Hard 数据集整体对比

| 数据集 / 语料 | 模式 | Recall@1 | Recall@3 | Recall@5 | Recall@10 | AllEvidence@5 | AllEvidence@10 |
|---|---|---:|---:|---:|---:|---:|---:|
| platform_docs_hard | BM25 | 0.5256 | 0.7933 | 0.8510 | 0.9551 | 0.7692 | 0.9231 |
| platform_docs_hard | SAG2 jev-1.16 | **0.6987** | **0.9423** | **0.9760** | **1.0000** | **0.9231** | **1.0000** |
| customer_kb_hard / initial | BM25 | 0.5938 | 0.8625 | 0.9125 | 0.9250 | 0.8750 | 0.9000 |
| customer_kb_hard / initial | SAG2 jev-1.16 | **0.6687** | **0.9187** | **0.9250** | **0.9250** | **0.9000** | **0.9000** |
| customer_kb_hard / after_update | BM25 | 0.6188 | 0.9250 | 0.9875 | 1.0000 | 0.9750 | 1.0000 |
| customer_kb_hard / after_update | SAG2 jev-1.16 | **0.6813** | **0.9812** | **1.0000** | **1.0000** | **1.0000** | **1.0000** |

SAG2 在 hard 集上的分类表现：

| 数据集 | 类别 | n | Recall@1 | Recall@5 | AllEvidence@5 |
|---|---|---:|---:|---:|---:|
| platform_docs_hard | exact | 20 | 0.80 | 1.00 | 1.00 |
| platform_docs_hard | multi_hop | 15 | 0.539 | 1.00 | 1.00 |
| platform_docs_hard | paraphrase | 15 | 0.683 | 0.917 | 0.733 |
| platform_docs_hard | old_version | 1 | 1.00 | 1.00 | 1.00 |
| customer_kb_hard / after_update | exact | 9 | 0.889 | 1.00 | 1.00 |
| customer_kb_hard / after_update | multi_hop | 9 | 0.667 | 1.00 | 1.00 |
| customer_kb_hard / after_update | paraphrase | 20 | 0.6125 | 1.00 | 1.00 |
| customer_kb_hard / after_update | update | 2 | 0.50 | 1.00 | 1.00 |

### Hard 集结论

- 相比原数据集，BM25 的 Recall@5 从 91.67% 降到 85.10%（platform），说明题目确实变难了；SAG2 **Recall@5 97.60%、Recall@10 100%、AllEvidence@5 92.31%**，提升明显且过 90 线。
- platform 的 **paraphrase Recall@5 91.67% 已过线**，但 **AllEvidence@5 73.33%** 仍偏低（多 gold 证据集容易漏一篇）；customer paraphrase 在 after_update 语料上达到 100%/100%。
- **Recall@1 仍只有 69.87%（platform）/68.13%（customer）**，说明 top-1 精度离 90 很远；如果“90 分”指 Recall@1，SAG2 还不够。
- 旧版本干扰题（`hp25`）SAG2 `Recall@1 = 1.0`，BM25 该项为 0，说明 Jev 对“当前接口 vs 旧版接口”的实体/版本约束判断有效。
- 更新前 `FactHit@10` 对更新类问题为 0.33（大部分新事实尚未入库是正常的），更新后为 **1.0**；SAG2 在 after_update 语料上的 update 类 `AllEvidence@5 = 1.0`。

## 观察

1. **SAG2 对 MRR/Recall@1 提升明显**：exact 和 multi_hop 都改善，说明 Jev 必要证据评分有效；无 Jev 的扩展基线明显低于 BM25，符合论文消融。
2. **Hard 集仍有提升空间**：paraphrase 的 AllEvidence@5（73.33%）和所有类别的 Recall@1 都不高，下一步优先补别名/查询改写与更多真实用户问法，再评估是否需要 embedding。
3. **更新场景可直接评估**：更新前更新题 `FactHit@10` 低、更新后 1.0；后续接入单文档增量索引后再测更新延迟与缓存失效。
4. **SAG2 真实结果已产出**：原集 `reports/sag2_jev-1.16.json`，hard 集 `reports/hard_sag2_jev-1.16.json`；离线基线在同名 offline 报告中。

## 下一步建议

- 用真实用户/服务经理 query 替换或扩展现有题目（每类目标 50–100 题），保留 gold doc + 关键事实
- 加分页面：同一接口不同版本、同名不同平台、客户旧偏好 vs 新偏好
- 真实 SAG2 结果已跑通；下一步重点补 paraphrase 短板（先补别名表和查询改写，再考虑 embedding）与扩充 harder query
- 更新场景后续接入每次仅重建变更文档的增量索引（SAG-Wiki 机制），而不是整库重建
