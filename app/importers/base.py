"""导入领域契约（DEVELOPMENT_SPEC 第 7.2、7.3 节，v1.1）。

本模块只定义"解析结果长什么样"与"ID/哈希如何派生"，不做 IO、不读写数据库。
EPUB/MOBI Importer 都实现 `BookImporter`；M3 负责把 `ParsedBook` 持久化。

ID 规则（写成测试，不要改动）：
- `document_id` = `doc_` + 文件 SHA-256 前 16 位。同一文件重复导入得到同一 ID，
  这也是"重复上传不生成第二份 Document"的基础。
- `section_id` = `sec_` + sha256(document_id + spine_href) 前 16 位。
- `block_id`   = `blk_` + sha256(document_id + spine_href + dom_path + text_hash) 前 16 位。
  以上均只依赖不可变输入，与解析顺序无关。
- `author_key` 由作者名规范化得到，只依赖名称本身，跨版本稳定。

v1.1（M2）新增：
- `ParsedBlock.source_role`：正文 `primary_text`，注释单元默认 `translator_note`；
  无法判定注释类型时质量报告记 `note_role_resolution=unknown`，不静默标成正文。
- `ParsedLink` 区分 `footnote_ref`（正文→注释）与 `footnote_backref`（注释→正文），
  外部链接只保留 `external_href`，不进入 `block_links`。
- `ParsedBook.author` / `author_key` / `parser_version` / `contributors`。
"""

import hashlib
import re
from typing import Literal

from pydantic import BaseModel, Field

from app.domain.enums import BlockType, ImportErrorCode, SourceRole
from app.domain.models import AuthorRef

DOC_ID_PREFIX = "doc_"
SECTION_ID_PREFIX = "sec_"
BLOCK_ID_PREFIX = "blk_"
ID_DIGEST_LEN = 16

# 规范化版本：任何规则变化必须提升该版本，并反映到 Document.parser_version。
NORMALIZER_VERSION = "whitespace/1"

# 保守规范化（v1.1 边界已实测并写死）：
# - 合并行内空白（ASCII 空格、制表、CR/LF、全角空格 U+3000、NBSP U+00A0）为单个半角空格；
# - 删除零宽空格 U+200B、软连字符 U+00AD、BOM U+FEFF：它们不可见，保留会破坏 FTS 与坐标；
# - 不做 NFKC／NFKD，不做繁简转换，不删普通标点，不改动 CJK 字符。
_WHITESPACE = re.compile("[ \t\\r\\n\u3000\u00a0]+")
_ZERO_WIDTH = re.compile("[\u200b\u00ad\ufeff]")

# 作者键：去标点、大小写归一、空白折叠为下划线；保留 CJK 字符。
_KEY_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_KEY_SPACE = re.compile(r"\s+")

# 中文/英文的“非作者贡献者”短语；出现这类短语的段落进入 contributors。
_CONTRIBUTOR = re.compile(
    r"(?i)(translated by|translation by|edited by|introduction by|introduced by|"
    r"with an introduction|preface by|foreword by|译|编|注|校)"
)


