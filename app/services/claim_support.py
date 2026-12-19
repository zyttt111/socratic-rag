"""Claim→Span 确定性支持度（DEVELOPMENT_SPEC 12.1，M13b/v1.12）。

- 支持度只依赖 `claim_type`、`frame` 与所引用 Span 的 `source_role`，不调用模型；
- `discussion_mode=true` 时全部记为 `no_text_basis`；
- judge 抽样是可选审计（`SUPPORT_JUDGE_ENABLED`），结果写 `support_audit`，
  不改写 `support` 或 `citations`（D81）。
"""

from __future__ import annotations

import json
from typing import Any

from app.domain.enums import SourceRole, StudyMode
from app.domain.models import Claim, EvidenceItem, StudyAnswer

SUPPORT_LEVELS = (
    "direct_text",
    "commentary",
    "anchored_interpretation",
    "interpretation",
    "synthesis",
    "open_question",
    "no_text_basis",
)

_PRIMARY = SourceRole.PRIMARY_TEXT.value
_COMMENTARY = {
    SourceRole.TRANSLATOR_NOTE.value,
    SourceRole.SECONDARY_INTERPRETATION.value,
}


def claim_support_level(
    claim: Claim,
    role_by_span: dict[str, str],
    *,
    discussion_mode: bool = False,
    mode: StudyMode = StudyMode.LOCATE,
) -> str:
    """单条 Claim 的确定性支持度（规则表见 spec 12.1 v1.12）。"""
    if discussion_mode:
        return "no_text_basis"
    roles = [role_by_span[span_id] for span_id in claim.evidence_span_ids if span_id in role_by_span]
    has_span = bool(roles)

    if claim.frame in {"comparison", "synthesis"} and has_span:
        return "synthesis"
    if claim.claim_type == "open_question":
        return "open_question"
    if claim.claim_type == "textual_fact":
        if _PRIMARY in roles:
            return "direct_text"
        return "interpretation"
    if claim.claim_type == "commentator_view":
        if any(role in _COMMENTARY for role in roles):
            return "commentary"
        return "interpretation"
    # ai_interpretation
    if has_span:
        return "anchored_interpretation"
    return "interpretation"


def compute_supports(
    answer: StudyAnswer,
    *,
    role_by_span: dict[str, str],
    mode: StudyMode,
) -> list[str]:
    discussion_mode = bool(answer.discussion_mode or answer.general_discussion is not None)
    return [
        claim_support_level(claim, role_by_span, discussion_mode=discussion_mode, mode=mode)
        for claim in answer.claims
    ]


def role_map_from_items(items: list[EvidenceItem]) -> dict[str, str]:
    return {item.span_id: item.source_role.value for item in items}


async def sample_support_audit(
    *,
    answer: StudyAnswer,
    items: list[EvidenceItem],
    gateway: Any,
    question: str,
) -> list[dict[str, str]]:
    """可选 judge 抽样（默认关闭）：对每条 Claim 返回 supported／partial／unsupported。

    只做审计，不改写 final_payload 的 support 与 citations；调用失败时返回空列表。
    """
    from app.domain.harness import ModelRequest
    from app.harness.model_gateway import GatewayError

    item_by_span = {item.span_id: item for item in items}
    claims_payload = []
    for index, claim in enumerate(answer.claims, start=1):
        claims_payload.append(
            {
                "claim_id": f"claim_{index}",
                "text": claim.text,
                "claim_type": claim.claim_type,
                "evidence": [
                    {
                        "span_id": span_id,
                        "exact_text": item_by_span[span_id].exact_text
                        if span_id in item_by_span
                        else "",
                    }
                    for span_id in claim.evidence_span_ids
                ],
            }
        )
    if not claims_payload:
        return []
    system = (
        "你是证据支持度审核员。只能依据给定引文原文判断每条 Claim 是否被证据支持，"
        "不要使用外部知识。输出 JSON 数组，每项 "
        '{"claim_id": "...", "verdict": "supported|partial|unsupported", "reason": "..."}。'
    )
    user = json.dumps(
        {"question": question, "claims": claims_payload}, ensure_ascii=False
    )
    try:
        response = await gateway.complete(
            ModelRequest(
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                tools=[],
            )
        )
    except GatewayError:
        return []
    content = str(response.assistant_message.get("content") or "").strip()
    if content.startswith("```"):
        lines = content.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            content = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    audit: list[dict[str, str]] = []
    valid_verdicts = {"supported", "partial", "unsupported"}
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        claim_id = str(entry.get("claim_id") or "")
        verdict = str(entry.get("verdict") or "")
        if not claim_id or verdict not in valid_verdicts:
            continue
        audit.append(
            {
                "claim_id": claim_id,
                "verdict": verdict,
                "reason": str(entry.get("reason") or ""),
            }
        )
    return audit


__all__ = [
    "SUPPORT_LEVELS",
    "claim_support_level",
    "compute_supports",
    "role_map_from_items",
    "sample_support_audit",
]
