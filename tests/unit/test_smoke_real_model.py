"""N1.1 真实模型冒烟脚本的离线单测（不访问网络）。

覆盖：
- `_load_env_file`：只读 KEY=VALUE、忽略注释/空行、不打印值；
- `_redact`：密钥不出现在输出；
- `_parse_sse`：帧解析（event/id/data）；
- `_usage_from_events`：只累加 `model.completed` 的 usage；
- `_case_plan`：从黄金 Case 读取 query/anchor/mode，未知 ID 显式失败；
- `main --dry-run`：配置缺失返回 2，配置齐全返回 0 且不调用模型。
"""

from __future__ import annotations

import json

import pytest

from scripts import smoke_real_model as smoke


def test_load_env_file_parses_key_values(tmp_path):
    path = tmp_path / ".env.local"
    path.write_text(
        "# comment\n\nMODEL_PROVIDER=openai\nMODEL_NAME= m1 \nMODEL_API_KEY='ark-x'\n",
        encoding="utf-8",
    )
    values = smoke._load_env_file(path)
    assert values == {
        "MODEL_PROVIDER": "openai",
        "MODEL_NAME": "m1",
        "MODEL_API_KEY": "ark-x",
    }


def test_redact_removes_secret_from_text():
    text = "Authorization: Bearer ark-super-secret-key-123456"
    out = smoke._redact(text, ["ark-super-secret-key-123456"])
    assert "ark-super-secret-key-123456" not in out
    assert "[REDACTED]" in out


def test_parse_sse_reads_event_id_data():
    text = (
        "id: 0\nevent: run.started\ndata: {\"sequence\": 0}\n\n"
        "id: 1\nevent: run.completed\ndata: {\"sequence\": 1}\n\n"
    )
    frames = smoke._parse_sse(text)
    assert [frame["id"] for frame in frames] == ["0", "1"]
    assert frames[0]["event"] == "run.started"
    assert json.loads(frames[1]["data"])["sequence"] == 1


def test_usage_from_events_only_counts_model_completed():
    events = [
        {"event_type": "model.completed", "payload": {"usage": {"input_tokens": 10, "output_tokens": 2}}},
        {"event_type": "model.completed", "payload": {"usage": {"input_tokens": 5, "total_tokens": 7}}},
        {"event_type": "tool.finished", "payload": {"usage": {"input_tokens": 999}}},
    ]
    assert smoke._usage_from_events(events) == {
        "input_tokens": 15,
        "output_tokens": 2,
        "total_tokens": 7,
    }


def test_case_plan_reads_golden_cases_and_rejects_unknown():
    plans = smoke._case_plan(["locate_001"])
    assert plans[0]["id"] == "locate_001"
    assert plans[0]["mode"] == "locate"
    assert plans[0]["anchor_block_id"]
    assert plans[0]["expected_span_ids"]
    with pytest.raises(SystemExit):
        smoke._case_plan(["nope_999"])


def test_dry_run_without_model_config_returns_2(monkeypatch, tmp_path):
    for key in ("MODEL_PROVIDER", "MODEL_NAME", "MODEL_API_KEY", "MODEL_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    assert smoke.main(["--dry-run"]) == 2


def test_dry_run_with_config_returns_0_and_redacts_key(monkeypatch, tmp_path, capsys):
    env_file = tmp_path / ".env.local"
    secret = "ark-dry-run-secret-1234567890"
    env_file.write_text(
        f"MODEL_PROVIDER=openai\nMODEL_NAME=m1\nMODEL_API_KEY={secret}\n"
        "MODEL_BASE_URL=https://example.test/v1\n",
        encoding="utf-8",
    )
    for key in ("MODEL_PROVIDER", "MODEL_NAME", "MODEL_API_KEY", "MODEL_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    code = smoke.main(["--env-file", str(env_file), "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0
    assert secret not in out
    assert "m1" in out
    assert "api_key_configured" in out
