#!/usr/bin/env python3
"""Read-only MSSP alarm query. Credentials stay in execution-scoped session state."""

from __future__ import annotations

import copy
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
SKILL_NAME = "mssp-alarm-query"
TZ = timezone(timedelta(hours=8))
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
INPUT_KEYS = {
    "customer", "start_time", "end_time", "event_status", "alarm_source",
    "service_status", "emergency_degree", "attack_direction",
}
COLUMNS = ["序号", "告警名称", "同步状态", "告警优先级", "主机IP", "告警标签",
           "访问方向", "威胁类型", "告警状态", "告警来源", "创建时间", "最近发生时间"]
Post = Callable[[str, dict[str, Any]], dict[str, Any]]


class QueryError(Exception):
    def __init__(self, code: str, message: str, *, detail: dict[str, Any] | None = None,
                 platform_sessions: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code, self.message = code, message
        self.detail, self.platform_sessions = detail, platform_sessions

    def payload(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message, "retryable": False}
        if self.detail:
            error["detail"] = self.detail
        payload: dict[str, Any] = {"ok": False, "error": error}
        if self.platform_sessions:
            payload["platform_sessions"] = self.platform_sessions
        return payload


def fail(code: str, message: str) -> None:
    raise QueryError(code, message)


def load_config() -> dict[str, Any]:
    return json.loads((ROOT / "references/api.json").read_text(encoding="utf-8"))


def text_required(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        fail("INPUT_INVALID", f"{label}必须是非空文本，最长200字符")
    return value.strip()


def timestamp_ms(value: object, *, end: bool) -> int:
    raw = text_required(value, "时间")
    pattern = r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})?)?"
    if re.fullmatch(pattern, raw) is None:
        fail("INPUT_INVALID", "时间须使用YYYY-MM-DD或ISO日期时间，不能传相对日期或裸时间戳")
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        fail("INPUT_INVALID", "日期或时间无效")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TZ)
    if end and len(raw) == 10:
        moment += timedelta(days=1, milliseconds=-1)
    elif end and re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})?", raw):
        moment += timedelta(minutes=1, milliseconds=-1)
    return (moment.astimezone(UTC) - EPOCH) // timedelta(milliseconds=1)


def validate_input(payload: object, config: dict[str, Any]) -> tuple[str | list[str], dict[str, Any]]:
    if not isinstance(payload, dict) or set(payload) - INPUT_KEYS:
        fail("INPUT_INVALID", "输入必须是业务参数对象，不能包含URL、凭据或任意请求体覆盖")
    requested = payload.get("customer")
    if isinstance(requested, list):
        if not requested:
            fail("INPUT_INVALID", "客户名单不能为空")
        customer = list(dict.fromkeys(text_required(item, "客户") for item in requested))
    else:
        customer = text_required(requested, "客户")
    start = timestamp_ms(payload.get("start_time"), end=False)
    end = timestamp_ms(payload.get("end_time"), end=True)
    if start > end:
        fail("INPUT_INVALID", "开始时间不能晚于结束时间")
    body = copy.deepcopy(config["body"])
    body["create_time"] = [start, end]
    for key in ("event_status", "alarm_source", "service_status"):
        if key in payload:
            body[key] = validate_filter(key, payload[key], config)
    priority = payload.get("emergency_degree", "all")
    if not isinstance(priority, str) or priority not in {"all", "critical", "high", "middle", "low"}:
        fail("INPUT_INVALID", "告警优先级编码无效")
    direction = payload.get("attack_direction", -1)
    if type(direction) is not int or direction not in {-1, 0, 1, 2}:
        fail("INPUT_INVALID", "访问方向编码无效")
    body.update(emergency_degree=priority, attack_direction=direction)
    body.update(limit=config["page_size"], offset=0)
    return customer, body


