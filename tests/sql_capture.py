"""Observe the real engine only for the duration of one assertion."""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine


@contextmanager
def capture_sql(engine: AsyncEngine, fragment: str = "") -> Iterator[list[str]]:
    statements: list[str] = []

    def observe(_connection: object, _cursor: object, statement: str, *_: object) -> None:
        if fragment in statement:
            statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", observe)
    try:
        yield statements
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe)
