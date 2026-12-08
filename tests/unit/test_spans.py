"""Span 坐标：DEVELOPMENT_SPEC 第 6.4 节不变量。"""

import pytest

from app.domain.spans import slice_span, text_hash, verify_span

TEXT = "先验唯心论体系（System des transzendentalen Idealismus）\n第一章  §1"


def test_hash_is_stable_and_prefixed():
    assert text_hash(TEXT).startswith("sha256:")
    assert text_hash(TEXT) == text_hash(TEXT)


def test_slice_whole_block_roundtrip():
    start, end = 0, len(TEXT)
    quote = slice_span(TEXT, start, end)
    assert quote == TEXT
    assert verify_span(TEXT, start, end, text_hash(quote))


def test_slice_unicode_offsets_are_character_based():
    start = TEXT.index("唯心")
    quote = slice_span(TEXT, start, start + 2)
    assert quote == "唯心"


def test_tampered_quote_hash_is_rejected():
    start, end = 0, 4
    assert not verify_span(TEXT, start, end, text_hash(TEXT[1:5]))


@pytest.mark.parametrize(
    "start,end",
    [(-1, 4), (3, 3), (5, 2), (0, len(TEXT) + 1)],
)
def test_invalid_offsets_raise(start, end):  # noqa: ANN001
    with pytest.raises(ValueError):
        slice_span(TEXT, start, end)


def test_verify_invalid_offsets_returns_false_not_raise():
    assert verify_span(TEXT, 10, 3, "sha256:deadbeef") is False
