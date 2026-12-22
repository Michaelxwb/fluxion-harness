"""Pure agent-core logic: no database, no Redis (see tests/conftest.py)."""

from pathlib import Path

import pytest


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    suite = Path(__file__).parent
    for item in items:
        if item.path.is_relative_to(suite):
            item.add_marker(pytest.mark.no_datastore)
