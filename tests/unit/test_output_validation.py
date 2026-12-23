"""M13a 确定性回答校验（spec 11.4、11.10、12.1，v1.11）：纯函数测试，不依赖数据库。"""

from __future__ import annotations

import json

import pytest

from app.agent import output as output_service
from app.domain.enums import AnswerStatus, SourceRole, StudyMode
from app.domain.models import (
    BookScope,
    Claim,
    EvidenceGroup,
    EvidenceItem,
    EvidencePacket,
    GeneralDiscussion,
    StudyAnswer,
)


def _item(
    span_id: str,
    *,
    author_key: str = "plato",
    source_role: SourceRole = SourceRole.PRIMARY_TEXT,
) -> EvidenceItem:
    return EvidenceItem(
        span_id=span_id,
        document_id="doc_x",
        author_key=author_key,
        work_title="理想国",
        section_path=["第七卷"],
        block_id=f"blk_{span_id}",
        start=0,
        end=4,
        exact_text="原文切片",
        source_role=source_role,
    )


def _packet(
    items: list[EvidenceItem] | None = None,
    *,
    author_key: str = "plato",
    coverage: str = "found",
    missing_authors: list[str] | None = None,
) -> EvidencePacket:
    group = EvidenceGroup(
        author_key=author_key,
        author_name="柏拉图",
        work_ids=["work_x"],
        items=items or [],
        coverage=coverage,  # type: ignore[arg-type]
    )
    return EvidencePacket(
        scope=BookScope(),
        groups=[group],
        missing_authors=list(missing_authors or []),
    )


def _answer(
    *,
    status: AnswerStatus = AnswerStatus.ANSWERED,
    claims: list[Claim] | None = None,
    discussion_mode: bool = False,
    general_discussion: GeneralDiscussion | None = None,
    unresolved_issues: list[str] | None = None,
) -> StudyAnswer:
    return StudyAnswer(
        status=status,
        claims=list(claims or []),
        discussion_mode=discussion_mode,
        general_discussion=general_discussion,
        unresolved_issues=list(unresolved_issues or []),
    )


def _codes(result: output_service.ValidationResult) -> list[str]:
    return [error.code for error in result.errors]


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def test_parse_study_answer_accepts_plain_and_fenced_json():
    payload = {
        "status": "answered",
        "claims": [
            {
                "text": "洞穴寓言位于第七卷。",
                "claim_type": "textual_fact",
                "frame": "per_author",
                "author_key": "plato",
                "evidence_span_ids": ["span_x"],
            }
        ],
    }
    plain = output_service.parse_study_answer(json.dumps(payload, ensure_ascii=False))
    assert plain.status == AnswerStatus.ANSWERED
    assert plain.claims[0].author_key == "plato"
    fenced = output_service.parse_study_answer(
        "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
    )
    assert fenced.claims[0].text == "洞穴寓言位于第七卷。"


@pytest.mark.parametrize(
    "text",
    ["", "   ", "不是 JSON", "[1, 2]", json.dumps({"status": "bogus"})],
)
def test_parse_study_answer_rejects_invalid_text(text: str):
    with pytest.raises(output_service.StudyAnswerFormatError):
        output_service.parse_study_answer(text)


def test_study_answer_schema_is_study_answer_json_schema():
    schema = output_service.study_answer_schema()
    assert schema["title"] == "StudyAnswer"
    assert "claims" in schema["properties"]


# ---------------------------------------------------------------------------
# 白名单与完整性
# ---------------------------------------------------------------------------


def test_valid_answer_with_primary_span_passes():
    packet = _packet([_item("span_1")])
    answer = _answer(
        claims=[
            Claim(
                text="洞穴寓言位于第七卷。",
                claim_type="textual_fact",
                author_key="plato",
                evidence_span_ids=["span_1"],
            )
        ]
    )
    result = output_service.validate_answer(answer, evidence_packets=[packet], mode=StudyMode.LOCATE)
    assert result.ok is True
    assert result.errors == []
    assert result.answer is answer


def test_unknown_span_not_in_library_is_unfixable():
    packet = _packet([_item("span_1")])
    answer = _answer(
        claims=[
            Claim(
                text="编造",
                claim_type="textual_fact",
                author_key="plato",
                evidence_span_ids=["span_forged"],
            )
        ]
    )
    result = output_service.validate_answer(
        answer, evidence_packets=[packet], mode=StudyMode.LOCATE
    )
    assert result.ok is False
    error = result.errors[0]
    assert error.code == "unknown_span"
    assert error.fixable is False
    assert error.span_ids == ["span_forged"]


