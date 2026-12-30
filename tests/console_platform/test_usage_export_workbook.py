import io

import pytest
from muad_api import AppError
from muad_console_platform.application.usage_export import RUN_FIELDS, export_window, make_usage_workbook
from openpyxl import load_workbook

pytestmark = pytest.mark.no_datastore


@pytest.mark.parametrize(
    ("start", "end", "hours"),
    [
        ("2026-12-23", "2026-12-29", 168),
        ("2026-12-28", "2026-12-28", 24),
        ("2026-12-28T16:00:00", "2026-12-28T17:00:00", 1),
        ("2026-12-28T08:00:00Z", "2026-12-28T09:00:00Z", 1),
    ],
)
def test_usage_export_window(start: str, end: str, hours: int) -> None:
    since, until = export_window(start, end, "Asia/Shanghai")
    assert until.timestamp() - since.timestamp() == hours * 3600
    assert since.isoformat().endswith("+08:00")


def test_usage_export_rejects_invalid_window() -> None:
    with pytest.raises(AppError):
        export_window("2026-12-29", "2026-12-23", "Asia/Shanghai")


def test_workbook_preserves_unknown_cache_and_large_integer_counts() -> None:
    since, until = export_window("2026-12-28", "2026-12-28", "Asia/Shanghai")
    row = dict.fromkeys(RUN_FIELDS)
    row.update(run_id="run-1", create_time=since, user_name="=1+2", inputs=10_000_000_000,
               outputs=3, known_total=10_000_000_003, missing_input=0, missing_output=0)
    book = load_workbook(io.BytesIO(make_usage_workbook([row], since, until, "Asia/Shanghai")))
    assert book.sheetnames == ["用量汇总", "按日统计", "运行明细"]
    summary = dict(list(book["用量汇总"].values)[1:])
    assert summary["总 Token"] == 10_000_000_003
    assert summary["缓存读取 Token"] is None
    detail = book["运行明细"]
    assert detail["F2"].value == "=1+2"
    assert detail["F2"].data_type == "s"
    assert detail.freeze_panes == "A2"
    assert detail.auto_filter.ref == "A1:Q2"
    book.close()


def test_workbook_exports_the_user_message_with_run_and_trace_ids() -> None:
    since, until = export_window("2026-12-28", "2026-12-28", "Asia/Shanghai")
    message = '=1+2\n请查询这周的告警，导出汇总'
    base = dict.fromkeys(RUN_FIELDS) | {"create_time": since}
    rows = [
        base | {"run_id": "run-1", "trace_id": "trace-1", "user_message": message},
        base | {"run_id": "run-2", "trace_id": "trace-2"},
    ]
    book = load_workbook(io.BytesIO(make_usage_workbook(rows, since, until, "Asia/Shanghai")))
    detail = book["运行明细"]
    cells = list(detail.values)
    assert cells[0][:3] == ("Run ID", "Trace ID", "用户消息")
    assert cells[1][:3] == ("run-1", "trace-1", message)
    assert detail["C2"].data_type == "s"
    assert cells[2][:3] == ("run-2", "trace-2", None)
    book.close()


def test_workbook_normalizes_text_to_excel_limits() -> None:
    since, until = export_window("2026-12-28", "2026-12-28", "Asia/Shanghai")
    row = dict.fromkeys(RUN_FIELDS) | {
        "create_time": since,
        "user_message": "第一行\x01\n" + "😀" * 20000,
        "known_total": 10**16 + 123,
    }
    book = load_workbook(io.BytesIO(make_usage_workbook([row], since, until, "Asia/Shanghai")))
    detail = book["运行明细"]
    exported = detail["C2"].value
    assert exported.startswith("第一行�\n") and exported.endswith("…")
    assert len(exported.encode("utf-16-le")) <= 32767 * 2
    assert detail["O2"].value == str(10**16 + 123)
    book.close()
