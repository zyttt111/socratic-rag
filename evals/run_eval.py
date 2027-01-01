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
import os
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

from evals.attribution import collect_bad_cases, summarize_bad_cases  # noqa: E402
from evals.metrics import (  # noqa: E402
    RunOutcome,
    aggregate_metrics,
    evaluate_outcome,
    human_review_template,
)
from evals.schema import (  # noqa: E402
    GoldenCase,
    available_fixture_books,
    case_required_books,
    load_cases,
    load_fixture_document,
    validate_case_set,
)

REPORT_SCHEMA_VERSION = "1"
DEFAULT_REPORT_DIR = ROOT / "docs" / "eval_reports"
# 声明的三本 Fixture 书（第三本康德 EPUB 受版权保护、不入库，本地自备）。
# 实际运行时只使用本地存在的书：见 `_available_books()`。
FIXTURE_BOOKS = ("plato_republic", "zhuangzi_inner_chapters", "kant_prolegomena")


def _available_books() -> tuple[str, ...]:
    """本地可用的 Fixture 书（缺康德 EPUB 时只跑前两本，不报错）。"""
    return available_fixture_books()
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


def _fixture_hashes(books: tuple[str, ...] | None = None) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for book in books or _available_books():
        doc = load_fixture_document(book)  # type: ignore[arg-type]
        hashes[book] = doc.file_hash
    return hashes


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# ---------------------------------------------------------------------------
# 评测环境：临时数据目录 + 迁移 + 导入两本 Fixture
# ---------------------------------------------------------------------------


ENV_FILE_KEYS = (
    "MODEL_PROVIDER",
    "MODEL_NAME",
    "MODEL_API_KEY",
    "MODEL_BASE_URL",
    "EMBEDDING_PROVIDER",
    "EMBEDDING_MODEL",
    "EMBEDDING_API_KEY",
    "EMBEDDING_BASE_URL",
    "EMBEDDING_DIM",
    "EMBEDDING_BATCH_SIZE",
)


def apply_env_files(paths: list[Path]) -> dict[str, str]:
    """把本地私有 KEY=VALUE 文件中的 MODEL_*/EMBEDDING_* 写入当前进程环境（N1.5，v1.24）。

    - 只接受白名单键（不读取 `.env` 主文件，避免离线测试被真实配置污染）；
    - 已有环境变量优先（与 scripts/reindex.py 一致）；
    - 返回实际写入的键名（不含值，便于报告/日志，绝不输出密钥）。
    """
    from scripts.smoke_common import load_env_file

    applied: dict[str, str] = {}
    for path in paths:
        values = load_env_file(path)
        for key in ENV_FILE_KEYS:
            value = values.get(key)
            if value is not None and not os.environ.get(key):
                os.environ[key] = value
                applied[key] = "set"
    return applied


async def _reindex_documents(settings) -> dict[str, dict[str, Any]]:  # noqa: ANN001
    """导入后重建精确 + 语义索引（N1.5，v1.24）。

    `ImportService` 只建精确索引；System C 的语义检索需要向量索引，否则
    `search_semantic` 返回 INDEX_NOT_READY 并降级。未配置 Embedding 时语义索引
    标 not_configured（不阻断精确检索）。
    """
    from app.repository import db as repo_db
    from app.repository import exact_index, vector_index
    from app.repository.models import Document
    from app.retrieval import embeddings as embedding_module

    results: dict[str, dict[str, Any]] = {}
    provider = embedding_module.create_embedding_provider(settings)
    with repo_db.get_session_factory()() as session:
        documents = session.query(Document).all()
        for document in documents:
            try:
                exact_index.rebuild_document_index(session, document)
                session.commit()
            except Exception as exc:  # noqa: BLE001 - 精确索引失败不阻断评测
                session.rollback()
                exact_index.mark_degraded(session, document.id, error_code="INDEX_BUILD_FAILED")
                session.commit()
                results[document.id] = {"exact": "failed", "error": str(exc)[:120]}
                continue
            semantic_status = "not_configured"
            semantic_rows = 0
            if provider is not None:
                try:
                    meta = vector_index.build_document_index(
                        session,
                        document,
                        provider,
                        batch_size=settings.embedding_batch_size,
                    )
                    session.commit()
                    semantic_status = meta.status if meta else "pending"
                    semantic_rows = meta.row_count if meta else 0
                except Exception as exc:  # noqa: BLE001 - 语义失败只降级
                    session.rollback()
                    vector_index.mark_degraded(
                        session, document.id, error_code="INDEX_BUILD_FAILED"
                    )
                    session.commit()
                    semantic_status = "degraded"
                    results[document.id] = {
                        "exact": "ready",
                        "semantic": semantic_status,
                        "error": str(exc)[:120],
                    }
                    continue
            results[document.id] = {
                "exact": "ready",
                "semantic": semantic_status,
                "semantic_rows": semantic_rows,
            }
    return results


