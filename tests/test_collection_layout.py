"""测试文件的导入名必须唯一：撞名时 `pytest tests/` 连收集都过不去。

pytest 默认的 prepend 导入模式按**路径**推模块名：目录链上有 `__init__.py` 的算包段，
第一个没有 `__init__.py` 的目录成为 basedir、它下面那一段起算模块名。于是两个**都没有**
包标记的目录里出现同名 `test_*.py` ⇒ 同一个模块名指向两个文件 ⇒ 收集阶段报
`import file mismatch`（报错里那句「remove __pycache__」是误导），而**单文件跑全绿**。
实例：2026-10-04 `tests/gateway/test_execution_progress.py` 与
`tests/acceptance/im_gateway/test_execution_progress.py`。约定见 `harness-test.md`。
"""

from __future__ import annotations

import collections
import fnmatch
import pathlib
import re

import yaml

TESTS_ROOT = pathlib.Path(__file__).resolve().parent


def _import_name(path: pathlib.Path) -> str:
    """按 pytest 的 prepend 规则推出该文件会被导入成什么模块名。"""
    parts = [path.stem]
    directory = path.parent
    while (directory / "__init__.py").exists() and directory != TESTS_ROOT:
        parts.append(directory.name)
        directory = directory.parent
    return ".".join(reversed(parts))


def test_no_two_test_modules_share_an_import_name() -> None:
    groups: dict[str, list[str]] = collections.defaultdict(list)
    for path in sorted(TESTS_ROOT.rglob("test_*.py")):
        groups[_import_name(path)].append(str(path.relative_to(TESTS_ROOT)))

    collisions = {name: paths for name, paths in groups.items() if len(paths) > 1}
    assert collisions == {}, (
        "这些测试文件会被导入成同一个模块名，`pytest tests/` 会在收集阶段中断"
        "（单文件跑却是绿的）；给其中一个目录补空的 `__init__.py`，或改个更具体的名字：\n"
        + "\n".join(f"  {name} ← {paths}" for name, paths in collisions.items())
    )


def test_ci_check_workflow_runs_every_test_module() -> None:
    """新增测试目录/文件必须被 check.yml 的某个分片收集，避免静默漏跑。"""
    repo_root = TESTS_ROOT.parent
    workflow = yaml.safe_load(
        (repo_root / ".github/workflows/check.yml").read_text(encoding="utf-8")
    )
    commands: list[str] = []
    for job in workflow["jobs"].values():
        matrix = (job.get("strategy") or {}).get("matrix") or {}
        for shard in matrix.get("shard", []):
            if isinstance(shard, dict):
                for key in ("command", "paths"):
                    if isinstance(shard.get(key), str):
                        commands.append(shard[key])
        for step in job.get("steps", []):
            if isinstance(step.get("run"), str):
                commands.append(step["run"])
    patterns = sorted({
        token.rstrip("'\",")
        for text in commands
        for token in re.findall(r"tests/[A-Za-z0-9_./*-]+", text)
    })

    def covered(relative: str) -> bool:
        for pattern in patterns:
            if fnmatch.fnmatch(relative, pattern):
                return True
            if relative.startswith(pattern.rstrip("/") + "/"):
                return True
        return False

    files = sorted(
        str(path.relative_to(repo_root))
        for path in TESTS_ROOT.rglob("test_*.py")
    )
    omitted = [path for path in files if not covered(path)]
    assert omitted == [], f"check.yml 未收集以下测试文件：{omitted}"
