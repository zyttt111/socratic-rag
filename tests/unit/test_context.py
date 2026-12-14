"""M8 纯逻辑单元测试：Span 身份、邻段参数与概念候选分类。

不碰数据库的部分单独测，保证边界规则（坐标身份、别名上限、定义语境只标候选）
不依赖导入流程也能回归。
"""

import pytest

from app.domain.models import ReadingAnchor
from app.retrieval import context
from app.services import evidence
from app.services.errors import ServiceError


def test_span_id_is_deterministic_and_identity_scoped():
    first = evidence.span_id_for("blk_1", 0, 5, "primary_text")
    assert first == evidence.span_id_for("blk_1", 0, 5, "primary_text")
    assert first != evidence.span_id_for("blk_1", 0, 6, "primary_text")
    assert first != evidence.span_id_for("blk_1", 0, 5, "translator_note")
    assert first.startswith("span_")


def test_span_view_model_requires_valid_range():
    from pydantic import ValidationError

    from app.domain.models import SpanView

    with pytest.raises(ValidationError):
        SpanView(
            span_id="span_x",
            block_id="blk_1",
            document_id="doc_1",
            start=5,
            end=3,
            exact_text="",
            quote_hash="sha256:0",
            source_role="primary_text",
        )


def test_reading_anchor_selection_must_be_paired():
    with pytest.raises(ValueError):
        ReadingAnchor(
            work_id="w",
            edition_id="e",
            document_id="d",
            section_id="s",
            block_id="b",
            selection_start=1,
        )


def test_neighbor_limits_are_enforced():
    with pytest.raises(ServiceError) as excinfo:
        context._validate_neighbor_args(before=11, after=0, max_chars=100)
    assert excinfo.value.code == "INVALID_ARGUMENTS"
    with pytest.raises(ServiceError):
        context._validate_neighbor_args(before=0, after=0, max_chars=0)
    with pytest.raises(ServiceError):
        context._validate_neighbor_args(before=0, after=0, max_chars=context.MAX_CHARS + 1)
    context._validate_neighbor_args(before=0, after=10, max_chars=context.MAX_CHARS)


def test_concept_terms_reject_empty_and_too_many_aliases():
    with pytest.raises(ServiceError):
        context._compile_terms("   ", [])
    with pytest.raises(ServiceError):
        context._compile_terms("先验", [f"alias{i}" for i in range(context.MAX_ALIASES + 1)])


def test_concept_terms_deduplicate_without_changing_order():
    terms = context._compile_terms("先验", ["先验", "transzendental", " "])
    assert [pattern.pattern for pattern in terms] == ["先验", "transzendental"]


def test_definition_context_is_only_a_candidate():
    text = "所谓天籁，是风吹万窍而各得其声。"
    start = text.index("天籁")
    kind = context._classify_mention(text, start, start + 2, "any")
    assert kind == "definition_candidate"

    plain = "女闻人籁而未闻地籁。"
    start = plain.index("人籁")
    assert context._classify_mention(plain, start, start + 2, "any") == "occurrence"

    filtered = context._classify_mention(plain, start, start + 2, "definition_candidate")
    assert filtered is None


def test_qualification_context_detected_only_before_mention():
    text = "这不是人籁，而是地籁。"
    start = text.index("地籁")
    kind = context._classify_mention(text, start, start + 2, "any")
    assert kind == "qualification"
