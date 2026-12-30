import io
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from muad_api import AppError
from muad_api.error_codes import ErrorCode
from openpyxl import Workbook  # type: ignore[import-untyped]
from openpyxl.cell import Cell, WriteOnlyCell  # type: ignore[import-untyped]
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE  # type: ignore[import-untyped]
from openpyxl.styles import Alignment, Font, PatternFill  # type: ignore[import-untyped]
from openpyxl.utils import get_column_letter  # type: ignore[import-untyped]
from openpyxl.worksheet._write_only import WriteOnlyWorksheet  # type: ignore[import-untyped]

from .usage_summary import MAX_DENSE_CALENDAR_DAYS, accumulate

ROW_LIMIT = 20000
METRICS = ("requests", "inputs", "cached", "covered", "outputs", "known_total",
           "missing_input", "missing_output")
RUN_FIELDS = ("run_id", "trace_id", "user_message", "create_time", "user_id", "user_name", "agent_id",
              "agent_name", "status", "channel_type", *METRICS[1:])
LABELS = dict(zip(
    ("date", *RUN_FIELDS[:10], *METRICS),
    ("日期", "Run ID", "Trace ID", "用户消息", "运行时间", "用户 ID", "用户名",
     "Agent ID", "Agent 名称", "状态", "来源", "请求次数", "总输入 Token",
     "缓存读取 Token", "已上报缓存字段的输入 Token", "输出 Token", "总 Token",
     "缺输入记录数", "缺输出记录数"),
    strict=True,
))
MAX_EXCEL_TEXT_BYTES = 32767 * 2
HEADER_FILL = PatternFill("solid", fgColor="1F4E78")
HEADER_FONT = Font(color="FFFFFF", bold=True)
MESSAGE_ALIGNMENT = Alignment(wrap_text=True, vertical="top")


def _boundary(raw: str, zone: ZoneInfo, *, end: bool) -> datetime:
    if len(raw) == 10:
        day = date.fromisoformat(raw)
        return datetime.combine(day + timedelta(days=end), time.min, zone)
    value = datetime.fromisoformat(raw)
    return value.replace(tzinfo=zone) if value.tzinfo is None else value.astimezone(zone)


def export_window(start: str, end: str, timezone: str) -> tuple[datetime, datetime]:
    try:
        zone = ZoneInfo(timezone)
        since = _boundary(start, zone, end=False)
        until = _boundary(end, zone, end=True)
        if since.timestamp() >= until.timestamp():
            raise ValueError("end must be after start")
    except (ValueError, OverflowError, ZoneInfoNotFoundError) as exc:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR) from exc
    return since, until


def _cell(sheet: WriteOnlyWorksheet, value: object, *, wrap: bool = False) -> Cell:
    if value is not None and (not isinstance(value, int) or abs(value) >= 10**15):
        text = ILLEGAL_CHARACTERS_RE.sub("�", str(value))
        encoded = text.encode("utf-16-le")
        if len(encoded) > MAX_EXCEL_TEXT_BYTES:
            text = encoded[:MAX_EXCEL_TEXT_BYTES - 2].decode("utf-16-le", errors="ignore") + "…"
        cell = WriteOnlyCell(sheet, text)
        cell.data_type = "s"
    else:
        cell = WriteOnlyCell(sheet, value)
        if value is not None:
            cell.number_format = "#,##0"
    if wrap:
        cell.alignment = MESSAGE_ALIGNMENT
    return cell


def _table(
    book: Workbook, title: str, labels: Sequence[str], widths: Sequence[int],
    rows: Iterable[Sequence[object]], *, wrap_column: int | None = None,
) -> None:
    sheet = book.create_sheet(title)
    sheet.freeze_panes = "A2"
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    headings = [_cell(sheet, label) for label in labels]
    for heading in headings:
        heading.fill = HEADER_FILL
        heading.font = HEADER_FONT
    sheet.append(headings)
    row_count = 1
    for row in rows:
        sheet.append([_cell(sheet, value, wrap=index == wrap_column) for index, value in enumerate(row)])
        row_count += 1
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(labels))}{row_count}"


def _summarize_usage(
    rows: list[dict[str, object]], since: datetime, until: datetime, timezone: str,
) -> tuple[dict[str, object], list[dict[str, object]], list[dict[str, object]]]:
    totals: dict[str, object] = dict.fromkeys(METRICS, None)
    totals["requests"] = 0
    first_day = since.date()
    final_day = until.date() - timedelta(days=until.time() == time.min)
    day_count = (final_day - first_day).days + 1
    sparse = day_count > MAX_DENSE_CALENDAR_DAYS
    days = [] if sparse else [
        (first_day + timedelta(days=index)).isoformat() for index in range(day_count)
    ]
    day_totals: dict[str, dict[str, object]] = {
        day: {"date": day, "requests": 0} for day in days
    }
    zone = ZoneInfo(timezone)
    details: list[dict[str, object]] = []
    for row in rows:
        created = row["create_time"]
        assert isinstance(created, datetime)
        local = created.astimezone(zone)
        day = local.date().isoformat()
        metrics = {field: row.get(field) for field in METRICS}
        metrics["requests"] = 1
        if metrics["inputs"] is None and metrics["outputs"] is None:
            metrics["known_total"] = None
        accumulate(totals, metrics)
        accumulate(day_totals.setdefault(day, {"date": day}), metrics)
        details.append({field: row[field] for field in RUN_FIELDS})
        details[-1]["create_time"] = local.isoformat()
    return totals, [day_totals[day] for day in sorted(day_totals)], details


def make_usage_workbook(
    rows: list[dict[str, object]], since: datetime, until: datetime, timezone: str,
) -> bytes:
    totals, daily, details = _summarize_usage(rows, since, until, timezone)
    book = Workbook(write_only=True)
    summary_rows = [
        ("开始时间（含）", since.isoformat(sep=" ")),
        ("结束时间（不含）", until.isoformat(sep=" ")),
        ("时区", timezone),
        *((LABELS[field], totals[field]) for field in METRICS),
    ]
    _table(book, "用量汇总", ("指标", "值"), (32, 32), summary_rows)
    daily_fields = ("date", *METRICS)
    _table(
        book, "按日统计", [LABELS[field] for field in daily_fields], (15, 14, 17, 18, 32, 17, 17, 16, 16),
        ([day.get(field) for field in daily_fields] for day in daily),
    )
    _table(
        book, "运行明细", [LABELS[field] for field in RUN_FIELDS],
        (39, 39, 72, 31, 39, 21, 39, 22, 17, 16, 17, 18, 32, 17, 17, 16, 16),
        ([detail[field] for field in RUN_FIELDS] for detail in details), wrap_column=2,
    )
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()
