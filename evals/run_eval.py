"""M18 黄金集评测 CLI（DEVELOPMENT_SPEC 17.4–17.8，v1.17）。

用法：

    uv run python evals/run_eval.py --model fake        # 离线框架自检（framework_only）
    uv run python evals/run_eval.py --model configured # 用配置的 MODEL_PROVIDER 真实评测

规则：
- 离线 `--model fake` 只验证「Case → 三组 Runner → 指标 → 报告」框架；
  报告 `run_status=framework_only`，不得当作真实模型效果；
- `--model configured` 但 `MODEL_PROVIDER` 未配置时，报告 `not_run`，不填预期数字；
- 报告写 `docs/eval_reports/eval_<日期>_<commit>.json` 与同名 `.md`；
- 不写密钥、源文件路径、原书全文；`expected` 的期望 Span 不由被评系统反填。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# 允许 `uv run python evals/run_eval.py` 直接执行（仓库根目录加入 sys.path）
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals.metrics import (  # noqa: E402
    RunOutcome,
    aggregate_metrics,
    evaluate_outcome,
    human_review_template,
)
from evals.schema import (  # noqa: E402
    GoldenCase,
    load_cases,
    load_fixture_document,
    validate_case_set,
)

REPORT_SCHEMA_VERSION = "1"
DEFAULT_REPORT_DIR = ROOT / "docs" / "eval_reports"
FIXTURE_BOOKS = ("plato_republic", "zhuangzi_inner_chapters")
REPORT_TEMPLATE_KEYS = (
    "run_at",
    "code_commit",
    "fixture_hashes",
    "model_config",
    "embedding_config",
    "case_count",
    "runners",
    "failed_cases",
    "known_deviations",
    "human_reviewer",
    "conclusion",
    "run_status",
)


def _git_commit() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True
        ).strip()
    except Exception:  # noqa: BLE001 - 仓库外运行不阻断报告
        return "unknown"


def _fixture_hashes() -> dict[str, str]:
    hashes: dict[str, str] = {}
    for book in FIXTURE_BOOKS:
        doc = load_fixture_document(book)  # type: ignore[arg-type]
        hashes[book] = doc.file_hash
    return hashes


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# ---------------------------------------------------------------------------
# 评测环境：临时数据目录 + 迁移 + 导入两本 Fixture
# ---------------------------------------------------------------------------


async def _prepare_runtime(settings) -> None:  # noqa: ANN001
    """迁移临时库并导入两本 Fixture（直接走 ImportService，不依赖 HTTP）。"""
    from alembic import command
    from alembic.config import Config

    from app.config import PROJECT_ROOT
    from app.repository import db as repo_db
    from app.services import imports as import_service

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", settings.database_url)
    command.upgrade(cfg, "head")
    repo_db.reset_engine()

    settings.ensure_dirs()
    service = import_service.create_import_service(settings)
    try:
        for book in FIXTURE_BOOKS:
            doc = load_fixture_document(book)  # type: ignore[arg-type]
            with open(doc.file_path, "rb") as fh:
                service.submit_upload(fh, doc.file_path.name)
        await _wait_imports_done()
    finally:
        service.shutdown(wait=True)
    repo_db.reset_engine()


async def _wait_imports_done(timeout: float = 60.0) -> None:
    import time

    from app.repository import db as repo_db
    from app.repository.models import Document

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with repo_db.get_session_factory()() as session:
            docs = {d.id: d.status for d in session.query(Document).all()}
            if len(docs) >= len(FIXTURE_BOOKS) and all(
                status == "ready" for status in docs.values()
            ):
                return
        await asyncio.sleep(0.05)
    raise TimeoutError("Fixture 导入超时")


def _build_context() -> Any:  # noqa: ANN401
    """从当前临时库构造 CaseRunContext（Fixture 的确定性 ID 与文本）。"""
    from app.repository import db as repo_db
    from app.repository.models import Block, Document, Edition, Section
    from app.services.citation_renderer import _edition_label
    from evals.baselines import CaseRunContext

    document_id_by_book: dict[str, str] = {}
    first_block_by_book: dict[str, str] = {}
    first_section_by_book: dict[str, str] = {}
    block_text_by_book: dict[str, dict[str, str]] = {}
    block_section_by_id: dict[str, str] = {}
    work_id_by_book: dict[str, str] = {}
    edition_id_by_book: dict[str, str] = {}
    span_text_by_span: dict[str, str] = {}
    span_block_by_span: dict[str, str] = {}
    fixture_titles: dict[str, str] = {}
    fixture_edition_labels: dict[str, str] = {}

    with repo_db.get_session_factory()() as session:
        for book in FIXTURE_BOOKS:
            doc_meta = load_fixture_document(book)  # type: ignore[arg-type]
            document = session.get(Document, doc_meta.document_id)
            if document is None:
                raise RuntimeError(f"Fixture 未导入：{book}")
            document_id_by_book[book] = document.id
            edition = session.get(Edition, document.edition_id)
            assert edition is not None
            work_id_by_book[book] = edition.work_id
            edition_id_by_book[book] = edition.id
            from app.repository.models import Work

            work = session.get(Work, edition.work_id)
            if work is not None:
                fixture_titles[book] = work.title or ""
            fixture_edition_labels[book] = _edition_label(edition)
            blocks = (
                session.query(Block)
                .filter(Block.document_id == document.id)
                .order_by(Block.reading_order)
                .all()
            )
            block_text_by_book[book] = {block.id: block.text for block in blocks}
            block_section_by_id.update({block.id: block.section_id for block in blocks})
            if blocks:
                first_block = next(
                    (b for b in blocks if b.block_type != "heading"), blocks[0]
                )
                first_block_by_book[book] = first_block.id
                first_section_by_book[book] = first_block.section_id
                section = session.get(Section, first_block.section_id)
                if section is not None:
                    first_section_by_book[book] = section.id
            # 为指标提供 Span -> exact_text 的确定性映射（不读 Agent 输出）
            from app.services.evidence import span_id_for

            for block in blocks:
                text = block.text
                for start in range(0, len(text), 1):
                    for end in range(start + 1, min(len(text), start + 64) + 1):
                        span_id = span_id_for(block.id, start, end, block.source_role)
                        span_text_by_span.setdefault(span_id, text[start:end])
                        span_block_by_span.setdefault(span_id, block.id)

    return CaseRunContext(
        document_id_by_book=document_id_by_book,
        first_block_id_by_book=first_block_by_book,
        first_section_id_by_book=first_section_by_book,
        block_text_by_book=block_text_by_book,
        block_section_by_id=block_section_by_id,
        span_text_by_span=span_text_by_span,
        span_block_by_span=span_block_by_span,
        work_id_by_book=work_id_by_book,
        edition_id_by_book=edition_id_by_book,
        fixture_titles=fixture_titles,
        fixture_edition_labels=fixture_edition_labels,
    )


# ---------------------------------------------------------------------------
# 指标聚合与报告
# ---------------------------------------------------------------------------


def _span_text_for_metrics(case: GoldenCase, ctx: Any) -> dict[str, str]:  # noqa: ANN401
    """只对 Case 期望 Span 提供 Fixture 文本（corpus 来自人工标注期望，不来自 Agent）。"""
    texts: dict[str, str] = {}
    for span_id in case.expected.acceptable_span_ids:
        if span_id in ctx.span_text_by_span:
            texts[span_id] = ctx.span_text_by_span[span_id]
    return texts


def _texts_by_span_all(ctx: Any) -> dict[str, str]:  # noqa: ANN401
    return dict(ctx.span_text_by_span)


def _section_by_block(ctx: Any) -> dict[str, str]:  # noqa: ANN401
    return dict(ctx.block_section_by_id)


def _summarize_runner(
    runner_name: str,
    outcomes: list[RunOutcome],
    cases_by_id: dict[str, GoldenCase],
    ctx: Any,  # noqa: ANN401
    *,
    reference_mode: bool,
    judge_by_case: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    per_case: list[dict[str, Any]] = []
    for outcome in outcomes:
        case = cases_by_id[outcome.case_id]
        per_case.append(
            evaluate_outcome(
                outcome,
                case,
                fixture_texts_by_span=_texts_by_span_all(ctx),
                section_by_block=_section_by_block(ctx),
                fixture_titles=dict(getattr(ctx, "fixture_titles", {}) or {}),
                fixture_edition_labels=dict(getattr(ctx, "fixture_edition_labels", {}) or {}),
                span_block_map=dict(getattr(ctx, "span_block_by_span", {}) or {}),
                reference_mode=reference_mode,
                judge_metrics=(judge_by_case or {}).get(outcome.case_id),
            )
        )
    statuses = {outcome.status for outcome in outcomes}
    if outcomes and statuses == {"framework_only"}:
        run_status = "framework_only"
    elif all(outcome.status in {"ok", "framework_only"} for outcome in outcomes) or any(outcome.status in {"ok", "framework_only"} for outcome in outcomes):
        run_status = "completed"
    else:
        run_status = "not_run"
    return {
        "runner": runner_name,
        "run_status": run_status,
        "outcome_count": len(outcomes),
        "metrics": aggregate_metrics(per_case),
        "per_case": per_case,
        "outcomes": [outcome.to_dict() for outcome in outcomes],
    }


def build_report(
    *,
    cases: list[GoldenCase],
    runner_summaries: dict[str, dict[str, Any]],
    model_mode: str,
    model_config: dict[str, Any],
    embedding_config: dict[str, Any],
    run_status: str,
) -> dict[str, Any]:
    failed: list[dict[str, Any]] = []
    for runner_name, summary in runner_summaries.items():
        for outcome in summary.get("outcomes", []):
            if outcome.get("status") == "error":
                failed.append(
                    {
                        "runner": runner_name,
                        "case_id": outcome.get("case_id"),
                        "error": outcome.get("error"),
                    }
                )
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "run_at": _now_iso(),
        "code_commit": _git_commit(),
        "fixture_hashes": _fixture_hashes(),
        "model_config": model_config,
        "embedding_config": embedding_config,
        "case_count": len(cases),
        "case_categories": _count_categories(cases),
        "runners": runner_summaries,
        "failed_cases": failed,
        "known_deviations": [],
        "human_reviewer": None,
        "human_review": human_review_template([case.id for case in cases]),
        "conclusion": _conclusion(run_status, model_mode),
        "run_status": run_status,
        "model_mode": model_mode,
    }


def _count_categories(cases: list[GoldenCase]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for case in cases:
        counts[case.category] = counts.get(case.category, 0) + 1
    return counts


def _conclusion(run_status: str, model_mode: str) -> str:
    if run_status == "framework_only":
        return (
            "framework_only：本次仅验证 Case→三组 Runner→指标→报告框架（--model fake）；"
            "不构成真实模型效果报告。"
        )
    if run_status == "not_run":
        return "not_run：未配置模型或未执行真实评测；本报告不包含任何效果数字。"
    return "completed：真实模型评测完成；人工指标仍需人工评审（human_review 未填）。"


def _md_report(report: dict[str, Any]) -> str:
    """按 spec 17.7 模板输出 Markdown。"""
    lines: list[str] = []
    lines.append("# 评测报告")
    lines.append("")
    lines.append(f"- 运行日期：{report['run_at']}")
    lines.append(f"- 代码 Commit：{report['code_commit']}")
    lines.append(f"- Fixture 版本：{json.dumps(report['fixture_hashes'], ensure_ascii=False)}")
    lines.append(f"- 模型与 Embedding 配置：{json.dumps(report['model_config'], ensure_ascii=False)} / {json.dumps(report['embedding_config'], ensure_ascii=False)}")
    lines.append(f"- Case 数量：{report['case_count']}")
    lines.append(f"- 运行状态：{report['run_status']}（{report.get('model_mode', '')}）")
    lines.append("")
    lines.append("## 三组结果")
    lines.append("")
    lines.append("| Runner | run_status | citation_integrity | citation_validity | evidence_recall | abstention_quality | over_abstention | unsupported_claim_rate | context_accuracy | author_attribution | scope_coverage | faithfulness | answer_correctness | answer_relevancy |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for name in ("direct_llm", "naive_rag", "full_system"):
        summary = report["runners"].get(name)
        if summary is None:
            lines.append(f"| {name} | not_run | not_run | not_run | not_run | not_run | not_run | not_run | not_run | not_run | not_run | not_run | not_run | not_run |")
            continue
        metrics = summary["metrics"]
        def _cell(metric_map: dict[str, Any], key: str) -> str:
            item = metric_map.get(key) or {}
            if item.get("status") == "ok" and item.get("value") is not None:
                return str(item["value"])
            return item.get("status", "not_run")
        lines.append(
            f"| {name} | {summary['run_status']} | {_cell(metrics, 'citation_integrity')} | "
            f"{_cell(metrics, 'citation_validity')} | "
            f"{_cell(metrics, 'evidence_recall')} | {_cell(metrics, 'abstention_quality')} | {_cell(metrics, 'over_abstention')} | "
            f"{_cell(metrics, 'unsupported_claim_rate')} | {_cell(metrics, 'context_accuracy')} | {_cell(metrics, 'author_attribution')} | "
            f"{_cell(metrics, 'scope_coverage')} | {_cell(metrics, 'faithfulness')} | "
            f"{_cell(metrics, 'answer_correctness')} | {_cell(metrics, 'answer_relevancy')} |"
        )
    lines.append("")
    lines.append("## 失败 Case")
    lines.append("")
    if report["failed_cases"]:
        for item in report["failed_cases"]:
            lines.append(f"- {item['runner']} / {item['case_id']}：{item['error']}")
    else:
        lines.append("- 无")
    lines.append("")
    lines.append("## 已知偏差")
    lines.append("")
    lines.append("- 无" if not report["known_deviations"] else "\n".join(f"- {x}" for x in report["known_deviations"]))
    lines.append("")
    lines.append("## 人工评审")
    lines.append("")
    lines.append(f"- 人工评审人：{report['human_reviewer'] if report['human_reviewer'] else 'not_run'}")
    lines.append("- 人工指标（evidence_sufficiency / teaching_policy / memory_precision）：not_run")
    lines.append("")
    lines.append("## 结论")
    lines.append("")
    lines.append(report["conclusion"])
    lines.append("")
    return "\n".join(lines)


def write_report(report: dict[str, Any], report_dir: Path | None = None) -> tuple[Path, Path]:
    directory = report_dir or DEFAULT_REPORT_DIR
    directory.mkdir(parents=True, exist_ok=True)
    date_part = report["run_at"][:10]
    mode_part = report.get("model_mode") or "configured"
    base = f"eval_{date_part}_{report['code_commit']}_{mode_part}"
    json_path = directory / f"{base}.json"
    md_path = directory / f"{base}.md"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False), encoding="utf-8"
    )
    md_path.write_text(_md_report(report), encoding="utf-8")
    return json_path, md_path


# ---------------------------------------------------------------------------
# LLM-as-judge（N1.4）
# ---------------------------------------------------------------------------


async def _judge_outcomes(
    gateway: Any,  # noqa: ANN401
    cases_by_id: dict[str, GoldenCase],
    results: dict[str, list[RunOutcome]],
) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    """对每个 Runner 的每个 ok 结果调用三项 judge；返回 runner -> case_id -> 指标。"""
    from evals.judges import judge_case

    judged: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for runner_name, outcomes in results.items():
        per_case: dict[str, dict[str, dict[str, Any]]] = {}
        for outcome in outcomes:
            case = cases_by_id[outcome.case_id]
            if outcome.status != "ok" or not outcome.text.strip():
                continue
            per_case[outcome.case_id] = await judge_case(
                gateway,
                question=case.query,
                answer=outcome.text,
                evidence=outcome.context_text,
                reference=case.reference_answer,
            )
        judged[runner_name] = per_case
    return judged


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


async def run_all(
    *,
    model_mode: str,
    report_dir: Path | None = None,
    report: bool = True,
    judge: bool = False,
) -> dict[str, Any]:
    """执行评测并返回报告 dict；`report=False` 不写文件（测试用）。

    `judge=True` 且 `model_mode=configured` 时对 ok 结果调用 LLM-as-judge
    （faithfulness / answer_correctness / answer_relevancy）；否则三项 judge 指标 `not_run`。
    """
    from app.config import Settings, get_settings
    from app.harness.model_gateway import model_gateway_configured

    cases = load_cases()
    # Case 集本身先校验（期望 Span 与 Fixture 的确定性一致性）
    fixture_docs = {
        book: load_fixture_document(book)  # type: ignore[arg-type]
        for book in FIXTURE_BOOKS
    }
    problems = validate_case_set(cases, fixtures=fixture_docs)
    if problems:
        raise RuntimeError("黄金 Case 集校验失败：" + "；".join(problems[:5]))

    configured = model_gateway_configured()
    model_config = {
        "model_provider": get_settings().model_provider,
        "model_name": get_settings().model_name,
        "model_mode": model_mode,
    }
    embedding_config = {
        "embedding_provider": get_settings().embedding_provider,
        "embedding_model": get_settings().embedding_model,
    }

    # 准备临时数据目录，避免污染用户数据
    with tempfile.TemporaryDirectory(prefix="philosophy-eval-") as tmp:
        settings = Settings(
            app_data_dir=Path(tmp),
            app_database_url=f"sqlite:///{Path(tmp) / 'eval.db'}",
            study_graph_enabled=False,
        )
        from app.config import get_settings as _get_settings
        from app.repository import db as repo_db

        # 让 app 层（run_manager / 导入单例 / logging）读取评测设置
        _get_settings.cache_clear()
        import os

        old_env = {
            key: os.environ.get(key)
            for key in ("APP_DATA_DIR", "APP_DATABASE_URL", "STUDY_GRAPH_ENABLED")
        }
        os.environ["APP_DATA_DIR"] = str(Path(tmp))
        os.environ["APP_DATABASE_URL"] = f"sqlite:///{Path(tmp) / 'eval.db'}"
        os.environ["STUDY_GRAPH_ENABLED"] = "false"
        _get_settings.cache_clear()
        repo_db.reset_engine()
        try:
            await _prepare_runtime(settings)
            ctx = _build_context()
            cases_by_id = {case.id: case for case in cases}
            runner_names = ("direct_llm", "naive_rag", "full_system")
            results: dict[str, list[RunOutcome]] = {}

            should_run = model_mode == "fake" or (model_mode == "configured" and configured)
            if not should_run:
                results = {
                    name: [
                        RunOutcome(runner=name, case_id=case.id, status="not_run")
                        for case in cases
                    ]
                    for name in runner_names
                }
            elif model_mode == "fake":
                results = {
                    "direct_llm": [
                        await _run_runner("direct_llm", case, ctx, None, settings, framework_only=True)
                        for case in cases
                    ],
                    "naive_rag": [
                        await _run_runner("naive_rag", case, ctx, None, settings, framework_only=True)
                        for case in cases
                    ],
                    "full_system": [
                        await _run_runner("full_system", case, ctx, None, settings, framework_only=True)
                        for case in cases
                    ],
                }
            else:
                from app.harness.model_gateway import create_model_gateway

                gateway = create_model_gateway(settings)
                results = {
                    "direct_llm": [
                        await _run_runner("direct_llm", case, ctx, gateway, settings)
                        for case in cases
                    ],
                    "naive_rag": [
                        await _run_runner("naive_rag", case, ctx, gateway, settings)
                        for case in cases
                    ],
                    "full_system": [
                        await _run_runner("full_system", case, ctx, gateway, settings)
                        for case in cases
                    ],
                }

            judge_by_runner: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
            if judge and model_mode == "configured" and configured:
                from app.harness.model_gateway import create_model_gateway

                judge_gateway = create_model_gateway(settings)
                judge_by_runner = await _judge_outcomes(judge_gateway, cases_by_id, results)

            summaries = {
                name: _summarize_runner(
                    name,
                    results[name],
                    cases_by_id,
                    ctx,
                    reference_mode=(name in {"direct_llm", "naive_rag"}),
                    judge_by_case=judge_by_runner.get(name),
                )
                for name in runner_names
            }
        finally:
            repo_db.reset_engine()
            for key, value in old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            from app.services.imports import reset_import_service

            reset_import_service()
            _get_settings.cache_clear()

    run_status = "framework_only" if model_mode == "fake" else ("completed" if configured else "not_run")
    report_data = build_report(
        cases=cases,
        runner_summaries=summaries,
        model_mode=model_mode,
        model_config=model_config,
        embedding_config=embedding_config,
        run_status=run_status,
    )
    if report:
        write_report(report_data, report_dir)
    return report_data


async def _run_runner(
    runner_name: str,
    case: GoldenCase,
    ctx: Any,  # noqa: ANN401
    gateway: Any,  # noqa: ANN401
    settings: Any,  # noqa: ANN401
    *,
    framework_only: bool = False,
) -> RunOutcome:
    from evals.baselines import run_direct_llm, run_full_system, run_naive_rag

    if runner_name == "direct_llm":
        return await run_direct_llm(case, ctx, gateway, framework_only=framework_only)
    if runner_name == "naive_rag":
        return await run_naive_rag(
            case, ctx, gateway, framework_only=framework_only, settings=settings
        )
    return await run_full_system(
        case, ctx, gateway, settings=settings, framework_only=framework_only
    )


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model",
        choices=["fake", "configured"],
        default="configured",
        help="fake=离线框架自检（framework_only）；configured=使用 MODEL_PROVIDER",
    )
    parser.add_argument(
        "--report-dir",
        default=None,
        help="报告目录（默认 docs/eval_reports）",
    )
    parser.add_argument(
        "--judge",
        action="store_true",
        help="启用 LLM-as-judge（faithfulness / answer_correctness / answer_relevancy）",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    report_dir = Path(args.report_dir) if args.report_dir else None
    report_data = asyncio.run(
        run_all(model_mode=args.model, report_dir=report_dir, judge=args.judge)
    )
    print(
        f"评测完成：run_status={report_data['run_status']}，"
        f"case_count={report_data['case_count']}，commit={report_data['code_commit']}"
    )
    for name, summary in report_data["runners"].items():
        print(f"  {name}: {summary['run_status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
