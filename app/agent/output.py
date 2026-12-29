"""M13a 确定性回答校验（DEVELOPMENT_SPEC 11.4、11.10、12.1，v1.11）。

- 解析模型最终消息为 `StudyAnswer`（严格 JSON + Pydantic）；
- Span 白名单限定为本次 Run 的 `EvidencePacket`（只认 `read_span` 实际返回的 `span_id`）；
- 区分可修复（`fixable=True`，M12 图可进入 repair）与不可修复（哈希错误、未知 Span、
  一般性讨论升级为 `textual_fact`）；
- 组装 12.1 形状的 `final_payload`，引文文本永远来自 CitationRenderer 按坐标现切。

本模块不调用模型、不修改 Span、不写库。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field
from pydantic import ValidationError as PydanticValidationError

from app.domain.enums import AnswerStatus, SourceRole, StudyMode
from app.domain.models import (
    Claim,
    EvidenceGroup,
    EvidenceItem,
    EvidencePacket,
    StudyAnswer,
)
from app.services.claim_support import claim_support_level
from app.services.teaching import (
    SOCRATIC_HINT_MAX,
    TeachingValidationContext,
)

# Socratic 泄露的确定性阈值（spec 11.4 / 12.3）：hint_level<=2 时不得给出完整解释。
# 【苏格拉底防剧透阈值】hint_level<=2 时，解释类文本超过 120 字就判为“提前泄露完整答案”。
# 这是用长度做确定性代理指标（启发式，省 token 但非语义理解，面试被追问要主动承认它的粗糙性）。
_SOCRATIC_LEAK_CLAIM_CHARS = 120

# 12.2：`textual_fact` 必须由原文（primary_text）Span 支撑。
_PRIMARY_ROLES = frozenset({SourceRole.PRIMARY_TEXT.value})
_COMMENTARY_ROLES = frozenset(
    {
        SourceRole.SECONDARY_INTERPRETATION.value,
        SourceRole.TRANSLATOR_NOTE.value,
    }
)


class StudyAnswerFormatError(ValueError):
    """模型最终消息不是合法 `StudyAnswer` JSON。"""


class ValidationError(BaseModel):
    """一条确定性的校验失败；`fixable` 对应 spec 11.4 的两类处理。"""

    code: str
    message: str
    fixable: bool
    claim_index: int | None = None
    span_ids: list[str] = Field(default_factory=list)


class ValidationResult(BaseModel):
    ok: bool
    errors: list[ValidationError] = Field(default_factory=list)
    answer: StudyAnswer | None = None


def _strip_code_fence(text: str) -> str:
    """模型偶尔把 JSON 包在 ```json 代码块里；只剥最外层围栏，不改内容。"""
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            return "\n".join(lines[1:-1]).strip()
    return stripped


# 【第一关：形状校验】只剥掉最外层可能存在的 ```json 围栏，然后用 Pydantic 严格校验字段、枚举和类型。
# 它能保证“长得像 StudyAnswer”，但不能保证“引用的 span_id 是真的”——那要靠下面第二关 validate_answer。
def parse_study_answer(text: str) -> StudyAnswer:
    """严格 JSON → `StudyAnswer`；任何格式错误抛 `StudyAnswerFormatError`。"""
    if not isinstance(text, str) or not text.strip():
        raise StudyAnswerFormatError("模型最终消息为空，无法解析为 StudyAnswer。")
    import json

    try:
        raw = json.loads(_strip_code_fence(text))
    except json.JSONDecodeError as exc:
        raise StudyAnswerFormatError(f"模型最终消息不是合法 JSON：{exc.msg}") from None
    if not isinstance(raw, dict):
        raise StudyAnswerFormatError("StudyAnswer 顶层必须是 JSON 对象。")
    try:
        return StudyAnswer.model_validate(raw)
    except PydanticValidationError as exc:
        raise StudyAnswerFormatError(f"StudyAnswer 字段校验失败：{exc.error_count()} 处错误。") from None


def study_answer_schema() -> dict[str, Any]:
    """供 `draft_structured_answer` 的 `response_schema` 使用（spec 11.10）。"""
    return StudyAnswer.model_json_schema()


def _whitelist(evidence_packets: list[EvidencePacket]) -> dict[str, EvidenceItem]:
    items: dict[str, EvidenceItem] = {}
    for packet in evidence_packets:
        for group in packet.groups:
            for item in group.items:
                items.setdefault(item.span_id, item)
    return items


def _found_authors(evidence_packets: list[EvidencePacket]) -> set[str]:
    return {
        group.author_key
        for packet in evidence_packets
        for group in packet.groups
        if group.coverage == "found" and group.items
    }