async def _prepare_runtime(settings) -> dict[str, dict[str, Any]]:  # noqa: ANN001
    """迁移临时库、导入三本 Fixture 并重建索引（直接走 ImportService，不依赖 HTTP）。"""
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
    books = _available_books()
    service = import_service.create_import_service(settings)
    try:
        for book in books:
            doc = load_fixture_document(book)  # type: ignore[arg-type]
            with open(doc.file_path, "rb") as fh:
                service.submit_upload(fh, doc.file_path.name)
        await _wait_imports_done(expected=len(books))
    finally:
        service.shutdown(wait=True)
    reindex = await _reindex_documents(settings)
    repo_db.reset_engine()
    return reindex


async def _wait_imports_done(*, expected: int | None = None, timeout: float = 60.0) -> None:
    import time

    from app.repository import db as repo_db
    from app.repository.models import Document

    target = expected if expected is not None else len(_available_books())
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with repo_db.get_session_factory()() as session:
            docs = {d.id: d.status for d in session.query(Document).all()}
            if len(docs) >= target and all(
                status == "ready" for status in docs.values()
            ):
                return
        await asyncio.sleep(0.05)
    raise TimeoutError("Fixture 导入超时")


def _build_context(cases: list[GoldenCase]) -> Any:  # noqa: ANN401
    """从当前临时库构造 CaseRunContext（Fixture 的确定性 ID 与文本）。

    N1.5（v1.24）：不再枚举全部 ≤64 字子串 Span（康德大书约 2000 万子串，代价过高）；
    只按 `cases` 的人工标注期望 Span 做定向解析（`resolve_case_spans`），
    引文完整性改由 `citation_verifier` 按「block 原文 + 坐标重算 span_id」逐条校验。
    """
    from app.repository import db as repo_db
    from app.repository.models import Block, Document, Edition, Section, Work
    from app.services.citation_renderer import _edition_label
    from evals.baselines import CaseRunContext
    from evals.schema import resolve_case_spans

    document_id_by_book: dict[str, str] = {}
    first_block_by_book: dict[str, str] = {}
    first_section_by_book: dict[str, str] = {}
    block_text_by_book: dict[str, dict[str, str]] = {}
    block_section_by_id: dict[str, str] = {}
    block_role_by_id: dict[str, str] = {}
    work_id_by_book: dict[str, str] = {}
    edition_id_by_book: dict[str, str] = {}
    fixture_titles: dict[str, str] = {}
    fixture_edition_labels: dict[str, str] = {}

    books = _available_books()
    with repo_db.get_session_factory()() as session:
        for book in books:
            doc_meta = load_fixture_document(book)  # type: ignore[arg-type]
            document = session.get(Document, doc_meta.document_id)
            if document is None:
                raise RuntimeError(f"Fixture 未导入：{book}")
            document_id_by_book[book] = document.id
            edition = session.get(Edition, document.edition_id)
            assert edition is not None
            work_id_by_book[book] = edition.work_id
            edition_id_by_book[book] = edition.id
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
            block_role_by_id.update({block.id: block.source_role for block in blocks})
            if blocks:
                first_block = next(
                    (b for b in blocks if b.block_type != "heading"), blocks[0]
                )
                first_block_by_book[book] = first_block.id
                first_section_by_book[book] = first_block.section_id
                section = session.get(Section, first_block.section_id)
                if section is not None:
                    first_section_by_book[book] = section.id

    # 只对人工标注的期望 Span 做定向解析（不读 Agent 输出，不自动反填）
    fixture_docs = {book: load_fixture_document(book) for book in books}  # type: ignore[arg-type]
    resolved = resolve_case_spans(cases, fixture_docs)  # book -> span_id -> (block, start, end)
    span_text_by_span: dict[str, str] = {}
    span_block_by_span: dict[str, str] = {}
    span_coords: dict[str, tuple[str, int, int]] = {}
    for found in resolved.values():
        for span_id, (block, start, end) in found.items():
            span_text_by_span.setdefault(span_id, block.text[start:end])
            span_block_by_span.setdefault(span_id, block.id)
            span_coords.setdefault(span_id, (block.id, start, end))

    return CaseRunContext(
        document_id_by_book=document_id_by_book,
        first_block_id_by_book=first_block_by_book,
        first_section_id_by_book=first_section_by_book,
        block_text_by_book=block_text_by_book,
        block_section_by_id=block_section_by_id,
        span_text_by_span=span_text_by_span,
        span_block_by_span=span_block_by_span,
        span_coords=span_coords,
        block_role_by_id=block_role_by_id,
        work_id_by_book=work_id_by_book,
        edition_id_by_book=edition_id_by_book,
        fixture_titles=fixture_titles,
        fixture_edition_labels=fixture_edition_labels,
    )


