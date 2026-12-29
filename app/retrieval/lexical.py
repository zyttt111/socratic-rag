"""精确检索词法：FTS 影子文本与查询 token（DEVELOPMENT_SPEC 7.4.2、附录 A.1）。

单一事实源：索引写入与查询编译必须调用同一组函数，否则会重演 “jieba 文档/查询
粒度不一致” 的漏召回（实测 2 字子串 56/98 命中，漏 42）。

规则：
- 连续 CJK 字符（U+4E00–U+9FFF、U+3400–U+4DBF）取 2-gram；长度 1 的片段保留单字。
  标点、空白不产生 bigram。
- 其余文字按连续字母/数字切词并 `casefold`（不改变偏移，偏移只在原文上计算）。
- 影子文本只参与召回与排名；`exact_text` 永远从原始 Block 文本切片。

已知边界（M6 不承诺）：单字中文查询无法命中 bigram 索引；简繁、异体、全角/半角
不做归一化，交由后续 parser_version / 索引重建处理。
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from functools import lru_cache

# 查询护栏（7.4.2、10.1）：token 与原文长度上限，防止上下文爆炸与恶意长查询。
MAX_QUERY_TOKENS = 24
MAX_QUERY_CHARS = 200

_CJK_RANGES = (
    (0x3400, 0x4DBF),  # CJK Ext-A
    (0x4E00, 0x9FFF),  # CJK Unified
)


def is_cjk(char: str) -> bool:
    code = ord(char)
    return any(start <= code <= end for start, end in _CJK_RANGES)


def _classify(char: str) -> str:
    if is_cjk(char):
        return "cjk"
    if char.isalnum():
        return "word"
    return ""


def _runs(text: str) -> list[tuple[str, str]]:
    """切出 (类别, 原文片段) 序列；标点/空白是分隔符。"""
    out: list[tuple[str, str]] = []
    current_kind = ""
    start = 0
    for index, char in enumerate(text):
        kind = _classify(char)
        if kind != current_kind:
            if current_kind and start < index:
                out.append((current_kind, text[start:index]))
            start = index
            current_kind = kind
    if current_kind and start < len(text):
        out.append((current_kind, text[start:]))
    return out


def _cjk_bigrams(run: str) -> list[str]:
    if len(run) <= 1:
        return [run]
    return [run[i : i + 2] for i in range(len(run) - 1)]


def _nfkc_casefold(run: str) -> str:
    # 只用于生成 token；原文字符串与偏移完全不受影响。
    return unicodedata.normalize("NFKC", run).casefold()


# 【中文全文检索的核心 trick：CJK 2-gram】把连续中文切成两两重叠的片段（如“理念论” -> “理念”“念论”），
# 英文等非中文先 NFKC 归一化再 casefold 转小写。索引和查询必须共用同一个 tokens()，否则两边切法不一致就搜不到。
def tokens(text: str) -> list[str]:
    """生成写入与查询共用的 token 序列（保持出现顺序，可重复）。"""
    out: list[str] = []
    for kind, run in _runs(text):
        if kind == "cjk":
            out.extend(_cjk_bigrams(run))
        else:
            out.append(_nfkc_casefold(run))
    return out


def shadow_text(text: str) -> str:
    """FTS `shadow` 列内容：token 以单个空格连接。"""
    return " ".join(tokens(text))


# 【带坐标的分词】除了 token 本身还记下它在原文里的 [start, end) 字符偏移，后面用来定位命中区间。
def token_offsets(text: str) -> list[tuple[int, int, str]]:
    """所有可检索 token 在原文中的区间（确定性扫描）。

    与 `tokens()` 共享 `_runs` 与 bigram 规则，只多了偏移。
    """
    out: list[tuple[int, int, str]] = []
    position = 0
    for kind, run in _runs(text):
        # `_runs` 按顺序切分，run 必然从 position 开始可找到（原文含重复时用 find+偏移）
        start = text.find(run, position)
        if start < 0:  # 理论上不会发生；保守回退
            start = position
        end = start + len(run)
        position = end
        if kind == "cjk":
            if len(run) <= 1:
                out.append((start, end, run))
            else:
                out.extend((start + i, start + i + 2, run[i : i + 2]) for i in range(len(run) - 1))
        else:
            out.append((start, end, _nfkc_casefold(run)))
    return out


class QueryTooComplexError(ValueError):
    """查询超过 token / 长度上限；API 层映射为 INVALID_ARGUMENTS。"""


@dataclass(frozen=True)
class CompiledQuery:
    query: str
    tokens: tuple[str, ...]
    match_expression: str
    highlight_terms: tuple[str, ...]

    @property
    def is_empty(self) -> bool:
        return not self.tokens


def _match_expression(query_tokens: list[str]) -> str:
    # 每个 token 用短语引号，末尾 `*` 做前缀匹配（兼容较短查询词与变格）。
    parts = [f'"{token.replace(chr(34), chr(34) * 2)}"*' for token in query_tokens]
    return " AND ".join(parts)


# 【为什么不支持单字中文查询】索引里存的是 2-gram，如果查询只有一个字（如“人”），用前缀匹配 "人"* 会命中所有“人*”词，
# 但在原文里做 2-gram 区间扫描又复现不了这个前缀语义，结果会自相矛盾——所以干脆明确拒绝单字中文检索词。
def _has_single_cjk_token(query_tokens: list[str]) -> bool:
    """单个汉字 token 无法在 bigram 索引上稳定复现区间，必须显式拒绝。

    FTS 的 `"人"*` 会命中以「人」开头的 2-gram 影子 token，但原文区间扫描只会
    产出 2-gram，无法复现单字，导致结果依赖标点位置、不可预测。
    """
    return any(len(token) == 1 and is_cjk(token) for token in query_tokens)


@lru_cache(maxsize=2048)
# 【查询编译与护栏】lru_cache 缓存编译结果。限制最多 24 个词、原始查询最多 200 字符，防止恶意超长查询拖垮 SQLite FTS。
# 生成的 MATCH 表达式形如 "理念"* AND "念论"*（前缀匹配 + AND 连接），基于 CJK 2-gram 而非 jieba 分词。
def compile_query(query: str) -> CompiledQuery:
    """把用户查询编译为 FTS MATCH 表达式；超限抛 QueryTooComplexError。

    去重但保留顺序：重复 bigram 只会增加噪声，不增加召回。
    """
    cleaned = query.strip()
    if len(cleaned) > MAX_QUERY_CHARS:
        raise QueryTooComplexError(f"查询超过 {MAX_QUERY_CHARS} 字符上限。")
    raw_tokens = tokens(cleaned)
    unique: list[str] = []
    for token in raw_tokens:
        if token not in unique:
            unique.append(token)
    if len(unique) > MAX_QUERY_TOKENS:
        raise QueryTooComplexError(f"查询产生超过 {MAX_QUERY_TOKENS} 个检索词。")
    if _has_single_cjk_token(unique):
        raise QueryTooComplexError("单字中文查询暂不支持，请使用至少 2 个字。")
    return CompiledQuery(
        query=cleaned,
        tokens=tuple(unique),
        match_expression=_match_expression(unique),
        highlight_terms=tuple(unique),
    )