def _missing_author_groups(evidence_packets: list[EvidencePacket]) -> dict[str, str]:
    """coverage=not_in_library 的作者 → 展示名（可能为空）。"""
    missing: dict[str, str] = {}
    for packet in evidence_packets:
        for group in packet.groups:
            if group.coverage == "not_in_library":
                missing.setdefault(group.author_key, group.author_name)
        for key in packet.missing_authors:
            missing.setdefault(key, "")
    return missing


def _version_difference_marker(document_ids: list[str]) -> str:
    """版本差异声明标记（spec 8.5 / 11.4）：`version_difference:<doc_a>,<doc_b>`。"""
    return "version_difference:" + ",".join(sorted(document_ids))


def _referenced_document_ids(
    answer: StudyAnswer, whitelist: dict[str, EvidenceItem]
) -> list[str]:
    """同一作品（作者+作品名）被引用的不同 Document（版本）列表；去重、排序。

    跨作者 compare 引用不同作者的 Document 是正常行为，不算版本冲突；
    只有同一作者同一作品的多个 Document 同时被引用时才需要声明版本差异。
    """
    by_work: dict[tuple[str, str], set[str]] = {}
    for claim in answer.claims:
        for span_id in claim.evidence_span_ids:
            item = whitelist.get(span_id)
            if item is None or not item.document_id:
                continue
            by_work.setdefault((item.author_key, item.work_title), set()).add(item.document_id)
    conflicted: set[str] = set()
    for document_ids in by_work.values():
        if len(document_ids) > 1:
            conflicted.update(document_ids)
    return sorted(conflicted)


# 【逐条主张校验规则速查】
# 1) span 哈希损坏 -> span_integrity_error（fixable=False，直接放弃或失败，绝不自动重试编造）；
# 2) 不在本次 EvidencePacket 白名单里 -> unknown_span（库里存在则 fixable=True，不存在则 False）；
# 3) textual_fact 必须至少引一个 primary_text（作者原文）Span，不能拿译注或 AI 解释冒充原文；
# 4) per_author 只能引用同一 author_key 的证据；comparison/synthesis 不能标成 textual_fact。
def _validate_claim(
    claim: Claim,
    index: int,
    *,
    mode: StudyMode,
    whitelist: dict[str, EvidenceItem],
    found_authors: set[str],
    span_integrity: dict[str, bool],
    known_span_ids: set[str],
    discussion_mode: bool,
) -> list[ValidationError]:
    errors: list[ValidationError] = []
    referenced_roles: list[str] = []
    referenced_authors: list[str] = []

    for span_id in claim.evidence_span_ids:
        if span_integrity.get(span_id) is False:
            errors.append(
                ValidationError(
                    code="span_integrity_error",
                    message="证据坐标或哈希校验失败，禁止通过修复绕过。",
                    fixable=False,
                    claim_index=index,
                    span_ids=[span_id],
                )
            )
            continue
        item = whitelist.get(span_id)
        if item is None:
            # 库中存在但未在本 Run 读取 → 可修复（补 read_span）；不存在 → 不可修复。
            in_library = span_id in known_span_ids
            errors.append(
                ValidationError(
                    code="unknown_span",
                    message=(
                        "Claim 引用了本次 Run 未读取的 Span。"
                        if in_library
                        else "Claim 引用了不存在的 Span。"
                    ),
                    fixable=in_library,
                    claim_index=index,
                    span_ids=[span_id],
                )
            )
            continue
        referenced_roles.append(item.source_role.value)
        referenced_authors.append(item.author_key)

    if claim.claim_type == "textual_fact" and not referenced_roles:
        errors.append(
            ValidationError(
                code="claim_type_mismatch",
                message="textual_fact 必须引用原文（primary_text）Span。",
                fixable=True,
                claim_index=index,
            )
        )
    elif claim.claim_type == "textual_fact" and not any(
        role in _PRIMARY_ROLES for role in referenced_roles
    ):
        errors.append(
            ValidationError(
                code="claim_type_mismatch",
                message="textual_fact 必须引用原文（primary_text）Span，不能只引用注释或研究解释。",
                fixable=True,
                claim_index=index,
            )
        )
    elif claim.claim_type == "commentator_view" and referenced_roles and not any(
        role in _COMMENTARY_ROLES for role in referenced_roles
    ):
        errors.append(
            ValidationError(
                code="claim_type_mismatch",
                message="commentator_view 必须引用注释或研究解释 Span。",
                fixable=True,
                claim_index=index,
            )
        )
    if discussion_mode and claim.claim_type == "textual_fact":
        errors.append(
            ValidationError(
                code="general_discussion_invalid",
                message="一般性讨论不得包含 textual_fact，不能把无依据内容升级为原文结论。",
                fixable=False,
                claim_index=index,
            )
        )

    if claim.frame == "per_author":
        if claim.author_key is None:
            errors.append(
                ValidationError(
                    code="claim_author_missing",
                    message="per_author Claim 必须给出 author_key。",
                    fixable=True,
                    claim_index=index,
                )
            )
        else:
            if any(author != claim.author_key for author in referenced_authors):
                errors.append(
                    ValidationError(
                        code="claim_author_missing",
                        message="per_author Claim 只能引用该作者的证据。",
                        fixable=True,
                        claim_index=index,
                        span_ids=list(claim.evidence_span_ids),
                    )
                )
            if mode == StudyMode.COMPARE and claim.author_key not in found_authors:
                errors.append(
                    ValidationError(
                        code="no_evidence_for_author",
                        message="该作者没有已检索证据，不能生成 per_author Claim。",
                        fixable=True,
                        claim_index=index,
                    )
                )
    else:
        # comparison / synthesis：被引用作者必须是已检索作者（coverage=found）的子集。
        out_of_scope = sorted({author for author in referenced_authors if author not in found_authors})
        if out_of_scope:
            errors.append(
                ValidationError(
                    code="synthesis_out_of_scope",
                    message="综合 Claim 引用了未检索作者或非 found 组的证据。",
                    fixable=True,
                    claim_index=index,
                    span_ids=list(claim.evidence_span_ids),
                )
            )
        if claim.claim_type == "textual_fact":
            errors.append(
                ValidationError(
                    code="synthesis_type_mismatch",
                    message="综合／比较 Claim 是 AI 解释，不得标为 textual_fact；请使用 ai_interpretation。",
                    fixable=True,
                    claim_index=index,
                )
            )
        if len(set(referenced_authors)) > 1 and claim.claim_type == "textual_fact":
            errors.append(
                ValidationError(
                    code="synthesis_type_mismatch",
                    message="不同作者的原文不能拼接为一条 textual_fact。",
                    fixable=True,
                    claim_index=index,
                    span_ids=list(claim.evidence_span_ids),
                )
            )
    return errors


