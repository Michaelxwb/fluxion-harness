# 状态与输出目录

正式 JavaScript 入口的工作区每次重新创建。只有本次交付物会发布，不能依赖上次执行的状态或缓存。下文的跨次持久化约定适用于 Python 入口。

使用平台注入的目录变量，不覆盖变量、不硬编码路径。

| 内容 | 目录 | 生命周期 |
|------|------|------------|
| 游戏进度、缓存等跨轮次状态 | `SKILL_DATA_DIR` | 跨调用、跨 Run 保留；受 workspace 配额和 TTL 管理 |
| 报告、单次执行结果 | `SKILL_OUTPUT_DIR` | 每次执行独立；草稿测试的输出目录为临时目录 |
| 无需保留的临时文件 | `/tmp` | 当前沙箱结束即丢弃 |

草稿通过 `execute(target="draft", ...)` 执行时，`SKILL_DATA_DIR` 是该草稿独享的测试目录。
正式 Skill 的 data 按用户与 Agent 共享，状态文件应放在业务自己的子目录中，避免同名覆盖。
草稿测试数据不进入提交包，审批通过后也不迁移到正式 data。

## Python 最小用法

```python
import json
import os
from pathlib import Path

# 使用相同代码测试和正式运行，平台负责区分两种数据目录。
data_dir = Path(os.environ["SKILL_DATA_DIR"]) / "my-skill"
data_dir.mkdir(parents=True, exist_ok=True)
(data_dir / "state.json").write_text(json.dumps({"step": 1}), encoding="utf-8")

output_dir = Path(os.environ["SKILL_OUTPUT_DIR"])
output_dir.mkdir(parents=True, exist_ok=True)
(output_dir / "result.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
```

需要目录变量时应明确校验；缺失时报告错误，不回落到源码目录。
Skill 根目录在正式执行中只读，不承载状态或结果。

## 交付前自检

`SKILL_OUTPUT_DIR` 不是工作目录：里面每个文件都会被平台登记成附件发给用户。跑完后必须列一遍：

```python
from pathlib import Path

output_files = sorted(p.name for p in Path(os.environ["SKILL_OUTPUT_DIR"]).iterdir())
# 逐个确认每个文件都是要交付给用户的结果
```

判断标准是用途，不是文件名或格式：逐个问“这个文件是不是用户这次要拿到的最终结果？”

- 是：留在 `SKILL_OUTPUT_DIR`。
- 不是：只要是为状态、缓存、分页游标、原始响应、调试日志、重试或临时过渡而写，就移到 `SKILL_DATA_DIR/<skill-name>/`（需要跨轮次保留）或 `/tmp`（一次性）。

同一个文件名在不同 Skill 里可能是交付物，也可能只是过程数据；不要用文件名清单判断。

## 草稿测试

使用同一 `draft_id` 分次运行真实草稿，验证前一次写入的状态能在下一次读取。
代码修改、失败、超时或 revision 冲突都不会自动清空已经写入的测试状态。
需要重新测试初始状态时，给 `execute(target="draft", ...)` 传 `reset_data=true`，只清空本草稿的数据。

最终结果仍通过脚本 stdout 交给模型总结；正式执行的输出文件由平台登记，供后续读取或下载。
