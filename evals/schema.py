"""黄金问题集 Case 契约与校验（DEVELOPMENT_SPEC 17.4、17.8，M18/v1.17）。

- `GoldenCase` 是对 YAML 的严格模型：`extra=forbid`，未知字段直接报错；
- `load_cases()` 读取 `evals/cases/*.yaml`，校验 id 唯一；
- Fixture 解析结果与期望 Span 的对应由 `verify_case_against_fixtures()` 验证：
  期望 Span 只能来自人工标注，这里只做“存在性/坐标一致”核对，绝不调用被评系统反填。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.config import PROJECT_ROOT, Settings
from app.domain.enums import BlockType
from app.importers.base import document_id_from_hash
from app.importers.epub_importer import EpubImporter
from app.services.evidence import span_id_for

CASES_DIR = PROJECT_ROOT / "evals" / "cases"
FIXTURES_DIR = PROJECT_ROOT / "tests" / "fixtures"

FixtureBook = Literal["plato_republic", "zhuangzi_inner_chapters", "kant_prolegomena"]
CaseCategory = Literal[
    "locate",
    "definition",
    "close_read",
    "footnote",
    "no_evidence",
    "compare",
    "discussion",
    "context",
    "memory",
]
CaseMode = Literal["locate", "close_read", "socratic", "compare"]
MemorySetup = Literal["pending", "approved", "rejected", "revoked", "promoted_note"]

FIXTURE_FILES: dict[str, str] = {
    "plato_republic": "plato_republic_jowett_excerpt.epub",
    "zhuangzi_inner_chapters": "zhuangzi_inner_chapters_excerpt.epub",
    # N1.5（v1.24）：用户提供的《任何一种能够作为科学出现的未来形而上学导论》
    # （康德，商务印书馆 2011，韦卓民 译）EPUB，不重打包、不修改字节，原样提交。
    "kant_prolegomena": "kant_prolegomena_excerpt.epub",
}

# 17.4 的九类别目标数量（第一版 ≥30）
CATEGORY_MINIMUMS: dict[str, int] = {
    "locate": 5,
    "definition": 5,
    "close_read": 5,
    "footnote": 3,
    "no_evidence": 6,
    "compare": 5,
    "discussion": 2,
    "context": 3,
    "memory": 3,
}


class CaseSchemaError(ValueError):
    """Case 文件不合法（YAML 形状、id 重复、字段错误）。"""


class CaseAnchor(BaseModel):
    """Case 中的当前段落锚点；ID 为 Fixture 确定性派生值。"""

    model_config = ConfigDict(extra="forbid")

    fixture_book: FixtureBook
    block_id: str = Field(min_length=1)
    section_id: str | None = None


class CaseScope(BaseModel):
    """Case 的检索范围；`fixture_books` 是夹具书库范围的简写。"""

    model_config = ConfigDict(extra="forbid")

    fixture_books: list[FixtureBook] = Field(default_factory=list)
    document_ids: list[str] = Field(default_factory=list)
    author_keys: list[str] = Field(default_factory=list)
    section_id: str | None = None


class ExpectedEvidence(BaseModel):
    """人工标注的期望证据与行为断言（17.4 + 17.8.2）。"""

    model_config = ConfigDict(extra="forbid")

    acceptable_span_ids: list[str] = Field(default_factory=list)
    required_section_ids: list[str] = Field(default_factory=list)
    must_abstain: bool = False
    forbidden_claims: list[str] = Field(default_factory=list)
    source_roles: list[str] = Field(default_factory=list)
    required_author_keys: list[str] = Field(default_factory=list)
    missing_author_keys: list[str] = Field(default_factory=list)
    required_claim_types: list[str] = Field(default_factory=list)
    expect_no_citation: bool | None = None

    @model_validator(mode="after")
    def _check_shape(self) -> ExpectedEvidence:
        if self.must_abstain and self.acceptable_span_ids:
            raise ValueError("must_abstain=true 时不得同时声明 acceptable_span_ids")
        if self.must_abstain and self.required_section_ids:
            raise ValueError("must_abstain=true 时不得同时声明 required_section_ids")
        if self.required_author_keys and self.missing_author_keys:
            overlap = set(self.required_author_keys) & set(self.missing_author_keys)
            if overlap:
                raise ValueError(f"作者键不能同时 required 与 missing：{sorted(overlap)}")
        return self


class GoldenCase(BaseModel):
    """黄金问题集单条 Case（DEVELOPMENT_SPEC 17.8.2）。"""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=3)
    category: CaseCategory
    fixture_book: FixtureBook
    mode: CaseMode
    anchor: CaseAnchor | None = None
    scope: CaseScope | None = None
    requested_authors: list[str] = Field(default_factory=list)
    discussion_mode: bool = False
    memory_setup: MemorySetup | None = None
    query: str = Field(min_length=1)
    expected: ExpectedEvidence
    # N1.4（v1.23）：人工参考答案，供 answer_correctness judge 使用；缺省时该指标 not_run。
    reference_answer: str | None = None
    human_notes: str = Field(min_length=1)

    @model_validator(mode="after")
    def _check_consistency(self) -> GoldenCase:
        prefix = self.id.rsplit("_", 1)[0]
        suffix = self.id.rsplit("_", 1)[-1]
        if not prefix or len(suffix) != 3 or not suffix.isdigit():
            raise ValueError("id 必须形如 <category>_<三位序号>（如 locate_001）")
        if prefix != self.category:
            raise ValueError(f"id 前缀 {prefix} 与 category {self.category} 不一致")
        if self.category == "discussion" and not self.discussion_mode:
            raise ValueError("discussion 类 Case 必须设置 discussion_mode=true")
        if self.category == "compare" and self.mode != "compare":
            raise ValueError("compare 类 Case 的 mode 必须为 compare")
        if self.category == "memory" and self.memory_setup is None:
            raise ValueError("memory 类 Case 必须给出 memory_setup")
        if self.category == "discussion" and self.mode == "compare":
            raise ValueError("discussion 类 Case 不适用于 compare 模式")
        if self.category != "discussion" and self.discussion_mode:
            raise ValueError("只有 discussion 类 Case 可以设置 discussion_mode=true")
        if self.memory_setup is not None and self.category != "memory":
            raise ValueError("memory_setup 只允许在 memory 类 Case 使用")
        return self


@dataclass(frozen=True)
class FixtureDocument:
    """一次 Fixture 解析结果（离线、不走数据库）。"""

    fixture_book: str
    file_path: Path
    file_hash: str
    document_id: str
    author_key: str
    author: str
    title: str
    sections: dict[str, str]  # section_id -> title
    blocks: dict[str, Any]  # block_id -> ParsedBlock
    spans: dict[str, tuple[str, int, int]]  # span_id -> (block_id, start, end)


def fixture_available(book: str, *, fixtures_dir: Path | None = None) -> bool:
    """Fixture 文件是否在本地存在（N1.5：第三本康德 EPUB 受版权保护、不入库，需本地自备）。"""
    filename = FIXTURE_FILES.get(book)
    if not filename:
        return False
    directory = fixtures_dir or FIXTURES_DIR
    return (directory / filename).is_file()


def available_fixture_books(*, fixtures_dir: Path | None = None) -> tuple[str, ...]:
    """当前本地可用的 Fixture 书（按 FIXTURE_FILES 声明顺序）。"""
    return tuple(book for book in FIXTURE_FILES if fixture_available(book, fixtures_dir=fixtures_dir))


def case_required_books(case: GoldenCase) -> set[str]:
    """Case 依赖的 Fixture 书集合：fixture_book + scope.fixture_books + anchor.fixture_book。"""
    books: set[str] = {case.fixture_book}
    if case.scope is not None:
        books.update(case.scope.fixture_books)
    if case.anchor is not None:
        books.add(case.anchor.fixture_book)
    return books


def load_fixture_document(book: FixtureBook, *, fixtures_dir: Path | None = None) -> FixtureDocument:
    """用真正的 `EpubImporter` 解析 Fixture（只读，不写库）。"""
    directory = fixtures_dir or FIXTURES_DIR
    file_path = directory / FIXTURE_FILES[book]
    if not file_path.is_file():
        raise FileNotFoundError(
            f"缺少 Fixture：{file_path}（第三本康德 EPUB 受版权保护、不入库，"
            "需自备并放到 tests/fixtures/ 下；见 tests/fixtures/README.md）"
        )
    raw = file_path.read_bytes()
    file_hash = hashlib.sha256(raw).hexdigest()
    document_id = document_id_from_hash(file_hash)
    importer = EpubImporter(Settings(app_data_dir=directory))
    parsed = importer.parse(file_path, document_id=document_id)
    spans: dict[str, tuple[str, int, int]] = {}
    for block in parsed.blocks:
        role = getattr(block.source_role, "value", block.source_role)
        span_id = span_id_for(block.id, 0, len(block.text), str(role))
        spans[span_id] = (block.id, 0, len(block.text))
    return FixtureDocument(
        fixture_book=book,
        file_path=file_path,
        file_hash=file_hash,
        document_id=document_id,
        author_key=parsed.author_key,
        author=parsed.author or "",
        title=parsed.title or "",
        sections={section.id: section.title for section in parsed.sections},
        blocks={block.id: block for block in parsed.blocks},
        spans=spans,
    )


def _span_id_fast(block_id: str, start: int, end: int, source_role: str) -> str:
    """与 `span_id_for` 完全等价的快速版：`span_{sha256(block_id\x1fstart\x1fend\x1frole)[:16]}`。

    `span_id_for` 每次都调用 `short_digest(*parts)` 拼 list 再 join；大书（康德 1391 Block、
    约 2100 万个子串）枚举时纯 Python 开销过高。这里按同一字节格式直接拼字符串，
    行为由 `test_fast_span_id_matches_span_id_for` 锁定。
    """
    payload = f"{block_id}\x1f{start}\x1f{end}\x1f{source_role}".encode()
    return f"span_{hashlib.sha256(payload).hexdigest()[:16]}"


def resolve_span_coords(
    fixture: FixtureDocument,
    span_ids: set[str] | list[str] | tuple[str, ...],
) -> dict[str, tuple[Any, int, int]]:
    """在 Fixture 中定位 span_id → (block, start, end)；找不到的 ID 不出现在结果中。

    对给定 ID 集合做一次全量扫描（不预先构建全表），找到即停；康德大书全扫约 6 秒。
    """
    targets = set(span_ids)
    found: dict[str, tuple[Any, int, int]] = {}
    if not targets:
        return found
    for block in fixture.blocks.values():
        if not targets:
            break
        role = str(getattr(block.source_role, "value", block.source_role))
        text = block.text
        for start in range(len(text)):
            base = hashlib.sha256(f"{block.id}\x1f{start}\x1f".encode())
            for end in range(start + 1, len(text) + 1):
                digest = base.copy()
                digest.update(f"{end}\x1f{role}".encode())
                span_id = f"span_{digest.hexdigest()[:16]}"
                if span_id in targets:
                    found[span_id] = (block, start, end)
                    targets.discard(span_id)
                    if not targets:
                        break
            if not targets:
                break
    return found


def verify_case_against_fixtures(
    case: GoldenCase,
    fixtures: dict[str, FixtureDocument] | None = None,
    *,
    span_resolution: dict[str, dict[str, tuple[Any, int, int]]] | None = None,
) -> list[str]:
    """核对 Case 声明的 ID 与 Fixture 真实解析结果一致；返回问题列表（空=通过）。

    注意：这里只验证 Case 自己写的期望值是否可由 Fixture 确定性派生，
    不会从被评系统或 Agent 输出反填 `acceptable_span_ids`。
    `span_resolution`（book -> span_id -> (block,start,end)）可由调用方批量传入，
    避免每个 Case 重复全扫大书。
    """
    problems: list[str] = []
    cache = fixtures or {}
    books: set[str] = {case.fixture_book}
    if case.scope is not None:
        books.update(case.scope.fixture_books)
        if case.scope.section_id and len(case.scope.fixture_books) > 1:
            problems.append("scope.section_id 只能用于单本书范围")
    if case.anchor is not None:
        books.add(case.anchor.fixture_book)

    resolved: dict[str, FixtureDocument] = {}
    for book in sorted(books):
        if book not in cache:
            cache[book] = load_fixture_document(book)  # type: ignore[arg-type]
        resolved[book] = cache[book]

    if case.anchor is not None:
        anchor_doc = resolved[case.anchor.fixture_book]
        block = anchor_doc.blocks.get(case.anchor.block_id)
        if block is None:
            problems.append(f"anchor.block_id 不存在：{case.anchor.block_id}")
        elif case.anchor.section_id is not None and block.section_id != case.anchor.section_id:
            problems.append(
                f"anchor.section_id 与 Block 实际 Section 不一致：{case.anchor.section_id}"
            )
        if block is not None and getattr(block.block_type, "value", block.block_type) == BlockType.HEADING.value:
            problems.append("anchor 不能指向 heading Block")

    all_sections: set[str] = set()
    for doc in resolved.values():
        all_sections.update(doc.sections)
    for section_id in case.expected.required_section_ids:
        if section_id not in all_sections:
            problems.append(f"required_section_ids 不存在于夹具：{section_id}")

    if case.expected.acceptable_span_ids:
        per_book = span_resolution if span_resolution is not None else {}
        for book in resolved:
            if book not in per_book:
                per_book[book] = resolve_span_coords(resolved[book], case.expected.acceptable_span_ids)
        for span_id in case.expected.acceptable_span_ids:
            owners = [book for book in resolved if span_id in per_book[book]]
            if not owners:
                problems.append(
                    f"acceptable_span_ids 不能由夹具 {sorted(resolved)} 的原文坐标确定性派生：{span_id}"
                )
                continue
            if case.expected.required_section_ids:
                allowed_sections = set(case.expected.required_section_ids)
                section_ok = any(
                    per_book[book][span_id][0].section_id in allowed_sections for book in owners
                )
                if not section_ok:
                    problems.append(
                        f"期望 Span {span_id} 的 Section 不在 required_section_ids 中"
                    )

    if case.scope is not None and case.scope.fixture_books:
        # required_author_keys 必须能在夹具作者中找到；missing 的键允许不在库。
        known_authors = {resolved[key].author_key for key in case.scope.fixture_books}
        for author_key in case.expected.required_author_keys:
            if author_key not in known_authors:
                problems.append(f"required_author_keys 不在夹具作者中：{author_key}")
    return problems


def resolve_case_spans(
    cases: list[GoldenCase],
    fixtures: dict[str, FixtureDocument],
) -> dict[str, dict[str, tuple[Any, int, int]]]:
    """批量解析全部 Case 的期望 Span 坐标（每本书只扫一次）。"""
    by_book: dict[str, set[str]] = {book: set() for book in fixtures}
    for case in cases:
        for span_id in case.expected.acceptable_span_ids:
            for book in fixtures:
                by_book[book].add(span_id)
    return {
        book: resolve_span_coords(fixtures[book], span_ids)
        for book, span_ids in by_book.items()
    }


def load_cases(cases_dir: Path | None = None) -> list[GoldenCase]:
    """读取并严格校验所有 YAML Case；id 重复或校验失败抛 `CaseSchemaError`。"""
    directory = cases_dir or CASES_DIR
    files = sorted(directory.glob("*.yaml"))
    cases: list[GoldenCase] = []
    seen: dict[str, Path] = {}
    for path in files:
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise CaseSchemaError(f"{path.name}: YAML 解析失败：{exc}") from exc
        items = raw if isinstance(raw, list) else [raw]
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise CaseSchemaError(f"{path.name}[{index}]: 顶层必须是对象")
            try:
                case = GoldenCase.model_validate(item)
            except ValidationError as exc:
                raise CaseSchemaError(
                    f"{path.name}[{index}]（{item.get('id', '?')}）：{exc.error_count()} 处错误："
                    f"{exc.errors()[0].get('msg')}"
                ) from exc
            if case.id in seen:
                raise CaseSchemaError(f"Case id 重复：{case.id}（{seen[case.id].name} 与 {path.name}）")
            seen[case.id] = path
            cases.append(case)
    if not cases:
        raise CaseSchemaError(f"目录没有 Case：{directory}")
    return cases


def validate_case_set(
    cases: list[GoldenCase],
    *,
    fixtures: dict[str, FixtureDocument] | None = None,
    check_category_minimums: bool = True,
    skip_unavailable_fixtures: bool = True,
) -> list[str]:
    """整集校验：类别最低数量、Fixture 派生一致性；返回问题列表（空=通过）。

    `skip_unavailable_fixtures=True`（默认，v1.24）：本地缺少某个 Fixture 文件
    （如康德 EPUB 受版权保护、未入库）时，跳过依赖该书的 Case 校验——否则干净环境
    无法运行离线测试。传入 `fixtures` 显式提供该书时不受影响。
    """
    problems: list[str] = []
    cache = dict(fixtures or {})
    if skip_unavailable_fixtures:
        checked: list[GoldenCase] = []
        for case in cases:
            required = case_required_books(case)
            available = all(
                book in cache or fixture_available(book) for book in required
            )
            if available:
                checked.append(case)
    else:
        checked = list(cases)
    counts: dict[str, int] = {}
    for case in checked:
        counts[case.category] = counts.get(case.category, 0) + 1
    if check_category_minimums:
        for category, minimum in CATEGORY_MINIMUMS.items():
            if counts.get(category, 0) < minimum:
                problems.append(
                    f"类别 {category} 数量 {counts.get(category, 0)} 少于目标 {minimum}"
                )
    all_span_ids = {
        span_id for case in checked for span_id in case.expected.acceptable_span_ids
    }
    span_resolution: dict[str, dict[str, tuple[Any, int, int]]] = {}
    if all_span_ids:
        for book in sorted({b for c in checked for b in case_required_books(c)}):
            if book not in cache:
                cache[book] = load_fixture_document(book)  # type: ignore[arg-type]
            span_resolution[book] = resolve_span_coords(cache[book], all_span_ids)
    for case in checked:
        for problem in verify_case_against_fixtures(
            case, cache, span_resolution=span_resolution
        ):
            problems.append(f"{case.id}: {problem}")
    return problems


__all__ = [
    "CASES_DIR",
    "CATEGORY_MINIMUMS",
    "CaseAnchor",
    "CaseSchemaError",
    "CaseScope",
    "ExpectedEvidence",
    "FIXTURE_FILES",
    "FixtureDocument",
    "GoldenCase",
    "available_fixture_books",
    "case_required_books",
    "fixture_available",
    "load_cases",
    "load_fixture_document",
    "resolve_case_spans",
    "resolve_span_coords",
    "validate_case_set",
    "verify_case_against_fixtures",
]
