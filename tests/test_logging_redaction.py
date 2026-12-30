import json
import logging
import time
from datetime import datetime
from typing import Any

import pytest
from muad_logging import clear_log_context, configure_logging, set_log_context
from muad_logging.formatter import TextLogFormatter
from muad_logging.redaction import RedactionFilter, redact_text, redact_value


def _record(message: str, *, args: tuple[Any, ...] = ()) -> logging.LogRecord:
    return logging.LogRecord(
        name='test.redaction',
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=args,
        exc_info=None,
    )


def test_redact_text_masks_sensitive_keys():
    assert redact_text('api_key=SECRETVALUE') == 'api_key=***'
    assert redact_text('password: hunter2') == 'password: ***'
    assert redact_text('refresh_token = abc123') == 'refresh_token = ***'


@pytest.mark.unit
def test_redact_multiline_diagnostics_with_escaped_key_preserves_json_lines() -> None:
    nested = r'{"api\u005fkey":"private","input_tokens":321}'
    diagnostic = json.dumps({"diagnostic": nested}) + '\n{"ok": false}\n'
    safe = redact_text(diagnostic)
    first, last = safe.splitlines()
    assert json.loads(json.loads(first)["diagnostic"]) == {"api_key": "***", "input_tokens": 321}
    assert json.loads(last) == {"ok": False} and safe.endswith("\n")
    assert redact_text(safe) == safe


@pytest.mark.unit
def test_excessive_json_depth_cannot_expose_the_diagnostic_or_abort_the_run() -> None:
    raw = "[" * 10_000 + '{"api_key":"private"}' + "]" * 10_000
    assert redact_text(raw) == "***"


def test_redact_text_masks_auth_scheme_tokens():
    assert redact_text('Bearer SECRETVALUE') == 'Bearer ***'
    assert redact_text('Basic dXNlcjpwYXNz') == 'Basic ***'


def test_redact_text_does_not_leak_authorization_header_token():
    assert 'SECRETVALUE' not in redact_text('Authorization: Bearer SECRETVALUE')


def test_redact_value_masks_nested_structures():
    payload = {
        'access_token': 'abc',
        'nested': {'password': 'p', 'keep': 'visible'},
        'items': [{'cookie': 'c'}, 'Bearer SECRETVALUE'],
    }
    redacted = redact_value(payload)
    assert redacted['access_token'] == '***'
    assert redacted['nested'] == {'password': '***', 'keep': 'visible'}
    assert redacted['items'][0] == {'cookie': '***'}
    assert redacted['items'][1] == 'Bearer ***'


def test_redaction_filter_redacts_message():
    record = _record('password=%s', args=('hunter2',))
    assert RedactionFilter().filter(record) is True
    assert record.getMessage() == 'password=***'


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []
        self.addFilter(RedactionFilter())

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_extra_fields_reach_the_formatter_and_are_redacted():
    """`extra={...}` 是标准库唯一的附加字段通道 —— 输出与脱敏**必须同时**覆盖它。

    此前两条链路都只认 `record.fields`（全仓 **0 个调用方**），于是 14 处
    `extra={...}`（`schedule_id`/`run_id`/`memory_key`/`metric`…）的结构化字段**静默丢失**；
    更糟的是脱敏边界挂在一个没人用的通道上 —— 谁单独把 formatter 那半修好，未脱敏的
    `extra` 就直接落盘。这条用例同时钉住两半，正是为了避免这种"只修一半"。
    """
    handler = _CaptureHandler()
    logger = logging.getLogger('test.extra-fields')
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)  # root 默认 WARNING，不设这一级 info 根本走不到 handler
    logger.propagate = False
    try:
        logger.info('scheduler_tick', extra={'schedule_id': 'sch-1', 'api_key': 'SECRETVALUE'})
    finally:
        logger.handlers = []

    record = handler.records[0]
    assert record.api_key == '***', '敏感键名必须按**键名**脱敏，而不是只处理值'
    text = TextLogFormatter('svc').format(record)
    assert 'schedule_id=sch-1' in text
    assert 'api_key=***' in text
    assert 'SECRETVALUE' not in text


def test_formatter_reserved_keys_win_over_log_context():
    clear_log_context()
    try:
        set_log_context(level='HACKED', message='OVERRIDDEN', trace_id='t1')
        text = TextLogFormatter('svc').format(_record('hello'))
    finally:
        clear_log_context()
    assert '[INFO]' in text and 'hello' in text
    assert 'level=HACKED' not in text and 'message=OVERRIDDEN' not in text
    assert 'trace_id=t1' in text


