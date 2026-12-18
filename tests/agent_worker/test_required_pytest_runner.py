from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = REPO_ROOT / "scripts" / "run_required_pytest.py"


def _load_runner() -> Any:
    spec = importlib.util.spec_from_file_location("required_pytest_runner", RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runner() -> Any:
    return _load_runner()


def _write_junit(path: Path, *, tests: int, failures: int = 0, errors: int = 0, skipped: int = 0) -> None:
    path.write_text(
        f'<testsuites><testsuite tests="{tests}" failures="{failures}" '
        f'errors="{errors}" skipped="{skipped}"/></testsuites>',
        encoding="utf-8",
    )


def test_parse_junit_counts_executed_and_evaluate(runner: Any, tmp_path: Path) -> None:
    junit = tmp_path / "junit.xml"
    _write_junit(junit, tests=3, failures=0, errors=0, skipped=1)
    counts = runner.parse_junit(junit)
    assert counts == {"collected": 3, "executed": 2, "failed": 0, "errors": 0, "skipped": 1}
    assert runner.evaluate_counts(counts, forbid_skips=True)
    with pytest.raises(ValueError):
        runner.parse_junit(tmp_path / "missing.xml")


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ({"collected": 2, "executed": 2, "failed": 0, "errors": 0, "skipped": 0}, False),
        ({"collected": 2, "executed": 1, "failed": 0, "errors": 0, "skipped": 1}, True),
        ({"collected": 2, "executed": 2, "failed": 1, "errors": 0, "skipped": 0}, True),
        ({"collected": 0, "executed": 0, "failed": 0, "errors": 0, "skipped": 0}, True),
    ],
)
def test_evaluate_counts_fails_on_skip_failure_or_empty(
    runner: Any, counts: dict[str, int], expected: bool
) -> None:
    assert bool(runner.evaluate_counts(counts, forbid_skips=True)) is expected


def test_check_database_reports_missing_database_url(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "_database_url", lambda: None)
    errors = runner.check_database(require_db=True, require_migrations=True)
    assert any("DATABASE_URL" in error for error in errors)


def test_check_database_reports_unavailable_pg(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "_database_url", lambda: "postgresql://x/y")

    def fail(_url: str) -> dict[str, Any]:
        raise OSError("no pg")

    monkeypatch.setattr(runner, "inspect_database", fail)
    errors = runner.check_database(require_db=True, require_migrations=False)
    assert any("ENV_BLOCKED" in error for error in errors)


def test_check_database_requires_tables_and_head_migration(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "_database_url", lambda: "postgresql://x/y")
    monkeypatch.setattr(runner, "_migration_heads", lambda: {"head-1"})

    def db_info(*, missing: list[str], version: str | None) -> dict[str, Any]:
        return {
            "pg_version": "15.18",
            "missing_tables": missing,
            "alembic_version": version,
            "has_alembic_version": version is not None,
        }

    async def info_missing_table(_url: str) -> dict[str, Any]:
        return db_info(missing=["task.schedule_fire"], version="head-1")

    async def info_old_version(_url: str) -> dict[str, Any]:
        return db_info(missing=[], version="old")

    async def info_ok(_url: str) -> dict[str, Any]:
        return db_info(missing=[], version="head-1")

    monkeypatch.setattr(runner, "inspect_database", info_missing_table)
    assert runner.check_database(require_db=True, require_migrations=True)
    monkeypatch.setattr(runner, "inspect_database", info_old_version)
    assert runner.check_database(require_db=True, require_migrations=True)
    monkeypatch.setattr(runner, "inspect_database", info_ok)
    assert runner.check_database(require_db=True, require_migrations=True) == []


def test_run_pytest_success_and_skip_rejection(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        junit_arg = next(arg for arg in command if arg.startswith("--junitxml="))
        junit = Path(junit_arg.split("=", 1)[1])
        _write_junit(junit, tests=2, skipped=1 if "skip" in command else 0)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner, "check_database", lambda **kwargs: [])
    code, summary = runner.run_pytest(
        ["tests/a.py"],
        junit_path=tmp_path / "ok.xml",
        forbid_skips=True,
        require_db=False,
        require_migrations=False,
    )
    assert code == 0 and summary["status"] == "PASSED"
    assert summary["counts"]["executed"] == 2
    def fake_skip_run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        junit = Path(next(arg for arg in command if arg.startswith("--junitxml=")).split("=", 1)[1])
        _write_junit(junit, tests=2, skipped=1)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_skip_run)
    code, summary = runner.run_pytest(
        ["tests/a.py"],
        junit_path=tmp_path / "skip.xml",
        forbid_skips=True,
        require_db=False,
        require_migrations=False,
    )
    assert code == runner.EXIT_TEST_FAILURE
    assert summary["status"] == "ENV_BLOCKED"
    assert summary["counts"]["skipped"] == 1
