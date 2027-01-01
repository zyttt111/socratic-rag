"""N1.5 真实评测报告与第三本书（康德）测试（离线，不访问网络）。

覆盖：
- 第三本 Fixture `kant_prolegomena` 注册与 Case 集：≥50 条、三本书均有 Case、全部有参考答案；
- 期望 Span 定向解析（`resolve_span_coords`）与快速 digest 与 `span_id_for` 等价；
- `evidence_recall` 同 Block 坐标重叠口径；`citation_integrity` 逐条校验（长 Span 也可校验）；
- `attribution`：坏 Case 归因的确定性规则；
- `run_all(model_mode="fake")` 报告新增 `bad_cases` / `runtime` / 评审工作表，`--cases` 过滤；
- `apply_env_files`：只读白名单键、已有环境变量优先、不输出值；
- `RunOutcome.validated` 序列化；System C 未校验 draft 归因。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from evals.attribution import collect_bad_cases, summarize_bad_cases
from evals.metrics import (
    RunOutcome,
    citation_integrity,
    evaluate_outcome,
    evidence_recall,
)
from evals.schema import (
    FIXTURE_FILES,
    available_fixture_books,
    fixture_available,
    load_cases,
    load_fixture_document,
    resolve_span_coords,
    validate_case_set,
    verify_case_against_fixtures,
)

FIXTURE_BOOKS = ("plato_republic", "zhuangzi_inner_chapters", "kant_prolegomena")
KANT_AVAILABLE = fixture_available("kant_prolegomena")
requires_kant = pytest.mark.skipif(
    not KANT_AVAILABLE,
    reason="第三本康德 EPUB 受版权保护、不入库；本地自备 tests/fixtures/kant_prolegomena_excerpt.epub 后运行",
)


def _case(case_id: str):
    return next(case for case in load_cases() if case.id == case_id)


def _fixtures():
    return {book: load_fixture_document(book) for book in available_fixture_books()}


# ---------------------------------------------------------------------------
# 第三本书与 Case 集
# ---------------------------------------------------------------------------


def test_third_fixture_is_registered():
    assert "kant_prolegomena" in FIXTURE_FILES
    assert FIXTURE_FILES["kant_prolegomena"].endswith(".epub")


def test_golden_set_has_at_least_50_cases_and_covers_three_books():
    cases = load_cases()
    assert len(cases) >= 50
    books = {case.fixture_book for case in cases}
    assert books == set(FIXTURE_BOOKS)
    assert len({case.id for case in cases}) == len(cases)
    # 全部 Case 都有人工参考答案（judge 的 answer_correctness 才可计算）
    assert [case.id for case in cases if not case.reference_answer] == []
    # 康德 Case 覆盖多个类别
    kant_categories = {case.category for case in cases if case.fixture_book == "kant_prolegomena"}
    assert {"locate", "definition", "close_read", "context", "no_evidence", "compare", "discussion"} <= kant_categories


def test_golden_set_validates_against_available_fixtures():
    cases = load_cases()
    assert validate_case_set(cases, fixtures=_fixtures()) == []


@requires_kant
def test_golden_set_validates_against_all_three_fixtures():
    cases = load_cases()
    fixtures = {book: load_fixture_document(book) for book in FIXTURE_BOOKS}
    assert validate_case_set(cases, fixtures=fixtures) == []


def test_fast_span_digest_matches_span_id_for():
    from app.services.evidence import span_id_for
    from evals.schema import _span_id_fast

    fixture = load_fixture_document("plato_republic")
    block = next(iter(fixture.blocks.values()))
    role = str(getattr(block.source_role, "value", block.source_role))
    for start in range(0, min(len(block.text), 10)):
        for end in range(start + 1, min(len(block.text), start + 12) + 1):
            assert _span_id_fast(block.id, start, end, role) == span_id_for(
                block.id, start, end, role
            )


def test_resolve_span_coords_finds_expected_spans_only():
    cases = load_cases()
    fixture = load_fixture_document("plato_republic")
    all_expected = {
        span_id
        for case in cases
        for span_id in case.expected.acceptable_span_ids
    }
    found = resolve_span_coords(fixture, all_expected)
    # 解析到的 Span 都是 plato Fixture 中真实存在的；至少覆盖 locate_001 的期望 Span
    assert found
    assert set(_case("locate_001").expected.acceptable_span_ids) <= set(found)
    assert set(found) <= all_expected
    for span_id, (block, start, end) in found.items():
        from app.services.evidence import span_id_for

        role = str(getattr(block.source_role, "value", block.source_role))
        assert span_id_for(block.id, start, end, role) == span_id
        assert 0 <= start < end <= len(block.text)


@requires_kant
def test_verify_case_with_precomputed_span_resolution_matches():
    cases = [c for c in load_cases() if c.fixture_book == "kant_prolegomena"]
    fixtures = {"kant_prolegomena": load_fixture_document("kant_prolegomena")}
    all_ids = {s for c in cases for s in c.expected.acceptable_span_ids}
    resolution = {"kant_prolegomena": resolve_span_coords(fixtures["kant_prolegomena"], all_ids)}
    for case in cases:
        assert verify_case_against_fixtures(case, fixtures, span_resolution=resolution) == []


def test_verify_case_rejects_span_in_wrong_section():
    case = _case("locate_001").model_copy(deep=True)
    # 取另一个 Section 的 Span 放进 required_section_ids 之外的 Case
    other = _case("locate_004").expected.acceptable_span_ids[0]
    case.expected.acceptable_span_ids = [other]
    problems = verify_case_against_fixtures(case, fixtures=_fixtures())
    assert any("Section 不在 required_section_ids" in p for p in problems)


# ---------------------------------------------------------------------------
# 指标口径
# ---------------------------------------------------------------------------


def test_evidence_recall_counts_same_block_coordinate_overlap():
    case = _case("locate_001")
    expected = case.expected.acceptable_span_ids[0]
    span_coords = {expected: ("blk_a", 10, 30)}
    # 引用了黄金 Span 的子区间（同一 Block 坐标重叠）
    child = "span_child_000000000000"
    span_coords[child] = ("blk_a", 15, 25)
    outcome = RunOutcome(
        runner="full_system",
        case_id=case.id,
        status="ok",
        cited_span_ids=[child],
    )
    metric = evidence_recall(outcome, case, span_coords=span_coords)
    assert metric["status"] == "ok"
    assert metric["value"] == 1.0
    assert "坐标重叠" in metric["note"]

    # 不同 Block 不重叠 → 0
    other = "span_other_000000000000"
    span_coords[other] = ("blk_b", 15, 25)
    miss = RunOutcome(runner="full_system", case_id=case.id, status="ok", cited_span_ids=[other])
    assert evidence_recall(miss, case, span_coords=span_coords)["value"] == 0.0
    # 无 span_coords 时保持旧口径（精确 span_id 命中）
    assert evidence_recall(outcome, case)["value"] == 0.0
    exact = RunOutcome(
        runner="full_system", case_id=case.id, status="ok", cited_span_ids=[expected]
    )
    assert evidence_recall(exact, case, span_coords=span_coords)["value"] == 1.0


def test_citation_integrity_with_verifier_handles_long_spans():
    from app.services.evidence import span_id_for

    text = "".join(chr(0x4E00 + i) for i in range(200))  # 每字符不同，避免 find 命中错误位置
    block_id = "blk_long"
    role = "primary_text"
    start, end = 10, 180  # 170 字，超过旧 ≤64 字子串枚举上限
    span_id = span_id_for(block_id, start, end, role)
    exact = text[start:end]
    good = RunOutcome(
        runner="full_system",
        case_id="locate_001",
        status="ok",
        citations=[{"span_id": span_id, "exact_text": exact, "block_id": block_id}],
    )

    def verify(citation):
        if citation["block_id"] != block_id:
            return False
        index = text.find(citation["exact_text"])
        if index < 0:
            return False
        return span_id_for(block_id, index, index + len(citation["exact_text"]), role) == citation["span_id"]

    assert citation_integrity(good, citation_verifier=verify)["value"] == 1.0
    tampered = RunOutcome(
        runner="full_system",
        case_id="locate_001",
        status="ok",
        citations=[{"span_id": span_id, "exact_text": exact[:-1] + "y", "block_id": block_id}],
    )
    assert citation_integrity(tampered, citation_verifier=verify)["value"] == 0.0
    # 旧口径（≤64 字子串映射）对长 Span 找不到 → 不命中
    assert citation_integrity(good, fixture_texts_by_span={})["value"] == 0.0


# ---------------------------------------------------------------------------
# 坏 Case 归因
# ---------------------------------------------------------------------------


def _summary(outcome: dict, metrics: dict) -> dict:
    return {
        "run_status": "completed",
        "outcomes": [outcome],
        "per_case": [{"case_id": outcome["case_id"], "category": "locate", "metrics": metrics}],
    }


def test_attribution_runner_error_and_unvalidated_draft():
    case = _case("locate_001")
    bad = collect_bad_cases(
        {case.id: case},
        {"full_system": _summary({"case_id": case.id, "runner": "full_system", "status": "error", "error": "TIMEOUT"}, {})},
    )
    assert bad[0]["reasons"] == ["runner_error"]

    draft = collect_bad_cases(
        {case.id: case},
        {
            "full_system": _summary(
                {
                    "case_id": case.id,
                    "runner": "full_system",
                    "status": "ok",
                    "answer_status": "answered",
                    "validated": False,
                    "citations": [],
                },
                {},
            )
        },
    )
    assert "unvalidated_draft" in draft[0]["reasons"]


def test_attribution_missed_and_over_abstention():
    no_ev = _case("no_evidence_001")
    missed = collect_bad_cases(
        {no_ev.id: no_ev},
        {
            "full_system": _summary(
                {
                    "case_id": no_ev.id,
                    "runner": "full_system",
                    "status": "ok",
                    "answer_status": "answered",
                    "validated": True,
                },
                {},
            )
        },
    )
    assert "missed_abstention" in missed[0]["reasons"]

    locate = _case("locate_001")
    over = collect_bad_cases(
        {locate.id: locate},
        {
            "full_system": _summary(
                {
                    "case_id": locate.id,
                    "runner": "full_system",
                    "status": "ok",
                    "answer_status": "insufficient_evidence",
                    "validated": True,
                },
                {},
            )
        },
    )
    assert "over_abstention" in over[0]["reasons"]


def test_attribution_metric_failures_and_summary():
    case = _case("locate_001")
    bad = collect_bad_cases(
        {case.id: case},
        {
            "full_system": _summary(
                {
                    "case_id": case.id,
                    "runner": "full_system",
                    "status": "ok",
                    "answer_status": "answered",
                    "validated": True,
                },
                {
                    "evidence_recall": {"status": "ok", "value": 0.0},
                    "citation_integrity": {"status": "ok", "value": 0.5},
                    "faithfulness": {"status": "ok", "value": 0.3},
                },
            )
        },
    )
    reasons = bad[0]["reasons"]
    assert "evidence_not_recalled" in reasons
    assert "citation_integrity_failure" in reasons
    assert "low_faithfulness" in reasons
    summary = summarize_bad_cases(bad)
    assert summary["total"] == 1
    assert summary["by_runner"] == {"full_system": 1}
    assert summary["by_primary_reason"] == {"evidence_not_recalled": 1}


def test_attribution_skips_not_run_and_framework_only():
    case = _case("locate_001")
    assert collect_bad_cases({case.id: case}, {"full_system": {"run_status": "framework_only"}}) == []
    assert collect_bad_cases({case.id: case}, {"full_system": {"run_status": "not_run"}}) == []


# ---------------------------------------------------------------------------
# run_eval 报告与 CLI
# ---------------------------------------------------------------------------


def test_fake_report_has_bad_cases_runtime_and_review_sheet(tmp_path: Path):
    from evals.run_eval import run_all

    report = asyncio.run(run_all(model_mode="fake", report_dir=tmp_path, report=True))
    assert report["run_status"] == "framework_only"
    # 本地有康德 EPUB 时 55 条；缺失时跳过 16 条康德 Case（39 条），不报错
    expected_cases = len(load_cases()) - len(report["runtime"]["skipped_cases_unavailable_fixtures"])
    assert report["case_count"] == expected_cases
    assert report["case_count"] >= 39
    assert set(report["runtime"]["fixture_books"]) <= set(FIXTURE_BOOKS)
    assert "bad_cases" in report and "bad_case_summary" in report
    assert report["runtime"]["study_graph_enabled"] is False
    assert set(report["runtime"]["reindex"])  # 本地可用 Fixture 都重建了索引
    json_text = next(tmp_path.glob("eval_*.json")).read_text(encoding="utf-8")
    assert "bad_cases" in json_text
    markdown = next(tmp_path.glob("eval_*.md")).read_text(encoding="utf-8")
    assert "坏 Case 与归因" in markdown
    assert "运行信息" in markdown
    sheets = list(tmp_path.glob("review_sheet_*.md"))
    assert len(sheets) == 1
    sheet = sheets[0].read_text(encoding="utf-8")
    assert "evidence_sufficiency" in sheet
    assert "locate_001" in sheet


def test_run_all_case_filter(tmp_path: Path):
    from evals.run_eval import run_all

    report = asyncio.run(
        run_all(model_mode="fake", report_dir=tmp_path, report=False, case_ids=["locate_001"])
    )
    assert report["case_count"] == 1
    assert report["runtime"]["case_filter"] == ["locate_001"]


def test_run_all_rejects_unknown_case_id():
    from evals.run_eval import run_all

    with pytest.raises(RuntimeError, match="未知 Case"):
        asyncio.run(run_all(model_mode="fake", report=False, case_ids=["nope_999"]))


def test_apply_env_files_only_whitelist_and_existing_env_wins(monkeypatch, tmp_path: Path):
    from evals import run_eval

    # apply_env_files 直接写 os.environ；用 monkeypatch 登记，测试结束自动恢复
    for key in run_eval.ENV_FILE_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MODEL_NAME", "env-model")
    path = tmp_path / ".env.local"
    path.write_text(
        "MODEL_PROVIDER=openai\nMODEL_NAME=file-model\nMODEL_API_KEY=secret-123456\n"
        "EMBEDDING_PROVIDER=ollama\nEMBEDDING_DIM=1024\nUNRELATED=should-not-be-read\n",
        encoding="utf-8",
    )
    import os

    before = {key: os.environ.get(key) for key in run_eval.ENV_FILE_KEYS}
    try:
        applied = run_eval.apply_env_files([path])
        assert os.environ["MODEL_PROVIDER"] == "openai"
        assert os.environ["MODEL_NAME"] == "env-model"  # 已有环境变量优先
        assert os.environ["EMBEDDING_DIM"] == "1024"
        assert "UNRELATED" not in os.environ
        assert "MODEL_API_KEY" in applied and applied["MODEL_API_KEY"] == "set"
        assert "secret-123456" not in json.dumps(applied)
    finally:
        # 直接恢复（monkeypatch 只跟踪它自己设置过的键）
        for key, value in before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_main_returns_2_for_missing_env_file(tmp_path: Path):
    from evals.run_eval import main

    assert main(["--model", "fake", "--env-file", str(tmp_path / "nope.env")]) == 2


def test_run_outcome_validated_serialized():
    outcome = RunOutcome(runner="full_system", case_id="x", validated=True)
    assert outcome.to_dict()["validated"] is True
    assert RunOutcome(runner="direct_llm", case_id="x").to_dict()["validated"] is None


def test_evaluate_outcome_passes_span_coords_and_verifier():
    case = _case("locate_001")
    expected = case.expected.acceptable_span_ids[0]
    child = "span_child_000000000000"
    outcome = RunOutcome(
        runner="full_system",
        case_id=case.id,
        status="ok",
        answer_status="answered",
        cited_span_ids=[child],
        citations=[{"span_id": child, "exact_text": "x", "block_id": "blk_a"}],
    )
    per_case = evaluate_outcome(
        outcome,
        case,
        span_coords={expected: ("blk_a", 0, 20), child: ("blk_a", 5, 10)},
        citation_verifier=lambda citation: True,
    )
    assert per_case["metrics"]["evidence_recall"]["value"] == 1.0
    assert per_case["metrics"]["citation_integrity"]["value"] == 1.0


def test_attribution_does_not_flag_author_attribution_for_ab_runners():
    case = _case("locate_001")
    for runner in ("direct_llm", "naive_rag"):
        bad = collect_bad_cases(
            {case.id: case},
            {
                runner: _summary(
                    {
                        "case_id": case.id,
                        "runner": runner,
                        "status": "ok",
                        "answer_status": "answered",
                        "validated": None,
                    },
                    {"author_attribution": {"status": "ok", "value": 0.0}},
                )
            },
        )
        assert bad == [], runner
