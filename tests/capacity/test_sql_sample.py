"""The sample runner uses local processes only. Actual SQL checks belong to the workspace."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts.capacity.sql_sample import collect


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    plan = {"clones": ["submit", "minor"], "versions": {"A": "base", "B": "changed"}}
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    for side in ("A", "B"):
        build = tmp_path / "build" / side
        build.mkdir(parents=True)
        (build / "isolated.sh").write_text('test -z "$MUAD_ACCEPTANCE_SHARED_DB"\n')
        (build / "env.sh").write_text('exec bash "$@"\n')
    (tmp_path / "jobs").mkdir()
    (tmp_path / "jobs/one.py").write_text(
        """set -eu
root=$(dirname "$0")/..
echo "$1 $2 $3 $5" >> "$root/calls"
if [ "$1" = measure ]; then
    mkdir "$4"
    echo "$2-$3-$5" > "$4/result"
fi
test ! -e "$root/fail-$2"
test "$(cat "$4/result")" = "$2-$3-$5"
if [ "$1" = check ]; then
    ver=base
    if [ "$2" = B ]; then ver=$(cat "$root/version"); fi
    if [ -e "$root/wrong-version" ]; then ver=bad; fi
    exclusion='[]'
    if [ -e "$root/excluded" ]; then exclusion='["accounting"]'; fi
    cat <<JSON
{"version":"$ver","group":"$3","environment":1,"ids":{"pg":"$2","redis":"$2","volume":"$2"},
 "cases":{"first":{"correct":32,"exclusions":$exclusion}}}
JSON
fi
"""
    )
    (tmp_path / "version").write_text("changed")
    return tmp_path


def test_one_pair_rechecks_without_remeasuring(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MUAD_ACCEPTANCE_SHARED_DB", "1")
    result = collect(workspace, "submit")
    assert collect(workspace, "submit") == result
    assert (workspace / "calls").read_text().splitlines() == [
        "measure A submit 32",
        "check A submit 32",
        "measure B submit 32",
        "check B submit 32",
        "check A submit 32",
        "check B submit 32",
    ]
    assert not (workspace / "results").exists()
    (result / "A/result").write_text("bad")
    with pytest.raises(subprocess.CalledProcessError):
        collect(workspace, "submit")
    plan = workspace / "plan.json"
    plan.write_text(plan.read_text().replace("changed", "another"))
    (workspace / "version").write_text("another")
    assert collect(workspace, "submit") != result


def test_interrupted_pair_is_preserved_and_both_sides_repeat(workspace: Path) -> None:
    flag = workspace / "fail-B"
    flag.touch()
    with pytest.raises(subprocess.CalledProcessError):
        collect(workspace, "minor")
    flag.unlink()
    result = collect(workspace, "minor")
    assert len(list(result.parent.glob("attempt-*/A/result"))) == 1
    assert (workspace / "calls").read_text().count("measure A minor") == 2
    with pytest.raises(ValueError, match="未登记"):
        collect(workspace, "../submit")


@pytest.mark.parametrize("flag", ["excluded", "wrong-version"])
def test_reject_bad_proof_even_when_checker_exits_zero(workspace: Path, flag: str) -> None:
    (workspace / flag).touch()
    with pytest.raises(ValueError):
        collect(workspace, "submit")
    assert not list((workspace / "samples").glob("submit/*/verified"))


def test_collector_change_requires_a_new_pair(workspace: Path) -> None:
    previous = collect(workspace, "submit")
    (workspace / "build/A/validate.py").write_text("changed")
    assert collect(workspace, "submit") != previous


def test_reuse_rejects_unverified_files(workspace: Path) -> None:
    previous = collect(workspace, "submit")
    (previous / "B/new-file").touch()
    with pytest.raises(ValueError, match="样本内容已变化"):
        collect(workspace, "submit")
    assert (workspace / "calls").read_text().count("measure ") == 2