def test_span_in_library_but_not_whitelisted_is_fixable():
    packet = _packet([_item("span_1")])
    answer = _answer(
        claims=[
            Claim(
                text="引用了未读取的 Span",
                claim_type="textual_fact",
                author_key="plato",
                evidence_span_ids=["span_other"],
            )
        ]
    )
    result = output_service.validate_answer(
        answer,
        evidence_packets=[packet],
        mode=StudyMode.LOCATE,
        known_span_ids={"span_other"},
    )
    assert result.ok is False
    assert result.errors[0].code == "unknown_span"
    assert result.errors[0].fixable is True


def test_hash_error_is_unfixable_and_cannot_be_bypassed():
    packet = _packet([_item("span_1")])
    answer = _answer(
        claims=[
            Claim(
                text="引用被篡改的原文",
                claim_type="textual_fact",
                author_key="plato",
                evidence_span_ids=["span_1"],
            )
        ]
    )
    result = output_service.validate_answer(
        answer,
        evidence_packets=[packet],
        mode=StudyMode.LOCATE,
        span_integrity={"span_1": False},
    )
    assert result.ok is False
    assert result.errors[0].code == "span_integrity_error"
    assert result.errors[0].fixable is False


def test_answered_without_evidence_is_rejected():
    answer = _answer(claims=[])
    result = output_service.validate_answer(
        answer, evidence_packets=[_packet([_item("span_1")])], mode=StudyMode.LOCATE
    )
    assert result.ok is False
    assert "answered_without_evidence" in _codes(result)


# ---------------------------------------------------------------------------
# Claim 类型与来源身份
# ---------------------------------------------------------------------------


def test_ai_interpretation_labeled_textual_fact_is_rejected():
    packet = _packet([_item("span_1", source_role=SourceRole.AI_INTERPRETATION)])
    answer = _answer(
        claims=[
            Claim(
                text="这是原文事实",
                claim_type="textual_fact",
                author_key="plato",
                evidence_span_ids=["span_1"],
            )
        ]
    )
    result = output_service.validate_answer(answer, evidence_packets=[packet], mode=StudyMode.LOCATE)
    assert result.ok is False
    assert "claim_type_mismatch" in _codes(result)


def test_textual_fact_requires_primary_text_span():
    packet = _packet([_item("span_note", source_role=SourceRole.TRANSLATOR_NOTE)])
    answer = _answer(
        claims=[
            Claim(
                text="把译注当原文",
                claim_type="textual_fact",
                author_key="plato",
                evidence_span_ids=["span_note"],
            )
        ]
    )
    result = output_service.validate_answer(answer, evidence_packets=[packet], mode=StudyMode.LOCATE)
    assert "claim_type_mismatch" in _codes(result)


def test_commentator_view_requires_commentary_span():
    packet = _packet([_item("span_1", source_role=SourceRole.PRIMARY_TEXT)])
    answer = _answer(
        claims=[
            Claim(
                text="研究者观点",
                claim_type="commentator_view",
                author_key="plato",
                evidence_span_ids=["span_1"],
            )
        ]
    )
    result = output_service.validate_answer(answer, evidence_packets=[packet], mode=StudyMode.LOCATE)
    assert "claim_type_mismatch" in _codes(result)


def test_per_author_claim_cannot_cite_other_author_span():
    plato = _packet([_item("span_p", author_key="plato")], author_key="plato")
    zhuang = _packet([_item("span_z", author_key="zhuang")], author_key="zhuang")
    answer = _answer(
        claims=[
            Claim(
                text="越界",
                claim_type="textual_fact",
                frame="per_author",
                author_key="plato",
                evidence_span_ids=["span_z"],
            )
        ]
    )
    result = output_service.validate_answer(
        answer, evidence_packets=[plato, zhuang], mode=StudyMode.COMPARE
    )
    assert result.ok is False
    assert "claim_author_missing" in _codes(result)


def test_synthesis_claim_cannot_cite_unretrieved_author():
    plato = _packet([_item("span_p", author_key="plato")], author_key="plato")
    zhuang = _packet(
        [_item("span_z", author_key="zhuang")],
        author_key="zhuang",
        coverage="no_relevant_passage",
    )
    answer = _answer(
        claims=[
            Claim(
                text="综合",
                claim_type="ai_interpretation",
                frame="synthesis",
                evidence_span_ids=["span_z"],
            )
        ]
    )
    result = output_service.validate_answer(
        answer,
        evidence_packets=[plato, zhuang],
        mode=StudyMode.COMPARE,
    )
    assert result.ok is False
    assert "synthesis_out_of_scope" in _codes(result)


def test_compare_per_author_claim_for_author_without_evidence_is_rejected():
    plato = _packet([_item("span_p", author_key="plato")], author_key="plato")
    zhuang = _packet([], author_key="zhuang", coverage="no_relevant_passage")
    answer = _answer(
        claims=[
            Claim(
                text="庄子认为",
                claim_type="ai_interpretation",
                frame="per_author",
                author_key="zhuang",
                evidence_span_ids=[],
            )
        ]
    )
    result = output_service.validate_answer(
        answer, evidence_packets=[plato, zhuang], mode=StudyMode.COMPARE
    )
    assert "no_evidence_for_author" in _codes(result)