class BookImportError(Exception):
    """导入失败。`code` 来自 `ImportErrorCode`；调用方不得把堆栈返回给前端。"""

    def __init__(self, code: ImportErrorCode, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code.value
        self.message = message
        self.details = details or {}


class CreatorRef(BaseModel):
    """OPF 中的贡献者；`role` 来自 opf:role 或 refinements，缺失为空。"""

    name: str
    role: str | None = None


def short_digest(*parts: str, length: int = ID_DIGEST_LEN) -> str:
    """对不可变输入做确定性摘要；parts 之间用 `\\x1f` 分隔避免拼接歧义。"""
    payload = "\x1f".join(parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:length]


def document_id_from_hash(file_hash: str) -> str:
    if len(file_hash) != 64:
        raise ValueError("file_hash must be a 64-char sha256 hex digest")
    return f"{DOC_ID_PREFIX}{file_hash[:16]}"


def section_id_for(document_id: str, spine_href: str) -> str:
    return f"{SECTION_ID_PREFIX}{short_digest(document_id, spine_href)}"


def block_id_for(document_id: str, spine_href: str, dom_path: str, text_hash: str) -> str:
    return f"{BLOCK_ID_PREFIX}{short_digest(document_id, spine_href, dom_path, text_hash)}"


def normalize_text(text: str) -> str:
    """合并行内空白、删除零宽字符并去首尾；保留普通标点与字符。"""
    return _WHITESPACE.sub(" ", _ZERO_WIDTH.sub("", text)).strip()


def author_key_for(name: str) -> str:
    """作者规范化键：`Plato` → `plato`；`庄周` → `庄周`；空名返回空串。"""
    cleaned = _KEY_PUNCT.sub("", normalize_text(name).casefold())
    return _KEY_SPACE.sub("_", cleaned).strip("_")


def resolve_author_ref(
    creators: list[CreatorRef], fallback_name: str
) -> tuple[AuthorRef, str, list[str]]:
    """从 OPF creators 解析作者；返回 (AuthorRef, 解析状态, contributors)。

    解析状态：`ok`（有作者）、`fallback`（无作者，用书名派生占位键）。
    显式 `role=aut` 优先；没有显式角色时，按分号拆分并以 “translated by/edited by…”
    等短语识别贡献者。作者不明确时宁可用占位键并告警，也不把译者当作者。
    """
    authors: list[str] = []
    contributors: list[str] = []

    for creator in creators:
        name = normalize_text(creator.name)
        if not name:
            continue
        role = (creator.role or "").strip().lower()
        if role:
            if role == "aut":
                authors.append(name)
            else:
                contributors.append(name)
            continue
        # 无显式角色：按分号拆段，用短语区分作者与译者/编者。
        for part in re.split(r"[;；]", name):
            part = normalize_text(part)
            if not part:
                continue
            if _CONTRIBUTOR.search(part):
                contributors.append(part)
            else:
                authors.append(part)

    if authors:
        primary = authors[0]
        alias = [a for a in authors[1:] if a]
        ref = AuthorRef(
            key=author_key_for(primary),
            name=primary,
            aliases=alias,
            source="opf_creator",
        )
        return ref, "ok", contributors

    fallback = AuthorRef(
        key=author_key_for(fallback_name) or "unknown",
        name=normalize_text(fallback_name) or "unknown",
        source="fallback",
    )
    return fallback, "fallback", contributors


class TocNode(BaseModel):
    """目录树节点。分组节点（如只有标题的 "Book VII"）也可以没有 href。"""

    title: str
    href: str | None = None      # OPF 相对路径，已去掉 fragment
    fragment: str | None = None
    order: int                   # TOC 先序遍历序号
    children: list["TocNode"] = Field(default_factory=list)


class ParsedSection(BaseModel):
    """M1 按 Spine 平铺；TOC 分组节点不生成 section。"""

    id: str
    parent_id: str | None = None
    title: str
    reading_order: int
    source_href: str | None = None
    toc_order: int | None = None


class ParsedBlock(BaseModel):
    id: str
    section_id: str
    reading_order: int
    block_type: BlockType
    source_role: SourceRole      # M2：primary_text / translator_note
    text: str                    # 规范化后的文本，Span 坐标基于它
    text_hash: str               # sha256: 前缀，复用 app.domain.spans.text_hash
    source_locator: dict


class ParsedLink(BaseModel):
    """内部链接关系。外部链接只保留 `external_href`，不写 block_links。"""

    source_block_id: str
    source_spine_href: str
    target_spine_href: str | None = None
    target_fragment: str | None = None
    target_block_id: str | None = None
    link_type: Literal["footnote_ref", "footnote_backref", "reference"]
    external_href: str | None = None


class ImportQualityReport(BaseModel):
    """门面字段与 spec 7.4 同名；数值必须来自真实解析，不用占位数字。"""

    section_count: int = 0
    block_count: int = 0
    empty_sections: list[str] = Field(default_factory=list)
    duplicate_blocks: list[str] = Field(default_factory=list)
    unmatched_toc_items: list[str] = Field(default_factory=list)
    orphan_notes: list[str] = Field(default_factory=list)
    unhandled_html_tags: dict[str, int] = Field(default_factory=dict)
    image_count: int = 0
    table_count: int = 0
    author_resolution: Literal["ok", "missing", "fallback"] = "ok"
    note_role_resolution: Literal["ok", "unknown"] = "ok"
    index_status: str = "pending"
    warnings: list[str] = Field(default_factory=list)

    # 解析过程的中间事实（不序列化到 API），用于组装最终报告。
    duplicate_entries: list[str] = Field(default_factory=list, exclude=True)
    unknown_note_blocks: int = Field(default=0, exclude=True)
    has_footnotes: bool = Field(default=False, exclude=True)
    has_endnotes: bool = Field(default=False, exclude=True)

class ParsedBook(BaseModel):
    document_id: str
    file_hash: str
    parser_version: str
    title: str
    author: AuthorRef | None = None
    author_key: str                    # 非空；缺失作者时为 fallback 键
    contributors: list[str] = Field(default_factory=list)
    language: str | None = None
    rights: str | None = None
    source_note: str | None = None
    cover_href: str | None = None      # 封面图片在 EPUB 内的 OPF 相对路径；无封面为 None
    toc: list[TocNode] = Field(default_factory=list)
    toc_source: Literal["nav", "ncx", "spine"] = "spine"
    sections: list[ParsedSection] = Field(default_factory=list)
    blocks: list[ParsedBlock] = Field(default_factory=list)
    links: list[ParsedLink] = Field(default_factory=list)
    stats: dict[str, int] = Field(default_factory=dict)   # 由 quality 派生，不单独维护
    quality: ImportQualityReport = Field(default_factory=ImportQualityReport)
    warnings: list[str] = Field(default_factory=list)
