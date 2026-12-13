"""M5 Gate A 集成验收：spec 19.3 的完整路径（离线，真实 SQLite + 真实解析）。

路径：启动 → 上传 EPUB → 查看报告 → 打开目录 → 阅读段落 → 调用 Span API
→ 精确还原原文 → 刷新恢复位置 → 按作者列出书库 → v1.1 删除清理。

Gate A 期间没有生产代码创建 `spans`（检索与 CitationRenderer 之前），
Span 由本文件按坐标物化（见 DEVELOPMENT_SPEC 14.4「Gate A 期间的 Span 来源」）。
"""

import random
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT
from app.domain.spans import text_hash
from app.importers.base import short_digest
from app.repository import db as repo_db
from app.repository.models import (
    Block,
    BlockLink,
    Document,
    Memory,
    Note,
    Section,
    Span,
)

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"
CHINESE = FIXTURES / "zhuangzi_inner_chapters_excerpt.epub"


def _wait_for_job(client: TestClient, job_id: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/api/v1/imports/{job_id}").json()
        if body["status"] in {"ready", "failed", "cancelled"}:
            return body
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} did not reach a terminal state")


def _import(client: TestClient, path: Path) -> dict:
    with open(path, "rb") as fh:
        response = client.post(
            "/api/v1/imports",
            files={"file": (path.name, fh, "application/epub+zip")},
        )
    assert response.status_code == 202, response.json()
    body = response.json()
    job = _wait_for_job(client, body["job_id"])
    assert job["status"] == "ready", job
    return {"document_id": body["document_id"], "job": job}


def _materialize_span(session, block: Block, start: int, end: int) -> Span:  # noqa: ANN001
    """Gate A 验收脚手架的 Span 物化：坐标与哈希由 Block 原文现算，不做修正。"""
    quote = block.text[start:end]
    span = Span(
        id=f"span_gate_a_{short_digest(block.id, str(start), str(end))}",
        block_id=block.id,
        start=start,
        end=end,
        quote_hash=text_hash(quote),
        source_role=block.source_role,
    )
    session.add(span)
    session.commit()
    return span


def _readable_sections(document_id: str) -> list[Section]:  # noqa: ANN001
    with repo_db.get_session_factory()() as session:
        return list(
            session.query(Section)
            .filter(Section.document_id == document_id)
            .order_by(Section.reading_order)
            .all()
        )


def _section_blocks(document_id: str, section_id: str) -> list[Block]:  # noqa: ANN001
    with repo_db.get_session_factory()() as session:
        return list(
            session.query(Block)
            .filter(Block.document_id == document_id, Block.section_id == section_id)
            .order_by(Block.reading_order)
            .all()
        )


# ---------------------------------------------------------------------------
# 1. 主路径：两本测试书
# ---------------------------------------------------------------------------


def test_gate_a_full_path_on_both_fixtures(api: TestClient):  # noqa: ANN001
    """启动 → 上传 → 报告 → 目录 → 正文 → Span → 位置 → 作者书库。"""
    english = _import(api, ENGLISH)
    chinese = _import(api, CHINESE)

    for result, author_key in ((english, "plato"), (chinese, None)):
        document_id = result["document_id"]

        # 查看报告：真实解析数值 + 来源身份
        detail = api.get(f"/api/v1/documents/{document_id}").json()
        assert detail["status"] == "ready"
        assert detail["quality"]["block_count"] > 0
        assert detail["quality"]["section_count"] > 0
        assert detail["quality_report"]["block_count"] == detail["quality"]["block_count"]
        if author_key is not None:
            assert detail["author_key"] == author_key

        # 打开目录：节点可解析到 section_id，Reading 顺序与 TOC 分开
        toc = api.get(f"/api/v1/documents/{document_id}/toc").json()
        leaf_section_ids = _toc_leaves(toc["nodes"])
        assert leaf_section_ids, "目录没有可定位的叶子节点"

        # 阅读段落：按章节 API 读回正文，Block 只含纯文本
        paragraphs = []
        for section_id in leaf_section_ids:
            page = api.get(
                f"/api/v1/documents/{document_id}/sections/{section_id}/blocks",
                params={"limit": 200},
            ).json()
            assert page["section_id"] == section_id
            for item in page["items"]:
                assert item["document_id"] == document_id
                assert item["source_role"] in {"primary_text", "translator_note", "editor_note"}
                assert "<" not in item["text"]
                if item["block_type"] == "paragraph":
                    paragraphs.append(item)
        assert paragraphs, "两本书至少都要有可读段落"

        # 调用 Span API：物化一个真实坐标，exact_text 必须等于数据库切片
        target = paragraphs[0]
        with repo_db.get_session_factory()() as session:
            block = session.get(Block, target["id"])
            start, end = 0, min(12, len(block.text))
            span = _materialize_span(session, block, start, end)
            expected = block.text[start:end]
            span_id = span.id
        body = api.get(f"/api/v1/spans/{span_id}").json()
        assert body["exact_text"] == expected
        assert body["exact_text"] == target["text"][: len(expected)]
        assert body["block_id"] == target["id"]
        assert body["document_id"] == document_id
        assert body["quote_hash"] == text_hash(expected)
        assert body["section_path_source"] in {"toc", "flat"}
        assert body["source_locator"]["spine_href"]

        # 刷新恢复位置：保存 → 新请求读取（等同刷新）→ 同一 Block 与选区
        section_id = target["section_id"]
        payload = {
            "section_id": section_id,
            "block_id": target["id"],
            "selection_start": start,
            "selection_end": end,
        }
        assert api.put(
            f"/api/v1/documents/{document_id}/position", json=payload
        ).status_code == 200
        restored = api.get(f"/api/v1/documents/{document_id}/position").json()
        assert restored["block_id"] == target["id"]
        assert restored["section_id"] == section_id
        assert restored["selection_start"] == start
        assert restored["selection_end"] == end
        assert restored["block_text"] == target["text"]

    # 按作者列出书库：两个作者、两本书，作者与作品可交叉索引
    authors = api.get("/api/v1/authors").json()["items"]
    author_names = {row["canonical_name"] for row in authors}
    assert {"Plato", "庄周"} <= author_names
    documents = api.get("/api/v1/documents").json()["items"]
    assert {doc["id"] for doc in documents} == {
        english["document_id"], chinese["document_id"]
    }
    works = api.get("/api/v1/works").json()["items"]
    for author_key in ("plato",):
        scoped = api.get("/api/v1/works", params={"author_key": author_key}).json()
        assert all(work["author_key"] == author_key for work in scoped["items"])
    assert len(works) == 2


