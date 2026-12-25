"""M21 设置 API 与本地覆盖文件（DEVELOPMENT_SPEC 14.2、18.1，v1.20，D128–D130）。

覆盖：GET/PUT 形状、数据发送模式推导、部分更新与省略/空串/null 语义、
非法输入 422、Calibre 路径热生效与回退、重启后持久化、文件权限 0600、
密钥不泄漏（响应/日志/导出/trace）、导出 settings 白名单不变。
"""

from __future__ import annotations

import json
import os
import stat

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings, write_settings_overrides
from app.domain.harness import ModelResponse
from app.harness.model_gateway import FakeModelGateway
from app.harness.run_manager import get_run_manager
from tests.integration.test_events_and_runs import _anchor_for
from tests.integration.test_import_api import ENGLISH, _import_ready


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001, ARG001
    manager = get_run_manager()
    manager.set_gateway_factory(None)
    yield client
    manager.set_gateway_factory(None)


def _put(api: TestClient, body: dict):  # noqa: ANN001
    return api.put("/api/v1/settings", json=body)


def _fake_executable(tmp_path):  # noqa: ANN001
    script = tmp_path / "ebook-convert"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    return script


# ---------------------------------------------------------------------------
# GET 形状与数据发送模式
# ---------------------------------------------------------------------------


def test_get_settings_shape_and_not_configured_mode(api: TestClient):  # noqa: ANN001
    body = api.get("/api/v1/settings").json()
    assert set(body) == {
        "app_host",
        "app_port",
        "app_data_dir",
        "app_log_level",
        "calibre_configured",
        "calibre_converter_path",
        "model_provider",
        "model_name",
        "model_base_url",
        "model_api_key_configured",
        "embedding_provider",
        "embedding_model",
        "embedding_base_url",
        "embedding_api_key_configured",
        "embedding_dim",
        "embedding_batch_size",
        "agent_max_steps",
        "agent_max_tool_failures",
        "retrieval_limit",
        "retrieval_rrf_k",
        "study_graph_enabled",
        "data_sending_mode",
        "data_sending",
    }
    assert body["data_sending_mode"] == "local_only"
    assert body["data_sending"] == {
        "book_parsing": "local",
        "index_storage": "local",
        "llm": "not_configured",
        "embedding": "not_configured",
        "memory_and_export": "local",
    }
    assert body["model_api_key_configured"] is False
    assert body["embedding_api_key_configured"] is False


