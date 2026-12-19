"""迁移链 0068–0070 在事务开头先拿住的 task 热表。

在线升级时旧版 Worker 仍在运行且锁序相反（排程领取先锁 task_schedule 再读
task_execution；认领/确认类事务先锁 task_execution 再碰 task_schedule）。若迁移
先做 ALTER 再等 task_schedule，就会与这些短事务形成死锁。开头一次性锁住本链
会改动的 task 表，把锁序反转的窗口压缩到这一条 LOCK TABLE 语句本身。
"""

from __future__ import annotations

from alembic import op

TASK_TABLES = (
    "task.task_schedule",
    "task.task_execution",
    "task.task_schedule_draft",
    "task.task_submission",
    "task.message_outbox",
    "task.task_delivery",
)


def lock_task_tables() -> None:
    op.execute("LOCK TABLE " + ", ".join(TASK_TABLES) + " IN ACCESS EXCLUSIVE MODE")
