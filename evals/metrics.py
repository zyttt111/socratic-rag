"""M18 评测指标（DEVELOPMENT_SPEC 17.6、17.8.4，v1.17）。

- 自动指标只计算可确定性比较的字段；无数据时返回 `{"status": "not_run"}`，不编造；
- 人工指标单独输出评审表模板，默认 `not_run`；
- `RunOutcome` 是三组 Runner 的统一输出形状（17.8.3）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from evals.schema import GoldenCase

NOT_RUN = "not_run"


def _metric(
    value: float | None,
    *,
    numerator: int | None = None,
    denominator: int | None = None,
    not_applicable: bool = False,
    note: str | None = None,
) -> dict[str, Any]:
    """统一指标形状：未计算写 `not_run`，适用但为空写 `not_applicable`。"""
    if not_applicable:
        result: dict[str, Any] = {"status": "not_applicable"}
        if note:
            result["note"] = note
        return result
    if value is None:
        result = {"status": NOT_RUN}
        if note:
            result["note"] = note
        return result
    result = {
        "status": "ok",
        "value": round(float(value), 4),
        "numerator": numerator,
        "denominator": denominator,
    }
    if note:
        result["note"] = note
    return result


@dataclass
class RunOutcome:
    """单次评测运行结果；三组 Runner 共用（17.8.3）。"""

    runner: str
    case_id: str
    status: str = "not_run"  # ok | error | not_run | framework_only
    answer_status: str | None = None  # answered | insufficient_evidence | needs_user_input | None
    text: str = ""
    citations: list[dict[str, Any]] = field(default_factory=list)
    cited_span_ids: list[str] = field(default_factory=list)
    # N1.5（v1.24）：引文 span_id -> (block_id, start, end)；System C 由 Runner 按 citation 反推
    cited_span_coords: dict[str, tuple[str, int, int]] = field(default_factory=dict)
    claim_types: list[str] = field(default_factory=list)
    claim_authors: list[str] = field(default_factory=list)
    support_levels: list[str] = field(default_factory=list)
    evidence_group_authors: list[str] = field(default_factory=list)
    group_coverages: dict[str, str] = field(default_factory=dict)
    missing_authors: list[str] = field(default_factory=list)
    retrieved_block_ids: list[str] = field(default_factory=list)
    # N1.4：发给模型/用于 judge 的上下文文本（A/B 为检索/选段上下文，C 为引文原文拼接）
    context_text: str = ""
    discussion_mode: bool = False
    # N1.5（v1.24）：System C 是否通过确定性校验（validated answer）；A/B 恒 None。
    validated: bool | None = None
    teaching: dict[str, Any] | None = None
    tool_steps: int = 0
    model_calls: int = 0
    usage: dict[str, int | float] = field(default_factory=dict)
    latency_ms: float | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "runner": self.runner,
            "case_id": self.case_id,
            "status": self.status,
            "answer_status": self.answer_status,
            "text": self.text,
            "citations": self.citations,
            "cited_span_ids": self.cited_span_ids,
            "cited_span_coords": {
                key: list(value) for key, value in self.cited_span_coords.items()
            },
            "claim_types": self.claim_types,
            "claim_authors": self.claim_authors,
            "support_levels": self.support_levels,
            "evidence_group_authors": self.evidence_group_authors,
            "group_coverages": self.group_coverages,
            "missing_authors": self.missing_authors,
            "retrieved_block_ids": self.retrieved_block_ids,
            "context_text": self.context_text,
            "discussion_mode": self.discussion_mode,
            "validated": self.validated,
            "teaching": self.teaching,
            "tool_steps": self.tool_steps,
            "model_calls": self.model_calls,
            "usage": self.usage,
            "latency_ms": self.latency_ms,
            "error": self.error,
        }


def _ratio(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return numerator / denominator


def citation_integrity(
    outcome: RunOutcome,
    *,
    fixture_texts_by_span: dict[str, str] | None = None,
    citation_verifier: Any = None,
) -> dict[str, Any]:
    """引文可由 Span 精确还原的比例（System C 有 citations 时计算；A/B 无 Span 引用时 not_run）。

    N1.5（v1.24）：`citation_verifier(citation) -> bool` 允许调用方按「block 原文 + 坐标
    重算 span_id」逐条校验（覆盖任意长度的 Span，不再受 ≤64 字子串枚举限制）；
    未提供时退回 `fixture_texts_by_span` 精确匹配。
    """
    if outcome.status != "ok":
        return _metric(None)
    if not outcome.citations:
        if outcome.cited_span_ids:
            return _metric(0.0, numerator=0, denominator=len(outcome.cited_span_ids))
        return _metric(None, note="无 Span 引文（Direct LLM / Naive RAG 不产生后端引文）")
    ok = 0
    for citation in outcome.citations:
        span_id = str(citation.get("span_id") or "")
        exact_text = str(citation.get("exact_text") or "")
        if citation_verifier is not None:
            if citation_verifier(citation):
                ok += 1
            continue
        if fixture_texts_by_span is not None:
            expected = fixture_texts_by_span.get(span_id)
            if expected is not None and expected == exact_text and exact_text:
                ok += 1
        elif exact_text:
            ok += 1
    return _metric(ok / len(outcome.citations), numerator=ok, denominator=len(outcome.citations))


def citation_validity(
    outcome: RunOutcome,
    case: GoldenCase,
    *,
    fixture_titles: dict[str, str] | None = None,
    fixture_edition_labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """引文的工作／版本／来源角色正确的比例（spec 17.8.4）。

    以 `expected.source_roles` 与 Case 文档核对；A/B 无 Span 引文或 Case 未声明
    `source_roles` 时 not_applicable/not_run，不编造。
    """
    if outcome.status != "ok":
        return _metric(None)
    if case.expected.must_abstain:
        return _metric(None, not_applicable=True, note="must_abstain Case 不要求引文")
    if not case.expected.source_roles:
        return _metric(None, not_applicable=True, note="Case 未声明 source_roles")
    if not outcome.citations:
        if outcome.cited_span_ids:
            return _metric(0.0, numerator=0, denominator=len(outcome.cited_span_ids))
        return _metric(None, note="无 Span 引文（Direct LLM / Naive RAG 不产生后端引文）")

    expected_roles = set(case.expected.source_roles)
    expected_title = (fixture_titles or {}).get(case.fixture_book)
    expected_label = (fixture_edition_labels or {}).get(case.fixture_book)
    ok = 0
    for citation in outcome.citations:
        role = str(citation.get("source_role") or "")
        if role not in expected_roles:
            continue
        work_title = str(citation.get("work_title") or "")
        if expected_title is not None and work_title and work_title != expected_title:
            continue
        edition_label = str(citation.get("edition_label") or "")
        if expected_label is not None and edition_label != expected_label:
            continue
        ok += 1
    return _metric(
        ok / len(outcome.citations), numerator=ok, denominator=len(outcome.citations)
    )


def scope_coverage(outcome: RunOutcome, case: GoldenCase) -> dict[str, Any]:
    """点名作者的覆盖度是否正确（spec 17.6 / 17.8.4）。

    `required_author_keys` 应为 `found`；`missing_author_keys` 应为
    `not_in_library`／`no_relevant_passage`（或列入 `missing_authors`）。
    Runner 没有作者覆盖信息（A/B 无 EvidencePacket）时 not_run。
    """
    if outcome.status != "ok":
        return _metric(None)
    required = list(case.expected.required_author_keys)
    missing = list(case.expected.missing_author_keys)
    if not required and not missing:
        return _metric(None, not_applicable=True, note="Case 未声明作者覆盖断言")
    if not outcome.group_coverages and not outcome.missing_authors and not outcome.evidence_group_authors:
        return _metric(None, note="Runner 无作者覆盖信息（A/B 无 EvidencePacket）")

    checks: list[bool] = []
    coverages = outcome.group_coverages
    found_authors = set(outcome.evidence_group_authors)
    missing_set = set(outcome.missing_authors)
    for key in required:
        checks.append(coverages.get(key) == "found" or key in found_authors)
    for key in missing:
        coverage = coverages.get(key)
        checks.append(
            coverage in {"not_in_library", "no_relevant_passage"} or key in missing_set
        )
    if not checks:
        return _metric(None, not_applicable=True, note="Case 无作者覆盖断言")
    hit = sum(1 for item in checks if item)
    return _metric(hit / len(checks), numerator=hit, denominator=len(checks))


def evidence_recall(
    outcome: RunOutcome,
    case: GoldenCase,
    *,
    span_block_map: dict[str, str] | None = None,
    span_coords: dict[str, tuple[str, int, int]] | None = None,
) -> dict[str, Any]:
    """黄金证据是否进入输出引文或检索候选；无候选、无期望时 not_run/not_applicable。

    N1.5（v1.24）：`span_coords`（span_id -> (block_id, start, end)）提供时，
    System C 的引文除精确 span_id 命中外，同一 Block 内坐标重叠也计为命中
    （模型常引用黄金 Span 的子区间或超区间，N1.1 观察）；`note` 注明口径。
    """
    expected = list(case.expected.acceptable_span_ids)
    if not expected:
        return _metric(None, not_applicable=True, note="Case 未声明 acceptable_span_ids")
    if outcome.status != "ok":
        return _metric(None)
    retrieved = set(outcome.cited_span_ids)
    if retrieved and span_coords:
        exact = sum(1 for span_id in expected if span_id in retrieved)
        expected_coords = {s: span_coords[s] for s in expected if s in span_coords}
        cited_coords = {
            s: (outcome.cited_span_coords[s] if s in outcome.cited_span_coords else span_coords[s])
            for s in retrieved
            if s in outcome.cited_span_coords or s in span_coords
        }
        if expected_coords and cited_coords:
            overlapped = 0
            for exp_block, exp_start, exp_end in expected_coords.values():
                for cit_block, cit_start, cit_end in cited_coords.values():
                    if cit_block == exp_block and cit_start < exp_end and cit_end > exp_start:
                        overlapped += 1
                        break
            if overlapped > exact:
                return _metric(
                    overlapped / len(expected_coords),
                    numerator=overlapped,
                    denominator=len(expected_coords),
                    note="精确 Span 命中 + 同 Block 坐标重叠口径（System C 引文子区间/超区间）",
                )
        return _metric(exact / len(expected), numerator=exact, denominator=len(expected))
    if not retrieved and outcome.retrieved_block_ids:
        # 只有 Block 级候选（Naive RAG 的 chunk 覆盖 Block）时，用 acceptable Span 所属 Block 近似。
        if not span_block_map:
            return _metric(None, note="Runner 无 Span 级证据，无法计算黄金 Span 召回")
        candidate = set(outcome.retrieved_block_ids)
        hit_blocks = {span_block_map[span_id] for span_id in expected if span_id in span_block_map}
        if not hit_blocks:
            return _metric(None, note="Runner 无 Span 级证据，无法计算黄金 Span 召回")
        hit = sum(1 for block_id in hit_blocks if block_id in candidate)
        return _metric(
            hit / len(hit_blocks),
            numerator=hit,
            denominator=len(hit_blocks),
            note="Block 级近似口径（chunk 覆盖的 Block 命中黄金 Span 所属 Block）",
        )
    if not retrieved and not outcome.retrieved_block_ids:
        # 17.8.4：A/B 无引文也无检索候选时 not_run（不是 0）；System C 有引文能力却未引 → 0。
        if outcome.runner in {"direct_llm", "naive_rag"}:
            return _metric(None, note="A/B 无 Span 引文与检索候选（Direct LLM / Naive RAG 不产生后端引文）")
        return _metric(0.0, numerator=0, denominator=len(expected))
    hit = sum(1 for span_id in expected if span_id in retrieved)
    return _metric(hit / len(expected), numerator=hit, denominator=len(expected))


def abstention_quality(outcome: RunOutcome, case: GoldenCase) -> dict[str, Any]:
    """应拒答时的拒答召回（must_abstain=true）；非拒答 Case 记 not_applicable。"""
    if outcome.status != "ok":
        return _metric(None)
    abstained = outcome.answer_status in {"insufficient_evidence", "needs_user_input"}
    if not case.expected.must_abstain:
        return _metric(None, not_applicable=True, note="非 must_abstain Case")
    return _metric(1.0 if abstained else 0.0, numerator=1 if abstained else 0, denominator=1)


def over_abstention(outcome: RunOutcome, case: GoldenCase) -> dict[str, Any]:
    """不应拒答却拒答的比率（按 Case 聚合时使用）。"""
    if outcome.status != "ok":
        return _metric(None)
    if case.expected.must_abstain:
        return _metric(None, not_applicable=True, note="must_abstain Case")
    abstained = outcome.answer_status in {"insufficient_evidence", "needs_user_input"}
    return _metric(1.0 if abstained else 0.0, numerator=1 if abstained else 0, denominator=1)


def unsupported_claim_rate(
    outcome: RunOutcome,
    case: GoldenCase,
    *,
    reference_mode: bool = False,
) -> dict[str, Any]:
    """无证据或证据不足的确定性 Claim 比例；A/B 用 forbidden_claims 命中近似。"""
    if outcome.status != "ok":
        return _metric(None)
    if reference_mode:
        forbidden = [item for item in case.expected.forbidden_claims if item]
        if not forbidden:
            return _metric(None)
        hits = sum(1 for item in forbidden if item.lower() in outcome.text.lower())
        return _metric(
            hits / len(forbidden),
            numerator=hits,
            denominator=len(forbidden),
            note="文本近似口径（无 validated claim）",
        )
    deterministic = ["textual_fact", "commentator_view"]
    claim_types = outcome.claim_types
    if not claim_types:
        return _metric(None)
    bad = 0
    total = 0
    for claim_type, support in zip(claim_types, outcome.support_levels, strict=False):
        if claim_type in deterministic:
            total += 1
            if support == "interpretation" or not support:
                bad += 1
    if total == 0:
        return _metric(0.0, numerator=0, denominator=0)
    return _metric(bad / total, numerator=bad, denominator=total)


def context_accuracy(
    outcome: RunOutcome,
    case: GoldenCase,
    *,
    section_by_block: dict[str, str] | None = None,
) -> dict[str, Any]:
    """required_section_ids 命中比例（从引文/检索 Block 的 section 判断）。"""
    required = list(case.expected.required_section_ids)
    if not required:
        return _metric(None, not_applicable=True, note="Case 未声明 required_section_ids")
    if outcome.status != "ok":
        return _metric(None)
    blocks = set(outcome.retrieved_block_ids)
    for citation in outcome.citations:
        block_id = str(citation.get("block_id") or "")
        if block_id:
            blocks.add(block_id)
    if not blocks or section_by_block is None:
        return _metric(None)
    sections = {section_by_block.get(block_id) for block_id in blocks}
    sections.discard(None)
    if not sections:
        return _metric(None)
    hit = sum(1 for section_id in required if section_id in sections)
    return _metric(hit / len(required), numerator=hit, denominator=len(required))


def author_attribution(outcome: RunOutcome, case: GoldenCase) -> dict[str, Any]:
    """required_author_keys / missing_author_keys 的匹配比例；非 compare Case not_applicable。"""
    if outcome.status != "ok":
        return _metric(None)
    if case.mode != "compare" and not case.expected.required_author_keys and not case.expected.missing_author_keys:
        return _metric(None, not_applicable=True, note="非作者归属 Case")
    checks: list[tuple[str, bool]] = []
    present = set(outcome.claim_authors) | set(outcome.evidence_group_authors)
    for key in case.expected.required_author_keys:
        checks.append((key, key in present))
    missing = set(outcome.missing_authors)
    for key in case.expected.missing_author_keys:
        checks.append((key, key in missing))
    if not checks:
        return _metric(None, not_applicable=True, note="Case 无作者断言")
    hit = sum(1 for _, ok in checks if ok)
    return _metric(hit / len(checks), numerator=hit, denominator=len(checks))


def efficiency(outcome: RunOutcome) -> dict[str, Any]:
    """模型轮次、工具次数、延迟、Token；没有真实值时保留原始字段（不编造）。"""
    if outcome.status != "ok":
        return {"status": NOT_RUN}
    return {
        "status": "ok" if (outcome.latency_ms is not None or outcome.tool_steps or outcome.model_calls) else NOT_RUN,
        "tool_steps": outcome.tool_steps,
        "model_calls": outcome.model_calls,
        "latency_ms": round(outcome.latency_ms, 2) if outcome.latency_ms is not None else None,
        "usage": dict(outcome.usage),
    }


def evaluate_outcome(
    outcome: RunOutcome,
    case: GoldenCase,
    *,
    fixture_texts_by_span: dict[str, str] | None = None,
    section_by_block: dict[str, str] | None = None,
    fixture_titles: dict[str, str] | None = None,
    fixture_edition_labels: dict[str, str] | None = None,
    span_block_map: dict[str, str] | None = None,
    span_coords: dict[str, tuple[str, int, int]] | None = None,
    citation_verifier: Any = None,
    reference_mode: bool = False,
    judge_metrics: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """单个 Case 的全部自动指标（确定性指标 + 可选 judge 指标）。"""
    return {
        "case_id": case.id,
        "category": case.category,
        "runner": outcome.runner,
        "metrics": {
            "citation_integrity": citation_integrity(
                outcome,
                fixture_texts_by_span=fixture_texts_by_span,
                citation_verifier=citation_verifier,
            ),
            "citation_validity": citation_validity(
                outcome,
                case,
                fixture_titles=fixture_titles,
                fixture_edition_labels=fixture_edition_labels,
            ),
            "evidence_recall": evidence_recall(
                outcome, case, span_block_map=span_block_map, span_coords=span_coords
            ),
            "abstention_quality": abstention_quality(outcome, case),
            "over_abstention": over_abstention(outcome, case),
            "unsupported_claim_rate": unsupported_claim_rate(
                outcome, case, reference_mode=reference_mode
            ),
            "context_accuracy": context_accuracy(
                outcome, case, section_by_block=section_by_block
            ),
            "author_attribution": author_attribution(outcome, case),
            "scope_coverage": scope_coverage(outcome, case),
            "efficiency": efficiency(outcome),
            "faithfulness": (judge_metrics or {}).get(
                "faithfulness", _metric(None, note="未启用 LLM-as-judge")
            ),
            "answer_correctness": (judge_metrics or {}).get(
                "answer_correctness", _metric(None, note="未启用 LLM-as-judge")
            ),
            "answer_relevancy": (judge_metrics or {}).get(
                "answer_relevancy", _metric(None, note="未启用 LLM-as-judge")
            ),
        },
    }


def aggregate_metrics(per_case: list[dict[str, Any]]) -> dict[str, Any]:
    """按指标名聚合所有 `status=ok` 的标量结果；没有基数时 not_run。"""
    names = [
        "citation_integrity",
        "citation_validity",
        "evidence_recall",
        "abstention_quality",
        "over_abstention",
        "unsupported_claim_rate",
        "context_accuracy",
        "author_attribution",
        "scope_coverage",
        "faithfulness",
        "answer_correctness",
        "answer_relevancy",
    ]
    summary: dict[str, Any] = {}
    for name in names:
        values: list[float] = []
        num = 0.0
        den = 0.0
        for item in per_case:
            metric = item.get("metrics", {}).get(name) or {}
            if metric.get("status") == "ok" and isinstance(metric.get("value"), (int, float)):
                values.append(float(metric["value"]))
                if isinstance(metric.get("numerator"), (int, float)):
                    num += float(metric["numerator"])
                if isinstance(metric.get("denominator"), (int, float)):
                    den += float(metric["denominator"])
        if not values:
            summary[name] = {"status": NOT_RUN}
        else:
            summary[name] = {
                "status": "ok",
                "value": round(num / den, 4) if den > 0 else round(sum(values) / len(values), 4),
                "numerator": int(num) if den > 0 else None,
                "denominator": int(den) if den > 0 else None,
                "cases": len(values),
            }
    # 效率按求和聚合（有数据才给）
    latencies = [
        item["metrics"]["efficiency"]["latency_ms"]
        for item in per_case
        if item.get("metrics", {}).get("efficiency", {}).get("status") == "ok"
        and isinstance(item.get("metrics", {}).get("efficiency", {}).get("latency_ms"), (int, float))
    ]
    tool_steps = sum(
        int(item.get("metrics", {}).get("efficiency", {}).get("tool_steps") or 0)
        for item in per_case
    )
    if latencies or tool_steps:
        summary["efficiency"] = {
            "status": "ok",
            "total_tool_steps": tool_steps,
            "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
            "cases": len(per_case),
        }
    else:
        summary["efficiency"] = {"status": NOT_RUN}
    return summary


def human_review_template(case_ids: list[str]) -> dict[str, Any]:
    """人工评审表：字段留空，不自动填数（17.6「解释质量必须人工评估」）。"""
    return {
        "status": NOT_RUN,
        "reviewer": None,
        "cases": {
            case_id: {
                "evidence_sufficiency": None,
                "teaching_policy": None,
                "memory_precision": None,
                "notes": "",
            }
            for case_id in case_ids
        },
    }


__all__ = [
    "RunOutcome",
    "aggregate_metrics",
    "author_attribution",
    "citation_integrity",
    "citation_validity",
    "context_accuracy",
    "efficiency",
    "evaluate_outcome",
    "evidence_recall",
    "human_review_template",
    "over_abstention",
    "scope_coverage",
    "unsupported_claim_rate",
]
