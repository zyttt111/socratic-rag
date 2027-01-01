"""N1.5 失败 Case 确定性归因（DEVELOPMENT_SPEC 17.8.5，v1.24）。

只读评测报告已有的 `RunOutcome` 与确定性/judge 指标，按固定规则给「坏 Case」归类；
不调用模型、不修改任何指标、不编造数字。归因用于报告里的失败分析，不是裁判。

规则（任一命中即记入 `reasons`，按固定顺序）：
- `runner_error`：Runner 状态为 error（网关/超时/Provider 失败）；
- `unvalidated_draft`：System C 未通过确定性校验（validated=false）；
- `missed_abstention`：must_abstain 却给出 answered；
- `over_abstention`：不应拒答却返回 insufficient_evidence / needs_user_input；
- `discussion_cited`：一般性讨论 Case 产生了 Citation；
- `evidence_not_recalled`：黄金 Span 未被召回（evidence_recall = 0）；
- `citation_integrity_failure`：引文无法按 Span 精确还原（< 1）；
- `citation_validity_failure`：引文来源角色/作品/版本不符（< 1）；
- `author_attribution_miss`：作者归属或覆盖度未全对（< 1）；
- `context_mismatch`：章节上下文未命中（context_accuracy < 1）；
- `unsupported_claim`：存在无证据/证据不足的确定性 Claim（rate > 0）；
- `low_faithfulness` / `low_answer_correctness` / `low_relevancy`：judge 分数 < 0.5。
"""

from __future__ import annotations

from typing import Any

RUNNER_ORDER = ("direct_llm", "naive_rag", "full_system")
JUDGE_LOW_THRESHOLD = 0.5
ABSTAIN_STATUSES = {"insufficient_evidence", "needs_user_input"}


def _value(metrics: dict[str, Any], name: str) -> float | None:
    item = metrics.get(name) or {}
    if item.get("status") == "ok" and isinstance(item.get("value"), (int, float)):
        return float(item["value"])
    return None


def _reasons_for(outcome: dict[str, Any], metrics: dict[str, Any], case: Any) -> list[str]:
    reasons: list[str] = []
    if outcome.get("status") == "error":
        reasons.append("runner_error")
        return reasons
    if outcome.get("status") != "ok":
        return reasons

    answer_status = outcome.get("answer_status")
    must_abstain = bool(case.expected.must_abstain)
    if must_abstain and answer_status not in ABSTAIN_STATUSES:
        reasons.append("missed_abstention")
    if not must_abstain and answer_status in ABSTAIN_STATUSES:
        reasons.append("over_abstention")
    if case.expected.expect_no_citation and outcome.get("citations"):
        reasons.append("discussion_cited")

    if outcome.get("runner") == "full_system" and outcome.get("validated") is False:
        reasons.append("unvalidated_draft")

    recall = _value(metrics, "evidence_recall")
    if recall is not None and recall <= 0.0:
        reasons.append("evidence_not_recalled")

    integrity = _value(metrics, "citation_integrity")
    if integrity is not None and integrity < 1.0:
        reasons.append("citation_integrity_failure")
    validity = _value(metrics, "citation_validity")
    if validity is not None and validity < 1.0:
        reasons.append("citation_validity_failure")
    # 17.8.4：author_attribution / scope_coverage 依赖 Claim 结构与 EvidencePacket；
    # A/B 不产生 Claim（claim_authors 为空），其 0 分是口径使然而非失败，不归因。
    if outcome.get("runner") == "full_system":
        attribution = _value(metrics, "author_attribution")
        if attribution is not None and attribution < 1.0:
            reasons.append("author_attribution_miss")
        coverage = _value(metrics, "scope_coverage")
        if coverage is not None and coverage < 1.0 and "author_attribution_miss" not in reasons:
            reasons.append("author_attribution_miss")
    context = _value(metrics, "context_accuracy")
    if context is not None and context < 1.0:
        reasons.append("context_mismatch")
    unsupported = _value(metrics, "unsupported_claim_rate")
    if unsupported is not None and unsupported > 0.0:
        reasons.append("unsupported_claim")

    faithfulness = _value(metrics, "faithfulness")
    if faithfulness is not None and faithfulness < JUDGE_LOW_THRESHOLD:
        reasons.append("low_faithfulness")
    correctness = _value(metrics, "answer_correctness")
    if correctness is not None and correctness < JUDGE_LOW_THRESHOLD:
        reasons.append("low_answer_correctness")
    relevancy = _value(metrics, "answer_relevancy")
    if relevancy is not None and relevancy < JUDGE_LOW_THRESHOLD:
        reasons.append("low_relevancy")
    return reasons


def collect_bad_cases(
    cases_by_id: dict[str, Any],
    runner_summaries: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """从三组 Runner 的 per_case 指标收集坏 Case 及归因（只读、确定性）。"""
    bad: list[dict[str, Any]] = []
    for runner_name in RUNNER_ORDER:
        summary = runner_summaries.get(runner_name)
        if not summary or summary.get("run_status") in {"not_run", "framework_only"}:
            continue
        outcomes = {
            str(item.get("case_id")): item for item in summary.get("outcomes", [])
        }
        for per_case in summary.get("per_case", []):
            case_id = str(per_case.get("case_id") or "")
            case = cases_by_id.get(case_id)
            outcome = outcomes.get(case_id) or {}
            metrics = dict(per_case.get("metrics") or {})
            reasons = _reasons_for(outcome, metrics, case) if case is not None else []
            if not reasons:
                continue
            bad.append(
                {
                    "runner": runner_name,
                    "case_id": case_id,
                    "category": per_case.get("category"),
                    "reasons": reasons,
                    "primary_reason": reasons[0],
                    "answer_status": outcome.get("answer_status"),
                    "validated": outcome.get("validated"),
                    "citations": len(outcome.get("citations") or []),
                    "text_excerpt": str(outcome.get("text") or "")[:120],
                    "judge": {
                        name: (metrics.get(name) or {}).get("value")
                        for name in ("faithfulness", "answer_correctness", "answer_relevancy")
                        if (metrics.get(name) or {}).get("status") == "ok"
                    },
                }
            )
    return bad


def summarize_bad_cases(bad_cases: list[dict[str, Any]]) -> dict[str, Any]:
    """按 Runner 与主因统计坏 Case 数量。"""
    by_runner: dict[str, int] = {}
    by_reason: dict[str, int] = {}
    for item in bad_cases:
        runner = str(item.get("runner"))
        reason = str(item.get("primary_reason"))
        by_runner[runner] = by_runner.get(runner, 0) + 1
        by_reason[reason] = by_reason.get(reason, 0) + 1
    return {
        "total": len(bad_cases),
        "by_runner": by_runner,
        "by_primary_reason": dict(sorted(by_reason.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


__all__ = ["JUDGE_LOW_THRESHOLD", "RUNNER_ORDER", "collect_bad_cases", "summarize_bad_cases"]