def test_formatter_reserved_keys_win_over_extra_fields():
    """保留键不得被 `extra` 覆写 —— `extra` 挂在 record 属性上，跟保留键同名时优先级要明确。"""
    clear_log_context()
    record = _record('hello')
    record.level = 'X'
    record.message = 'Y'
    record.custom = 1
    text = TextLogFormatter('svc').format(record)
    assert '[INFO]' in text and 'hello' in text
    assert 'level=X' not in text and 'message=Y' not in text
    assert 'custom=1' in text


def test_configure_logging_rejects_invalid_level(tmp_path):
    with pytest.raises(ValueError):
        configure_logging('test-invalid-level', log_dir=tmp_path, level='NOT-A-LEVEL', console=False)


def test_configure_logging_redacts_secrets_in_log_file(tmp_path):
    service = 'test-redaction-e2e'
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    configure_logging(service, log_dir=tmp_path, console=False)
    try:
        logging.getLogger('test.redaction').info('Authorization: Bearer SECRETVALUE')
    finally:
        logging.shutdown()
        for handler in list(root.handlers):
            root.removeHandler(handler)

    day = datetime.now().astimezone().strftime('%Y-%m-%d')
    text = (tmp_path / service / f'{day}.log').read_text(encoding='utf-8')
    assert 'SECRETVALUE' not in text
    assert '***' in text


def test_configure_logging_writes_extra_fields_and_redacts_them(tmp_path):
    """端到端：`extra={...}` 必须**既落进日志文件、又不泄露敏感值**。

    这是整条链路（root handler + RedactionFilter + TextLogFormatter）的合并断言 ——
    上一版这两半各改各的，单看任何一半都是绿的，合起来却一条字段都写不出去。
    """
    service = 'test-extra-fields-file'
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    configure_logging(service, log_dir=tmp_path, console=False)
    try:
        logging.getLogger('test.redaction').info(
            'scheduler_tick', extra={'schedule_id': 'sch-1', 'api_key': 'SECRETVALUE'}
        )
    finally:
        logging.shutdown()
        for handler in list(root.handlers):
            root.removeHandler(handler)

    day = datetime.now().astimezone().strftime('%Y-%m-%d')
    text = (tmp_path / service / f'{day}.log').read_text(encoding='utf-8')
    assert 'SECRETVALUE' not in text
    line = text.strip().splitlines()[-1]
    assert 'schedule_id=sch-1' in line
    assert 'api_key=***' in line


def test_redact_text_masks_structured_quoted_credentials_and_pem() -> None:
    json_line = 'KeyError: "access_token":"DUMMY_A","display":"visible"'
    redacted = redact_text(json_line)
    assert "DUMMY_A" not in redacted
    assert '"access_token":"***"' in redacted
    assert "visible" in redacted

    quoted = redact_text("access_token='DUMMY_B' password=plain")
    assert "DUMMY_B" not in quoted and "plain" not in quoted

    pem = "before\n-----BEGIN PRIVATE KEY-----\nPEM_BODY_SECRET\n-----END PRIVATE KEY-----\nafter"
    redacted_pem = redact_text(pem)
    assert "PEM_BODY_SECRET" not in redacted_pem
    assert "before" in redacted_pem and "after" in redacted_pem


def test_redact_text_masks_every_cookie_pair_and_keeps_attributes() -> None:
    cookie = redact_text("Cookie: first=SECRET1; second=SECRET2; third=SECRET3")
    assert "SECRET1" not in cookie and "SECRET2" not in cookie and "SECRET3" not in cookie
    set_cookie = redact_text(
        "Set-Cookie: muad_chat_session=SECRET1; Path=/; HttpOnly; SameSite=strict"
    )
    assert "SECRET1" not in set_cookie
    assert "Path=/" in set_cookie and "HttpOnly" in set_cookie


def test_redact_value_keeps_diagnostic_token_counts_and_masks_credentials() -> None:
    redacted = redact_value(
        {
            "input_tokens": 3,
            "output_tokens": 4,
            "token_coverage": 1.0,
            "authToken": "AUTH_SECRET",
            "DBPassword": "DB_SECRET",
            "credentials": "CRED_SECRET",
        }
    )
    assert redacted == {
        "input_tokens": 3,
        "output_tokens": 4,
        "token_coverage": 1.0,
        "authToken": "***",
        "DBPassword": "***",
        "credentials": "***",
    }


