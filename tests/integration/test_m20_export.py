"""M20 导出：JSON／Markdown、非敏感设置、AI/用户分层与脚本（v1.19，D122–D123）。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, get_settings
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001, ARG001
    return client


def _first_block(api: TestClient, document_id: str) -> dict:
    toc = api.get(f"/api/v1/documents/{document_id}/toc").json()
    node = toc["nodes"][0]
    while node.get("section_id") is None:
        node = node["children"][0]
    section_id = node["section_id"]
    blocks = api.get(
        f"/api/v1/documents/{document_id}/sections/{section_id}/blocks?limit=1"
    ).json()
    return blocks["items"][0]


def _seed(api: TestClient) -> dict:
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = api.get(f"/api/v1/documents/{document_id}").json()["work_id"]
    block = _first_block(api, document_id)
    span = api.post(
        "/api/v1/spans",
        json={"block_id": block["id"], "start": 0, "end": min(8, len(block["text"]))},
    ).json()

    concept = api.post(
        "/api/v1/memories",
        json={
            "memory_type": "concept_card",
            "payload": {
                "concept_name": "洞穴",
                "work_id": work_id,
                "ai_summary": "AI 摘要：洞穴比喻",
                "learner_paraphrase": "我的复述：从影到光",
                "open_questions": ["洞穴与太阳的关系？"],
            },
            "scope_work_id": work_id,
        },
    )
    assert concept.status_code == 201, concept.text

    user_note = api.post(
        "/api/v1/notes",
        json={
            "document_id": document_id,
            "block_id": block["id"],
            "note_type": "annotation",
            "origin": "user",
            "body_md": "用户笔记正文",
        },
    )
    assert user_note.status_code == 201, user_note.text
    ai_note = api.post(
        "/api/v1/notes",
        json={
            "document_id": document_id,
            "block_id": block["id"],
            "note_type": "ai_summary",
            "origin": "ai",
            "body_md": "AI 笔记正文",
            "source_run_id": "run_x",
            "source_span_ids": [span["span_id"]],
        },
    )
    assert ai_note.status_code == 201, ai_note.text
    return {"document_id": document_id, "work_id": work_id}


def test_json_export_includes_non_sensitive_settings_and_layers(api: TestClient):  # noqa: ANN001
    _seed(api)
    exported = api.get("/api/v1/export").json()
    assert exported["schema_version"] == "1"
    settings = exported["settings"]
    assert set(settings) == {
        "model_provider",
        "model_name",
        "embedding_provider",
        "embedding_model",
        "embedding_dim",
        "retrieval_limit",
        "retrieval_rrf_k",
    }
    dumped = json.dumps(exported, ensure_ascii=False)
    for forbidden in ("source_path", "api_key", "file_hash", "app_data_dir", "calibre_converter_path"):
        assert forbidden not in dumped
    memory = next(row for row in exported["memories"] if row["memory_type"] == "concept_card")
    assert memory["ai_summary"] == "AI 摘要：洞穴比喻"
    assert memory["learner_paraphrase"] == "我的复述：从影到光"


def test_markdown_export_is_versioned_and_layered(api: TestClient):  # noqa: ANN001
    _seed(api)
    response = api.get("/api/v1/export", params={"format": "markdown"})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/markdown")
    body = response.text
    assert "schema_version: 1" in body
    assert "exported_at:" in body
    assert "## 概念" in body
    assert "## 记忆" in body
    assert "## 笔记" in body
    assert "## 非敏感设置" in body
    assert "**AI 摘要**" in body and "AI 摘要：洞穴比喻" in body
    assert "**我的复述**" in body and "我的复述：从影到光" in body
    assert "### AI 生成的笔记" in body
    assert "### 用户笔记" in body
    assert "AI 笔记正文" in body and "用户笔记正文" in body
    assert "## 记忆提案（历史）" not in body
    for forbidden in ("source_path", "api_key", "file_hash"):
        assert forbidden not in body


def test_markdown_export_with_history_includes_proposals(api: TestClient):  # noqa: ANN001
    _seed(api)
    default = api.get("/api/v1/export", params={"format": "markdown"}).text
    history = api.get(
        "/api/v1/export", params={"format": "markdown", "include_history": "true"}
    ).text
    assert "## 记忆提案（历史）" not in default
    assert "## 记忆提案（历史）" in history
    assert "include_history: true" in history


def test_invalid_export_format_is_422(api: TestClient):  # noqa: ANN001
    response = api.get("/api/v1/export", params={"format": "pdf"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_ARGUMENTS"
    assert response.json()["error"]["details"]["reason"] == "invalid_format"


def test_export_settings_never_contains_secrets(monkeypatch, api: TestClient):  # noqa: ANN001
    monkeypatch.setenv("MODEL_API_KEY", "sk-secret-model")
    monkeypatch.setenv("EMBEDDING_API_KEY", "sk-secret-embedding")
    get_settings.cache_clear()
    exported = api.get("/api/v1/export").json()
    dumped = json.dumps(exported, ensure_ascii=False)
    assert "sk-secret-model" not in dumped
    assert "sk-secret-embedding" not in dumped
    assert "api_key" not in dumped


def test_export_script_writes_markdown_file(migrated_engine, tmp_path, capsys):  # noqa: ANN001, ARG001
    from scripts import export_data

    output = tmp_path / "out" / "export.md"
    code = export_data.main(["--format", "markdown", "--output", str(output)])
    assert code == 0
    body = output.read_text(encoding="utf-8")
    assert "schema_version: 1" in body
    assert "## 非敏感设置" in body
    assert "api_key" not in body
    assert "exported schema_version=1" in capsys.readouterr().err

    code = export_data.main([])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == "1"
    assert "settings" in payload