# 【教学模式硬校验】Socratic 未退出时 hint_level=0 只允许 open_question；close_read 无后续原文却输出正文判违规；
# compare 不得引用点名作者（requested_authors）之外的证据。
def _validate_teaching_mode(
    answer: StudyAnswer,
    *,
    mode: StudyMode,
    whitelist: dict[str, EvidenceItem],
    teaching_context: TeachingValidationContext | None,
    discussion_mode: bool,
) -> list[ValidationError]:
    """教学模式专属确定性校验（M14/v1.13）：Socratic 泄露、Close Read 不续编、Compare 边界。"""
    context = teaching_context or TeachingValidationContext()
    errors: list[ValidationError] = []
    if mode == StudyMode.SOCRATIC and not discussion_mode and not context.socratic_exited:
        level = (
            SOCRATIC_HINT_MAX
            if context.hint_level is None
            else max(0, min(SOCRATIC_HINT_MAX, context.hint_level))
        )
        for index, claim in enumerate(answer.claims):
            if level == 0 and claim.claim_type != "open_question":
                errors.append(
                    ValidationError(
                        code="socratic_leak",
                        message="hint_level=0 只允许提出一个诊断问题（open_question），不得给出解释。",
                        fixable=True,
                        claim_index=index,
                    )
                )
                continue
            if (
                level <= 2
                and claim.claim_type in {"ai_interpretation", "commentator_view"}
                and len(claim.text.strip()) > _SOCRATIC_LEAK_CLAIM_CHARS
            ):
                errors.append(
                    ValidationError(
                        code="socratic_leak",
                        message="当前 hint_level 下给出了完整解释，泄露了后续提示级别才应出现的内容。",
                        fixable=True,
                        claim_index=index,
                    )
                )
    if (
        mode == StudyMode.CLOSE_READ
        and context.continuation_requested
        and not context.next_passage_available
        and answer.status == AnswerStatus.ANSWERED
        and any(claim.text.strip() for claim in answer.claims)
    ):
        errors.append(
            ValidationError(
                code="continuation_not_available",
                message="当前段落之后没有后续原文，不得续编；请明确说明并拒答。",
                fixable=True,
            )
        )
    if mode == StudyMode.COMPARE:
        requested = set(context.requested_authors or ())
        if requested:
            for index, claim in enumerate(answer.claims):
                out_of_declared = sorted(
                    {
                        author
                        for author in (
                            whitelist[span_id].author_key
                            for span_id in claim.evidence_span_ids
                            if span_id in whitelist
                        )
                        if author not in requested
                    }
                )
                if out_of_declared:
                    errors.append(
                        ValidationError(
                            code="synthesis_out_of_scope",
                            message="Claim 引用了未点名作者（requested_authors 之外）的证据。",
                            fixable=True,
                            claim_index=index,
                            span_ids=list(claim.evidence_span_ids),
                        )
                    )
    return errors