def test_redact_text_masks_prefixed_cookie_and_truncated_json() -> None:
    prefixed = redact_text("request Cookie: first=SAFE_FIRST; second=COOKIE_SECOND")
    assert "SAFE_FIRST" not in prefixed and "COOKIE_SECOND" not in prefixed
    assert "request Cookie:" in prefixed

    truncated = redact_text('{"api_key":"CANARY')
    assert "CANARY" not in truncated


def test_redact_text_cookie_processing_is_linear() -> None:
    payload = "Cookie: " + "x" * 100_000
    started = time.monotonic()
    redacted = redact_text(payload)
    elapsed = time.monotonic() - started
    assert "x" in redacted or redacted.startswith("Cookie:")
    assert elapsed < 0.5, f"long cookie redaction took {elapsed:.3f}s"


def test_json_text_uses_structured_key_policy_even_when_truncated() -> None:
    for key in ("authToken", "DBPassword", "credentials", "x-api-key"):
        prefix = 'stderr: {"input_tokens":12,"nested":{"' + key + '":"CANARY'
        for suffix in ('"}}', "", chr(92)):
            result = redact_text(prefix + suffix)
            assert "CANARY" not in result
            assert '"input_tokens":12' in result
    assert "CANARY" not in redact_text('{"credentials":{"key":"CANARY"}}')

def test_redact_text_preserves_normal_fields_in_escaped_json() -> None:
    inner = '{"api_key": "CANARY", "name": "should-keep", "success": true}'
    text = json.dumps({"content": inner})
    redacted = redact_text(text)
    assert "CANARY" not in redacted
    outer = json.loads(redacted)
    inner_redacted = json.loads(outer["content"])
    assert inner_redacted == {
        "api_key": "***",
        "name": "should-keep",
        "success": True,
    }


def test_redact_text_masks_multiple_escaped_json_fields_and_keeps_structure() -> None:
    raw = '{\"api_key\": \"CANARY\", \"token\": \"SECOND\", \"name\": \"keep\", \"success\": false}'
    redacted = redact_text(raw)
    assert "CANARY" not in redacted and "SECOND" not in redacted
    assert redacted == (
        '{\"api_key\": \"***\", \"token\": \"***\", '
        '\"name\": \"keep\", \"success\": false}'
    )
    assert json.loads(redacted.replace("\\\"", "\"")) == {
        "api_key": "***",
        "token": "***",
        "name": "keep",
        "success": False,
    }


def test_redact_text_handles_nested_multiple_escape_levels_and_truncated_escaped_json() -> None:
    inner = '{"api_key": "CANARY", "name": "should-keep", "success": true}'
    once = json.dumps({"content": inner})
    twice = json.dumps({"outer": once})
    redacted = redact_text(twice)
    assert "CANARY" not in redacted
    assert "should-keep" in redacted and "success" in redacted
    assert json.loads(redacted)["outer"]

    truncated = json.dumps({"content": '{"api_key": "CANARY'})
    assert "CANARY" not in redact_text(truncated)
    assert "CANARY" not in redact_text('{"content": "{\\"api_key\\": \\"CANARY')


def test_redact_text_escaped_json_keeps_diagnostic_token_fields() -> None:
    raw = '{\"input_tokens\": 12, \"api_key\": \"CANARY\", \"history_budget_tokens\": 251904}'
    redacted = redact_text(raw)
    assert "CANARY" not in redacted
    assert '\"input_tokens\": 12' in redacted
    assert '\"history_budget_tokens\": 251904' in redacted

def test_redact_text_handles_structured_object_value_without_dropping_siblings() -> None:
    plain = '{"credentials":{"key":"CANARY"},"name":"keep","success":true}'
    plain_redacted = redact_text(plain)
    assert "CANARY" not in plain_redacted
    assert json.loads(plain_redacted) == {
        "credentials": "***",
        "name": "keep",
        "success": True,
    }

    inner = '{"credentials": {"key": "CANARY"}, "name": "keep", "success": true}'
    escaped = json.dumps({"content": inner})
    escaped_redacted = redact_text(escaped)
    assert "CANARY" not in escaped_redacted
    inner_redacted = json.loads(json.loads(escaped_redacted)["content"])
    assert inner_redacted == {
        "credentials": "***",
        "name": "keep",
        "success": True,
    }