def test_data_sending_mode_local_and_cloud(api: TestClient):  # noqa: ANN001
    updated = _put(
        api,
        {
            "model_provider": "openai",
            "model_name": "local-model",
            "model_base_url": "http://127.0.0.1:11434/v1",
            "embedding_provider": "openai",
            "embedding_model": "local-embed",
            "embedding_base_url": "http://localhost:11434/v1",
        },
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["data_sending"]["llm"] == "local"
    assert body["data_sending"]["embedding"] == "local"
    assert body["data_sending_mode"] == "local_only"

    cloud = _put(api, {"embedding_base_url": "https://api.openai.com/v1"})
    assert cloud.status_code == 200, cloud.text
    body = cloud.json()
    assert body["data_sending"]["llm"] == "local"
    assert body["data_sending"]["embedding"] == "cloud"
    assert body["data_sending_mode"] == "cloud_enabled"

    # base_url 留空时使用各 Provider 默认云端端点 → cloud
    blank = _put(
        api,
        {
            "model_base_url": "",
            "embedding_base_url": "",
            "embedding_model": "",
            "embedding_provider": "",
            "model_name": "",
            "model_provider": "",
        },
    )
    body = blank.json()
    assert body["data_sending"]["llm"] == "not_configured"
    assert body["data_sending"]["embedding"] == "not_configured"
    assert body["data_sending_mode"] == "local_only"


# ---------------------------------------------------------------------------
# PUT 语义
# ---------------------------------------------------------------------------


def test_put_partial_update_and_reset_semantics(api: TestClient, monkeypatch):  # noqa: ANN001
    monkeypatch.setenv("MODEL_NAME", "env-model")
    get_settings.cache_clear()

    body = _put(api, {"model_name": "page-model"}).json()
    assert body["model_name"] == "page-model"

    # 省略的字段不变
    body = _put(api, {"embedding_dim": 768}).json()
    assert body["model_name"] == "page-model"
    assert body["embedding_dim"] == 768

    # null = 删除本地覆盖，回退环境变量
    body = _put(api, {"model_name": None}).json()
    assert body["model_name"] == "env-model"

    # 空串 = 显式覆盖为空
    body = _put(api, {"model_name": ""}).json()
    assert body["model_name"] is None

    overrides = json.loads(get_settings().settings_overrides_path.read_text(encoding="utf-8"))
    assert overrides["model_name"] == ""
    assert overrides["embedding_dim"] == 768
    monkeypatch.delenv("MODEL_NAME")
    get_settings.cache_clear()


def test_put_invalid_fields_return_422(api: TestClient):  # noqa: ANN001
    unknown = _put(api, {"not_a_setting": 1})
    assert unknown.status_code == 422
    assert unknown.json()["error"]["code"] == "INVALID_ARGUMENTS"

    bad_provider = _put(api, {"model_provider": "mystery"})
    assert bad_provider.status_code == 422
    assert bad_provider.json()["error"]["code"] == "INVALID_ARGUMENTS"

    bad_dim = _put(api, {"embedding_dim": 0})
    assert bad_dim.status_code == 422
    assert bad_dim.json()["error"]["code"] == "INVALID_ARGUMENTS"

    # 未通过校验的请求不写覆盖文件
    assert not get_settings().settings_overrides_path.exists()


def test_put_calibre_path_takes_effect_and_reverts(api: TestClient, tmp_path, monkeypatch):  # noqa: ANN001
    monkeypatch.setenv("CALIBRE_CONVERTER_PATH", "")
    get_settings.cache_clear()
    assert api.get("/api/v1/capabilities").json()["mobi"] is False

    script = _fake_executable(tmp_path)
    body = _put(api, {"calibre_converter_path": str(script)}).json()
    assert body["calibre_converter_path"] == str(script)
    assert body["calibre_configured"] is True
    caps = api.get("/api/v1/capabilities").json()
    assert caps["mobi"] is True
    assert caps["calibre_path_configured"] is True
    # ImportService 持有的 settings 同步更新
    from app.services.imports import get_import_service

    assert get_import_service()._settings.calibre_converter_path == str(script)

    # 空串覆盖为空 → mobi 不可用
    body = _put(api, {"calibre_converter_path": ""}).json()
    assert body["calibre_converter_path"] == ""
    assert api.get("/api/v1/capabilities").json()["mobi"] is False

    # null 删除覆盖 → 回退环境变量
    monkeypatch.setenv("CALIBRE_CONVERTER_PATH", str(script))
    get_settings.cache_clear()
    body = _put(api, {"calibre_converter_path": None}).json()
    assert body["calibre_converter_path"] == str(script)
    assert api.get("/api/v1/capabilities").json()["mobi"] is True


def test_put_model_and_embedding_take_effect(api: TestClient):  # noqa: ANN001
    body = _put(
        api,
        {
            "model_provider": "openai",
            "model_name": "page-model",
            "model_api_key": "sk-page-test-secret-123456",
            "embedding_provider": "openai",
            "embedding_model": "page-embed",
            "embedding_api_key": "sk-embed-test-secret-123456",
            "embedding_dim": 1536,
        },
    ).json()
    assert body["model_api_key_configured"] is True
    assert body["embedding_api_key_configured"] is True
    caps = api.get("/api/v1/capabilities").json()
    assert caps["llm"] is True
    assert caps["embedding"] is True
    assert get_run_manager().available() is True
    assert get_run_manager().settings.model_name == "page-model"


def test_put_secrets_are_never_echoed_or_logged(api: TestClient, monkeypatch):  # noqa: ANN001
    secret = "sk-m21-secret-should-not-leak-987654th"

    from app.logging import configure_logging, reset_logging_for_tests

    configure_logging(get_settings(), console=False)
    try:
        response = _put(api, {"model_provider": "openai", "model_name": "m", "model_api_key": secret})
        assert response.status_code == 200, response.text
        assert secret not in response.text
        assert secret not in api.get("/api/v1/settings").text
        body = api.get("/api/v1/settings").json()
        assert body["model_api_key_configured"] is True

        exported = api.get("/api/v1/export").text
        assert secret not in exported
        assert set(api.get("/api/v1/export").json()["settings"]) == {
            "model_provider",
            "model_name",
            "embedding_provider",
            "embedding_model",
            "embedding_dim",
            "retrieval_limit",
            "retrieval_rrf_k",
        }

        log_path = get_settings().logs_dir / "app.jsonl"
        if log_path.exists():
            assert secret not in log_path.read_text(encoding="utf-8")

        # 写日志时新密钥同样脱敏
        import logging as std_logging

        std_logging.getLogger("m21.secret.check").info("API key is %s", secret)
        assert secret not in log_path.read_text(encoding="utf-8")

        # Trace 不泄漏
        document_id = _import_ready(api, ENGLISH)["document_id"]
        anchor = _anchor_for(document_id)
        session = api.post(
            "/api/v1/study/sessions",
            json={
                "anchor": anchor.model_dump(mode="json"),
                "scope": {"document_ids": [document_id]},
                "mode": "locate",
            },
        ).json()
        get_run_manager().set_gateway_factory(
            lambda: FakeModelGateway(
                responses=[
                    ModelResponse(
                        assistant_message={"role": "assistant", "content": "草稿"},
                        finish_reason="stop",
                    )
                ]
            )
        )
        created = api.post(
            "/api/v1/study/runs",
            json={
                "session_id": session["id"],
                "query": "测试",
                "mode": "locate",
                "anchor": anchor.model_dump(mode="json"),
                "scope": {"document_ids": [document_id]},
            },
        ).json()
        import time

        deadline = time.time() + 5
        while time.time() < deadline:
            view = api.get(f"/api/v1/study/runs/{created['run_id']}").json()
            if view["status"] in {"completed", "failed", "cancelled"}:
                break
            time.sleep(0.02)
        assert secret not in api.get(f"/api/v1/study/runs/{created['run_id']}/trace").text
    finally:
        reset_logging_for_tests()
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 持久化与重启
# ---------------------------------------------------------------------------


def test_overrides_file_permissions_and_restart_persistence(api: TestClient):  # noqa: ANN001
    body = _put(api, {"model_name": "persisted-model", "embedding_dim": 512}).json()
    assert body["model_name"] == "persisted-model"

    path = get_settings().settings_overrides_path
    assert path.is_file()
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600, oct(mode)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert set(stored) == {"model_name", "embedding_dim"}

    # 模拟重启：清缓存后重新读取
    get_settings.cache_clear()
    restarted = get_settings()
    assert restarted.model_name == "persisted-model"
    assert restarted.embedding_dim == 512


def test_corrupt_or_unknown_override_file_is_ignored(api: TestClient):  # noqa: ANN001
    path = get_settings().settings_overrides_path
    path.write_text("{not json", encoding="utf-8")
    get_settings.cache_clear()
    assert get_settings().model_name == ""

    # 未知键与非法值：整个覆盖文件被忽略（不部分应用）
    path.write_text(
        json.dumps({"model_name": "ok-model", "unknown_key": 1, "embedding_dim": 0}),
        encoding="utf-8",
    )
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.model_name == ""
    assert settings.embedding_dim != 0  # 非法覆盖被整体忽略，回退默认/环境值

    write_settings_overrides(path, {"model_name": "ok-model"})
    get_settings.cache_clear()
    assert get_settings().model_name == "ok-model"
    path.unlink()
    get_settings.cache_clear()
