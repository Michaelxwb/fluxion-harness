import re
from pathlib import Path

import pytest
import yaml
from muad_api import AppError, ErrorCode, paginate
from muad_api.catalog import MessageCatalog

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / 'config/api-messages.yaml'
SOURCE_ROOTS = (ROOT / 'apps', ROOT / 'packages')
SOURCE_EXCLUDES = {'node_modules', '.venv', '__pycache__'}
APP_ERROR_LITERAL = re.compile(r'AppError\s*\(\s*["\'](?P<code>[A-Z][A-Z0-9_]*)["\']')
ERROR_CODE_MEMBER = re.compile(r'ErrorCode\.(?P<name>[A-Z][A-Z0-9_]*)')


def _source_files() -> list[Path]:
    return [
        path
        for root in SOURCE_ROOTS
        for path in root.rglob('*.py')
        if not SOURCE_EXCLUDES.intersection(path.parts)
    ]


def _used_source_codes() -> tuple[set[str], set[str]]:
    literals: set[str] = set()
    members: set[str] = set()
    for path in _source_files():
        text = path.read_text(encoding='utf-8')
        literals.update(match.group('code') for match in APP_ERROR_LITERAL.finditer(text))
        members.update(match.group('name') for match in ERROR_CODE_MEMBER.finditer(text))
    return literals, members


def _catalog() -> MessageCatalog:
    return MessageCatalog(CATALOG_PATH)


def _write_catalog(tmp_path: Path, body: str) -> Path:
    path = tmp_path / 'api-messages.yaml'
    path.write_text(body, encoding='utf-8')
    return path


def test_catalog_codes_match_error_code_enum_bidirectionally():
    catalog = _catalog()
    assert catalog.codes() - {'0'} == {code.value for code in ErrorCode}
    assert '0' in catalog.codes()
    assert catalog.has('RUN_BUSY')
    assert catalog.has('SKILL_PACKAGE_INVALID')
    assert not catalog.has('DOES_NOT_EXIST')


def test_source_error_codes_are_registered():
    catalog = _catalog()
    literals, members = _used_source_codes()
    unknown_members = members - set(ErrorCode.__members__)
    assert not unknown_members, f'unknown ErrorCode members used in source: {sorted(unknown_members)}'
    used = literals | {str(ErrorCode[name]) for name in members}
    assert 'COMMON_INTERNAL_ERROR' in used
    missing = used - catalog.codes()
    assert not missing, f'error codes used in source but absent from catalog: {sorted(missing)}'


def test_every_catalog_code_has_non_empty_messages():
    catalog = _catalog()
    for code in catalog.codes():
        spec = catalog.spec(code)
        assert 100 <= spec.http_status <= 599
        for locale in ('zh-CN', 'en-US'):
            assert spec.messages[locale].strip()
    assert catalog.has('COMMON_INTERNAL_ERROR')


def test_catalog_rejects_invalid_http_status(tmp_path):
    path = _write_catalog(
        tmp_path,
        'codes:\n'
        '  COMMON_INTERNAL_ERROR:\n'
        '    http_status: 42\n'
        '    messages:\n'
        '      zh-CN: 系统内部错误\n'
        '      en-US: Internal server error\n',
    )
    with pytest.raises(ValueError):
        MessageCatalog(path)


def test_catalog_rejects_missing_locale(tmp_path):
    path = _write_catalog(
        tmp_path,
        'codes:\n'
        '  COMMON_INTERNAL_ERROR:\n'
        '    http_status: 500\n'
        '    messages:\n'
        '      zh-CN: 系统内部错误\n',
    )
    with pytest.raises(ValueError):
        MessageCatalog(path)


def test_catalog_requires_internal_error_fallback(tmp_path):
    path = _write_catalog(
        tmp_path,
        'codes:\n'
        '  COMMON_BAD_REQUEST:\n'
        '    http_status: 400\n'
        '    messages:\n'
        '      zh-CN: 请求参数错误\n'
        '      en-US: Bad request\n',
    )
    with pytest.raises(ValueError):
        MessageCatalog(path)


def test_paginate_returns_default_page_shape():
    result = paginate(items=[1, 2, 3], total=3)
    assert result == {'items': [1, 2, 3], 'page': 1, 'page_size': 20, 'total': 3}


def test_paginate_rejects_page_zero():
    with pytest.raises(AppError) as exc_info:
        paginate(items=[], page=0, total=0)
    assert exc_info.value.code == ErrorCode.COMMON_VALIDATION_ERROR


def test_paginate_rejects_page_size_above_maximum():
    with pytest.raises(AppError) as exc_info:
        paginate(items=[], page_size=101, total=0)
    assert exc_info.value.code == ErrorCode.COMMON_VALIDATION_ERROR