@pytest.mark.parametrize(
    "value",
    [123, True, False, None, "CANARY\\", {"nested": "CANARY\\"}, ["CANARY\\"]],
)
def test_redact_text_keeps_nested_json_valid_for_special_sensitive_values(value: Any) -> None:
    inner = json.dumps({"api_key": value, "name": "keep", "success": True})
    expected = {"api_key": "***", "name": "keep", "success": True}

    plain_redacted = redact_text(inner)
    assert "CANARY" not in plain_redacted
    assert json.loads(plain_redacted) == expected

    outer_redacted = redact_text(json.dumps({"content": inner}))
    assert "CANARY" not in outer_redacted
    assert json.loads(json.loads(outer_redacted)["content"]) == expected

    raw_redacted = redact_text(inner.replace('"', '\\"'))
    assert "CANARY" not in raw_redacted
    assert json.loads(raw_redacted.replace('\\"', '"')) == expected


def test_redact_text_preserves_normal_trailing_backslash_field_in_nested_json() -> None:
    inner = json.dumps(
        {"api_key": "CANARY\\", "name": "keep\\", "success": True}
    )
    expected = {"api_key": "***", "name": "keep\\", "success": True}

    plain = redact_text(inner)
    assert "CANARY" not in plain
    assert json.loads(plain) == expected

    outer = redact_text(json.dumps({"content": inner}))
    assert "CANARY" not in outer
    assert json.loads(json.loads(outer)["content"]) == expected

@pytest.mark.parametrize(
    "text",
    [
        '{"city":"杭州","limit":5}',
        '{"city": "杭州", "limit": 5}',
        '[1,2]',
        '1.00',
        '1e3',
        '{"nested":{"values":[1,2],"enabled":true,"none":null}}',
        '{\"city\":\"杭州\",\"limit\":5}',
        '{\"city\": \"杭州\", \"limit\": 5}',
    ],
)
def test_redact_text_leaves_plain_json_exactly_unchanged(text: str) -> None:
    assert redact_text(text) == text

def test_redact_text_masks_all_duplicate_json_key_occurrences() -> None:
    for text in (
        '{"api_key":"TEST_CANARY","api_key":"***"}',
        '{"api_key":"TEST_CANARY","api_key":"***","name":"keep"}',
        '{"payload":{"api_key":"TEST_CANARY"},"payload":{"api_key":"***"},"name":"keep"}',
    ):
        redacted = redact_text(text)
        assert "TEST_CANARY" not in redacted
        json.loads(redacted)
    assert redact_text('{"a":1,"a":2}') == '{"a":1,"a":2}'

    inner = '{"api_key":"TEST_CANARY","api_key":"***","name":"keep"}'
    outer = redact_text(json.dumps({"content": inner}))
    assert "TEST_CANARY" not in outer
    inner_redacted = json.loads(json.loads(outer)["content"])
    assert inner_redacted["api_key"] == "***" and inner_redacted["name"] == "keep"

    raw_rescaped = redact_text(inner.replace('"', '\\"'))
    assert "TEST_CANARY" not in raw_rescaped
    assert json.loads(raw_rescaped.replace('\\"', '"'))["api_key"] == "***"

def test_redact_text_masks_duplicate_json_keys_with_unicode_escapes() -> None:
    for text in (
        '{"api_key":"TEST_CANARY","\\u0061pi_key":"***"}',
        '{"\\u0061pi_key":"TEST_CANARY","api_key":"***"}',
        '{"\\u0061pi_key":123,"api_key":"***"}',
        '{"\\u0061pi_key":"TEST_CANARY"}',
        '{"payload":{"\\u0061pi_key":"TEST_CANARY","api_key":"***"},"payload":{"\\u0061pi_key":"***"}}',
    ):
        redacted = redact_text(text)
        assert "TEST_CANARY" not in redacted
        json.loads(redacted)
    assert redact_text('{"\\u0063ity":"杭州","city":"上海"}') == '{"\\u0063ity":"杭州","city":"上海"}'

    inner = '{"api_key":"TEST_CANARY","\\u0061pi_key":"***"}'
    outer = redact_text(json.dumps({"content": inner}))
    assert "TEST_CANARY" not in outer
    assert "TEST_CANARY" not in json.loads(outer)["content"]
    raw = redact_text(inner.replace('"', '\\"'))
    assert "TEST_CANARY" not in raw
