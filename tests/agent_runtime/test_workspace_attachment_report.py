"""S-01 with synthetic data, real runtime storage and a fixed script at the process boundary."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import subprocess
import sys
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic

import pytest
import sqlalchemy as sa
from muad_agent_core.sandbox import (
    MIN_BWRAP_VERSION,
    BwrapProbe,
    BwrapRunner,
    SandboxResult,
    SandboxSpec,
)
from muad_agent_core.tools import ToolCall, ToolRegistry, ToolResult
from muad_agent_runtime.application import workspace_shell
from muad_agent_runtime.application.async_tools.continuation_service import ExecutionIdentity
from muad_agent_runtime.application.attachments.inbound import persist_inbound_attachments
from muad_agent_runtime.application.attachments.workspace_inputs import WorkspaceInputPolicy
from muad_agent_runtime.application.executor import (
    ExecutionDefaults,
    ExecutorRequest,
    ExecutorRunContext,
    build_registry,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Artifact, CanonicalEvent, Conversation, RunRecord
from muad_artifact_store import NfsArtifactStore, SkillArtifactCache
from muad_contracts import AttachmentRef, DeliveryRouteInput, ResolveDefinitionResponse
from muad_contracts.attachments import XLSX_MEDIA_TYPE
from muad_contracts.enums import RunStatus
from openpyxl import Workbook, load_workbook

from .conftest import TenantContext

# This literal is the only code the subprocess can run. The tool's command is never passed to a shell.
_SCRIPT = """import csv, json, os, sys
from collections import Counter
from pathlib import Path
from openpyxl import Workbook, load_workbook

source = load_workbook(sys.argv[1], read_only=True)
with open(sys.argv[2], encoding="utf-8", newline="") as f:
    groups = {r["客户"]: r["分组"] for r in csv.DictReader(f)}
output = Workbook(write_only=True)
detail = output.create_sheet("明细")
detail.append(["工作表", "源行号", "业务编号", "客户", "检查结论"])
keys, counts = Counter(), Counter()
hits = matches = 0
for sheet in source:
    source_rows = sheet.iter_rows(min_row=2, max_col=4, values_only=True)
    for n, (ident, customer, evidence, note) in enumerate(source_rows, 2):
        keys[sheet.title, n] += 1
        counts[customer] += 1
        detail.append([sheet.title, n, ident, customer, "有记录" if evidence else "未判定"])
        hits += (note or "").count("银杉")
        matches += "银杉" in (note or "")
        if sheet.title == "明细一" and n == 2:
            ends = (note[:4], note[-4:], len(note))
source.close()
summary = output.create_sheet("汇总")
summary.append(["客户", "分组", "已处理"])
for customer, count in sorted(counts.items()):
    summary.append([customer, groups[customer], count])
path = Path(os.environ["SKILL_OUTPUT_DIR"]) / "report.xlsx"
output.save(path)
check = load_workbook(path, read_only=True)
rows = list(check["明细"].iter_rows(min_row=2, values_only=True))
assert Counter((r[0], r[1]) for r in rows) == keys and all(v == 1 for v in keys.values())
assert Counter(r[3] for r in rows) == counts
assert {c: n for c, _, n in check["汇总"].iter_rows(min_row=2, values_only=True)} == counts
check.close()
print(json.dumps(dict(processed=len(rows), hits=hits, matching_rows=matches, ends=ends,
                      path=str(Path(*path.parts[-3:])))))
