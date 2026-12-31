"""N1.2 真实 Embedding 冒烟脚本的离线单测（不访问网络）。

覆盖：
- `_apply_env_file`（scripts.reindex）：只写 EMBEDDING_*、已有环境变量优先、缺失文件退出码 2；
- `_check_semantic_probe`：目标排名、整 Block 命中、单书范围断言；
- `_check_hybrid_probe`：RRF 双路排名断言；
- `_check_dim_mismatch` / `_check_service_unavailable`：用桩 httpx 客户端验证请求与断言；
- `main --dry-run`：配置缺失返回 2，配置齐全返回 0 且不调用 Embedding。
"""

from __future__ import annotations

import pytest

from scripts import reindex as reindex_script
from scripts import smoke_real_embedding as smoke

EMBEDDING_KEYS = (
    "EMBEDDING_PROVIDER",
    "EMBEDDING_MODEL",
    "EMBEDDING_API_KEY",
    "EMBEDDING_BASE_URL",
    "EMBEDDING_DIM",
    "EMBEDDING_BATCH_SIZE",
)


@pytest.fixture(autouse=True)
def _clear_embedding_env(monkeypatch):  # noqa: ANN001
    for key in EMBEDDING_KEYS:
        monkeypatch.delenv(key, raising=False)
    yield
    for key in EMBEDDING_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_reindex_apply_env_file_only_sets_embedding_keys(monkeypatch, tmp_path):
    path = tmp_path / ".env.embed.local"
    path.write_text(
        "# comment\nEMBEDDING_PROVIDER=ollama\nEMBEDDING_MODEL=bge-m3\n"
        "EMBEDDING_DIM=1024\nMODEL_NAME=should-not-be-read\n",
        encoding="utf-8",
    )
    reindex_script._apply_env_file(path)
    import os

    assert os.environ["EMBEDDING_PROVIDER"] == "ollama"
    assert os.environ["EMBEDDING_MODEL"] == "bge-m3"
    assert os.environ["EMBEDDING_DIM"] == "1024"
    assert "MODEL_NAME" not in os.environ


def test_reindex_apply_env_file_keeps_existing_env(monkeypatch, tmp_path):
    monkeypatch.setenv("EMBEDDING_MODEL", "env-model")
    path = tmp_path / ".env.embed.local"
    path.write_text("EMBEDDING_MODEL=file-model\n", encoding="utf-8")
    reindex_script._apply_env_file(path)
    import os

    assert os.environ["EMBEDDING_MODEL"] == "env-model"


def test_reindex_main_missing_env_file_returns_2(tmp_path):
    assert reindex_script.main(["--env-file", str(tmp_path / "nope")]) == 2


def _semantic_body(items: list[dict]) -> dict:
    return {"mode": "semantic", "items": items}


def _hit(block_id: str, rank: int, document_id: str = "doc_a", text: str = "abc") -> dict:
    return {
        "block_id": block_id,
        "document_id": document_id,
        "semantic_rank": rank,
        "exact_rank": None,
        "combined_score": 0.5,
        "match_start": 0,
        "match_end": len(text),
        "exact_text": text,
        "span_id": None,
    }


def test_check_semantic_probe_rank_and_whole_block():
    probe = {"id": "p", "query": "q", "target_block_id": "b1", "max_rank": 2}
    result = {"status": 200, "elapsed_ms": 1.0, "body": _semantic_body([_hit("b0", 1), _hit("b1", 2)])}
    check = smoke._check_semantic_probe(result, probe, "doc_a")
    assert check["rank_ok"] is True
    assert check["whole_block_ok"] is True
    assert check["scope_ok"] is True

    missing = {"status": 200, "elapsed_ms": 1.0, "body": _semantic_body([_hit("b0", 1)])}
    check = smoke._check_semantic_probe(missing, probe, "doc_a")
    assert check["rank_ok"] is False


def test_check_semantic_probe_rejects_cross_document():
    probe = {"id": "p", "query": "q", "target_block_id": "b1", "max_rank": 2}
    result = {
        "status": 200,
        "elapsed_ms": 1.0,
        "body": _semantic_body([_hit("b1", 1, document_id="doc_other")]),
    }
    check = smoke._check_semantic_probe(result, probe, "doc_a")
    assert check["scope_ok"] is False


def test_check_semantic_probe_rejects_partial_interval():
    probe = {"id": "p", "query": "q", "target_block_id": "b1", "max_rank": 2}
    hit = _hit("b1", 1)
    hit["match_end"] = 1
    result = {"status": 200, "elapsed_ms": 1.0, "body": _semantic_body([hit])}
    check = smoke._check_semantic_probe(result, probe, "doc_a")
    assert check["whole_block_ok"] is False


