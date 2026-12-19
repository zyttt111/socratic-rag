"""M13b Claim→Span 支持度：确定性规则表（spec 12.1 v1.12）。"""

from __future__ import annotations

from app.agent import output as output_service
from app.domain.enums import AnswerStatus, SourceRole, StudyMode
from app.domain.models import Claim, EvidenceItem, EvidencePacket, GeneralDiscussion, StudyAnswer
from app.services.claim_support import claim_support_level, compute_supports


def _item(span_id: str, role: SourceRole) -> EvidenceItem:
    return EvidenceItem(
        span_id=span_id,
        document_id="doc_x",
        author_key="plato",
        work_title="理想国",
        section_path=[],
        block_id="blk_1",
        start=0,
        end=4,
        exact_text="原文",
        source_role=role,
    )


def _packet(items: list[EvidenceItem]) -> EvidencePacket:
    return EvidencePacket.model_validate(
        {
            "anchor": None,
            "scope": {"document_ids": ["doc_x"]},
            "groups": [
                {
                    "author_key": "plato",
                    "author_name": "柏拉图",
                    "work_ids": [],
                    "items": [i.model_dump(mode="json") for i in items],
                    "coverage": "found" if items else "no_relevant_passage",
                }
            ],
        }
    )


def _roles() -> dict[str, str]:
    return {
        "span_text": SourceRole.PRIMARY_TEXT.value,
        "span_note": SourceRole.TRANSLATOR_NOTE.value,
        "span_study": SourceRole.SECONDARY_INTERPRETATION.value,
    }


def test_support_rules_table():
    roles = _roles()
    assert claim_support_level(
        Claim(text="t", claim_type="textual_fact", author_key="p", evidence_span_ids=["span_text"]),
        roles,
    ) == "direct_text"
    assert claim_support_level(
        Claim(text="t", claim_type="commentator_view", author_key="p", evidence_span_ids=["span_note"]),
        roles,
    ) == "commentary"
    assert claim_support_level(
        Claim(text="t", claim_type="commentator_view", author_key="p", evidence_span_ids=["span_study"]),
        roles,
    ) == "commentary"
    assert claim_support_level(
        Claim(text="t", claim_type="ai_interpretation", author_key="p", evidence_span_ids=["span_text"]),
        roles,
    ) == "anchored_interpretation"
    assert claim_support_level(
        Claim(text="t", claim_type="ai_interpretation", author_key="p", evidence_span_ids=[]),
        roles,
    ) == "interpretation"
    assert claim_support_level(
        Claim(text="t", claim_type="textual_fact", frame="synthesis", author_key="p", evidence_span_ids=["span_text"]),
        roles,
    ) == "synthesis"
    assert claim_support_level(
        Claim(text="t", claim_type="open_question", author_key="p", evidence_span_ids=[]),
        roles,
    ) == "open_question"
    assert claim_support_level(
        Claim(text="t", claim_type="textual_fact", author_key="p", evidence_span_ids=["span_text"]),
        roles,
        discussion_mode=True,
    ) == "no_text_basis"


def test_build_final_payload_writes_support_for_each_claim():
    items = [_item("span_text", SourceRole.PRIMARY_TEXT), _item("span_note", SourceRole.TRANSLATOR_NOTE)]
    answer = StudyAnswer(
        status=AnswerStatus.ANSWERED,
        claims=[
            Claim(text="原文事实", claim_type="textual_fact", author_key="plato", evidence_span_ids=["span_text"]),
            Claim(text="注释观点", claim_type="commentator_view", author_key="plato", evidence_span_ids=["span_note"]),
        ],
    )
    payload = output_service.build_final_payload(
        run_id="run_x",
        answer=answer,
        evidence_packets=[_packet(items)],
        mode=StudyMode.LOCATE,
        citations=[
            {"citation_id": "cit_1", "span_id": "span_text"},
            {"citation_id": "cit_2", "span_id": "span_note"},
        ],
    )
    assert [block["support"] for block in payload["answer_blocks"]] == ["direct_text", "commentary"]


def test_discussion_mode_support_is_no_text_basis():
    items = [_item("span_text", SourceRole.PRIMARY_TEXT)]
    answer = StudyAnswer(
        status=AnswerStatus.INSUFFICIENT_EVIDENCE,
        claims=[Claim(text="讨论", claim_type="ai_interpretation", author_key="plato")],
        general_discussion=GeneralDiscussion(text="讨论正文"),
        discussion_mode=True,
    )
    supports = compute_supports(
        answer,
        role_by_span={"span_text": SourceRole.PRIMARY_TEXT.value},
        mode=StudyMode.LOCATE,
    )
    assert supports == ["no_text_basis"]
    payload = output_service.build_final_payload(
        run_id="run_x",
        answer=answer,
        evidence_packets=[_packet(items)],
        mode=StudyMode.LOCATE,
        citations=[{"citation_id": "cit_1", "span_id": "span_text"}],
    )
    assert payload["answer_blocks"][0]["support"] == "no_text_basis"
    assert payload["citations"] == []