def _citation_verifier(ctx: Any):  # noqa: ANN401, ANN202
    """按 block 原文 + 坐标重算 span_id 校验单条 Citation（覆盖任意长度 Span）。"""
    from app.services.evidence import span_id_for

    block_text: dict[str, str] = {}
    for per_book in ctx.block_text_by_book.values():
        block_text.update(per_book)
    roles: dict[str, str] = dict(getattr(ctx, "block_role_by_id", {}) or {})

    def verify(citation: dict[str, Any]) -> bool:
        span_id = str(citation.get("span_id") or "")
        exact_text = str(citation.get("exact_text") or "")
        block_id = str(citation.get("block_id") or "")
        text = block_text.get(block_id)
        role = roles.get(block_id)
        if not span_id or not exact_text or text is None or not role:
            return False
        start = 0
        while True:
            index = text.find(exact_text, start)
            if index < 0:
                return False
            if span_id_for(block_id, index, index + len(exact_text), role) == span_id:
                return True
            start = index + 1

    return verify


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
    verifier = _citation_verifier(ctx) if runner_name == "full_system" else None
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
                span_coords=dict(getattr(ctx, "span_coords", {}) or {}),
                citation_verifier=verifier,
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
    known_deviations: list[str] | None = None,
    runtime_info: dict[str, Any] | None = None,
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
    cases_by_id = {case.id: case for case in cases}
    bad_cases = collect_bad_cases(cases_by_id, runner_summaries)
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "run_at": _now_iso(),
        "code_commit": _git_commit(),
        "fixture_hashes": _fixture_hashes(runtime_info.get("fixture_books")),
        "model_config": model_config,
        "embedding_config": embedding_config,
        "case_count": len(cases),
        "case_categories": _count_categories(cases),
        "runners": runner_summaries,
        "failed_cases": failed,
        "bad_cases": bad_cases,
        "bad_case_summary": summarize_bad_cases(bad_cases),
        "known_deviations": list(known_deviations or []),
        "runtime": dict(runtime_info or {}),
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
    bad_cases = report.get("bad_cases") or []
    summary = report.get("bad_case_summary") or {}
    lines.append("## 坏 Case 与归因")
    lines.append("")
    if bad_cases:
        lines.append(f"共 {summary.get('total', len(bad_cases))} 条；按 Runner：{json.dumps(summary.get('by_runner', {}), ensure_ascii=False)}；"
                     f"按主因：{json.dumps(summary.get('by_primary_reason', {}), ensure_ascii=False)}")
        lines.append("")
        lines.append("| Runner | Case | 类别 | 主因 | 全部归因 | answer_status | validated | citations |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for item in bad_cases:
            lines.append(
                f"| {item['runner']} | {item['case_id']} | {item.get('category', '')} | "
                f"{item.get('primary_reason', '')} | {', '.join(item.get('reasons', []))} | "
                f"{item.get('answer_status')} | {item.get('validated')} | {item.get('citations')} |"
            )
    else:
        lines.append("- 无")
    lines.append("")
    runtime = report.get("runtime") or {}
    if runtime:
        lines.append("## 运行信息")
        lines.append("")
        lines.append(f"- 图路径（study_graph_enabled）：{runtime.get('study_graph_enabled')}")
        lines.append(f"- 索引重建：{json.dumps(runtime.get('reindex', {}), ensure_ascii=False)}")
        lines.append(f"- 环境文件：{json.dumps(runtime.get('env_files', []), ensure_ascii=False)}")
        lines.append(f"- 只应用了键名（不含值）：{json.dumps(runtime.get('env_keys_applied', []), ensure_ascii=False)}")
        lines.append("")
    lines.append("## 已知偏差")
    lines.append("")
    lines.append("- 无" if not report["known_deviations"] else "\n".join(f"- {x}" for x in report["known_deviations"]))
    lines.append("")
    lines.append("## 人工评审")
    lines.append("")
    lines.append(f"- 人工评审人：{report['human_reviewer'] if report['human_reviewer'] else 'not_run'}")
    lines.append("- 人工指标（evidence_sufficiency / teaching_policy / memory_precision）：not_run（模板见 human_review；空评审表见同目录 review_sheet_*.md，需人工填写）")
    lines.append("")
    lines.append("## 结论")
    lines.append("")
    lines.append(report["conclusion"])
    lines.append("")
    return "\n".join(lines)


def _review_sheet_md(report: dict[str, Any]) -> str:
    """人工评审工作表（N1.5，v1.24）：逐 Case 空表，不代填任何分数。"""
    lines = ["# 人工评审工作表", ""]
    lines.append(f"- 报告：{report['run_at']} / commit {report['code_commit']} / case {report['case_count']}")
    lines.append("- 评审人：（待填）")
    lines.append("- 说明：evidence_sufficiency / teaching_policy / memory_precision 三列由人工填写 0–2 分或 good/partial/bad；未评保持空，不自动填数。")
    lines.append("")
    lines.append("| Case | 类别 | 问题 | System C answer_status | validated | 引文数 | evidence_sufficiency | teaching_policy | memory_precision | notes |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    full = report["runners"].get("full_system") or {}
    outcomes = {str(o.get("case_id")): o for o in full.get("outcomes", [])}
    cases_by_id = report.get("_cases") or {}
    for case_id in cases_by_id:
        outcome = outcomes.get(case_id, {})
        case = cases_by_id[case_id]
        query = str(getattr(case, "query", ""))[:40].replace("|", "／")
        lines.append(
            f"| {case_id} | {getattr(case, 'category', '')} | {query} | "
            f"{outcome.get('answer_status')} | {outcome.get('validated')} | "
            f"{len(outcome.get('citations') or [])} |  |  |  |  |"
        )
    lines.append("")
    return "\n".join(lines)


def _write_review_sheet(report: dict[str, Any], report_dir: Path | None = None) -> Path | None:
    """写人工评审工作表（空表，不代填）；无 `_cases` 时跳过。"""
    cases_by_id = report.get("_cases")
    if not cases_by_id:
        return None
    directory = report_dir or DEFAULT_REPORT_DIR
    directory.mkdir(parents=True, exist_ok=True)
    date_part = report["run_at"][:10]
    path = directory / f"review_sheet_{date_part}_{report['code_commit']}.md"
    path.write_text(_review_sheet_md(report), encoding="utf-8")
    return path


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
    env_files: list[Path] | None = None,
    case_ids: list[str] | None = None,
) -> dict[str, Any]:
    """执行评测并返回报告 dict；`report=False` 不写文件（测试用）。

    `judge=True` 且 `model_mode=configured` 时对 ok 结果调用 LLM-as-judge
    （faithfulness / answer_correctness / answer_relevancy）；否则三项 judge 指标 `not_run`。

    N1.5（v1.24）：
    - `env_files`：本地私有 KEY=VALUE 文件（如 `.env.ark.local` / `.env.embed.local`），
      只读取 MODEL_*/EMBEDDING_* 白名单键并写入进程环境，运行后恢复，不打印值；
    - `case_ids`：只跑指定 Case（默认全部）；
    - configured 模式启用图路径（`STUDY_GRAPH_ENABLED=true`，结构化输出兜底）；
      导入后重建精确 + 语义索引；fake 模式保持直接 Loop + 脚本网关。
    """
    from app.config import Settings, get_settings
    from app.harness.model_gateway import model_gateway_configured

    books = _available_books()
    all_cases = load_cases()
    cases = list(all_cases)
    if case_ids:
        wanted = set(case_ids)
        unknown = sorted(wanted - {case.id for case in all_cases})
        if unknown:
            raise RuntimeError(f"未知 Case：{', '.join(unknown)}")
        cases = [case for case in all_cases if case.id in wanted]
        missing_books = sorted(
            {book for case in cases for book in case_required_books(case)} - set(books)
        )
        if missing_books:
            raise RuntimeError(
                f"Case 依赖的 Fixture 本地缺失：{', '.join(missing_books)}"
                "（第三本康德 EPUB 受版权保护、不入库，需自备到 tests/fixtures/）"
            )
    skipped_cases = [
        case.id
        for case in cases
        if not case_required_books(case) <= set(books)
    ]
    cases = [case for case in cases if case.id not in set(skipped_cases)]
    # Case 集本身先校验（期望 Span 与 Fixture 的确定性一致性）
    fixture_docs = {
        book: load_fixture_document(book)  # type: ignore[arg-type]
        for book in books
    }
    problems = validate_case_set(cases, fixtures=fixture_docs, check_category_minimums=False)
    if problems:
        raise RuntimeError("黄金 Case 集校验失败：" + "；".join(problems[:5]))

    old_env = {
        key: os.environ.get(key)
        for key in (*ENV_FILE_KEYS, "APP_DATA_DIR", "APP_DATABASE_URL", "STUDY_GRAPH_ENABLED")
    }
    applied_keys: dict[str, str] = {}
    if env_files:
        applied_keys = apply_env_files(env_files)
    from app.config import get_settings as _get_settings

    _get_settings.cache_clear()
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

    graph_enabled = model_mode == "configured"
    runtime_info: dict[str, Any] = {
        "study_graph_enabled": graph_enabled,
        "env_files": [str(path) for path in (env_files or [])],
        "env_keys_applied": sorted(applied_keys),
        "case_filter": list(case_ids or []),
        "fixture_books": list(books),
        "skipped_cases_unavailable_fixtures": skipped_cases,
    }
    summaries: dict[str, dict[str, Any]] = {}

    # 准备临时数据目录，避免污染用户数据
    with tempfile.TemporaryDirectory(prefix="philosophy-eval-") as tmp:
        settings = Settings(
            app_data_dir=Path(tmp),
            app_database_url=f"sqlite:///{Path(tmp) / 'eval.db'}",
            study_graph_enabled=graph_enabled,
        )
        from app.repository import db as repo_db

        os.environ["APP_DATA_DIR"] = str(Path(tmp))
        os.environ["APP_DATABASE_URL"] = f"sqlite:///{Path(tmp) / 'eval.db'}"
        os.environ["STUDY_GRAPH_ENABLED"] = "true" if graph_enabled else "false"
        _get_settings.cache_clear()
        repo_db.reset_engine()
        try:
            runtime_info["reindex"] = await _prepare_runtime(settings)
            ctx = _build_context(cases)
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
        runtime_info=runtime_info,
    )
    report_data["_cases"] = {case.id: case for case in cases}
    if report:
        _write_review_sheet(report_data, report_dir)
        write_report({k: v for k, v in report_data.items() if k != "_cases"}, report_dir)
    report_data.pop("_cases", None)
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
    parser.add_argument(
        "--env-file",
        action="append",
        type=Path,
        default=None,
        help="本地私有 KEY=VALUE 文件（如 .env.ark.local），可重复；只读取 MODEL_*/EMBEDDING_*",
    )
    parser.add_argument(
        "--cases",
        default=None,
        help="逗号分隔的 Case ID（默认全部）",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    report_dir = Path(args.report_dir) if args.report_dir else None
    env_files = list(args.env_file or [])
    for path in env_files:
        if not path.is_file():
            print(f"找不到环境文件：{path}", file=sys.stderr)
            return 2
    case_ids = [item.strip() for item in (args.cases or "").split(",") if item.strip()] or None
    report_data = asyncio.run(
        run_all(
            model_mode=args.model,
            report_dir=report_dir,
            judge=args.judge,
            env_files=env_files or None,
            case_ids=case_ids,
        )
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
