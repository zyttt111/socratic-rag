"""导入领域契约（DEVELOPMENT_SPEC 第 7.2 节）。

本模块只定义"解析结果长什么样"与"ID/哈希如何派生"，不做 IO、不读写数据库。
EPUB/MOBI Importer 都实现 `BookImporter`；M3 负责把 `ParsedBook` 持久化。

ID 规则（写成测试，不要改动）：
- `document_id` = `doc_` + 文件 SHA-256 前 16 位。同一文件重复导入得到同一 ID，
  这也是"重复上传不生成第二份 Document"的基础。
- `section_id` = `sec_` + sha256(document_id + spine_href) 前 16 位。
- `block_id`   = `blk_` + sha256(document_id + spine_href + dom_path + text_hash) 前 16 位。
  以上均只依赖不可变输入，与解析顺序无关。
"""

import hashlib
import re
from typing import Literal

from pydantic import BaseModel, Field

from app.domain.enums import BlockType, ImportErrorCode

DOC_ID_PREFIX = "doc_"
SECTION_ID_PREFIX = "sec_"
BLOCK_ID_PREFIX = "blk_"
ID_DIGEST_LEN = 16

# 保守规范化：仅合并行内空白（含全角空格 U+3000）为单个半角空格并去首尾。
# 不删字、不改标点、不做繁简转换；换行与段落边界由 Block 提取阶段决定。
_WHITESPACE = re.compile(r"[ \t\r\n　]+")


class BookImportError(Exception):
    """导入失败。`code` 来自 `ImportErrorCode`；调用方不得把堆栈返回给前端。"""

    def __init__(self, code: ImportErrorCode, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code.value
        self.message = message
        self.details = details or {}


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
    """合并行内空白并去首尾；保留原始标点与字符。"""
    return _WHITESPACE.sub(" ", text).strip()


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
    text: str                    # 规范化后的文本，Span 坐标基于它
    text_hash: str               # sha256: 前缀，复用 app.domain.spans.text_hash
    source_locator: dict


class ParsedLink(BaseModel):
    """内部链接关系。target_block_id 在 M1 只在目标单元已解析后才填。"""

    source_block_id: str
    source_spine_href: str
    target_spine_href: str | None = None
    target_fragment: str | None = None
    target_block_id: str | None = None
    link_type: Literal["footnote", "reference", "external"]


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
    index_status: str = "pending"
    warnings: list[str] = Field(default_factory=list)


class ParsedBook(BaseModel):
    document_id: str
    file_hash: str
    title: str
    author: str | None = None
    language: str | None = None
    rights: str | None = None
    source_note: str | None = None
    toc: list[TocNode] = Field(default_factory=list)
    toc_source: Literal["nav", "ncx", "spine"] = "spine"
    sections: list[ParsedSection] = Field(default_factory=list)
    blocks: list[ParsedBlock] = Field(default_factory=list)
    links: list[ParsedLink] = Field(default_factory=list)
    stats: dict[str, int] = Field(default_factory=dict)
    quality: ImportQualityReport = Field(default_factory=ImportQualityReport)
    warnings: list[str] = Field(default_factory=list)