# ---------------------------------------------------------------------------
# 一般性讨论与缺失作者
# ---------------------------------------------------------------------------


def test_general_discussion_without_user_request_is_rejected():
    answer = _answer(
        status=AnswerStatus.INSUFFICIENT_EVIDENCE,
        general_discussion=GeneralDiscussion(text="模型自行讨论"),
    )
    result = output_service.validate_answer(
        answer, evidence_packets=[_packet()], mode=StudyMode.LOCATE
    )
    assert result.ok is False
    assert "general_discussion_invalid" in _codes(result)


def test_general_discussion_requested_without_claims_passes():
    answer = _answer(
        status=AnswerStatus.INSUFFICIENT_EVIDENCE,
        general_discussion=GeneralDiscussion(text="用户显式选择的一般性讨论"),
    )
    result = output_service.validate_answer(
        answer,
        evidence_packets=[_packet()],
        mode=StudyMode.LOCATE,
        discussion_requested=True,
    )
    assert result.ok is True


def test_general_discussion_textual_fact_is_unfixable():
    answer = _answer(
        status=AnswerStatus.INSUFFICIENT_EVIDENCE,
        claims=[
            Claim(
                text="无依据的原文结论",
                claim_type="textual_fact",
                author_key="plato",
                evidence_span_ids=[],
            )
        ],
        general_discussion=GeneralDiscussion(text="讨论"),
    )
    result = output_service.validate_answer(
        answer,
        evidence_packets=[_packet()],
        mode=StudyMode.LOCATE,
        discussion_requested=True,
    )
    assert result.ok is False
    errors = [e for e in result.errors if e.code == "general_discussion_invalid"]
    assert errors and all(e.fixable is False for e in errors if e.message.startswith("一般性讨论不得"))


def test_version_conflict_requires_declared_difference():
    first = _item("span_a").model_copy(update={"document_id": "doc_a"})
    second = _item("span_b").model_copy(update={"document_id": "doc_b"})
    packet = _packet([first, second])
    answer = _answer(
        claims=[
            Claim(
                text="两个版本都谈到了洞穴。",
                claim_type="textual_fact",
                author_key="plato",
                evidence_span_ids=["span_a", "span_b"],
            )
        ]
    )
    result = output_service.validate_answer(answer, evidence_packets=[packet], mode=StudyMode.LOCATE)
    conflict = [e for e in result.errors if e.code == "version_conflict"]
    assert conflict and conflict[0].fixable is True
    assert "version_difference:doc_a,doc_b" in conflict[0].message

    declared = _answer(
        claims=answer.claims,
        unresolved_issues=["version_difference:doc_a,doc_b 两个版本措辞不同。"],
    )
    result2 = output_service.validate_answer(declared, evidence_packets=[packet], mode=StudyMode.LOCATE)
    assert "version_conflict" not in _codes(result2)

    # 单一 Document 不触发
    single = _answer(
        claims=[
            Claim(
                text="只引用一个版本。",
                claim_type="textual_fact",
                author_key="plato",
                evidence_span_ids=["span_a"],
            )
        ]
    )
    result3 = output_service.validate_answer(single, evidence_packets=[packet], mode=StudyMode.LOCATE)
    assert "version_conflict" not in _codes(result3)


def test_missing_author_must_be_declared():
    packet = _packet(
        [],
        author_key="plato",
        coverage="not_in_library",
        missing_authors=["plato"],
    )
    answer = _answer(
        status=AnswerStatus.INSUFFICIENT_EVIDENCE,
        unresolved_issues=[],
    )
    result = output_service.validate_answer(
        answer, evidence_packets=[packet], mode=StudyMode.COMPARE
    )
    assert "missing_author_unaccounted" in _codes(result)

    declared = _answer(
        status=AnswerStatus.INSUFFICIENT_EVIDENCE,
        unresolved_issues=["当前书库没有柏拉图的作品。"],
    )
    result2 = output_service.validate_answer(
        declared, evidence_packets=[packet], mode=StudyMode.COMPARE
    )
    assert result2.ok is True


# ---------------------------------------------------------------------------
# final_payload 组装
# ---------------------------------------------------------------------------