# 【第二关：业务与证据纯函数校验】全程不调模型、不写数据库，可单测、可复现、零成本。
# 额外把关：模型不能自作主张切 discussion_mode（必须用户显式请求）；discussion 模式禁止引用任何 Span 且必须带免责声明；
# answered 至少有一条 Claim 带证据（纯 open_question 除外）；同作品跨版本引用必须在 unresolved_issues 声明 version_difference。
def validate_answer(
    answer: StudyAnswer,
    *,
    evidence_packets: list[EvidencePacket],
    mode: StudyMode,
    span_integrity: dict[str, bool] | None = None,
    known_span_ids: set[str] | None = None,
    discussion_requested: bool = False,
    teaching_context: TeachingValidationContext | None = None,
) -> ValidationResult:
    """确定性校验（spec 11.4、11.10）；纯函数，不调用模型、不写库。"""
    whitelist = _whitelist(evidence_packets)
    found_authors = _found_authors(evidence_packets)
    missing_authors = _missing_author_groups(evidence_packets)
    integrity = span_integrity or {}
    known = known_span_ids or set()
    discussion_mode = bool(answer.discussion_mode or answer.general_discussion is not None)
    errors: list[ValidationError] = []

    if answer.general_discussion is not None and not discussion_requested:
        errors.append(
            ValidationError(
                code="general_discussion_invalid",
                message="一般性讨论必须由用户显式选择，模型不得自行切换。",
                fixable=True,
            )
        )
    if answer.discussion_mode and answer.general_discussion is None:
        errors.append(
            ValidationError(
                code="general_discussion_invalid",
                message="discussion_mode=true 时必须提供 general_discussion。",
                fixable=True,
            )
        )
    if answer.general_discussion is not None and any(
        claim.evidence_span_ids for claim in answer.claims
    ):
        errors.append(
            ValidationError(
                code="general_discussion_invalid",
                message="一般性讨论不产生 Citation，也不得在 Claim 中引用证据。",
                fixable=True,
            )
        )
    if discussion_mode and answer.status == AnswerStatus.ANSWERED and not answer.general_discussion:
        errors.append(
            ValidationError(
                code="general_discussion_invalid",
                message="一般性讨论回答必须带 disclaimer 文本。",
                fixable=True,
            )
        )

    for index, claim in enumerate(answer.claims):
        errors.extend(
            _validate_claim(
                claim,
                index,
                mode=mode,
                whitelist=whitelist,
                found_authors=found_authors,
                span_integrity=integrity,
                known_span_ids=known,
                discussion_mode=discussion_mode,
            )
        )

    errors.extend(
        _validate_teaching_mode(
            answer,
            mode=mode,
            whitelist=whitelist,
            teaching_context=teaching_context,
            discussion_mode=discussion_mode,
        )
    )

    # 跨版本（spec 8.5 / 11.4）：引用了不同 Document 的 Span 时，必须在
    # unresolved_issues 中显式声明版本差异；否则视为「版本冲突未处理」。
    referenced_documents = _referenced_document_ids(answer, whitelist)
    if len(referenced_documents) > 1:
        marker = _version_difference_marker(referenced_documents)
        declared = " ".join(answer.unresolved_issues)
        if marker not in declared:
            errors.append(
                ValidationError(
                    code="version_conflict",
                    message=(
                        "回答引用了不同版本的原文，必须在 unresolved_issues 中说明版本差异"
                        f"（{marker}）。"
                    ),
                    fixable=True,
                )
            )

    # 只有 open_question（例如 Socratic hint_level=0 的诊断问题）不要求引用证据；
    # 其余 answered 回答必须至少有一条 Claim 引用证据。
    open_questions_only = bool(answer.claims) and all(
        claim.claim_type == "open_question" for claim in answer.claims
    )
    if (
        answer.status == AnswerStatus.ANSWERED
        and not any(claim.evidence_span_ids for claim in answer.claims)
        and not open_questions_only
    ):
        errors.append(
            ValidationError(
                code="answered_without_evidence",
                message="status=answered 但没有任何 Claim 引用证据。",
                fixable=True,
            )
        )

    # 点名但书库缺失的作者必须在 unresolved_issues 中明确声明。
    if missing_authors:
        declared = " ".join(answer.unresolved_issues)
        for author_key, author_name in missing_authors.items():
            if author_key and author_key not in declared and (
                not author_name or author_name not in declared
            ):
                errors.append(
                    ValidationError(
                        code="missing_author_unaccounted",
                        message="点名作者不在书库，回答必须明确说明缺失。",
                        fixable=True,
                    )
                )

    if errors:
        return ValidationResult(ok=False, errors=errors, answer=None)
    return ValidationResult(ok=True, errors=[], answer=answer)


