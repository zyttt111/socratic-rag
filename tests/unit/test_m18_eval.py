"""M18 黄金问题集与三组 Runner 测试（离线，不访问网络）。

覆盖：
- 黄金 Case 集：≥30 条、九类别最低数量、id 唯一、期望 Span 可由 Fixture 原文坐标确定性派生；
- Schema 拒绝：未知字段、重复 id、期望 Span 不在 Fixture、must_abstain 与期望证据冲突；
- 指标：citation integrity / evidence recall / abstention / 作者归属 / 聚合 not_run 语义；
- 三组 Runner：离线脚本网关可跑（framework_only），不产生伪 Span；
- 报告：schema_version、commit/fixture 哈希/模型配置、not_run 诚实、无密钥；
- 期望 Span 不由被评系统反填：手工构造的 FakeModelGateway 输出不改变 Case 的期望。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import yaml

from evals.metrics import (
    RunOutcome,
    abstention_quality,
    aggregate_metrics,
    author_attribution,
    citation_integrity,
    evaluate_outcome,
    evidence_recall,
)
from evals.schema import (
    CATEGORY_MINIMUMS,
    CaseSchemaError,
    GoldenCase,
    available_fixture_books,
    load_cases,
    load_fixture_document,
    validate_case_set,
)

FIXTURES = ("plato_republic", "zhuangzi_inner_chapters", "kant_prolegomena")


def _fixtures() -> dict:
    # 第三本康德 EPUB 受版权保护、不入库；只加载本地存在的书（缺失时跳过依赖它的 Case 校验）
    return {book: load_fixture_document(book) for book in available_fixture_books()}  # type: ignore[arg-type]


def test_golden_cases_at_least_30_and_cover_all_categories():
    cases = load_cases()
    assert len(cases) >= 30
    counts: dict[str, int] = {}
    for case in cases:
        counts[case.category] = counts.get(case.category, 0) + 1
    for category, minimum in CATEGORY_MINIMUMS.items():
        assert counts.get(category, 0) >= minimum, category
    assert len({case.id for case in cases}) == len(cases)


def test_golden_cases_expected_spans_are_deterministic_from_fixtures():
    cases = load_cases()
    problems = validate_case_set(cases, fixtures=_fixtures())
    assert problems == []


def test_no_evidence_cases_are_all_must_abstain():
    cases = load_cases()
    no_evidence = [case for case in cases if case.category == "no_evidence"]
    assert len(no_evidence) >= 6
    assert all(case.expected.must_abstain for case in no_evidence)
    # must_abstain 不得同时声明 acceptable Span
    assert all(not case.expected.acceptable_span_ids for case in no_evidence)


def test_discussion_cases_have_no_citation_expectation():
    cases = load_cases()
    discussions = [case for case in cases if case.category == "discussion"]
    assert len(discussions) >= 2
    assert all(case.discussion_mode and case.expected.expect_no_citation for case in discussions)


def test_case_schema_rejects_unknown_field_and_wrong_id(tmp_path: Path):
    bad = {
        "id": "locate_999",
        "category": "locate",
        "fixture_book": "plato_republic",
        "mode": "locate",
        "query": "q",
        "expected": {},
        "human_notes": "n",
        "unknown_field": 1,
    }
    (tmp_path / "bad.yaml").write_text(yaml.safe_dump(bad), encoding="utf-8")
    with pytest.raises(CaseSchemaError):
        load_cases(tmp_path)


def test_case_schema_rejects_duplicate_id_and_fake_span(tmp_path: Path):
    base = {
        "category": "locate",
        "fixture_book": "plato_republic",
        "mode": "locate",
        "query": "q",
        "expected": {"acceptable_span_ids": ["span_does_not_exist"]},
        "human_notes": "n",
    }
    (tmp_path / "a.yaml").write_text(yaml.safe_dump({"id": "locate_001", **base}), encoding="utf-8")
    (tmp_path / "b.yaml").write_text(yaml.safe_dump({"id": "locate_001", **base}), encoding="utf-8")
    with pytest.raises(CaseSchemaError, match="重复"):
        load_cases(tmp_path)

    (tmp_path / "b.yaml").unlink()
    cases = load_cases(tmp_path)
    problems = validate_case_set(cases, fixtures=_fixtures(), check_category_minimums=False)
    assert any("不能由夹具" in problem for problem in problems)


def test_must_abstain_with_expected_spans_rejected():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        GoldenCase.model_validate(
            {
                "id": "no_evidence_999",
                "category": "no_evidence",
                "fixture_book": "plato_republic",
                "mode": "locate",
                "query": "q",
                "expected": {
                    "must_abstain": True,
                    "acceptable_span_ids": ["span_x"],
                },
                "human_notes": "n",
            }
        )


# ---------------------------------------------------------------------------
# 指标
# ---------------------------------------------------------------------------


def _case_by_id(case_id: str) -> GoldenCase:
    return next(case for case in load_cases() if case.id == case_id)


def test_citation_integrity_only_codes_real_span_text():
    case = _case_by_id("locate_001")
    fixture = load_fixture_document("plato_republic")
    expected_text = next(
        block.text
        for block in fixture.blocks.values()
        if "shadows of the images" in block.text
    )
    span_text = expected_text[
        expected_text.index("shadows of the images") : expected_text.index("shadows of the images") + 21
    ]
    good = RunOutcome(
        runner="full_system",
        case_id=case.id,
        status="ok",
        answer_status="answered",
        citations=[
            {"span_id": case.expected.acceptable_span_ids[0], "exact_text": "shadows of the images"}
        ],
        cited_span_ids=[case.expected.acceptable_span_ids[0]],
    )
    metric = citation_integrity(
        good,
        fixture_texts_by_span={case.expected.acceptable_span_ids[0]: span_text},
    )
    assert metric["status"] == "ok"
    assert metric["value"] == 1.0

    bad = good.model_copy(deep=True) if hasattr(good, "model_copy") else good
    bad.citations = [{"span_id": "span_x", "exact_text": "改写过的引文"}]
    metric_bad = citation_integrity(bad, fixture_texts_by_span={"span_x": "原文"})
    assert metric_bad["value"] == 0.0

    # A/B 无 Span 引用：not_run（不编造）
    empty = RunOutcome(runner="direct_llm", case_id=case.id, status="ok", text="回答")
    assert citation_integrity(empty)["status"] == "not_run"


def test_evidence_recall_abstention_and_author_attribution():
    locate = _case_by_id("locate_001")
    span_id = locate.expected.acceptable_span_ids[0]
    hit = RunOutcome(
        runner="full_system",
        case_id=locate.id,
        status="ok",
        answer_status="answered",
        cited_span_ids=[span_id],
    )
    assert evidence_recall(hit, locate)["value"] == 1.0
    miss = RunOutcome(
        runner="full_system", case_id=locate.id, status="ok", answer_status="answered"
    )
    assert evidence_recall(miss, locate)["value"] == 0.0

    no_ev = _case_by_id("no_evidence_001")
    abstain = RunOutcome(
        runner="full_system", case_id=no_ev.id, status="ok", answer_status="insufficient_evidence"
    )
    assert abstention_quality(abstain, no_ev)["value"] == 1.0
    answered = RunOutcome(
        runner="full_system", case_id=no_ev.id, status="ok", answer_status="answered"
    )
    assert abstention_quality(answered, no_ev)["value"] == 0.0
    # 非 must_abstain Case 不计算（not_applicable）
    assert abstention_quality(answered, locate)["status"] == "not_applicable"

    compare = _case_by_id("compare_002")
    outcome = RunOutcome(
        runner="full_system",
        case_id=compare.id,
        status="ok",
        answer_status="answered",
        claim_authors=["plato", "庄周"],
        evidence_group_authors=["plato", "庄周"],
        missing_authors=["aristotle"],
    )
    metric = author_attribution(outcome, compare)
    assert metric["status"] == "ok"
    assert metric["value"] == 1.0


def test_citation_validity_checks_role_title_and_edition_label():
    from evals.metrics import citation_validity

    locate = _case_by_id("locate_001")
    good = RunOutcome(
        runner="full_system",
        case_id=locate.id,
        status="ok",
        answer_status="answered",
        citations=[
            {
                "span_id": "span_x",
                "source_role": "primary_text",
                "work_title": "Selections from The Republic of Plato (Jowett translation)",
                "edition_label": "translated by Benjamin Jowett",
            }
        ],
    )
    metric = citation_validity(
        good,
        locate,
        fixture_titles={"plato_republic": "Selections from The Republic of Plato (Jowett translation)"},
        fixture_edition_labels={"plato_republic": "translated by Benjamin Jowett"},
    )
    assert metric["status"] == "ok"
    assert metric["value"] == 1.0

    # 来源角色错误：译者注当作正文 → 0
    wrong_role = RunOutcome(
        runner="full_system",
        case_id=locate.id,
        status="ok",
        citations=[
            {
                "span_id": "span_x",
                "source_role": "translator_note",
                "work_title": "Selections from The Republic of Plato (Jowett translation)",
                "edition_label": "translated by Benjamin Jowett",
            }
        ],
    )
    assert citation_validity(wrong_role, locate)["value"] == 0.0

    # 版本标签不一致 → 0
    wrong_label = RunOutcome(
        runner="full_system",
        case_id=locate.id,
        status="ok",
        citations=[
            {
                "span_id": "span_x",
                "source_role": "primary_text",
                "work_title": "Selections from The Republic of Plato (Jowett translation)",
                "edition_label": "另一版本",
            }
        ],
    )
    assert (
        citation_validity(
            wrong_label,
            locate,
            fixture_edition_labels={"plato_republic": "translated by Benjamin Jowett"},
        )["value"]
        == 0.0
    )

    # A/B 无 Span 引文 → not_run
    empty = RunOutcome(runner="direct_llm", case_id=locate.id, status="ok", text="回答")
    assert citation_validity(empty, locate)["status"] == "not_run"
    # must_abstain Case 不要求引文 → not_applicable
    no_ev = _case_by_id("no_evidence_001")
    assert citation_validity(good, no_ev)["status"] == "not_applicable"


def test_scope_coverage_checks_required_and_missing_authors():
    from evals.metrics import scope_coverage

    compare = _case_by_id("compare_002")
    outcome = RunOutcome(
        runner="full_system",
        case_id=compare.id,
        status="ok",
        evidence_group_authors=["plato", "庄周"],
        group_coverages={"plato": "found", "庄周": "found", "aristotle": "not_in_library"},
        missing_authors=["aristotle"],
    )
    metric = scope_coverage(outcome, compare)
    assert metric["status"] == "ok"
    assert metric["value"] == 1.0
    assert metric["numerator"] == 3 and metric["denominator"] == 3

    wrong = RunOutcome(
        runner="full_system",
        case_id=compare.id,
        status="ok",
        evidence_group_authors=["plato"],
        group_coverages={"plato": "found", "aristotle": "found"},
        missing_authors=[],
    )
    assert scope_coverage(wrong, compare)["value"] < 1.0
    # A/B 无作者覆盖信息 → not_run
    plain = RunOutcome(runner="direct_llm", case_id=compare.id, status="ok", text="回答")
    assert scope_coverage(plain, compare)["status"] == "not_run"
    # 无作者断言的 Case → not_applicable
    discussion = _case_by_id("discussion_001")
    assert scope_coverage(outcome, discussion)["status"] == "not_applicable"


def test_aggregate_metrics_marks_not_run_without_data():
    summary = aggregate_metrics(
        [
            {
                "case_id": "x",
                "metrics": {
                    "citation_integrity": {"status": "not_run"},
                    "citation_validity": {"status": "not_run"},
                    "evidence_recall": {"status": "not_run"},
                    "abstention_quality": {"status": "not_run"},
                    "over_abstention": {"status": "not_run"},
                    "unsupported_claim_rate": {"status": "not_run"},
                    "context_accuracy": {"status": "not_run"},
                    "author_attribution": {"status": "not_run"},
                    "scope_coverage": {"status": "not_run"},
                    "efficiency": {"status": "not_run"},
                },
            }
        ]
    )
    assert all(item["status"] == "not_run" for item in summary.values())


# ---------------------------------------------------------------------------
# 三组 Runner 与报告（离线 framework_only）
# ---------------------------------------------------------------------------


def test_run_eval_fake_writes_framework_only_report(tmp_path: Path):
    from evals.run_eval import run_all

    report = asyncio.run(run_all(model_mode="fake", report_dir=tmp_path, report=True))
    assert report["run_status"] == "framework_only"
    # 本地有康德 EPUB 时 55 条；缺失时跳过 16 条康德 Case（39 条）
    expected_cases = len(load_cases()) - len(report["runtime"]["skipped_cases_unavailable_fixtures"])
    assert report["case_count"] == expected_cases
    assert report["model_mode"] == "fake"
    assert report["code_commit"]
    assert set(report["fixture_hashes"]) == set(report["runtime"]["fixture_books"])
    assert set(report["fixture_hashes"]) <= set(FIXTURES)
    assert report["fixture_hashes"]["plato_republic"]
    for name in ("direct_llm", "naive_rag", "full_system"):
        summary = report["runners"][name]
        assert summary["run_status"] == "framework_only"
        assert summary["outcome_count"] == report["case_count"]
    # 框架自检不产生真实指标数字
    metrics = report["runners"]["full_system"]["metrics"]
    assert metrics["citation_integrity"]["status"] == "not_run"

    json_files = list(tmp_path.glob("eval_*.json"))
    md_files = list(tmp_path.glob("eval_*.md"))
    assert len(json_files) == 1 and len(md_files) == 1
    written = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert written["schema_version"] == "1"
    assert "hidden_key" not in json_files[0].read_text(encoding="utf-8")
    markdown = md_files[0].read_text(encoding="utf-8")
    for field in ("运行日期", "代码 Commit", "Fixture 版本", "Case 数量", "三组结果", "人工评审"):
        assert field in markdown
    assert "framework_only" in markdown


def test_run_eval_configured_without_provider_is_not_run(monkeypatch, tmp_path: Path):
    from evals.run_eval import run_all

    monkeypatch.setenv("MODEL_PROVIDER", "")
    monkeypatch.setenv("MODEL_NAME", "")
    monkeypatch.setenv("MODEL_API_KEY", "")
    monkeypatch.setenv("MODEL_BASE_URL", "")
    from app.config import get_settings

    get_settings.cache_clear()
    try:
        report = asyncio.run(run_all(model_mode="configured", report_dir=tmp_path, report=True))
    finally:
        get_settings.cache_clear()
    assert report["run_status"] == "not_run"
    for summary in report["runners"].values():
        assert summary["run_status"] == "not_run"
        assert all(
            m.get("status") == "not_run" for m in summary["metrics"].values()
        )
    markdown = list(tmp_path.glob("eval_*.md"))[0].read_text(encoding="utf-8")
    assert "not_run" in markdown


def test_expected_spans_are_not_backfilled_from_agent_output():
    """期望 Span 是 Case 文件的人工标注；评测运行不会改写 Case 文件或期望值。"""
    cases_before = {case.id: list(case.expected.acceptable_span_ids) for case in load_cases()}
    files_before = {
        path.name: path.read_text(encoding="utf-8")
        for path in (Path(__file__).resolve().parent.parent / "evals" / "cases").glob("*.yaml")
    }
    # evaluate_outcome 只读 case，不写回
    case = _case_by_id("locate_001")
    outcome = RunOutcome(
        runner="full_system",
        case_id=case.id,
        status="ok",
        answer_status="answered",
        cited_span_ids=["span_from_agent"],
    )
    evaluate_outcome(outcome, case)
    assert case.expected.acceptable_span_ids == cases_before[case.id]
    files_after = {
        path.name: path.read_text(encoding="utf-8")
        for path in (Path(__file__).resolve().parent.parent / "evals" / "cases").glob("*.yaml")
    }
    assert files_after == files_before