APP_ERROR_WITH_ARGS = re.compile(
    r"AppError\(\s*(?:ErrorCode\.)?[\"']?(?P<code>[A-Z][A-Z0-9_]*)[\"']?\s*,\s*message_args\s*=\s*\{(?P<args>[^}]*)\}",
    re.S,
)
ARG_KEY = re.compile(r"[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']\s*:")
PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def test_message_args_keys_exist_in_catalog_templates():
    """调用点传的 message_args 键必须在目录模板里有对应占位符。

    否则该参数会被静默丢弃（`str.format` 忽略多余关键字），用户看到的是通用文案 ——
    这正是 model/user/platform 的"冲突"类错误码一度无法显示冲突对象的原因。
    """
    catalog = _catalog()
    problems: list[str] = []

    for path in _source_files():
        text = path.read_text(encoding="utf-8")
        for match in APP_ERROR_WITH_ARGS.finditer(text):
            code = match.group("code")
            if code not in catalog.codes():
                problems.append(f"{path.name}: 未登记 code {code}")
                continue
            supplied = set(ARG_KEY.findall(match.group("args")))
            spec = catalog.spec(code)
            for locale, template in spec.messages.items():
                available = set(PLACEHOLDER.findall(template))
                missing = supplied - available
                if missing:
                    problems.append(
                        f"{path.name}: {code} 的 message_args {sorted(missing)} 在 {locale} 模板里没有占位符"
                    )

    assert problems == [], "message_args 与目录模板不匹配：\n" + "\n".join(sorted(set(problems)))


def test_runner_terminal_codes_are_registered() -> None:
    """Runner 终态码必须能被网关按目录渲染：缺一条就会退化成「内部错误」（真实事故）。"""
    catalog = _catalog()
    for code in ("RUN_BUDGET_EXCEEDED", "RUN_DEADLINE_EXCEEDED", "VERIFICATION_EXHAUSTED"):
        assert catalog.has(code), f"{code} 必须在消息目录里"


def test_build_response_renders_message_args_without_leaking_to_data():
    """message_args 只用于渲染 msg，绝不下发到 wire（`data` 保持原样、封套 6 字段不变）。"""
    from muad_api.response import build_response

    catalog = _catalog()
    body = build_response(
        catalog,
        code="ATTACHMENT_COUNT_EXCEEDED",
        message_args={"limit": 5},
    )
    assert "{limit}" not in body.msg
    assert body.msg == catalog.message("ATTACHMENT_COUNT_EXCEEDED", "zh-CN", {"limit": 5})
    assert body.data is None
    assert set(body.model_dump(mode="json")) == {
        "code", "msg", "data", "trace_id", "request_id", "timestamp",
    }


def test_build_response_passes_through_rendered_message():
    """转发场景：上游已渲染好的文案（rendered_message）原样作为 msg，不再用 code 重渲染。

    这是 im-gateway 转发 runtime 错误时避免 `{limit}` 占位符泄漏的关键路径。
    """
    from muad_api.response import build_response

    catalog = _catalog()
    body = build_response(
        catalog,
        code="ATTACHMENT_COUNT_EXCEEDED",
        rendered_message="一次最多接收 5 个附件，请分批重新发送；本次未处理",
    )
    assert body.msg == "一次最多接收 5 个附件，请分批重新发送；本次未处理"
    assert "{limit}" not in body.msg
    assert body.data is None


def test_reply_window_handoff_copy_includes_instructions_in_both_languages():
    raw = yaml.safe_load(CATALOG_PATH.read_text(encoding="utf-8")) or {}
    text = raw["activity_messages"]["fixed"]["reply_window_handoff"]

    assert "请勿重复发起新对话" in text["zh-CN"]
    assert "do not start another conversation" in text["en-US"]
    assert all("/stop" in text[locale] for locale in ("zh-CN", "en-US"))


def test_run_busy_im_activity_copy_explains_unhandled_message():
    """RUN_BUSY 的 IM 专用文案必须说明：上一轮未结束、新消息未处理、后续内容可能无关。"""
    raw = yaml.safe_load(CATALOG_PATH.read_text(encoding="utf-8")) or {}
    fixed = raw["activity_messages"]["fixed"]
    text = fixed["run_busy_new_message"]

    assert text["zh-CN"].strip()
    assert text["en-US"].strip()
    assert "上一条" in text["zh-CN"]
    assert "暂未处理" in text["zh-CN"]
    assert "无关" in text["zh-CN"]
    assert "/stop" in text["zh-CN"]
    assert "Previous" in text["en-US"]
    assert "isn't handled" in text["en-US"]
    assert "/stop" in text["en-US"]
