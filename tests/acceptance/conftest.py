"""[每次运行独立数据存储] 验收基座：本会话独占一个空库 + 一个独立 Redis DB。

**为什么需要**：验收各域共用一份 dev 库时，任务队列的 claim 与投递的选取都**不带租户谓词**
（Worker 是无状态通用工作池，任务行自带 `tenant_id`；`worker/claimer.py:20-27`、
`delivery/service.py:120-139`），而各栈的出站渠道端点又是**栈级 env**（`CHANNEL_PROBE_URL`
让 Gateway 换用 HTTP 探针适配器，`im-gateway/main.py:35-39`）。于是别的套件（或 dev 服务）
留下的可领取/待投递行会被本栈领走、并按**本栈**端点投递 —— 表现为「我的探针里出现别人的投递」，
断言随机红且**单跑绿、串跑红**（2026-10-02 实测：`verify-e2e` 的 14 条 verifier 顺序执行下
task_schedule 的投递用例必红，单独跑全绿）。给每次运行一份空库 + 独立 Redis DB 后，这类
跨套件干扰在结构上不可能发生。

建库 / 迁移 / 清理的**唯一实现**在 `tests/acceptance/datastores.py`：pytest 侧（本文件）与
Playwright 侧（`e2e/support/isolated-datastores.ts` 调其 CLI）共用，避免两份逻辑漂移。

**逃生阀**：`MUAD_ACCEPTANCE_SHARED_DB=1` 时不建库，沿用环境里现有的库（仅用于排查对比）。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.acceptance.datastores import (
    DatastoreUnavailableError,
    isolated_datastore_env,
)

# 验收栈在宿主直接执行受控测试 Skill；生产/K8s 仍由 ConfigMap 显式 pin bwrap。
os.environ.setdefault("SANDBOX_MODE", "dev-unsafe")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """This suite owns its databases (see tests/acceptance/datastores.py); skip the clone."""

    # pytest 收集钩子收到整次调用的用例，混跑时普通测试仍需独立克隆库。
    root = Path(__file__).resolve().parent
    for item in items:
        if item.path.is_relative_to(root):
            item.add_marker(pytest.mark.own_datastore)


@pytest.fixture(scope="session", autouse=True)
def isolated_datastores() -> Iterator[None]:
    """本会话独占一个空库 + 独立 Redis DB；结束时丢弃。"""
    try:
        with isolated_datastore_env():
            yield
    except DatastoreUnavailableError as exc:  # pragma: no cover - 环境前提
        pytest.fail(str(exc))
