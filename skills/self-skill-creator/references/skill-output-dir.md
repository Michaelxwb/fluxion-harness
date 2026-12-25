# 状态与输出目录

正式 JavaScript 入口的工作区每次重新创建。只有本次交付物会发布，不能依赖上次执行的状态或缓存。下文的跨次持久化约定适用于 Python 入口。

使用平台注入的目录变量，不覆盖变量、不硬编码路径。

| 内容 | 目录 | 生命周期 |
|------|------|------------|
| 游戏进度、缓存等跨轮次状态 | `SKILL_DATA_DIR` | 跨调用、跨 Run 保留；受 workspace 配额和 TTL 管理 |
| 报告、单次执行结果 | `SKILL_OUTPUT_DIR` | 每次执行独立；草稿测试的输出目录为临时目录 |
| 无需保留的临时文件 | `/tmp` | 当前沙箱结束即丢弃 |

正式 Skill 的 `SKILL_DATA_DIR` 按**同用户 + 同 Agent**共享：该 Agent 下所有正式 Python Skill、会话与定时任务都能读写同一份 `data/`（跨 Agent 隔离）。业务数据（如 `companies.json`、`incidents.json`）可以直接跨 Skill 共享；草稿通过 `execute(target="draft", ...)` 执行时，`SKILL_DATA_DIR` 是该草稿独享的测试目录 `draft-tests/<draft_id>/data`，测试数据不进入提交包，审批通过后也不迁移到正式 data，`reset_data=true` 只清本草稿数据。
`outputs/`（正式 Skill 登记）与 `deliverables/`（workspace shell/Worker Task）仍按执行隔离，不属于共享数据；正式 JavaScript/offline 入口不挂共享数据，每次使用隔离临时工作区并使用 `SKILL_DATA_DIR` 的隔离临时目录（仅本次可见）。

### 共享数据文件规范

- **业务数据共享**：允许跨 Skill 读写业务文件；不要假设只有当前 Skill 能访问或修改共享数据。
- **自身缓存独立子目录**：Skill 自己的缓存、临时状态、原始响应、日志写在 `SKILL_DATA_DIR/<skill-name>/` 或独立缓存子目录（如 `cache/<skill-name>/`），避免与其他 Skill 同名文件互相覆盖。平台不按 Skill 限制目录，也不提供全局分布式锁。
- **原子写**：更新共享文件时先写同目录临时文件并 flush，再 `os.replace` 原子替换，避免其他 Skill/定时任务读到半写文件。
- **并发读改写**：多个执行同时修改同一业务文件时，按业务需要做版本检查、CAS、文件锁或互斥更新，并确认最终保留的内容；平台不提供跨 Skill 分布式锁。
- **业务密钥与平台凭据边界**：Skill 自带的业务配置/密钥（如 `config/ti_source.json`）在共享 `data/` 中时，同 Agent 下所有正式 Skill 都可读取；建议放在该 Skill 独立子目录并明确共享范围。平台 Owner 凭据（模型/Bot/MCP/用户凭据）不得进入共享目录、日志、快照或导出。
- **草稿目录保护**：`skill-drafts/`、`draft-tests/` 仅平台与草稿测试路径使用；workspace shell、正式 Python Skill 与宿主 workspace 工具不能读取或写入，也不能通过符号链接绕过。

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

### 共享状态原子替换与并发版本检查示例

```python
import json
import os
import time
from pathlib import Path

LOCK_STALE_SEC = 300


def atomic_write_json(path: Path, payload: dict) -> None:
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def _acquire_lock(lock: Path) -> int:
    try:
        return os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        # 进程崩溃可能留下锁文件；超过 LOCK_STALE_SEC 才允许清理并重试。
        if time.time() - lock.stat().st_mtime < LOCK_STALE_SEC:
            raise RuntimeError("共享状态正被其他执行更新，请稍后重试") from exc
        lock.unlink(missing_ok=True)
        try:
            return os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as retry_exc:
            raise RuntimeError("共享状态正被其他执行更新，请稍后重试") from retry_exc


def update_with_revision(path: Path, mutate) -> None:
    state = {"revision": 1, "items": []}
    lock = path.with_suffix(path.suffix + ".lock")
    descriptor = _acquire_lock(lock)
    try:
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
        expected = state.get("revision", 0)
        updated = mutate(state)
        updated["revision"] = expected + 1
        atomic_write_json(path, updated)
    finally:
        os.close(descriptor)
        lock.unlink(missing_ok=True)
```

Skill 侧只允许写 `SKILL_DATA_DIR/<skill-name>/`；若采用版本字段/CAS，先比较读取到的 `revision`/版本再替换，冲突时重读或返回明确失败，不能静默覆盖别人的更新。

### 大结果与必要交付物

- 完整结果写入 `SKILL_OUTPUT_DIR`（如 `result.json` 作为附件）；stdout 只打印有界摘要，说明完整内容见附件，不要完整打印大结果。
- 必要交付物写入失败（权限、磁盘、目录缺失）必须按统一失败信封（stderr 最后一条 JSON，非零退出）退出；**不得先打印成功结果或声称已交付**。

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