def _merged_groups(evidence_packets: list[EvidencePacket]) -> list[EvidenceGroup]:
    merged: dict[str, EvidenceGroup] = {}
    order: list[str] = []
    for packet in evidence_packets:
        for group in packet.groups:
            if group.author_key not in merged:
                merged[group.author_key] = group.model_copy(deep=True)
                order.append(group.author_key)
                continue
            existing = merged[group.author_key]
            seen = {item.span_id for item in existing.items}
            existing.items.extend(item for item in group.items if item.span_id not in seen)
            for work_id in group.work_ids:
                if work_id not in existing.work_ids:
                    existing.work_ids.append(work_id)
            if group.coverage == "found":
                existing.coverage = "found"
    return [merged[key] for key in order]


# 【最终载荷组装】把通过校验的 StudyAnswer 转成前端直接可渲染的结构：
# answer_blocks（含 claim_id、support 支持度徽章、citation_ids）、evidence_groups、citations 卡片、teaching 等。
def build_final_payload(
    *,
    run_id: str,
    answer: StudyAnswer,
    evidence_packets: list[EvidencePacket],
    mode: StudyMode,
    citations: list[dict[str, Any]],
    warnings: list[str] | None = None,
    memory_proposals: list[dict[str, Any]] | None = None,
    teaching: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """组装 12.1 形状的 `final_payload`（v1.11：answer_blocks 带 claim_id/citation_ids）。"""
    citation_by_span: dict[str, str] = {}
    for citation in citations:
        span_id = str(citation.get("span_id") or "")
        citation_id = str(citation.get("citation_id") or "")
        if span_id and citation_id:
            citation_by_span.setdefault(span_id, citation_id)

    discussion_mode = bool(answer.discussion_mode or answer.general_discussion is not None)
    role_by_span: dict[str, str] = {}
    for packet in evidence_packets:
        for group in packet.groups:
            for item in group.items:
                role_by_span.setdefault(item.span_id, item.source_role.value)

    answer_blocks: list[dict[str, Any]] = []
    for index, claim in enumerate(answer.claims, start=1):
        answer_blocks.append(
            {
                "claim_id": f"claim_{index}",
                "text": claim.text,
                "claim_type": claim.claim_type,
                "frame": claim.frame,
                "author_key": claim.author_key,
                "evidence_span_ids": list(claim.evidence_span_ids),
                "citation_ids": [
                    citation_by_span[span_id]
                    for span_id in claim.evidence_span_ids
                    if span_id in citation_by_span
                ],
                "support": claim_support_level(
                    claim,
                    role_by_span,
                    discussion_mode=discussion_mode,
                    mode=mode,
                ),
            }
        )
    groups = _merged_groups(evidence_packets)
    missing_authors: list[str] = []
    for packet in evidence_packets:
        for key in packet.missing_authors:
            if key not in missing_authors:
                missing_authors.append(key)
    for group in groups:
        if group.coverage == "not_in_library" and group.author_key not in missing_authors:
            missing_authors.append(group.author_key)

    payload_warnings = list(warnings or [])
    if discussion_mode and answer.general_discussion is not None:
        disclaimer = answer.general_discussion.disclaimer
        if disclaimer and disclaimer not in payload_warnings:
            payload_warnings.append(disclaimer)

    return {
        "run_id": run_id,
        "status": answer.status.value,
        "answer_blocks": answer_blocks,
        "evidence_groups": [group.model_dump(mode="json") for group in groups],
        "citations": [] if discussion_mode else list(citations),
        "teaching": teaching,
        "discussion_mode": discussion_mode,
        "missing_authors": missing_authors,
        "memory_proposals": list(memory_proposals or []),
        "warnings": payload_warnings,
    }


__all__ = [
    "StudyAnswerFormatError",
    "ValidationError",
    "ValidationResult",
    "build_final_payload",
    "parse_study_answer",
    "study_answer_schema",
    "validate_answer",
]
