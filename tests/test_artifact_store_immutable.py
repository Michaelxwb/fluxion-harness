"""共享"不可变发布"原语：`publish_if_absent`（2026-10-06）。

这条原语存在的理由就是**并发**：这个形状在本仓曾有三份实现，其中两份写成 `path.exists()` 再
`os.replace` —— 检查与发布之间的窗口让两个写者都能"成功"，后者静默覆盖前者。所以这里钉的不是
"文件写出来了"，而是"同键只有一个赢家、读方永远看不到半截"。
"""

from __future__ import annotations

import hashlib
import io
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from muad_artifact_store import (
    ArtifactContentMismatch,
    NfsArtifactStore,
    publish_if_absent,
)
from muad_artifact_store.immutable import STREAM_CHUNK_BYTES


def test_publishes_complete_content_and_leaves_no_temporary_file(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "dir" / "artifact.bin"

    publish_if_absent(target, b"payload")

    assert target.read_bytes() == b"payload"
    assert [path.name for path in target.parent.iterdir()] == ["artifact.bin"]


def test_refuses_to_publish_over_existing_bytes(tmp_path: Path) -> None:
    target = tmp_path / "artifact.bin"
    publish_if_absent(target, b"first")

    with pytest.raises(FileExistsError):
        publish_if_absent(target, b"second")

    assert target.read_bytes() == b"first", "既有字节必须一字不动"


def test_concurrent_publishers_have_exactly_one_winner(tmp_path: Path) -> None:
    """两个写者同时发布同一个键：一个成功、另一个 `FileExistsError`，磁盘内容属于赢家。

    用线程屏障把两者**同时**推到发布点：若实现是"先判存在再替换"，两边都会成功、后者覆盖前者，
    这条用例就会红。
    """
    target = tmp_path / "artifact.bin"
    barrier = threading.Barrier(2)
    outcomes: list[object] = []

    def attempt(data: bytes) -> None:
        barrier.wait(timeout=5)
        try:
            publish_if_absent(target, data)
            outcomes.append(data)
        except FileExistsError as exc:
            outcomes.append(exc)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(attempt, [b"first", b"second"]))

    winners = [item for item in outcomes if not isinstance(item, FileExistsError)]
    assert len(winners) == 1, outcomes
    assert target.read_bytes() == winners[0]


def test_store_write_keeps_naming_the_storage_key_in_its_error(tmp_path: Path) -> None:
    """`NfsArtifactStore.write` 委托给原语，但**保留自己的诊断信息**（报的是 storage_key）。"""
    store = NfsArtifactStore(tmp_path)
    store.write("skills/s1/a1/skill.zip", b"zip")

    with pytest.raises(FileExistsError, match="skills/s1/a1/skill.zip"):
        store.write("skills/s1/a1/skill.zip", b"other")


def test_stream_publishes_multi_chunk_content_and_leaves_no_temporary_file(
    tmp_path: Path,
) -> None:
    content = b"x" * (STREAM_CHUNK_BYTES * 2 + 7)
    store = NfsArtifactStore(tmp_path)
    temp = store.stage_stream(
        io.BytesIO(content),
        expected_size=len(content),
        expected_checksum="sha256:" + hashlib.sha256(content).hexdigest(),
    )

    store.publish_staged(temp, "artifacts/result.bin")
    store.discard_staged(temp)

    target = tmp_path / "artifacts" / "result.bin"
    assert target.read_bytes() == content
    assert [path.name for path in target.parent.iterdir()] == ["result.bin"]
    assert list((tmp_path / ".staging").iterdir()) == []


def test_stream_mismatch_publishes_nothing(tmp_path: Path) -> None:
    store = NfsArtifactStore(tmp_path)

    with pytest.raises(ArtifactContentMismatch):
        store.stage_stream(
            io.BytesIO(b"real bytes"),
            expected_size=10,
            expected_checksum="sha256:" + "0" * 64,
        )

    assert list((tmp_path / ".staging").iterdir()) == []
    assert not (tmp_path / "artifact.bin").exists()


