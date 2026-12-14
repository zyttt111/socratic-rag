"""精确检索词法单测（spec 7.4.2、附录 A.1）。

重点证明：
- 2 字中文子串可召回（jieba 方案漏掉的 `人籁`/`大舟`/`北冥`）；
- 标点、空白不产生 bigram；
- 英文大小写与全角归一后仍能匹配，但偏移始终映射回原文；
- 查询护栏与 MATCH 表达式安全（引号转义）。
"""

import pytest

from app.retrieval.lexical import (
    MAX_QUERY_CHARS,
    MAX_QUERY_TOKENS,
    CompiledQuery,
    QueryTooComplexError,
    compile_query,
    shadow_text,
    token_offsets,
    tokens,
)

ZH = "今者吾丧我，汝知之乎？女闻人籁而未闻地籁，女闻地籁而未闻天籁夫！"
EN = "The unexamined life is not worth living; KNOWLEDGE differs from opinion."


def test_cjk_bigrams_include_cross_word_substrings():
    # 这些查询在 jieba 方案下会漏召回（文档切分粒度不同）。
    text = "且夫水之积也不厚，则其负大舟也无力。北冥有鱼，其名为鲲。道隐于小成，言隐于荣华。"
    found = set(tokens(ZH)) | set(tokens(text))
    for term in ("人籁", "天籁", "大舟", "北冥", "荣华"):
        assert term in found


def test_punctuation_and_whitespace_do_not_create_bigrams():
    assert "，" not in shadow_text(ZH)
    assert "？" not in shadow_text(ZH)
    # 相邻 2 字必须来自连续 CJK，不跨标点：`乎？女` 的 `？女` 不应出现
    assert "？女" not in shadow_text(ZH)
    assert "闻地" in shadow_text(ZH)


def test_single_cjk_char_kept_as_token():
    assert "鲲" in tokens("鲲")
    assert tokens("鲲之大") == ["鲲之", "之大"]


def test_english_words_casefold_and_shadow():
    assert tokens("KNOWLEDGE") == ["knowledge"]
    assert "knowledge" in shadow_text(EN)
    assert "the" in shadow_text(EN)


def test_mixed_script_runs_are_split():
    shadow = shadow_text("先验 transzendental")
    assert "先验" in shadow
    assert "transzendental" in shadow


def test_token_offsets_are_original_character_offsets():
    offsets = token_offsets(ZH)
    for start, end, term in offsets:
        assert 0 <= start < end <= len(ZH)
        # 引文将按这些偏移从原文切片；影子 token 不参与切片
        assert term == ZH[start:end].casefold() or term == ZH[start:end]
    found = {term for _, _, term in offsets}
    assert "人籁" in found and "天籁" in found


def test_token_offsets_english_lowercase_maps_to_original_case():
    offsets = [item for item in token_offsets(EN) if item[2] == "knowledge"]
    assert len(offsets) == 1
    start, end, _ = offsets[0]
    assert EN[start:end] == "KNOWLEDGE"


def test_compile_query_dedupes_and_prefixes():
    compiled = compile_query("人籁 人籁")
    assert isinstance(compiled, CompiledQuery)
    assert compiled.tokens == ("人籁",)
    assert compiled.match_expression == '"人籁"*'


def test_compile_query_escapes_double_quotes():
    compiled = compile_query('"quoted"')
    # 引号不属于字母/数字，不会产生 token；表达式不得包含未转义的裸引号
    assert compiled.match_expression == '"quoted"*'


def test_compile_query_limits_characters():
    with pytest.raises(QueryTooComplexError):
        compile_query("字" * (MAX_QUERY_CHARS + 1))


def test_compile_query_limits_tokens():
    with pytest.raises(QueryTooComplexError):
        compile_query(" ".join(f"word{i}" for i in range(MAX_QUERY_TOKENS + 1)))


def test_compile_query_rejects_single_cjk_char():
    """单字中文无法在 bigram 索引上稳定复现区间：必须显式拒绝，而不是返回不稳定结果。"""
    for query in ("人", "鲲", "人 天"):
        with pytest.raises(QueryTooComplexError):
            compile_query(query)


def test_compile_query_allows_single_ascii_letter():
    # 英文单词本身可以更短；前缀匹配由 FTS 负责，不在此拒绝。
    assert compile_query("I").tokens == ("i",)


def test_compile_query_empty():
    compiled = compile_query("   ，。 ")
    assert compiled.is_empty
    assert compiled.match_expression == ""