def _toc_leaves(nodes: list[dict]) -> list[str]:
    leaves: list[str] = []
    for node in nodes:
        if node["children"]:
            leaves.extend(_toc_leaves(node["children"]))
        elif node["section_id"]:
            leaves.append(node["section_id"])
    return leaves


# ---------------------------------------------------------------------------
# 2. Gate A 人工重点：随机抽检坐标
# ---------------------------------------------------------------------------


def test_gate_a_random_block_audit_matches_original_slices(api: TestClient):  # noqa: ANN001
    """随机抽 3 个 Block：DB 原文切片、quote_hash、API exact_text 三方一致。"""
    result = _import(api, ENGLISH)
    document_id = result["document_id"]

    with repo_db.get_session_factory()() as session:
        blocks = (
            session.query(Block)
            .filter(Block.document_id == document_id)
            .order_by(Block.reading_order)
            .all()
        )
    assert len(blocks) >= 3
    sampled = random.Random(20261213).sample(blocks, 3)

    for block in sampled:
        start = 0
        end = len(block.text)
        with repo_db.get_session_factory()() as session:
            live = session.get(Block, block.id)
            span = _materialize_span(session, live, start, end)
            expected = live.text[start:end]
            span_id = span.id
        body = api.get(f"/api/v1/spans/{span_id}").json()
        assert body["exact_text"] == expected
        assert body["quote_hash"] == text_hash(expected)
        assert len(expected) == end - start


def test_gate_a_tampered_block_fails_span_instead_of_quoting_changed_text(api: TestClient):  # noqa: ANN001
    """坐标链路的负向验收：原文变化后，旧 Span 返回 SPAN_INTEGRITY_ERROR。"""
    result = _import(api, ENGLISH)
    document_id = result["document_id"]
    with repo_db.get_session_factory()() as session:
        block = (
            session.query(Block)
            .filter(Block.document_id == document_id, Block.block_type == "paragraph")
            .first()
        )
        span = _materialize_span(session, block, 0, min(8, len(block.text)))
        span_id = span.id
        block_id = block.id

    with repo_db.get_session_factory()() as session:
        block = session.get(Block, block_id)
        block.text = "篡改后的开头" + block.text
        session.commit()

    response = api.get(f"/api/v1/spans/{span_id}")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "SPAN_INTEGRITY_ERROR"


# ---------------------------------------------------------------------------
# 3. 目录顺序与 Spine 顺序不一致
# ---------------------------------------------------------------------------