def test_store_publish_staged_refuses_to_overwrite(tmp_path: Path) -> None:
    store = NfsArtifactStore(tmp_path)
    first = store.stage_stream(
        io.BytesIO(b"first"),
        expected_size=5,
        expected_checksum="sha256:" + hashlib.sha256(b"first").hexdigest(),
    )
    store.publish_staged(first, "artifact.bin")
    store.discard_staged(first)

    second = store.stage_stream(
        io.BytesIO(b"second"),
        expected_size=6,
        expected_checksum="sha256:" + hashlib.sha256(b"second").hexdigest(),
    )
    with pytest.raises(FileExistsError, match="artifact.bin"):
        store.publish_staged(second, "artifact.bin")
    store.discard_staged(second)

    assert (tmp_path / "artifact.bin").read_bytes() == b"first"


def test_cleanup_staged_removes_only_expired_files(tmp_path: Path) -> None:
    store = NfsArtifactStore(tmp_path)
    staging = tmp_path / ".staging"
    staging.mkdir()
    old, fresh = staging / ".tmp-old", staging / ".tmp-fresh"
    old.write_bytes(b"old")
    fresh.write_bytes(b"fresh")
    os.utime(old, (time.time() - 7200, time.time() - 7200))

    assert store.cleanup_staged(older_than_sec=3600) == 1
    assert not old.exists()
    assert fresh.exists()


def test_stage_append_key_streams_merged_bytes_and_hashes(tmp_path: Path) -> None:
    store = NfsArtifactStore(tmp_path)
    store.write("docs/a.txt", b"first-")
    staged, size, checksum = store.stage_append_key("docs/a.txt", b"second", max_bytes=64)
    try:
        assert staged.read_bytes() == b"first-second"
        assert size == 12
        assert checksum == "sha256:" + hashlib.sha256(b"first-second").hexdigest()
        assert staged.parent == tmp_path / ".staging"
    finally:
        store.discard_staged(staged)


@pytest.mark.parametrize("component", ["file", "dir"])
def test_stage_append_key_rejects_symlink_components(tmp_path: Path, component: str) -> None:
    store = NfsArtifactStore(tmp_path)
    outside = tmp_path.parent / f"outside-{tmp_path.name}"
    outside.mkdir(exist_ok=True)
    (outside / "secret.txt").write_bytes(b"secret")
    if component == "file":
        (tmp_path / "link.txt").symlink_to(outside / "secret.txt")
        key = "link.txt"
    else:
        (tmp_path / "linked").symlink_to(outside, target_is_directory=True)
        key = "linked/secret.txt"
    with pytest.raises(ValueError, match="invalid storage_key"):
        store.stage_append_key(key, b"+more", max_bytes=1024)
    staging = tmp_path / ".staging"
    assert not staging.exists() or not list(staging.iterdir())


def test_stage_append_fd_closes_descriptor_on_limit_error(tmp_path: Path) -> None:
    store = NfsArtifactStore(tmp_path)
    source = tmp_path / "existing.bin"
    source.write_bytes(b"12345")
    fd = os.open(source, os.O_RDONLY)
    with pytest.raises(ValueError, match="append exceeds max_bytes"):
        store._stage_append_fd(fd, b"x", max_bytes=5)  # noqa: SLF001
    with pytest.raises(OSError):
        os.fstat(fd)


@pytest.mark.parametrize("component", ["file", "dir"])
def test_stage_append_path_rejects_symlink_components(tmp_path: Path, component: str) -> None:
    store = NfsArtifactStore(tmp_path)
    outside = tmp_path.parent / f"outside-path-{tmp_path.name}"
    outside.mkdir(exist_ok=True)
    (outside / "secret.txt").write_bytes(b"secret")
    if component == "file":
        link = tmp_path / "link.txt"
        link.symlink_to(outside / "secret.txt")
        existing = link
    else:
        (tmp_path / "linked").symlink_to(outside, target_is_directory=True)
        existing = tmp_path / "linked" / "secret.txt"
    with pytest.raises(ValueError, match="invalid storage_key"):
        store.stage_append(existing, b"+more", max_bytes=1024)