def test_build_final_payload_links_claims_to_citations():
    packet = _packet([_item("span_1"), _item("span_2")])
    answer = _answer(
        claims=[
            Claim(
                text="第一处",
                claim_type="textual_fact",
                author_key="plato",
                evidence_span_ids=["span_1", "span_2"],
            ),
            Claim(
                text="第二处",
                claim_type="ai_interpretation",
                author_key="plato",
                evidence_span_ids=["span_2"],
            ),
        ]
    )
    citations = [
        {"citation_id": "cit_1", "span_id": "span_1"},
        {"citation_id": "cit_2", "span_id": "span_2"},
    ]
    payload = output_service.build_final_payload(
        run_id="run_x",
        answer=answer,
        evidence_packets=[packet],
        mode=StudyMode.LOCATE,
        citations=citations,
    )
    assert payload["run_id"] == "run_x"
    assert payload["status"] == "answered"
    assert [block["claim_id"] for block in payload["answer_blocks"]] == ["claim_1", "claim_2"]
    assert payload["answer_blocks"][0]["citation_ids"] == ["cit_1", "cit_2"]
    assert payload["answer_blocks"][1]["citation_ids"] == ["cit_2"]
    assert payload["citations"] == citations
    assert payload["discussion_mode"] is False
    assert payload["teaching"] is None
    assert payload["memory_proposals"] == []
    assert payload["missing_authors"] == []


def test_build_final_payload_discussion_mode_has_no_citations_and_disclaimer():
    packet = _packet([_item("span_1")])
    answer = _answer(
        status=AnswerStatus.INSUFFICIENT_EVIDENCE,
        discussion_mode=True,
        general_discussion=GeneralDiscussion(text="一般性讨论正文"),
    )
    payload = output_service.build_final_payload(
        run_id="run_x",
        answer=answer,
        evidence_packets=[packet],
        mode=StudyMode.LOCATE,
        citations=[{"citation_id": "cit_1", "span_id": "span_1"}],
    )
    assert payload["discussion_mode"] is True
    assert payload["citations"] == []
    assert payload["warnings"] == ["该段为一般性讨论，无当前书库原文依据。"]


def test_build_final_payload_reports_missing_authors():
    packet = _packet([], author_key="plato", coverage="not_in_library", missing_authors=["plato"])
    answer = _answer(status=AnswerStatus.INSUFFICIENT_EVIDENCE)
    payload = output_service.build_final_payload(
        run_id="run_x",
        answer=answer,
        evidence_packets=[packet],
        mode=StudyMode.COMPARE,
        citations=[],
    )
    assert payload["missing_authors"] == ["plato"]
    assert payload["evidence_groups"][0]["coverage"] == "not_in_library"


def test_compare_synthesis_claim_must_be_ai_interpretation():
    plato = _packet([_item("span_p", author_key="plato")], author_key="plato")
    zhuang = _packet([_item("span_z", author_key="zhuang")], author_key="zhuang")
    answer = _answer(
        claims=[
            Claim(
                text="两者都把表象当作不真实的。",
                claim_type="textual_fact",
                frame="synthesis",
                evidence_span_ids=["span_p", "span_z"],
            )
        ]
    )
    result = output_service.validate_answer(
        answer, evidence_packets=[plato, zhuang], mode=StudyMode.COMPARE
    )
    assert result.ok is False
    assert "synthesis_type_mismatch" in _codes(result)


def test_compare_claim_outside_requested_authors_is_rejected():
    plato = _packet([_item("span_p", author_key="plato")], author_key="plato")
    zhuang = _packet([_item("span_z", author_key="zhuang")], author_key="zhuang")
    answer = _answer(
        claims=[
            Claim(
                text="综合",
                claim_type="ai_interpretation",
                frame="synthesis",
                evidence_span_ids=["span_p", "span_z"],
            )
        ]
    )
    from app.services.teaching import TeachingValidationContext

    result = output_service.validate_answer(
        answer,
        evidence_packets=[plato, zhuang],
        mode=StudyMode.COMPARE,
        teaching_context=TeachingValidationContext(requested_authors=("plato",)),
    )
    assert result.ok is False
    assert "synthesis_out_of_scope" in _codes(result)


def test_socratic_open_question_only_answer_is_allowed_without_evidence():
    packet = _packet([_item("span_1")])
    answer = _answer(
        claims=[
            Claim(
                text="你认为火光象征什么？",
                claim_type="open_question",
                author_key="plato",
                evidence_span_ids=[],
            )
        ]
    )
    from app.services.teaching import TeachingValidationContext

    ok = output_service.validate_answer(
        answer,
        evidence_packets=[packet],
        mode=StudyMode.SOCRATIC,
        teaching_context=TeachingValidationContext(hint_level=0),
    )
    assert ok.ok is True

    # 非 open_question 的回答仍要求证据
    bad = _answer(
        claims=[
            Claim(
                text="洞穴寓言讲的是理念世界。",
                claim_type="ai_interpretation",
                author_key="plato",
                evidence_span_ids=[],
            )
        ]
    )
    rejected = output_service.validate_answer(
        bad, evidence_packets=[packet], mode=StudyMode.LOCATE
    )
    assert "answered_without_evidence" in _codes(rejected)