def test_gate_a_toc_order_differs_from_spine_but_reading_is_spine(api: TestClient):  # noqa: ANN001
    """英文 fixture 的 NCX 顺序故意与 Spine 不同：目录按 TOC，正文按阅读顺序。"""
    result = _import(api, ENGLISH)
    document_id = result["document_id"]

    toc = api.get(f"/api/v1/documents/{document_id}/toc").json()
    toc_titles = [node["title"] for node in _flatten(toc["nodes"]) if node["section_id"]]

    sections = _readable_sections(document_id)
    spine_titles = [section.title for section in sections]
    assert toc_titles, "TOC 叶子节点为空"
    assert toc_titles != spine_titles, "fixture 应保持 TOC 与 Spine 顺序不同"

    # 正文仍严格按 Spine reading_order，且每节可读
    reading_orders = [section.reading_order for section in sections]
    assert reading_orders == sorted(reading_orders)
    for section in sections:
        blocks = _section_blocks(document_id, section.id)
        if blocks:
            assert [block.reading_order for block in blocks] == sorted(
                block.reading_order for block in blocks
            )


def _flatten(nodes: list[dict]) -> list[dict]:
    flat: list[dict] = []
    for node in nodes:
        flat.append(node)
        flat.extend(_flatten(node["children"]))
    return flat


# ---------------------------------------------------------------------------
# 4. 重复上传、损坏文件
# ---------------------------------------------------------------------------


def test_gate_a_duplicate_and_damaged_uploads_leave_no_orphans(api: TestClient, tmp_path: Path):  # noqa: ANN001
    first = _import(api, ENGLISH)
    with open(ENGLISH, "rb") as fh:
        duplicate = api.post(
            "/api/v1/imports",
            files={"file": (ENGLISH.name, fh, "application/epub+zip")},
        )
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True
    assert duplicate.json()["document_id"] == first["document_id"]

    damaged = tmp_path / "gate_a_damaged.epub"
    damaged.write_bytes(b"\x00" * 1024)
    rejected = api.post(
        "/api/v1/imports",
        files={"file": (damaged.name, damaged.read_bytes(), "application/epub+zip")},
    )
    assert rejected.status_code == 415

    with repo_db.get_session_factory()() as session:
        assert session.query(Document).count() == 1
        assert (
            session.query(Block).filter(Block.document_id == first["document_id"]).count()
            == first["job"]["quality"]["block_count"]
        )


# ---------------------------------------------------------------------------
# 5. 笔记与删除（v1.1 追加）
# ---------------------------------------------------------------------------


def test_gate_a_note_survives_and_deletion_marks_it_stale(api: TestClient):  # noqa: ANN001
    result = _import(api, ENGLISH)
    document_id = result["document_id"]
    with repo_db.get_session_factory()() as session:
        block = (
            session.query(Block)
            .filter(Block.document_id == document_id, Block.block_type == "paragraph")
            .first()
        )
        block_id, section_id = block.id, block.section_id

    created = api.post(
        "/api/v1/notes",
        json={
            "document_id": document_id,
            "block_id": block_id,
            "selection_start": 0,
            "selection_end": min(6, len(api.get(f"/api/v1/blocks/{block_id}").json()["text"])),
            "body_md": "Gate A 验收笔记",
        },
    )
    assert created.status_code == 201, created.json()
    note_id = created.json()["id"]

    # 刷新/新请求后笔记仍在，锚点仍可解析
    listed = api.get("/api/v1/notes", params={"document_id": document_id}).json()
    assert any(note["id"] == note_id for note in listed["items"])
    anchor = api.get(f"/api/v1/blocks/{block_id}").json()
    assert anchor["section_id"] == section_id

    # 删除书：笔记不物理删除，标记 source_stale；正文与派生行全部清理
    with repo_db.get_session_factory()() as session:
        session.add(
            Memory(
                id="mem_gate_a",
                memory_type="concept_card",
                payload={"concept_name": "洞穴"},
                evidence=[{"span_id": "span_deleted_by_gate_a"}],
            )
        )
        session.add(
            Span(
                id="span_deleted_by_gate_a",
                block_id=block_id,
                start=0,
                end=1,
                quote_hash=text_hash(anchor["text"][:1]),
                source_role=anchor["source_role"],
            )
        )
        session.commit()

    deleted = api.delete(f"/api/v1/documents/{document_id}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True

    with repo_db.get_session_factory()() as session:
        assert session.get(Document, document_id) is None
        assert session.query(Block).filter(Block.document_id == document_id).count() == 0
        assert session.query(BlockLink).filter(
            BlockLink.source_block_id == block_id
        ).count() == 0
        assert session.query(Span).filter(Span.id == "span_deleted_by_gate_a").count() == 0
        note = session.get(Note, note_id)
        assert note is not None and note.status == "source_stale"
        memory = session.get(Memory, "mem_gate_a")
        assert memory is not None  # 记忆本体保留
        assert memory.evidence[0]["status"] == "evidence_stale"

    # 重复删除幂等
    again = api.delete(f"/api/v1/documents/{document_id}")
    assert again.status_code == 200
    assert again.json()["already_deleted"] is True


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001
    """已迁移的临时库 + 应用（lifespan 会启动导入 worker）。"""
    return client
