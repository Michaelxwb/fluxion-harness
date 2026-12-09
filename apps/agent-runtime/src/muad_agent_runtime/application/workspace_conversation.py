"""Deterministic maintenance replies based solely on the current user turn."""
import re
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from muad_agent_core.sandbox.workspace import WorkspaceUnavailable
from muad_common import process_settings
from muad_contracts.workspace_recovery import RecoveryAction

from ..infrastructure.db import get_session_factory
from ..infrastructure.workspace_recovery import WorkspaceOwner
from .workspace_actions import run_action

REASONS = {"workspace_size": "工作区容量超限", "workspace_files": "工作区文件数超限",
           "user_size": "用户总配额超限", "user_files": "用户总文件数超限"}
TOKEN = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"


def parse_recovery(text: str) -> RecoveryAction | None:
    text = text.strip().removesuffix("。").removeprefix("请").removeprefix("帮我")
    if text in {"清理工作区", "管理工作区", "清理一下工作区", "查看工作区", "清除工作区"}:
        return RecoveryAction(action="list")
    if text in {"重新统计用量", "刷新工作区用量", "重新统计工作区用量"}:
        return RecoveryAction(action="recount")
    if text.startswith("查看目录 "):
        return RecoveryAction(action="list", directory=text[5:].strip())
    if text.startswith("清理文件 "):
        return RecoveryAction(action="preview", paths=[x.strip() for x in text[5:].splitlines() if x.strip()])
    files = re.fullmatch(
        r"(?:只)?(?:删除|清理|删掉|删)\s*(.+?)\s*(?:中的|里的|下的)\s*(?:全部|所有|三个|3个)?\s*ZIP(?:文件|分包)?",
        text,
        re.I,
    )
    if files:
        return RecoveryAction(action="list", directory=files[1].strip(), select_zip=True)
    if text in {"确认清理", "取消清理"}:
        return RecoveryAction(action="confirm" if text == "确认清理" else "cancel")
    decision = re.fullmatch(rf"(确认清理|取消清理)\s+({TOKEN})", text)
    if decision:
        return RecoveryAction(action="confirm" if decision[1] == "确认清理" else "cancel",
                              plan_id=UUID(decision[2]))
    return None


def usage_text(usage: dict[str, Any]) -> str:
    before, now, user, limits = (usage[k] for k in ("before", "current", "user", "limits"))
    status = REASONS[usage["reason"]] if usage["reason"] else "配额已恢复，可在本会话重试原操作。"
    return (
        f"工作区 {before['size_bytes']} → {now['size_bytes']} 字节，上限 {limits['workspace_bytes']}；"
        f"文件 {before['file_count']} → {now['file_count']}。用户总量 {user['size_bytes']} / "
        f"{limits['user_bytes']} 字节。文件数上限 {limits['file_limit']}，"
        f"用户文件数 {user['file_count']}。{status}"
    )


def reply_text(result: dict[str, Any]) -> str:
    if "items" in result:
        rows = [f"{r['path']}  {r['size']} 字节" for r in result["items"]]
        return "\n".join(
            [
                "管理工作区",
                *rows,
                "可回复“查看目录 路径”或“清理文件 相对路径”（多个文件每行一个）。"
                "若文件已经删除，回复“重新统计用量”。",
            ]
        )
    if "plan_id" in result:
        return "\n".join([*result["paths"], f"共 {len(result['paths'])} 个文件，预计释放 "
                          f"{result['estimated_bytes']} 字节。回复“确认清理 {result['plan_id']}”"
                          f"或“取消清理 {result['plan_id']}”。"])
    labels = {
        "deleted": "已删除",
        "absent": "已不存在",
        "changed": "文件已变化，已保留",
        "unavailable": "删除失败",
    }
    rows = [f"{path}  {labels[state]}" for path, state in result.get("results", {}).items()]
    if result.get("status") == "cancelled":
        return "已取消清理。"
    if result.get("usage_pending"):
        return "\n".join([*rows, "用量待刷新，请回复“重新统计用量”。"])
    return "\n".join([*rows, usage_text(result["usage"])])


async def recovery_reply(owner: WorkspaceOwner, conversation: UUID, action: RecoveryAction) -> str:
    if action.action in {"confirm", "cancel"} and action.plan_id is None:
        command = "确认清理" if action.action == "confirm" else "取消清理"
        return (f"请从要操作的清单中复制完整的“{command} 清单编号”并发送。"
                "如果清单已过期，请重新发送原清理请求，核对新清单后再操作。")
    try:
        async with get_session_factory()() as session:
            result = await run_action(session, owner, conversation, action)
            if action.select_zip:
                if result["total"] > len(result["items"]):
                    return "该目录包含多页文件，请在管理工作区中选择需要清理的 ZIP。"
                paths = [
                    r["path"]
                    for r in result["items"]
                    if r["kind"] == "file" and r["path"].lower().endswith(".zip")
                ]
                if not paths:
                    return "此目录中没有 ZIP 文件，请提供完整的工作区相对目录。"
                result = await run_action(
                    session, owner, conversation, RecoveryAction(action="preview", paths=paths)
                )
        reply = reply_text(result)
        base = process_settings().workspace_management_url
        if base and action.action == "list":
            reply += (
                "\n管理工作区："
                + base.rstrip("/")
                + "?"
                + urlencode({"workspaceConversation": str(conversation)})
            )
        return reply
    except (OSError, WorkspaceUnavailable) as exc:
        if str(exc) == "workspace in use":
            return "当前工作区有任务执行中，请在任务结束后再试。"
        return "无法完成此次操作，请核对目录、文件或确认清单后重试。"
