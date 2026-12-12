"""结构化日志与密钥脱敏（DEVELOPMENT_SPEC 第 16.1–16.2 节）。"""

import json
import logging
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.logging import (
    JsonFormatter,
    configure_logging,
    redact,
    reset_logging_for_tests,
    reset_request_id,
    reset_run_id,
    set_request_id,
    set_run_id,
)
from app.repository import db as repo_db


@pytest.fixture(autouse=True)
def _clean_logging():
    reset_logging_for_tests()
    yield
    reset_logging_for_tests()


def _read_lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_redact_removes_configured_secret_and_generic_patterns():
    secret = "sk-live-abcdef123456"
    text = f"key={secret} bearer=Bearer abcdefghijklmnop api_key: supersecretvalue"
    out = redact(text, secrets=[secret])
    assert secret not in out
    assert "abcdefghijklmnop" not in out
    assert "supersecretvalue" not in out
    assert out.count("[REDACTED]") >= 3


def test_json_formatter_includes_context_and_extra(tmp_path):
    settings = Settings(app_data_dir=tmp_path, model_api_key="sk-configured-123456", app_log_level="INFO")
    configure_logging(settings, console=False)
    token = set_request_id("req_log_test")
    run_token = set_run_id("run_log_test")
    try:
        logging.getLogger("app.test").warning(
            "anthropic api key sk-configured-123456", extra={"tool": "search_exact"}
        )
    finally:
        reset_request_id(token)
        reset_run_id(run_token)

    lines = _read_lines(tmp_path / "logs" / "app.jsonl")
    entry = lines[-1]
    assert entry["level"] == "WARNING"
    assert entry["message"] == "anthropic api key [REDACTED]"
    assert entry["request_id"] == "req_log_test"
    assert entry["run_id"] == "run_log_test"
    assert entry["extra"]["tool"] == "search_exact"


def test_json_formatter_redacts_secret_in_exception(tmp_path):
    settings = Settings(app_data_dir=tmp_path, model_api_key="sk-exc-secret-999", app_log_level="INFO")
    configure_logging(settings, console=False)
    formatter = JsonFormatter(secrets=["sk-exc-secret-999"])
    try:
        raise RuntimeError("provider rejected key sk-exc-secret-999")
    except RuntimeError:
        record = logging.LogRecord(
            "app.test", logging.ERROR, __file__, 1, "boom", None, sys.exc_info()
        )
        payload = json.loads(formatter.format(record))
    assert "sk-exc-secret-999" not in payload["exception"]
    # 堆栈里 raise 行与末行都会出现密钥，两处都必须脱敏
    assert payload["exception"].count("[REDACTED]") >= 1


def test_json_formatter_redacts_secret_in_nested_extra(tmp_path):
    settings = Settings(app_data_dir=tmp_path, model_api_key="sk-nested-abcdef", app_log_level="INFO")
    configure_logging(settings, console=False)
    formatter = JsonFormatter()
    record = logging.LogRecord(
        "app.test", logging.INFO, __file__, 1, "tool result", None, None,
    )
    record.tool = {"name": "read_span", "headers": {"authorization": "Bearer sk-nested-abcdef"}}
    payload = json.loads(formatter.format(record))
    assert payload["extra"]["tool"]["headers"]["authorization"] == "Bearer [REDACTED]"


def test_json_formatter_redacts_secret_containing_json_escapes(tmp_path):
    """密钥含引号时，若先 json.dumps 再替换就匹配不到；必须序列化前脱敏。"""
    secret = 'sk-"quoted"-value'
    settings = Settings(app_data_dir=tmp_path, model_api_key=secret, app_log_level="INFO")
    configure_logging(settings, console=False)
    formatter = JsonFormatter(secrets=[secret])
    record = logging.LogRecord("app.test", logging.INFO, __file__, 1, f"k={secret}", None, None)
    raw = formatter.format(record)
    assert "quoted" not in raw
    assert "[REDACTED]" in raw


def test_requests_write_jsonl_and_unhandled_error_is_logged(tmp_data_dir, monkeypatch):
    from app.api import health as health_api

    def _explode() -> str:
        raise RuntimeError("provider key sk-generic-abcdef12 failed")

    monkeypatch.setattr(health_api, "_migration_status", _explode)
    from app.main import create_app

    app = create_app()

    with TestClient(app, raise_server_exceptions=False) as client:
        ok = client.get("/api/v1/meta")
        assert ok.status_code == 200
        assert ok.headers["x-request-id"].startswith("req_")

        crashed = client.get("/api/v1/health", headers={"x-request-id": "req_crash_test"})
        assert crashed.status_code == 500
        assert crashed.json()["error"]["code"] == "INTERNAL_ERROR"

    lines = _read_lines(tmp_data_dir / "logs" / "app.jsonl")
    errors = [line for line in lines if line["level"] == "ERROR"]
    assert errors, f"未处理异常必须写入日志；实际日志: {lines[-5:]}"
    assert any("unhandled exception" in line["message"] for line in errors)
    # 未处理异常的分支必须保留 request_id，才能从日志回溯到具体请求
    assert any(line.get("request_id") == "req_crash_test" for line in errors)
    assert all("sk-generic-abcdef12" not in json.dumps(line) for line in lines)


def test_api_never_exposes_secrets(tmp_data_dir, monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY", "sk-api-exposure-test-123")
    get_settings.cache_clear()
    repo_db.reset_engine()
    from app.main import create_app

    with TestClient(create_app()) as client:
        body = client.get("/api/v1/settings").text
    assert "sk-api-exposure-test-123" not in body
    get_settings.cache_clear()
    repo_db.reset_engine()
