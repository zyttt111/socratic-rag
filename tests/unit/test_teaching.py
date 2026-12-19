"""M14 教学模式确定性规则（spec 12.3–12.4、8.5，v1.13）：纯函数测试，不依赖数据库。"""

from __future__ import annotations

from app.agent.output import ValidationResult, validate_answer
from app.domain.enums import AnswerStatus, SourceRole, StudyMode
from app.domain.models import (
    BookScope,
    Claim,
    EvidenceGroup,
    EvidenceItem,
    EvidencePacket,
    StudyAnswer,
)
from app.services.teaching import (
    TeachingValidationContext,
    build_teaching,
    is_continuation_request,
    is_socratic_exit_request,
    missing_authors_from_packets,
    resolve_socratic_hint,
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


def _codes(result: ValidationResult) -> list[str]:
    return [error.code for error in result.errors]


def _claim(text: str = "洞穴寓言位于第七卷。", **overrides) -> Claim:
    data = {
        "text": text,
        "claim_type": "textual_fact",
        "frame": "per_author",
        "author_key": "plato",
        "evidence_span_ids": ["span_1"],
    }
    data.update(overrides)
    return Claim(**data)


# ---------------------------------------------------------------------------
# hint_level 规则
# ---------------------------------------------------------------------------


def test_hint_starts_at_zero_and_advances_one_level_per_run():
    assert resolve_socratic_hint(
        previous_hint_level=None, requested_hint_level=None, query="这段话什么意思"
    ) == (0, False)
    assert resolve_socratic_hint(
        previous_hint_level=0, requested_hint_level=None, query="再提示一下"
    ) == (1, False)
    assert resolve_socratic_hint(
        previous_hint_level=1, requested_hint_level=None, query="还是不懂"
    ) == (2, False)
    assert resolve_socratic_hint(
        previous_hint_level=3, requested_hint_level=None, query="继续"
    ) == (4, False)
    assert resolve_socratic_hint(
        previous_hint_level=4, requested_hint_level=None, query="继续"
    ) == (4, False)


def test_client_requested_hint_level_is_not_trusted_to_skip_or_reset():
    # 客户端请求 4 不能跳级：上一轮 0 → 仍然只升到 1
    assert resolve_socratic_hint(
        previous_hint_level=0, requested_hint_level=4, query="解释"
    ) == (1, False)
    # 客户端请求 0 不能重置：上一轮 2 → 仍然升到 3
    assert resolve_socratic_hint(
        previous_hint_level=2, requested_hint_level=0, query="解释"
    ) == (3, False)
    # 第一轮恒为 0
    assert resolve_socratic_hint(
        previous_hint_level=None, requested_hint_level=4, query="解释"
    ) == (0, False)


def test_socratic_exit_phrase_grants_full_explanation():
    assert is_socratic_exit_request("请直接解释这一段")
    assert is_socratic_exit_request("直接告诉我答案")
    assert not is_socratic_exit_request("请提示我关键词")
    assert resolve_socratic_hint(
        previous_hint_level=0, requested_hint_level=None, query="请直接解释"
    ) == (4, True)


def test_continuation_phrase_detection():
    assert is_continuation_request("请继续下一段")
    assert is_continuation_request("后续原文是什么")
    assert not is_continuation_request("这句话是什么意思")


# ---------------------------------------------------------------------------
# Socratic 泄露校验
# ---------------------------------------------------------------------------


def test_socratic_level0_only_allows_open_question():
    packet = _packet([_item("span_1")])
    answer = StudyAnswer(
        status=AnswerStatus.ANSWERED,
        claims=[
            Claim(
                text="洞穴寓言位于第七卷。",
                claim_type="textual_fact",
                author_key="plato",
                evidence_span_ids=["span_1"],
            )
        ],
    )
    result = validate_answer(
        answer,
        evidence_packets=[packet],
        mode=StudyMode.SOCRATIC,
        teaching_context=TeachingValidationContext(hint_level=0),
    )
    assert result.ok is False
    assert "socratic_leak" in _codes(result)

    question = StudyAnswer(
        status=AnswerStatus.ANSWERED,
        claims=[
            Claim(
                text="你觉得洞穴寓言中的火光象征什么？",
                claim_type="open_question",
                author_key="plato",
                evidence_span_ids=["span_1"],
            )
        ],
    )
    ok = validate_answer(
        question,
        evidence_packets=[packet],
        mode=StudyMode.SOCRATIC,
        teaching_context=TeachingValidationContext(hint_level=0),
    )
    assert ok.ok is True


def test_socratic_low_level_long_interpretation_is_leak_but_exit_allows():
    packet = _packet([_item("span_1")])
    long_text = "这是一段完整的解释。" * 20
    answer = StudyAnswer(
        status=AnswerStatus.ANSWERED,
        claims=[_claim(long_text, claim_type="ai_interpretation")],
    )
    leaked = validate_answer(
        answer,
        evidence_packets=[packet],
        mode=StudyMode.SOCRATIC,
        teaching_context=TeachingValidationContext(hint_level=2),
    )
    assert leaked.ok is False
    assert "socratic_leak" in _codes(leaked)

    exited = validate_answer(
        answer,
        evidence_packets=[packet],
        mode=StudyMode.SOCRATIC,
        teaching_context=TeachingValidationContext(
            hint_level=4, socratic_exited=True
        ),
    )
    assert exited.ok is True

    level4 = validate_answer(
        answer,
        evidence_packets=[packet],
        mode=StudyMode.SOCRATIC,
        teaching_context=TeachingValidationContext(hint_level=4),
    )
    assert level4.ok is True


# ---------------------------------------------------------------------------
# Close Read 不续编
# ---------------------------------------------------------------------------


def test_close_read_continuation_without_next_passage_is_rejected():
    packet = _packet([_item("span_1")])
    answer = StudyAnswer(
        status=AnswerStatus.ANSWERED,
        claims=[_claim()],
    )
    result = validate_answer(
        answer,
        evidence_packets=[packet],
        mode=StudyMode.CLOSE_READ,
        teaching_context=TeachingValidationContext(
            continuation_requested=True, next_passage_available=False
        ),
    )
    assert result.ok is False
    assert "continuation_not_available" in _codes(result)

    # 没有要求续编时正常
    normal = validate_answer(
        answer,
        evidence_packets=[packet],
        mode=StudyMode.CLOSE_READ,
        teaching_context=TeachingValidationContext(
            continuation_requested=False, next_passage_available=False
        ),
    )
    assert normal.ok is True

    # 有后续原文时允许
    available = validate_answer(
        answer,
        evidence_packets=[packet],
        mode=StudyMode.CLOSE_READ,
        teaching_context=TeachingValidationContext(
            continuation_requested=True, next_passage_available=True
        ),
    )
    assert available.ok is True


# ---------------------------------------------------------------------------
# Compare 完整规则
# ---------------------------------------------------------------------------


def test_compare_synthesis_cannot_be_textual_fact():
    plato = _packet([_item("span_p", author_key="plato")], author_key="plato")
    zhuang = _packet([_item("span_z", author_key="zhuangzi")], author_key="zhuangzi")
    answer = StudyAnswer(
        status=AnswerStatus.ANSWERED,
        claims=[
            Claim(
                text="两人都认为实在超越表象。",
                claim_type="textual_fact",
                frame="synthesis",
                author_key=None,
                evidence_span_ids=["span_p", "span_z"],
            )
        ],
    )
    result = validate_answer(
        answer,
        evidence_packets=[plato, zhuang],
        mode=StudyMode.COMPARE,
    )
    assert result.ok is False
    assert "synthesis_type_mismatch" in _codes(result)


def test_compare_claim_cannot_cite_undelcared_author():
    plato = _packet([_item("span_p", author_key="plato")], author_key="plato")
    zhuang = _packet([_item("span_z", author_key="zhuangzi")], author_key="zhuangzi")
    answer = StudyAnswer(
        status=AnswerStatus.ANSWERED,
        claims=[
            Claim(
                text="柏拉图认为……",
                claim_type="ai_interpretation",
                frame="per_author",
                author_key="plato",
                evidence_span_ids=["span_p"],
            )
        ],
    )
    result = validate_answer(
        answer,
        evidence_packets=[plato, zhuang],
        mode=StudyMode.COMPARE,
        teaching_context=TeachingValidationContext(requested_authors=("plato",)),
    )
    assert result.ok is True

    out = StudyAnswer(
        status=AnswerStatus.ANSWERED,
        claims=[
            Claim(
                text="柏拉图认为……",
                claim_type="ai_interpretation",
                frame="per_author",
                author_key="plato",
                evidence_span_ids=["span_p", "span_z"],
            )
        ],
    )
    out_of_declared = validate_answer(
        out,
        evidence_packets=[plato, zhuang],
        mode=StudyMode.COMPARE,
        teaching_context=TeachingValidationContext(requested_authors=("plato",)),
    )
    assert out_of_declared.ok is False
    assert "claim_author_missing" in _codes(out_of_declared) or (
        "synthesis_out_of_scope" in _codes(out_of_declared)
    )


def test_missing_authors_from_packets_includes_not_found_and_no_passage():
    packet = _packet([], author_key="zhuangzi", coverage="not_in_library")
    packet.groups.append(
        EvidenceGroup(
            author_key="plato",
            author_name="柏拉图",
            work_ids=[],
            items=[],
            coverage="found",
        )
    )
    assert missing_authors_from_packets([packet]) == ["zhuangzi"]


def test_build_teaching_locates_null_and_modes_shaped():
    assert build_teaching(StudyMode.LOCATE) is None
    socratic = build_teaching(StudyMode.SOCRATIC, hint_level=0)
    assert socratic == {
        "mode": "socratic",
        "hint_level": 0,
        "next_hint_level": 1,
        "socratic_exited": False,
    }
    assert build_teaching(StudyMode.CLOSE_READ, close_read_next_available=False) == {
        "mode": "close_read",
        "next_passage_available": False,
    }
    compare = build_teaching(
        StudyMode.COMPARE,
        requested_authors=["plato", "zhuangzi"],
        missing_authors=["zhuangzi"],
    )
    assert compare["mode"] == "compare"
    assert compare["requested_authors"] == ["plato", "zhuangzi"]
    assert compare["missing_authors"] == ["zhuangzi"]
