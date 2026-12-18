#!/usr/bin/env python3
"""Run required pytest suites with fail-closed environment and skip checks.

This wrapper is intentionally explicit: it never changes global pytest configuration.
Missing PostgreSQL, missing schema/migrations, missing/invalid JUnit output, or any
skipped test is reported as ENV_BLOCKED / failure with a non-zero exit code.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

REPO_ROOT = Path(__file__).resolve().parents[1]
# Running this file as a script puts only ``scripts/`` on sys.path; migration
# scripts import ``migrations.*`` modules, so make the repository root importable.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
MIGRATIONS_DIR = REPO_ROOT / "migrations"
REQUIRED_TABLES = (
    ("task", "task_schedule"),
    ("task", "task_schedule_revision"),
    ("task", "schedule_fire"),
    ("task", "task_execution"),
    ("control", "model_credential"),
    ("runtime", "run_record"),
)

EXIT_OK = 0
EXIT_TEST_FAILURE = 2
EXIT_ENV_BLOCKED = 3
EXIT_NO_TESTS = 4


def parse_junit(path: Path) -> dict[str, int]:
    """Return executed/failed/errors/skipped/collected counts from a JUnit XML file."""
    if not path.is_file():
        raise ValueError(f"JUnit report not found: {path}")
    try:
        root = ElementTree.parse(path).getroot()
    except (OSError, ElementTree.ParseError) as exc:
        raise ValueError(f"invalid JUnit report: {type(exc).__name__}") from exc
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    if not suites:
        raise ValueError("JUnit report contains no testsuite")
    tests = failures = errors = skipped = 0
    for suite in suites:
        tests += int(suite.attrib.get("tests", 0))
        failures += int(suite.attrib.get("failures", 0))
        errors += int(suite.attrib.get("errors", 0))
        skipped += int(suite.attrib.get("skipped", 0))
    executed = tests - skipped
    return {
        "collected": tests,
        "executed": executed,
        "failed": failures,
        "errors": errors,
        "skipped": skipped,
    }


def evaluate_counts(counts: dict[str, int], *, forbid_skips: bool) -> list[str]:
    errors: list[str] = []
    if counts["collected"] <= 0 or counts["executed"] <= 0:
        errors.append("no required tests were executed")
    if counts["failed"] > 0 or counts["errors"] > 0:
        errors.append(
            f"required tests failed (failed={counts['failed']}, errors={counts['errors']})"
        )
    if counts["skipped"] > 0:
        suffix = " (forbidden)" if forbid_skips else ""
        errors.append(f"required tests skipped: {counts['skipped']}{suffix}")
    return errors


def _database_url() -> str | None:
    url = os.environ.get("DATABASE_URL")
    if url:
        return url
    try:
        from muad_common import SharedSettings

        return SharedSettings().database_url
    except Exception:
        return None


def _migration_heads() -> set[str]:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    return set(ScriptDirectory.from_config(cfg).get_heads())


async def inspect_database(url: str) -> dict[str, Any]:
    """Inspect real PostgreSQL schema and alembic version; raises on unavailability."""
    import asyncpg

    dsn = url.replace("postgresql+asyncpg://", "postgresql://", 1)
    connection = await asyncpg.connect(dsn, timeout=8)
    try:
        version = await connection.fetchval("SELECT version()")
        missing: list[str] = []
        for schema, table in REQUIRED_TABLES:
            exists = await connection.fetchval(
                "SELECT to_regclass($1) IS NOT NULL", f"{schema}.{table}"
            )
            if not exists:
                missing.append(f"{schema}.{table}")
        migration_row = None
        has_alembic = await connection.fetchval(
            "SELECT to_regclass('public.alembic_version') IS NOT NULL"
        )
        if has_alembic:
            migration_row = await connection.fetchval("SELECT version_num FROM alembic_version")
        return {
            "pg_version": str(version or ""),
            "missing_tables": missing,
            "alembic_version": migration_row,
            "has_alembic_version": bool(has_alembic),
        }
    finally:
        await connection.close()


def _run_in_thread(factory: Callable[[], Any]) -> Any:
    """Avoid asyncio.run in the caller process: it clears an existing event loop."""
    box: list[Any] = []
    failure: list[BaseException] = []

    def target() -> None:
        loop = asyncio.new_event_loop()
        try:
            box.append(loop.run_until_complete(factory()))
        except BaseException as exc:  # noqa: BLE001
            failure.append(exc)
        finally:
            loop.close()

    thread = threading.Thread(target=target, name="required-pytest-db-check")
    thread.start()
    thread.join()
    if failure:
        raise failure[0]
    return box[0]


def check_database(*, require_db: bool, require_migrations: bool) -> list[str]:
    if not require_db and not require_migrations:
        return []
    url = _database_url()
    if not url:
        return ["ENV_BLOCKED: DATABASE_URL is not configured"]
    try:
        info = _run_in_thread(lambda: inspect_database(url))
    except Exception as exc:  # noqa: BLE001 - environment failures are reported explicitly
        return [f"ENV_BLOCKED: PostgreSQL unavailable ({type(exc).__name__})"]
    errors: list[str] = []
    if info["missing_tables"]:
        errors.append(
            "ENV_BLOCKED: missing required tables: " + ", ".join(info["missing_tables"])
        )
    if require_migrations:
        if not info["has_alembic_version"] or not info["alembic_version"]:
            errors.append("ENV_BLOCKED: alembic_version missing")
        else:
            try:
                heads = _migration_heads()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"ENV_BLOCKED: cannot read migration heads ({type(exc).__name__})")
            else:
                if info["alembic_version"] not in heads:
                    errors.append(
                        "ENV_BLOCKED: database migration version "
                        f"{info['alembic_version']!r} is not head {sorted(heads)!r}"
                    )
    return errors


def run_pytest(
    pytest_args: list[str],
    *,
    junit_path: Path,
    forbid_skips: bool,
    require_db: bool,
    require_migrations: bool,
    python: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute pytest and return (exit_code, summary)."""
    env_errors = check_database(require_db=require_db, require_migrations=require_migrations)
    if env_errors:
        return EXIT_ENV_BLOCKED, {
            "status": "ENV_BLOCKED",
            "errors": env_errors,
            "counts": None,
        }
    junit_path.parent.mkdir(parents=True, exist_ok=True)
    if junit_path.exists():
        junit_path.unlink()
    command = [
        python or sys.executable,
        "-m",
        "pytest",
        "-q",
        f"--junitxml={junit_path}",
        *pytest_args,
    ]
    completed = subprocess.run(command, cwd=REPO_ROOT, check=False)
    try:
        counts = parse_junit(junit_path)
    except ValueError as exc:
        return EXIT_ENV_BLOCKED, {
            "status": "ENV_BLOCKED",
            "errors": [f"ENV_BLOCKED: {exc}"],
            "counts": None,
            "pytest_exit": completed.returncode,
        }
    errors = evaluate_counts(counts, forbid_skips=forbid_skips)
    if completed.returncode != 0:
        errors.append(f"pytest exited with code {completed.returncode}")
    if errors:
        status = "ENV_BLOCKED" if counts["skipped"] > 0 and forbid_skips else "FAILED"
        if counts["collected"] <= 0 or counts["executed"] <= 0:
            status = "ENV_BLOCKED"
        return EXIT_TEST_FAILURE, {
            "status": status,
            "errors": errors,
            "counts": counts,
            "pytest_exit": completed.returncode,
        }
    return EXIT_OK, {"status": "PASSED", "errors": [], "counts": counts, "pytest_exit": 0}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--forbid-skips", action="store_true")
    parser.add_argument("--require-db", action="store_true")
    parser.add_argument("--require-migrations", action="store_true")
    parser.add_argument("--junit", type=Path)
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    pytest_args = list(args.pytest_args)
    if pytest_args and pytest_args[0] == "--":
        pytest_args = pytest_args[1:]
    junit_path = args.junit
    temporary = None
    if junit_path is None:
        temporary = tempfile.NamedTemporaryFile(suffix=".xml", delete=False)
        temporary.close()
        junit_path = Path(temporary.name)
    code, summary = run_pytest(
        pytest_args,
        junit_path=junit_path,
        forbid_skips=args.forbid_skips,
        require_db=args.require_db,
        require_migrations=args.require_migrations,
    )
    print(json.dumps(summary, ensure_ascii=False))
    if temporary is not None:
        Path(temporary.name).unlink(missing_ok=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
