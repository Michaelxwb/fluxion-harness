"""Run inside the Linux sandbox image, using the shared Runtime/Worker factory."""
import asyncio
import json
import tempfile
import time
from pathlib import Path

from muad_agent_core.skill import (
    OutputLimits,
    SkillExecutionRequest,
    build_sandboxed_skill_executor,
)
from muad_common import SharedSettings
from muad_contracts.shared_egress import TrustedInvocation
from muad_platform_sdk.egress_ipc import InvocationEgressBroker
from muad_platform_sdk.shared_redis import SharedRedisMeter
from muad_platform_sdk.skill_access import SkillPlatformContext
from redis.asyncio import Redis

SCRIPT = r"""
const started = Date.now();
const fs = require("node:fs");
const {execFileSync} = require("node:child_process");
function connect(port) {
  const socket = require("node:net").connect(port, "127.0.0.1");
  socket.on("connect", () => { socket.end(); process.exitCode = 2; });
  socket.on("error", error => {
    if (!["ENETUNREACH","ECONNREFUSED","EHOSTUNREACH"].includes(error.code)) throw error;
    console.log("blocked");
  });
}
const [port, id] = process.argv.slice(2);
if (fs.existsSync("/workspace/data/marker") || fs.existsSync("/tmp/fx-session") ||
    fs.existsSync("/tmp/fx-egress") || process.env.MUAD_EGRESS_SOCKET ||
    process.env.SKILL_SESSION || fs.existsSync("/workspace/previous")) throw Error("shared state");
fs.writeFileSync("/workspace/data/marker", id);
const child = execFileSync(process.execPath, ["-e", "(" + connect.toString() + ")(" + port + ")"]);
if (child.toString().trim() !== "blocked") throw Error("child");
fs.writeFileSync(process.env.SKILL_OUTPUT_DIR + "/result.txt", id);
const tmp = fs.statfsSync("/tmp");
console.error(JSON.stringify({started, tmpBytes: (tmp.blocks - tmp.bfree) * tmp.bsize}));
connect(Number(port));
"""


async def probe_js() -> dict[str, object]:
    connections: list[bool] = []

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connections.append(True)
        writer.close()

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server, Redis() as client:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await reader.read()
        writer.close()
        await writer.wait_closed()
        assert len(connections) == 1
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill = root / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: local-js\ndescription: offline\n---\n")
            (skill / "scripts/main.cjs").write_text(SCRIPT)
            workspace = root / "shared"
            workspace.mkdir()
            (workspace / "previous").touch()
            (workspace / "data").mkdir()
            (workspace / "data/marker").touch()
            samples = await asyncio.gather(*(
                run_js(skill, workspace, port, name, client) for name in ("plain", "metered")
            ))
            samples.append(await run_js(skill, workspace, port, "repeat", client))
            samples.append(await run_js(skill, workspace, port, "limited-output", client))
            print(json.dumps(samples))
    return {"ok": len(connections) == 1, "connections": len(connections)}


async def run_js(
    skill: Path, workspace: Path, port: int, name: str, client: Redis,
) -> dict[str, int | str]:
    broker = InvocationEgressBroker(
        meter=SharedRedisMeter(client, domain="local-js", epoch="probe"),
        invocation=TrustedInvocation("execution", name, "segment"),
        resolve=lambda metadata: None, deadline_seconds=20, cleanup_seconds=1,
    )
    executor = build_sandboxed_skill_executor(SharedSettings(sandbox_mode="bwrap"))
    limited = name == "limited-output"
    started = time.time_ns() // 1_000_000
    result = await executor.execute(SkillExecutionRequest(
        ready_dir=skill, workspace_dir=workspace, execution_id=name,
        argv=(str(port), name), input={}, source="USER", timeout_sec=20,
        platform_context=SkillPlatformContext(
            tenant_id="probe", actor_user_id="owner", execution_id=name, execution_type="RUN",
            platform_keys=("probe",), console_url="http://127.0.0.1", redis_url=None, service_token=None,
        ),
        env={"SKILL_SESSION": "marker", "MUAD_EGRESS_SOCKET": "marker"},
        egress_broker=None if name == "plain" else broker,
        output_limits=OutputLimits(max_file_bytes=1) if limited else OutputLimits(),
    ))
    assert not result.platform_sessions
    assert result.exit_code == 0 and result.stdout.strip() == "blocked", result
    if limited:
        assert result.output_notice and not result.outputs
        assert not (workspace / "outputs" / name).exists()
    else:
        output, = result.outputs
        assert output.path == workspace / "outputs" / name / "result.txt"
        assert output.path.read_text() == name
    sample = json.loads(result.stderr.splitlines()[-1])
    return {
        "case": name, "startup_ms": sample["started"] - started,
        "total_ms": time.time_ns() // 1_000_000 - started, "tmp_bytes": sample["tmpBytes"],
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(probe_js())))