"""
_COMMAND = f"python - /inputs/0.xlsx /inputs/1.csv <<'PY'\n{_SCRIPT}PY"


class _ReportRunner(BwrapRunner):
    """Execute only the test fixture, translating the two sandbox paths to their private sources."""

    async def run(self, spec: SandboxSpec) -> SandboxResult:
        assert spec.command == ("sh", "-c", _COMMAND)
        (mount,) = (m for m in spec.mounts if m.target == "/inputs")
        assert mount.readonly and not mount.optional
        self.inputs = mount.source
        output = Path(spec.env["SKILL_OUTPUT_DIR"]).relative_to("/workspace")
        assert output.parts[0] == "deliverables" and ".." not in output.parts
        started = monotonic()
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-I", "-", self.inputs / "0.xlsx", self.inputs / "1.csv"],
            input=_SCRIPT, text=True, encoding="utf-8", capture_output=True, check=True,
            cwd=spec.workspace_dir, env={"SKILL_OUTPUT_DIR": str(spec.workspace_dir / output)},
            timeout=spec.timeout_sec,
        )
        return SandboxResult(
            result.returncode, result.stdout, result.stderr, int(1000 * (monotonic() - started)),
            process_completed=True,
        )


type Detail = tuple[str, int, str, str, str]


def _sample() -> tuple[bytes, list[Detail]]:
    book = Workbook(write_only=True)
    expected: list[Detail] = []
    for title, counts, blanks in (("明细一", (360, 240, 100), 18), ("明细二", (240, 260, 118), 12)):
        sheet = book.create_sheet(title)
        sheet.append(["业务编号", "客户", "证据", "备注"])
        customers = (c for c, n in zip(("客户甲", "客户乙", "客户丙"), counts, strict=True) for _ in range(n))
        for row, customer in enumerate(customers, 2):
            ident = "重复编号" if row == 2 or (title == "明细一" and row == 3) else f"{title}-{row}"
            note = "银杉" if 4 <= row <= 6 else ""
            if title == "明细一" and row == 4:
                note *= 2
            if title == "明细一" and row == 2:
                note = "长段开始" + "字" * 21_000 + "长段结束"
            missing = row < 2 + blanks
            sheet.append([ident, customer, None if missing else "有记录", note])
            expected.append((title, row, ident, customer, "未判定" if missing else "有记录"))
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue(), expected


async def _receive(
    tenant: TenantContext, store: NfsArtifactStore, data: bytes,
) -> tuple[RunRecord, list[str]]:
    owner = dict(tenant_id=tenant.tenant_id, user_id=tenant.platform_user_id, agent_id=tenant.agent_id)
    async with get_session_factory()() as session:
        conversation = Conversation(**owner)
        session.add(conversation)
        await session.flush()
        prior = RunRecord(
            **owner, conversation_id=conversation.id, status=RunStatus.COMPLETED,
            input_text="告警明细", trace_id=uuid.uuid4().hex,
        )
        current = RunRecord(
            **owner, conversation_id=conversation.id, status=RunStatus.RUNNING,
            input_text="逐行检查两个工作表，按客户统计，发回明细及汇总", trace_id=uuid.uuid4().hex,
            lease_owner="report", lease_until=datetime.now(UTC) + timedelta(minutes=5), execution_epoch=1,
        )
        session.add_all((prior, current))
        await session.flush()
        ids = []
        groups = '客户,分组\n客户甲,"北,区"\n客户乙,南区\n客户丙,东区\n'.encode()
        for run, content, filename, media in (
            (prior, data, "告警明细.xlsx", XLSX_MEDIA_TYPE), (current, groups, "分组.csv", "text/csv"),
        ):
            key = f"inbound/{uuid.uuid4().hex}/0"
            store.write(key, content)
            (saved,) = await persist_inbound_attachments(
                session, tenant_id=run.tenant_id, run_id=run.id, conversation_id=run.conversation_id,
                refs=[AttachmentRef(
                    storage_key=key, kind="DOCUMENT", filename=filename, media_type=media,
                    size=len(content), checksum=hashlib.sha256(content).hexdigest(), source_channel="WEBCHAT",
                )],
            )
            ids.append(str(saved.artifact_id))
        await session.commit()
    return current, ids


async def _invoke(registry: ToolRegistry, name: str, **args: object) -> ToolResult:
    handler = registry.get(name).handler
    assert handler is not None
    return await handler(args, call=ToolCall(call_id=f"report-{name}", name=name, arguments=args))


async def _published_report(run: RunRecord, receipt: ToolResult, store: NfsArtifactStore) -> bytes:
    fact = receipt.outcome.delivery_fact
    assert fact is not None and fact.confirmed
    async with get_session_factory()() as session:
        artifact, event = (await session.execute(
            sa.select(Artifact, CanonicalEvent)
            .join(CanonicalEvent, CanonicalEvent.artifact_id == Artifact.id)
            .where(
                Artifact.tenant_id == run.tenant_id, Artifact.run_id == run.id,
                CanonicalEvent.tenant_id == run.tenant_id, CanonicalEvent.run_id == run.id,
                CanonicalEvent.conversation_id == run.conversation_id,
                CanonicalEvent.event_type == "ARTIFACT_CREATED",
            )
        )).one()
        assert str(artifact.id) == fact.artifact_id and str(artifact.version) == fact.version
        assert event.payload_json["available"] is True and event.payload_json["filename"] == "report.xlsx"
    data = store.resolve(artifact.storage_key).read_bytes()
    assert fact.checksum == artifact.checksum == "sha256:" + hashlib.sha256(data).hexdigest()
    return data


def _check_report(data: bytes, expected: list[Detail]) -> None:
    report = load_workbook(io.BytesIO(data), read_only=True)
    assert report.sheetnames == ["明细", "汇总"]
    header, *rows = report["明细"].values
    assert header == ("工作表", "源行号", "业务编号", "客户", "检查结论")
    assert Counter(rows) == Counter(expected)
    # Omitting a row while duplicating its neighbor preserves group and verdict totals.
    assert Counter([*rows[:-1], rows[-2]]) != Counter(expected)
    assert Counter(row[-1] for row in rows) == {"有记录": 1288, "未判定": 30}
    assert list(report["汇总"].values) == [
        ("客户", "分组", "已处理"), ("客户丙", "东区", 218),
        ("客户乙", "南区", 500), ("客户甲", "北,区", 600),
    ]
    report.close()


@pytest.mark.integration
async def test_historical_workbook_to_verified_published_report(
    tenant: TenantContext, resolved: ResolveDefinitionResponse,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = NfsArtifactStore(tmp_path / "artifacts")
    monkeypatch.setenv("ARTIFACT_ROOT", str(store.root))
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("SANDBOX_MODE", "bwrap")
    runner = _ReportRunner(BwrapProbe("fixture", MIN_BWRAP_VERSION, "fixture"))
    monkeypatch.setattr(workspace_shell, "build_sandbox_runner_from_settings", lambda settings: runner)
    data, expected = _sample()
    run, ids = await _receive(tenant, store, data)
    request = ExecutorRequest(
        agent=resolved.agent, model=resolved.model, input_text=run.input_text,
        is_cancel_requested=lambda: asyncio.sleep(0, result=False),
        execution=ExecutionDefaults(workspace_inputs=WorkspaceInputPolicy()),
        execution_identity=ExecutionIdentity.of(run),
        run_context=ExecutorRunContext(
            run.tenant_id, run.id, run.conversation_id, run.user_id,
            delivery_route=DeliveryRouteInput(
                channel="WEBCHAT", bot_id="demo", external_user_id=str(run.user_id),
            ),
        ),
    )
    registry = build_registry(
        request=request, cache=SkillArtifactCache(store, tmp_path / "cache"),
        mcp_adapter=None, audit_writer=None,
    )
    result = await _invoke(registry, "execute", target="workspace", attachment_ids=ids, command=_COMMAND)
    payload = json.loads(result.content)
    assert payload["exit_code"] == 0 and not payload["output_truncated"] and not runner.inputs.exists()
    assert payload["changed_files"] == ["report.xlsx"]
    progress = json.loads(payload["stdout"])
    path = progress.pop("path")
    assert progress == {
        "processed": 1318, "hits": 7, "matching_rows": 6, "ends": ["长段开始", "长段结束", 21008],
    }
    receipt = await _invoke(registry, "deliver_artifact", path=path)
    _check_report(await _published_report(run, receipt, store), expected)
