"""Health 与能力探测。"""


def test_health_ok_when_data_dir_writable(client):  # noqa: ANN001
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    assert body["data_dir_writable"] is True
    # 未迁移时如实报告，不伪装 ready
    assert body["migrations"] in ("not_migrated", "ok", "empty")


def test_health_reports_migration_version_when_migrated(client, migrated_engine):  # noqa: ANN001
    r = client.get("/api/v1/health")
    assert r.json()["migrations"] == "0003"


def test_capabilities_degrade_without_calibre_or_models(client):  # noqa: ANN001
    body = client.get("/api/v1/capabilities").json()
    assert body["epub"] is True
    assert body["mobi"] is False
    assert body["llm"] is False
    assert body["embedding"] is False


def test_settings_never_echoes_secrets(client, monkeypatch):  # noqa: ANN001
    monkeypatch.setenv("MODEL_API_KEY", "sk-secret-should-not-appear")
    from app.config import get_settings

    get_settings.cache_clear()
    r = client.get("/api/v1/settings")
    assert "sk-secret-should-not-appear" not in r.text


def test_request_id_header_is_returned(client):  # noqa: ANN001
    r = client.get("/api/v1/meta")
    assert r.headers["x-request-id"].startswith("req_")


def test_error_envelope_shape(client):  # noqa: ANN001
    r = client.get("/api/v1/does-not-exist")
    body = r.json()
    assert r.status_code == 404
    assert set(body["error"]) == {"code", "message", "request_id", "details"}
    assert "Traceback" not in r.text