def validate_filter(key: str, value: object, config: dict[str, Any]) -> list[Any]:
    if not isinstance(value, list) or len(value) > 30:
        fail("INPUT_INVALID", f"{key}必须是长度不超过30的数组")
    if key == "service_status":
        valid = all(type(item) is int and item >= 0 for item in value)
    else:
        allowed = set(config["maps"]["status"]) if key == "event_status" else {"xdr_incident", "mssp"}
        valid = all(isinstance(item, str) and item in allowed for item in value)
    if not valid:
        fail("INPUT_INVALID", f"{key}包含未确认的编码")
    return list(dict.fromkeys(value))


def diagnostic_text(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    return "".join(character for character in value if character.isprintable())[:limit]


def session_error_fields(value: object) -> dict[str, Any]:
    """Project only SDK error fields; never forward raw CLI stderr or session material.

    The broker/SDK has already redacted credential values in detail.message.
    """
    if not isinstance(value, dict):
        return {}
    error: dict[str, Any] = {}
    code = value.get("code")
    if isinstance(code, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", code):
        error["code"] = code
    if type(value.get("retryable")) is bool:
        error["retryable"] = value["retryable"]
    raw_detail = value.get("detail")
    if isinstance(raw_detail, dict):
        detail: dict[str, Any] = {}
        if type(raw_detail.get("http_status")) is int:
            detail["http_status"] = raw_detail["http_status"]
        business_code = raw_detail.get("business_code")
        if type(business_code) is int:
            detail["business_code"] = business_code
        elif isinstance(business_code, str):
            detail["business_code"] = diagnostic_text(business_code, 128)
        message = diagnostic_text(raw_detail.get("message"), 1000)
        if message:
            detail["message"] = message
        if detail:
            error["detail"] = detail
    return error


def session_failure(stderr: str, returncode: int) -> QueryError:
    detail: dict[str, Any] = {"session_manager_exit_code": returncode}
    failed_platforms = []
    session_error: dict[str, Any] = {}
    for line in reversed(stderr.splitlines()):
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if not isinstance(payload, dict) or not any(key in payload for key in ("error", "platform_sessions")):
            continue
        session_error = session_error_fields(payload.get("error"))
        report = payload.get("platform_sessions")
        platforms = report.get("platforms") if isinstance(report, dict) else None
        for item in platforms if isinstance(platforms, list) else []:
            if not isinstance(item, dict) or item.get("available") is not False:
                continue
            key = diagnostic_text(item.get("key"), 128)
            if not key:
                continue
            failed: dict[str, Any] = {"key": key, "available": False}
            name = diagnostic_text(item.get("name"), 200)
            if name:
                failed["name"] = name
            error = session_error_fields(item.get("error"))
            if error:
                failed["error"] = error
            failed_platforms.append(failed)
        break
    if session_error:
        detail["session_error"] = session_error
    return QueryError(
        "SESSION_UNAVAILABLE", "平台登录态获取失败，请检查平台配置及当前使用者凭据",
        detail=detail,
        platform_sessions={"platforms": failed_platforms} if failed_platforms else None,
    )


def resolve_state_file() -> Path:
    local = os.environ.get("MUAD_LOCAL_SESSION_STATE", "").strip()
    if not os.environ.get("MUAD_SESSION_SOCKET") and local:
        return Path(local)
    try:
        result = subprocess.run(
            ["session-manager", "get-state", "--skill-name", SKILL_NAME],
            capture_output=True, text=True, check=False, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        fail("SESSION_UNAVAILABLE", "无法获取平台会话，请检查当前执行环境的session-manager")
    if result.returncode != 0:
        raise session_failure(result.stderr or "", result.returncode)
    try:
        path = json.loads(result.stdout)["sessionStateFile"]
        if not isinstance(path, str) or not path:
            raise ValueError
        return Path(path)
    except (ValueError, KeyError, TypeError):
        fail("SESSION_UNAVAILABLE", "平台返回的会话文件引用无效")


def platform_connection(config: dict[str, Any], path: Path) -> tuple[str, dict[str, str]]:
    try:
        state = json.loads(path.read_text(encoding="utf-8-sig"))
        section = state["platforms"][config["platform_key"]]
        profile = section["requestProfile"]
        base = profile["baseUrl"].rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username:
            raise ValueError
        headers = profile_headers(profile, section.get("cookies", []))
        return base, headers
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        fail("SESSION_UNAVAILABLE", "平台会话缺少有效服务地址或请求配置，请检查平台接入")


def profile_headers(profile: dict[str, Any], cookies: list[dict[str, Any]]) -> dict[str, str]:
    pairs = {str(item["name"]): str(item["value"]) for item in cookies
             if isinstance(item, dict) and item.get("name") and item.get("value") is not None}
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if pairs:
        headers["Cookie"] = "; ".join(f"{key}={value}" for key, value in pairs.items())
    host = profile.get("hostHeader")
    if isinstance(host, dict):
        headers.update({str(key): str(value) for key, value in host.items()})
    elif isinstance(host, str) and host:
        headers["Host"] = host
    if profile.get("referer"):
        headers["Referer"] = str(profile["referer"])
    for item in profile.get("csrf") or []:
        if isinstance(item, dict) and item.get("cookie") in pairs and item.get("header"):
            headers[str(item["header"])] = pairs[item["cookie"]]
    headers.update({str(key): str(value) for key, value in (profile.get("staticHeaders") or {}).items()})
    return headers


class ApiClient:
    def __init__(self, config: dict[str, Any], base: str, headers: dict[str, str]) -> None:
        import requests  # Installed in the target platform image, not bundled with credentials.
        self.config, self.base, self.headers = config, base, headers
        self.started = time.monotonic()
        self.http = requests.Session()

    def __call__(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        remaining = self.config["max_elapsed_seconds"] - (time.monotonic() - self.started)
        if remaining <= 0:
            fail("QUERY_BUDGET_EXCEEDED", "本次查询达到时间预算，结果可能不完整")
        if path not in {self.config["alarm_path"], self.config["customer_path"]}:
            fail("ENDPOINT_NOT_ALLOWED", "仅允许已配置的两个只读查询接口")
        parsed = urlsplit(path)
        if not path.startswith("/") or path.startswith("//") or parsed.netloc or parsed.scheme:
            fail("ENDPOINT_NOT_ALLOWED", "接口配置必须为当前平台的相对路径")
        try:
            with self.http.post(
                self.base + path, json=body, headers=self.headers, stream=True,
                timeout=min(self.config["request_timeout_seconds"], remaining), allow_redirects=False,
            ) as response:
                check_http_status(response.status_code)
                raw = bytearray()
                for chunk in response.iter_content(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw) > self.config["max_response_bytes"]:
                        fail("RESPONSE_TOO_LARGE", "查询响应超过本次读取上限")
                    if time.monotonic() - self.started > self.config["max_elapsed_seconds"]:
                        fail("QUERY_BUDGET_EXCEEDED", "本次查询达到时间预算，结果可能不完整")
        except QueryError:
            raise
        except Exception:
            fail("NETWORK_ERROR", "平台请求失败，请检查网络和平台会话；未输出认证材料")
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            fail("RESPONSE_SCHEMA_UNSUPPORTED", "接口未返回可识别的JSON，不能判定为0条")
        if not isinstance(result, dict) or type(result.get("code")) is bool:
            fail("RESPONSE_SCHEMA_UNSUPPORTED", "接口业务封套结构不匹配")
        if result.get("code") not in (0, "0", "Success", "success"):
            fail("API_ERROR", "接口业务码未表示成功，请检查平台权限或接口接入")
        return result

    def close(self) -> None:
        self.http.close()


def check_http_status(status: int) -> None:
    if status in (401, 403):
        fail("AUTH_FAILED", "平台拒绝访问，请检查平台登录态及当前账号的客户权限")
    if 300 <= status < 400:
        fail("REDIRECT_REJECTED", "接口发生重定向，可能需要重新认证；未自动跟随")
    if status != 200:
        fail("HTTP_ERROR", f"查询接口返回HTTP {status}")


def at_path(payload: dict[str, Any], path: str) -> Any:
    value: Any = payload
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def parse_page(payload: dict[str, Any], config: dict[str, Any]) -> tuple[list[dict[str, Any]], int | None]:
    lists = [value for path in config["rows_paths"]
             if isinstance(value := at_path(payload, path), list)]
    if len(lists) != 1 or any(not isinstance(row, dict) for row in lists[0]):
        fail("RESPONSE_SCHEMA_UNSUPPORTED", "未找到唯一、有效的记录数组；请维护列表字段映射，不能当作0条")
    totals = []
    for path in config["total_paths"]:
        value = at_path(payload, path)
        if value is None:
            continue
        if type(value) is int and value >= 0:
            totals.append(value)
        elif isinstance(value, str) and value.isdigit():
            totals.append(int(value))
        else:
            fail("RESPONSE_SCHEMA_UNSUPPORTED", "接口总数字段无效")
    if len(set(totals)) > 1:
        fail("RESPONSE_SCHEMA_UNSUPPORTED", "接口返回了互相冲突的总数")
    return lists[0], totals[0] if totals else None


@dataclass
class Collected:
    rows: list[dict[str, Any]]
    total: int | None = None
    complete: bool = False
    issue: str = ""
    pages: int = 0
    issue_code: str = ""


def check_batch_scope(batch: list[dict[str, Any]], body: dict[str, Any]) -> None:
    if "company_id" not in body:
        return
    allowed = {str(value) for value in body["company_id"]}
    for row in batch:
        identity = row.get("company_id")
        if identity is None:
            continue
        values = identity if isinstance(identity, list) else [identity]
        if any(str(value) not in allowed for value in values):
            fail("CUSTOMER_SCOPE_MISMATCH", "接口返回了其他客户的记录，本页未展示")


def collect_pages(post: Post, path: str, body: dict[str, Any], config: dict[str, Any]) -> Collected:
    result = Collected([])
    seen_pages: set[str] = set()
    seen_ids: set[str] = set()
    offset = 0
    for page_number in range(config["max_pages"]):
        request = {**copy.deepcopy(body), "offset": offset}
        try:
            batch, total = parse_page(post(path, request), config)
            check_batch_scope(batch, body)
            if page_number and result.total != total:
                fail("TOTAL_CHANGED", "分页期间总数发生变化，请重新查询")
            result.total = total
            result.pages += 1
            digest = hashlib.sha256(
                json.dumps(batch, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
            if batch and digest in seen_pages:
                fail("PAGINATION_STALLED", "接口重复返回相同页面，分页未完成")
            seen_pages.add(digest)
            if total is not None and offset + len(batch) > total:
                fail("TOTAL_MISMATCH", "实际返回记录数超过接口总数")
            ids = [str(row["alarm_id"]) for row in batch if row.get("alarm_id") is not None]
            if len(ids) != len(set(ids)) or set(ids) & seen_ids:
                fail("PAGINATION_OVERLAP", "分页出现重复告警编号，数据可能正在变化，请重新查询")
            seen_ids.update(ids)
            result.rows.extend(batch)
            offset += len(batch)
            if not batch or (total is not None and offset == total):
                result.complete = total is None or offset == total
                result.issue = "" if result.complete else "接口提前返回空页，与总数不一致"
                result.issue_code = "" if result.complete else "TOTAL_MISMATCH"
                return result
        except QueryError as error:
            result.issue = f"{error.code}：{error.message}"
            result.issue_code = error.code
            return result
        time.sleep(config["page_interval_seconds"])
    result.issue = "达到单次查询页数上限，分页未完成"
    result.issue_code = "PAGE_BUDGET_EXCEEDED"
    return result


def first_field(row: dict[str, Any], fields: list[str]) -> Any:
    for field in fields:
        value = at_path(row, field)
        if value is not None and value != "" and value != []:
            return value
    return None


def customer_item(row: dict[str, Any], config: dict[str, Any]) -> dict[str, str]:
    identity = first_field(row, config["customer_id_fields"])
    name = first_field(row, config["customer_name_fields"])
    if (
        not isinstance(identity, (str, int)) or isinstance(identity, bool)
        or not isinstance(name, str) or not name
    ):
        fail("CUSTOMER_SCHEMA_UNSUPPORTED", "客户目录名称或ID字段不匹配，请维护接入配置")
    return {"id": str(identity), "name": name}


def resolve_customer(customer: str, post: Post, config: dict[str, Any]) -> dict[str, Any]:
    body = {"keyword": customer, "offset": 0, "limit": config["customer_page_size"]}
    pages = collect_pages(post, config["customer_path"], body, config)
    if not pages.complete:
        fail("CUSTOMER_LOOKUP_FAILED", f"客户目录查询未完成：{pages.issue}")
    unique = {item["id"]: item for row in pages.rows if (item := customer_item(row, config))}
    exact = [item for item in unique.values() if customer in (item["id"], item["name"])]
    if len(exact) == 1:
        return {"status": "RESOLVED", "customer": exact[0]}
    candidates = exact or [item for item in unique.values() if customer.casefold() in item["name"].casefold()]
    if not candidates:
        fail("CUSTOMER_NOT_FOUND", "当前账号可见的客户目录中未找到匹配客户，请核对名称或ID")
    return {
        "status": "NEEDS_INPUT",
        "candidates": sorted(candidates, key=lambda item: (item["name"], item["id"])),
    }


def plain(value: Any) -> str:
    if value is None or value == "" or value == []:
        return "未提供"
    if isinstance(value, list):
        return "、".join(plain(item) for item in value) or "未提供"
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    return "未提供"


def mapped(value: Any, dictionary: dict[str, str], *, raw_unknown: bool = False) -> str:
    if value is None or value == "" or value == []:
        return "未提供"
    if isinstance(value, list):
        return "、".join(mapped(item, dictionary, raw_unknown=raw_unknown) for item in value)
    key = str(value)
    if key in dictionary:
        return dictionary[key]
    if isinstance(value, str) and value in dictionary.values():
        return value
    return plain(value) if raw_unknown else "未识别"


def display_ms(value: int) -> str:
    moment = (EPOCH + timedelta(milliseconds=value)).astimezone(TZ)
    text = moment.strftime("%Y-%m-%d %H:%M:%S")
    return text + (f".{moment.microsecond // 1000:03d}" if moment.microsecond else "")


def display_time(value: Any) -> str:
    if value is None or value == "":
        return "未提供"
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            milliseconds = int(value if abs(value) >= 100_000_000_000 else value * 1000)
            return display_ms(milliseconds)
        if isinstance(value, str) and re.fullmatch(r"-?\d+(?:\.\d+)?", value):
            return display_time(float(value))
        return display_ms(timestamp_ms(value, end=False))
    except (QueryError, ValueError, OverflowError):
        return "未识别"


def cell(value: Any) -> str:
    text = html.escape(plain(value), quote=False).replace("\\", "\\\\")
    for character in ("[", "]", "`", "*", "_"):
        text = text.replace(character, "\\" + character)
    return text.replace("|", "&#124;").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def threat_text(value: Any) -> str:
    text = plain(value)
    return re.sub(r"\s*(?:（字段\s*manage_sub_type_cn）|\(字段\s*manage_sub_type_cn\))\s*$", "", text)


def render_row(
    index: int, row: dict[str, Any], config: dict[str, Any], customer_name: str | None = None,
) -> str:
    values = {key: first_field(row, names) for key, names in config["row_fields"].items()}
    maps = config["maps"]
    columns = [index, plain(values["name"]), mapped(values["sync"], maps["sync"]),
               mapped(values["priority"], maps["priority"]), plain(values["host_ip"]),
               plain(values["tags"]), mapped(values["direction"], maps["direction"]),
               threat_text(values["threat"]), mapped(values["status"], maps["status"]),
               mapped(values["source"], maps["source"]), display_time(values["created"]),
               display_time(values["latest"])]
    if customer_name is not None:
        columns.insert(1, customer_name)
    return "| " + " | ".join(cell(value) for value in columns) + " |"


def customer_label(customer: dict[str, str]) -> str:
    return f"{customer['name']}（{customer['id']}）"


def filter_line(customers: str, body: dict[str, Any], config: dict[str, Any]) -> str:
    maps = config["maps"]
    parts = [f"客户={customers}",
             f"创建时间={display_ms(body['create_time'][0])}至{display_ms(body['create_time'][1])}（北京时间）"]
    for key, label, dictionary in (("event_status", "告警状态", maps["status"]),
                                   ("alarm_source", "告警来源", maps["source"]),
                                   ("service_status", "服务状态", maps["service"])):
        parts.append(f"{label}=" + (mapped(body[key], dictionary, raw_unknown=True) if body[key] else "全部"))
    if body["emergency_degree"] != "all":
        parts.append("告警优先级=" + mapped(body["emergency_degree"], maps["priority"]))
    if body["attack_direction"] != -1:
        parts.append("访问方向=" + mapped(body["attack_direction"], maps["direction"]))
    parts.append("排序=最近发生时间降序")
    return "筛选条件：" + "；".join(cell(part) for part in parts)


def table_header(columns: list[str]) -> list[str]:
    return ["| " + " | ".join(columns) + " |", "| " + " | ".join(["---"] * len(columns)) + " |"]


def render_result(customer: dict[str, str], body: dict[str, Any], pages: Collected,
                  config: dict[str, Any]) -> dict[str, Any]:
    line = filter_line(customer_label(customer), body, config)
    if not pages.complete:
        status = "结果不完整" if pages.rows else "查询失败"
        line += f"；{status}：{cell(pages.issue)}（已获取{len(pages.rows)}条）"
    table = table_header(COLUMNS)
    table.extend(render_row(index, row, config) for index, row in enumerate(pages.rows, 1))
    if not pages.rows:
        label = "无符合条件的告警" if pages.complete else "查询失败，不能判定为无告警"
        table.append("| — | " + label + " | " + " | ".join(["—"] * (len(COLUMNS) - 2)) + " |")
    result = {"status": "COMPLETED" if pages.complete else "INCOMPLETE", "complete": pages.complete,
            "customer": customer, "returned": len(pages.rows), "total": pages.total,
            "pages": pages.pages, "issue": pages.issue, "markdown": line + "\n\n" + "\n".join(table)}
    if not pages.complete:
        result["error"] = {"code": pages.issue_code or "QUERY_INCOMPLETE", "message": pages.issue,
                           "retryable": False}
    return result


def customer_alarms(
    customer: dict[str, str], body: dict[str, Any], post: Post, config: dict[str, Any],
) -> Collected:
    return collect_pages(post, config["alarm_path"], {**body, "company_id": [customer["id"]]}, config)


def query_many(
    requested: list[str], body: dict[str, Any], post: Post, config: dict[str, Any],
) -> dict[str, Any]:
    reports = []
    records = []
    seen_ids = set()
    for term in requested:
        try:
            selected = resolve_customer(term, post, config)
        except QueryError as exc:
            reports.append({"label": term, "status": "FAILED", "issue": exc.message, "code": exc.code})
            continue
        if selected["status"] == "NEEDS_INPUT":
            candidates = selected["candidates"]
            reports.append({"label": term, "status": "NEEDS_INPUT", "candidates": candidates,
                            "issue": "待确认客户：" + "、".join(map(customer_label, candidates))})
            continue
        customer = selected["customer"]
        if customer["id"] in seen_ids:
            continue
        seen_ids.add(customer["id"])
        pages = customer_alarms(customer, body, post, config)
        label = customer_label(customer)
        report = {"label": label, "customer": customer, "returned": len(pages.rows), "total": pages.total,
                  "status": "COMPLETED" if pages.complete else "INCOMPLETE"}
        if not pages.complete:
            report.update(issue=pages.issue, code=pages.issue_code)
        reports.append(report)
        records.extend((customer, row) for row in pages.rows)

    line = filter_line("、".join(report["label"] for report in reports), body, config)
    failed = [r for r in reports if r["status"] in ("FAILED", "INCOMPLETE")]
    pending = any(r["status"] == "NEEDS_INPUT" for r in reports)
    if failed:
        any_result = bool(records) or any(r["status"] == "COMPLETED" for r in reports)
        line += "；结果不完整" if any_result or pending else "；查询失败"
    for report in reports:
        if "issue" in report:
            line += f"；{cell(report['label'])}：{cell(report['issue'])}"
        elif not report["returned"]:
            line += f"；{cell(report['label'])}：0条"

    def latest_key(record):
        value = display_time(first_field(record[1], config["row_fields"]["latest"]))
        return value if value[0].isdigit() else ""

    records.sort(key=latest_key, reverse=True)
    columns = [COLUMNS[0], "客户名称", *COLUMNS[1:]]
    table = table_header(columns)
    name_counts = Counter(r["customer"]["name"] for r in reports if "customer" in r)
    for index, (customer, row) in enumerate(records, 1):
        name = customer_label(customer) if name_counts[customer["name"]] > 1 else customer["name"]
        table.append(render_row(index, row, config, name))
    if not records:
        message = "尚无可展示的告警记录" if failed or pending else "无符合条件的告警"
        table.append("| " + " | ".join(["—", "—", message, *(["—"] * (len(columns) - 3))]) + " |")
    status = "COMPLETED"
    if failed:
        status = "INCOMPLETE"
    elif pending:
        status = "NEEDS_INPUT"
    result = {"status": status, "complete": status == "COMPLETED", "customers": reports,
              "returned": len(records), "markdown": line + "\n\n" + "\n".join(table)}
    if failed:
        result["error"] = {"code": "QUERY_INCOMPLETE", "retryable": False,
                           "message": "；".join(f"{r['label']}：{r['issue']}" for r in failed)}
    return result


def query(payload: object, post: Post, config: dict[str, Any]) -> dict[str, Any]:
    customer_text, body = validate_input(payload, config)
    if isinstance(customer_text, list):
        return query_many(customer_text, body, post, config)
    selected = resolve_customer(customer_text, post, config)
    if selected["status"] != "RESOLVED":
        return selected
    customer = selected["customer"]
    pages = customer_alarms(customer, body, post, config)
    return render_result(customer, body, pages, config)


def main() -> int:
    client = None
    try:
        raw = sys.stdin.read(65537)
        if len(raw) > 65536:
            fail("INPUT_INVALID", "输入超过长度上限")
        payload = json.loads(raw)
        config = load_config()
        validate_input(payload, config)  # Reject invalid input before acquiring a session.
        base, headers = platform_connection(config, resolve_state_file())
        client = ApiClient(config, base, headers)
        result = query(payload, client, config)
        print(json.dumps(result, ensure_ascii=False))
        if "error" in result:
            print(json.dumps({"ok": False, "error": result["error"]}, ensure_ascii=False), file=sys.stderr)
            return 1
        return 0
    except QueryError as error:
        print(json.dumps(error.payload(), ensure_ascii=False), file=sys.stderr)
        return 1
    except (ValueError, OSError):
        error = {
            "code": "INPUT_OR_CONFIG_INVALID",
            "message": "输入JSON或技能配置不可读取",
            "retryable": False,
        }
        print(json.dumps({"ok": False, "error": error}, ensure_ascii=False), file=sys.stderr)
        return 1
    except Exception:
        error = {
            "code": "SKILL_EXECUTION_FAILED",
            "message": "技能执行异常，请检查运行依赖及接入配置",
            "retryable": False,
        }
        print(json.dumps({"ok": False, "error": error}, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        if client is not None:
            client.close()


if __name__ == "__main__":
    sys.exit(main())
