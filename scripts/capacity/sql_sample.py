"""Collect one diagnostic A/B pair for one group in a prepared SQL workspace."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SAMPLES = 32


def _identity(root: Path, group: str) -> str:
    plan = json.loads((root / "plan.json").read_bytes())
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", group) or group not in plan["clones"]:
        raise ValueError("未登记的采集组")
    if plan["versions"]["A"] == plan["versions"]["B"]:
        raise ValueError("需要不同的对照与候选版本")
    inputs = [root / "plan.json", Path(__file__), *sorted((root / "jobs").glob("*.py"))]
    for side in ("A", "B"):
        build = root / "build" / side
        inputs.extend([build / "env.sh", build / "isolated.sh", *sorted(build.glob("*.py"))])
        for name in ("jobs", "base", "diagnosis"):
            inputs.extend(sorted((build / name).rglob("*.py")))
    digest = hashlib.sha256(f"{group}:{SAMPLES}:{sys.version}".encode())
    for path in inputs:
        digest.update(os.fsencode(path.relative_to(root) if path.is_relative_to(root) else path.name))
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _run(root: Path, pair: Path, group: str, *, reuse: bool) -> None:
    env = dict(os.environ, TZ="UTC")
    plan = json.loads((root / "plan.json").read_bytes())
    checks = []
    for name in ("CREATE_FIXTURE", "PYTHONOPTIMIZE", "MUAD_ACCEPTANCE_SHARED_DB"):
        env.pop(name, None)
    for side in ("A", "B"):
        build = root / "build" / side
        prefix = ["bash", str(build / "env.sh"), str(root / "jobs/one.py")]
        args = [side, group, str(pair / side), str(SAMPLES)]
        if not reuse:
            subprocess.run(["bash", build / "isolated.sh"], check=True, env=env)
            subprocess.run([*prefix, "measure", *args], check=True, env=env)
        raw = subprocess.check_output([*prefix, "check", *args], env=env)
        proof = json.loads(raw)
        if proof["version"] != plan["versions"][side] or proof["group"] != group:
            raise ValueError("采集版本或分组不符")
        if not proof["cases"] or any(
            row["correct"] != SAMPLES or row["exclusions"] != [] for row in proof["cases"].values()
        ):
            raise ValueError("小样本核账失败")
        checks.append(proof)
    a, b = checks
    if a["cases"].keys() != b["cases"].keys() or a["environment"] != b["environment"]:
        raise ValueError("对照环境或场景不一致")
    if any(a["ids"][k] == b["ids"][k] for k in ("pg", "redis", "volume")):
        raise ValueError("需要独立实例")


def _fingerprint(pair: Path) -> dict[str, str]:
    files = {}
    for side in ("A", "B"):
        for path in (pair / side).rglob("*"):
            if path.is_symlink():
                raise ValueError("小样本文件不能是符号链接")
            if path.is_file():
                with path.open("rb") as stream:
                    files[str(path.relative_to(pair))] = hashlib.file_digest(stream, "sha256").hexdigest()
    return files


def collect(root: Path, group: str) -> Path:
    root = root.resolve(strict=True)
    key = _identity(root, group)
    folder = root / "samples" / group / key
    folder.mkdir(parents=True, exist_ok=True)
    with (root / "samples/collect.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        complete = folder / "verified"
        # Failed attempts stay separate. Never combine halves of different pairs.
        reuse = complete.exists()
        pair = complete if reuse else Path(tempfile.mkdtemp(prefix="attempt-", dir=folder))
        _run(root, pair, group, reuse=reuse)
        if _identity(root, group) != key:
            raise RuntimeError("采集期间清单或入口已变化")
        manifest = pair / "sha256.json"
        files = _fingerprint(pair)
        if reuse:
            if json.loads(manifest.read_bytes()) != files:
                raise ValueError("复用样本内容已变化")
            return complete
        manifest.write_text(json.dumps(files, sort_keys=True))
        return pair.rename(complete)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("group")
    args = parser.parse_args()
    os.umask(0o077)
    print("仅用于小样本诊断，未判定正式性能", collect(args.workspace, args.group))