def test_check_hybrid_probe_requires_both_ranks():
    probe = {"query": "q", "target_block_id": "b1"}
    hit = _hit("b1", 1)
    hit["exact_rank"] = 2
    body = {"mode": "hybrid", "items": [hit]}
    result = {"status": 200, "elapsed_ms": 1.0, "body": body}
    check = smoke._check_hybrid_probe(result, probe, "doc_a")
    assert check["both_ranks_ok"] is True

    hit["exact_rank"] = None
    check = smoke._check_hybrid_probe(result, probe, "doc_a")
    assert check["both_ranks_ok"] is False


class _StubResponse:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body

    def json(self) -> dict:
        return self._body


class _StubHttp:
    """记录 PUT 并返回预设 GET/POST 响应的小桩。"""

    def __init__(self, responses: dict[tuple[str, str], list[_StubResponse]]):
        self.responses = {key: list(value) for key, value in responses.items()}
        self.calls: list[tuple[str, str]] = []

    def put(self, path: str, json: dict | None = None):  # noqa: ANN001, A002
        self.calls.append(("PUT", path))
        return _StubResponse(200, {})

    def post(self, path: str, json: dict | None = None):  # noqa: ANN001, A002
        self.calls.append(("POST", path))
        return self.responses[(path, "post")].pop(0)

    def get(self, path: str):  # noqa: ANN001
        return self.responses[(path, "get")].pop(0)


def test_check_dim_mismatch_asserts_index_not_ready_and_degrade():
    http = _StubHttp(
        {
            ("/api/v1/search/semantic", "post"): [
                _StubResponse(409, {"error": {"code": "INDEX_NOT_READY"}})
            ],
            ("/api/v1/search/hybrid", "post"): [
                _StubResponse(
                    200,
                    {"mode": "exact", "degraded_reason": "semantic_index_not_ready", "items": []},
                )
            ],
        }
    )
    result = smoke._check_dim_mismatch(http, "doc_a", 1025)
    assert result["semantic_ok"] is True
    assert result["hybrid_ok"] is True
    # PUT 设错维度 → semantic → hybrid → PUT 恢复原维度（null）
    assert http.calls == [
        ("PUT", "/api/v1/settings"),
        ("POST", "/api/v1/search/semantic"),
        ("POST", "/api/v1/search/hybrid"),
        ("PUT", "/api/v1/settings"),
    ]


def test_check_service_unavailable_asserts_degrade():
    http = _StubHttp(
        {
            ("/api/v1/settings", "get"): [_StubResponse(200, {"embedding_base_url": ""})],
            ("/api/v1/search/semantic", "post"): [
                _StubResponse(
                    200,
                    {
                        "mode": "exact",
                        "degraded_reason": "embedding_unavailable",
                        "notes": ["Embedding 服务调用失败，已降级为精确检索；未使用语义召回。"],
                    },
                )
            ],
            ("/api/v1/search/hybrid", "post"): [
                _StubResponse(
                    200,
                    {"mode": "exact", "degraded_reason": "embedding_unavailable", "items": []},
                )
            ],
        }
    )
    result = smoke._check_service_unavailable(http, "doc_a")
    assert result["semantic_ok"] is True
    assert result["hybrid_ok"] is True


def test_dry_run_without_embedding_config_returns_2(capsys):
    assert smoke.main(["--dry-run"]) == 2


def test_dry_run_with_config_returns_0_and_redacts_key(tmp_path, capsys):
    env_file = tmp_path / ".env.embed.local"
    secret = "sk-embed-dry-run-secret-1234567890"
    env_file.write_text(
        f"EMBEDDING_PROVIDER=ollama\nEMBEDDING_MODEL=bge-m3\nEMBEDDING_API_KEY={secret}\n"
        "EMBEDDING_BASE_URL=http://127.0.0.1:11434/v1\nEMBEDDING_DIM=1024\n",
        encoding="utf-8",
    )
    code = smoke.main(["--env-file", str(env_file), "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0
    assert secret not in out
    assert "bge-m3" in out
    assert "api_key_configured" in out


def test_dry_run_rejects_non_integer_dim(tmp_path):
    env_file = tmp_path / ".env.embed.local"
    env_file.write_text(
        "EMBEDDING_PROVIDER=ollama\nEMBEDDING_MODEL=bge-m3\nEMBEDDING_DIM=abc\n",
        encoding="utf-8",
    )
    assert smoke.main(["--env-file", str(env_file), "--dry-run"]) == 2
