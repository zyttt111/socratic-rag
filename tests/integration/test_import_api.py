"""M3 导入服务与 API 集成测试（离线，真实 SQLite + 真实解析）。

覆盖 DEVELOPMENT_SPEC 7.1（状态机/去重/取消/重试/恢复）、7.7（删除）、7.8（位置）、
14.3–14.4（书库与阅读）、14.8（笔记）与 6.4 的数据不变量。
"""

import threading
import time
import zipfile
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, get_settings
from app.domain.enums import DocumentStatus
from app.domain.spans import text_hash
from app.repository import db as repo_db
from app.repository.models import (
    Author,
    Block,
    BlockLink,
    Document,
    Edition,
    ImportJob,
    Memory,
    Note,
    ReadingPosition,
    Section,
    Span,
    Work,
)
from app.services import imports as import_service

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"
CHINESE = FIXTURES / "zhuangzi_inner_chapters_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001
    """已迁移的临时库 + 应用（lifespan 会启动导入 worker）。"""
    return client


def _wait_for_job(client: TestClient, job_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/api/v1/imports/{job_id}").json()
        if body["status"] in {"ready", "failed", "cancelled"}:
            return body
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} did not reach a terminal state")


def _upload(client: TestClient, path: Path) -> tuple[int, dict]:
    with open(path, "rb") as fh:
        response = client.post(
            "/api/v1/imports",
            files={"file": (path.name, fh, "application/epub+zip")},
        )
    return response.status_code, response.json()


def _import_ready(client: TestClient, path: Path) -> dict:
    status_code, body = _upload(client, path)
    assert status_code == 202, body
    job = _wait_for_job(client, body["job_id"])
    assert job["status"] == "ready", job
    return {"document_id": body["document_id"], "job": job}


# ---------------------------------------------------------------------------
# 导入与去重
# ---------------------------------------------------------------------------


def test_import_epub_then_read_toc_and_blocks(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, ENGLISH)
    document_id = result["document_id"]

    document = api.get(f"/api/v1/documents/{document_id}").json()
    assert document["status"] == "ready"
    assert document["author_key"] == "plato"
    assert document["parser_version"].startswith("epub-m2/1")
    assert document["toc_source"] == "nav"
    assert document["quality"]["block_count"] == 19

    toc = api.get(f"/api/v1/documents/{document_id}/toc").json()
    assert toc["toc_source"] == "nav"
    assert toc["nodes"][0]["title"] == "Book VII"
    assert toc["nodes"][0]["section_id"] is None  # 分组节点只有标题
    children = [c["title"] for c in toc["nodes"][0]["children"]]
    assert children == ["Book VII. The Idea of the Good", "Book VII. The Allegory of the Cave"]
    assert all(c["section_id"] for c in toc["nodes"][0]["children"])

    # 用 Block API 校对：读取第一个正文 Section 的 Block
    with repo_db.get_session_factory()() as session:
        section = (
            session.query(Section)
            .filter(Section.document_id == document_id, Section.reading_order == 1)
            .one()
        )
        section_id = section.id
    blocks = api.get(
        f"/api/v1/documents/{document_id}/sections/{section_id}/blocks?limit=3"
    ).json()
    assert blocks["items"][0]["block_type"] == "heading"
    assert blocks["items"][0]["source_role"] == "primary_text"
    assert blocks["items"][1]["text"].startswith("And now, I said")
    assert blocks["items"][0]["section_path"][0] == "Book VII"
    assert blocks["items"][0]["section_path_source"] == "toc"
    assert len(blocks["items"]) == 3
    assert blocks["next_cursor"] is not None
    # 游标续读不重不漏
    follow = api.get(
        f"/api/v1/documents/{document_id}/sections/{section_id}/blocks"
        f"?limit=3&cursor={blocks['next_cursor']}"
    ).json()
    assert follow["items"][0]["reading_order"] == blocks["items"][-1]["reading_order"] + 1

    # 全文 Block 数量一致
    total = 0
    cursor = 0
    while True:
        page = api.get(
            f"/api/v1/documents/{document_id}/sections/{section_id}/blocks"
            f"?limit=50&cursor={cursor}"
        ).json()
        total += len(page["items"])
        if page["next_cursor"] is None:
            break
        cursor = page["next_cursor"]
    with repo_db.get_session_factory()() as session:
        expected = session.query(Block).filter(Block.section_id == section_id).count()
    assert total == expected


def test_notes_blocks_carry_translator_role(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, ENGLISH)
    document_id = result["document_id"]
    with repo_db.get_session_factory()() as session:
        notes_section = (
            session.query(Section)
            .filter(Section.document_id == document_id, Section.title == "Notes")
            .one()
        )
        notes_section_id = notes_section.id
        roles = (
            session.query(Block.source_role)
            .filter(Block.section_id == notes_section_id)
            .all()
        )
    assert roles and all(role == "translator_note" for (role,) in roles)
    page = api.get(
        f"/api/v1/documents/{document_id}/sections/{notes_section_id}/blocks"
    ).json()
    assert page["items"][0]["source_role"] == "translator_note"


def test_duplicate_upload_does_not_create_second_document(api: TestClient):  # noqa: ANN001
    first = _import_ready(api, ENGLISH)
    code, body = _upload(api, ENGLISH)
    assert code == 200
    assert body["duplicate"] is True
    assert body["document_id"] == first["document_id"]
    assert body["status"] == "ready"
    # 重复请求自身的 Job 记录也标记 duplicate（与原 Job 区分）
    duplicate_job = api.get(f"/api/v1/imports/{body['job_id']}").json()
    assert duplicate_job["duplicate"] is True
    assert duplicate_job["document_id"] == first["document_id"]

    with repo_db.get_session_factory()() as session:
        assert session.query(Document).count() == 1
        assert session.query(Block).filter(Block.document_id == first["document_id"]).count() == 19
        jobs = session.query(ImportJob).all()
        assert len(jobs) == 2
        assert sum(1 for job in jobs if job.duplicate) == 1


def test_corrupt_file_fails_without_partial_rows(api: TestClient, tmp_path: Path):  # noqa: ANN001
    bad_path = tmp_path / "generated_bad.epub"
    bad_path.write_bytes(b"not an epub")
    code, body = _upload(api, bad_path)
    assert code == 415
    assert body["error"]["code"] == "UNSUPPORTED_FORMAT"
    assert "Traceback" not in str(body)

    # 非规范 EPUB 在上传阶段即拒绝（spec 7.1.1），不进入 Job，也不留下任何记录
    raw = ENGLISH.read_bytes()
    truncated_path = tmp_path / "generated_truncated.epub"
    truncated_path.write_bytes(raw[: len(raw) // 2])
    code, body = _upload(api, truncated_path)
    assert code == 415
    assert body["error"]["code"] == "UNSUPPORTED_FORMAT"

    plain_zip_path = tmp_path / "generated_plain.zip"
    with zipfile.ZipFile(plain_zip_path, "w") as zf:
        zf.writestr("hello.txt", "not a book")
    code, body = _upload(api, plain_zip_path)
    assert code == 415
    assert body["error"]["code"] == "UNSUPPORTED_FORMAT"

    with repo_db.get_session_factory()() as session:
        assert session.query(Document).count() == 0
        assert session.query(ImportJob).count() == 0
    originals = get_settings().originals_dir
    assert not any(originals.glob("*.epub"))
    assert not any((originals / ".tmp").glob("*.part"))


def test_mimetype_valid_but_broken_epub_fails_in_job(api: TestClient, tmp_path: Path):  # noqa: ANN001
    """mimetype 合规但结构损坏：进入 Job 并以 INVALID_EPUB 失败，可重试、可删除。"""
    broken_path = tmp_path / "generated_broken.epub"
    with zipfile.ZipFile(broken_path, "w") as zf:
        zf.writestr(
            zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED
        )
    code, body = _upload(api, broken_path)
    assert code == 202, body
    job = _wait_for_job(api, body["job_id"])
    assert job["status"] == "failed"
    assert job["error_code"] == "INVALID_EPUB"
    assert job["error_message"]


def test_upload_too_large_is_rejected(api: TestClient, monkeypatch):  # noqa: ANN001
    monkeypatch.setenv("UPLOAD_MAX_BYTES", "1024")
    get_settings.cache_clear()
    import_service.reset_import_service()
    try:
        code, body = _upload(api, ENGLISH)
    finally:
        import_service.reset_import_service()
        monkeypatch.delenv("UPLOAD_MAX_BYTES", raising=False)
        get_settings.cache_clear()
    assert code == 413
    assert body["error"]["code"] == "UPLOAD_TOO_LARGE"


def test_cancel_before_worker_finishes(api: TestClient, monkeypatch):  # noqa: ANN001
    """在解析前请求取消：Job 进入 cancelling，最终 cancelled，不留下 Block。"""
    service = import_service.get_import_service()

    original_run = service._run_job

    def slow_run(job_id: str) -> None:  # noqa: ANN202
        # 模拟 worker 卡在解析前；取消请求必须先于阶段推进
        time.sleep(0.5)
        original_run(job_id)

    monkeypatch.setattr(service, "_run_job", slow_run)
    status_code, body = _upload(api, ENGLISH)
    assert status_code == 202
    cancelled = api.delete(f"/api/v1/imports/{body['job_id']}")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] in {"cancelling", "cancelled"}

    job = _wait_for_job(api, body["job_id"])
    assert job["status"] == "cancelled"
    with repo_db.get_session_factory()() as session:
        document = session.get(Document, body["document_id"])
        assert document is not None
        assert document.status == DocumentStatus.CANCELLED.value
        assert session.query(Block).filter(Block.document_id == body["document_id"]).count() == 0


def test_retry_after_failure(api: TestClient, monkeypatch):  # noqa: ANN001
    """第一次解析失败 → Job failed；retry 创建新 Job 并成功。"""
    from app.importers import epub_importer

    original_parse = epub_importer.EpubImporter.parse
    failed_once = {"done": False}

    def flaky_parse(self, path, document_id=None):  # noqa: ANN001, ANN202
        if not failed_once["done"]:
            failed_once["done"] = True
            from app.domain.enums import ImportErrorCode
            from app.importers.base import BookImportError

            raise BookImportError(ImportErrorCode.INVALID_EPUB, "模拟解析失败")
        return original_parse(self, path, document_id=document_id)

    monkeypatch.setattr(epub_importer.EpubImporter, "parse", flaky_parse)
    status_code, body = _upload(api, CHINESE)
    job = _wait_for_job(api, body["job_id"])
    assert job["status"] == "failed"
    assert job["error_code"] == "INVALID_EPUB"
    assert job["error_message"]

    retry = api.post(f"/api/v1/imports/{body['job_id']}/retry")
    assert retry.status_code == 202
    retried = _wait_for_job(api, retry.json()["job_id"])
    assert retried["status"] == "ready"

    with repo_db.get_session_factory()() as session:
        # 失败 Job 保留审计；旧文档行被重试复用
        assert session.query(ImportJob).filter(ImportJob.document_id == body["document_id"]).count() == 2
        assert session.query(Document).count() == 1


def test_recover_interrupted_jobs(api: TestClient):  # noqa: ANN001
    with repo_db.get_session_factory()() as session:
        document = Document(
            id="doc_interrupted", edition_id=None, file_hash="b" * 64,
            file_format="epub", source_path="originals/b.epub", status="parsing",
        )
        session.add(document)
        session.add(
            ImportJob(
                id="job_interrupted", document_id="doc_interrupted", status="parsing",
                stage="parsing", progress=30, cancel_requested=False,
            )
        )
        session.commit()

    service = import_service.get_import_service()
    count = service.recover_interrupted()
    assert count >= 1
    with repo_db.get_session_factory()() as session:
        job = session.get(ImportJob, "job_interrupted")
        assert job.status == "failed"
        assert job.error_code == "IMPORT_INTERRUPTED"
        assert session.get(Document, "doc_interrupted").status == "failed"


# ---------------------------------------------------------------------------
# 书库聚合
# ---------------------------------------------------------------------------


def test_authors_and_works_grouping(api: TestClient):  # noqa: ANN001
    _import_ready(api, ENGLISH)
    _import_ready(api, CHINESE)

    authors = api.get("/api/v1/authors").json()["items"]
    keys = {author["canonical_name"] for author in authors}
    assert "Plato" in keys and "庄周" in keys
    plato = next(a for a in authors if a["canonical_name"] == "Plato")
    assert plato["document_count"] == 1 and plato["work_count"] == 1

    works = api.get("/api/v1/works").json()["items"]
    assert len(works) == 2
    plato_works = api.get("/api/v1/works?author_key=plato").json()["items"]
    assert len(plato_works) == 1
    assert plato_works[0]["document_count"] == 1


def test_patch_document_metadata_recomputes_author(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, CHINESE)
    document_id = result["document_id"]
    with repo_db.get_session_factory()() as session:
        edition_id = session.get(Document, document_id).edition_id
        work_id = session.get(Edition, edition_id).work_id

    patched = api.patch(
        f"/api/v1/documents/{document_id}",
        json={"author_name": "Zhuang Zhou", "language": "zh"},
    )
    assert patched.status_code == 200
    body = patched.json()
    assert body["author_key"] == "zhuang_zhou"
    with repo_db.get_session_factory()() as session:
        work = session.get(Work, work_id)
        # work_id 不随元数据修改而变
        assert work.id == work_id
        assert work.author_key == "zhuang_zhou"
        assert work.author == "Zhuang Zhou"


# ---------------------------------------------------------------------------
# Span
# ---------------------------------------------------------------------------


def test_span_returns_exact_slice_and_verifies_hash(api: TestClient):  # noqa: ANN001
    from app.importers.base import short_digest

    result = _import_ready(api, ENGLISH)
    document_id = result["document_id"]
    with repo_db.get_session_factory()() as session:
        block = (
            session.query(Block)
            .filter(Block.document_id == document_id, Block.block_type == "paragraph")
            .first()
        )
        assert block is not None
        start, end = 0, min(12, len(block.text))
        quote = block.text[start:end]
        span = Span(
            id=f"span_{short_digest(block.id, str(start), str(end))}",
            block_id=block.id, start=start, end=end,
            quote_hash=text_hash(quote), source_role=block.source_role,
        )
        session.add(span)
        session.commit()
        span_id = span.id
        expected_text = quote

    body = api.get(f"/api/v1/spans/{span_id}").json()
    assert body["exact_text"] == expected_text
    assert body["section_path_source"] in {"toc", "flat"}
    assert body["source_locator"]["spine_href"]

    # 篡改 Block 文本后，旧 Span 必须失败而不是返回被篡改的"引文"
    with repo_db.get_session_factory()() as session:
        block = session.get(Block, body["block_id"])
        block.text = "篡改后的文本" + block.text
        session.commit()
    response = api.get(f"/api/v1/spans/{span_id}")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "SPAN_INTEGRITY_ERROR"


def test_block_api_reports_section_path(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, ENGLISH)
    document_id = result["document_id"]
    with repo_db.get_session_factory()() as session:
        cave = (
            session.query(Section)
            .filter(Section.document_id == document_id, Section.reading_order == 1)
            .one()
        )
        block = (
            session.query(Block)
            .filter(Block.section_id == cave.id, Block.block_type == "paragraph")
            .first()
        )
        block_id = block.id
    body = api.get(f"/api/v1/blocks/{block_id}").json()
    assert body["document_id"] == document_id
    # TOC 分组节点 "Book VII" 必须出现在路径里（6.3.1）
    assert body["section_path"] == ["Book VII", "Book VII. The Allegory of the Cave"]
    assert body["section_path_source"] == "toc"
    assert body["text"]
    assert body["links"] == [] or all("target_block_id" in link for link in body["links"])

    missing = api.get("/api/v1/blocks/blk_missing")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "BLOCK_NOT_FOUND"


def test_links_are_persisted_for_internal_targets(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, ENGLISH)
    with repo_db.get_session_factory()() as session:
        links = session.query(BlockLink).filter(
            BlockLink.source_block_id.in_(
                sa.select(Block.id).where(Block.document_id == result["document_id"])
            )
        ).all()
    assert {link.link_type for link in links} == {"footnote_ref", "footnote_backref"}
    assert all(link.target_block_id for link in links)


# ---------------------------------------------------------------------------
# 阅读位置
# ---------------------------------------------------------------------------


def test_position_roundtrip_across_clients(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, ENGLISH)
    document_id = result["document_id"]
    with repo_db.get_session_factory()() as session:
        block = (
            session.query(Block)
            .filter(Block.document_id == document_id, Block.block_type == "paragraph")
            .first()
        )
        payload = {
            "section_id": block.section_id,
            "block_id": block.id,
            "selection_start": 2,
            "selection_end": 8,
            "pinned": False,
        }

    empty = api.get(f"/api/v1/documents/{document_id}/position")
    assert empty.status_code == 204

    put = api.put(f"/api/v1/documents/{document_id}/position", json=payload)
    assert put.status_code == 200
    assert put.json()["block_id"] == payload["block_id"]

    got = api.get(f"/api/v1/documents/{document_id}/position").json()
    assert got["section_id"] == payload["section_id"]
    assert got["selection_start"] == 2 and got["selection_end"] == 8

    # 非法偏移与跨书 Block 被拒绝
    bad = api.put(
        f"/api/v1/documents/{document_id}/position",
        json={**payload, "selection_start": -1},
    )
    assert bad.status_code == 422

    other = _import_ready(api, CHINESE)
    cross = api.put(
        f"/api/v1/documents/{other['document_id']}/position",
        json=payload,
    )
    assert cross.status_code == 422
    assert cross.json()["error"]["code"] == "INVALID_ARGUMENTS"


def test_position_stale_after_block_removed(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, ENGLISH)
    document_id = result["document_id"]
    with repo_db.get_session_factory()() as session:
        block = (
            session.query(Block)
            .filter(Block.document_id == document_id, Block.block_type == "paragraph")
            .first()
        )
        session.add(
            ReadingPosition(
                id="pos_test", document_id=document_id,
                section_id=block.section_id, block_id="blk_missing",
                selection_start=None, selection_end=None, pinned=False,
            )
        )
        session.commit()

    response = api.get(f"/api/v1/documents/{document_id}/position")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "POSITION_STALE"


# ---------------------------------------------------------------------------
# 笔记（EX1）
# ---------------------------------------------------------------------------


def _first_paragraph(api: TestClient, document_id: str) -> tuple[str, str]:  # noqa: ANN001
    with repo_db.get_session_factory()() as session:
        block = (
            session.query(Block)
            .filter(Block.document_id == document_id, Block.block_type == "paragraph")
            .first()
        )
        return block.id, block.section_id


def test_note_crud_and_anchor_validation(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, ENGLISH)
    document_id = result["document_id"]
    block_id, _ = _first_paragraph(api, document_id)

    created = api.post(
        "/api/v1/notes",
        json={
            "document_id": document_id,
            "block_id": block_id,
            "selection_start": 0,
            "selection_end": 7,
            "note_type": "annotation",
            "origin": "user",
            "body_md": "我的批注",
        },
    )
    assert created.status_code == 201
    note_id = created.json()["id"]

    listed = api.get(f"/api/v1/notes?document_id={document_id}").json()
    assert any(note["id"] == note_id for note in listed["items"])

    patched = api.patch(f"/api/v1/notes/{note_id}", json={"body_md": "修订后的批注"})
    assert patched.status_code == 200
    assert patched.json()["revision"] == 2

    # 越界偏移与跨书锚点被拒绝
    bad_offset = api.post(
        "/api/v1/notes",
        json={
            "document_id": document_id,
            "block_id": block_id,
            "selection_start": 0,
            "selection_end": 10_000,
            "body_md": "越界",
        },
    )
    assert bad_offset.status_code == 422

    other = _import_ready(api, CHINESE)
    cross = api.post(
        "/api/v1/notes",
        json={"document_id": other["document_id"], "block_id": block_id, "body_md": "跨书"},
    )
    assert cross.status_code == 422

    # AI 笔记必须带来源
    missing_source = api.post(
        "/api/v1/notes",
        json={
            "document_id": document_id,
            "block_id": block_id,
            "origin": "ai",
            "body_md": "AI 草稿",
        },
    )
    assert missing_source.status_code == 422

    archived = api.delete(f"/api/v1/notes/{note_id}")
    assert archived.json()["purged"] is False
    assert api.get(f"/api/v1/notes/{note_id}").json()["status"] == "archived"

    purged = api.delete(f"/api/v1/notes/{note_id}?purge=true")
    assert purged.json()["purged"] is True
    assert api.get(f"/api/v1/notes/{note_id}").status_code == 404


# ---------------------------------------------------------------------------
# 删除（7.7）
# ---------------------------------------------------------------------------


def test_delete_document_cascades_and_is_idempotent(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, ENGLISH)
    document_id = result["document_id"]
    block_id, _ = _first_paragraph(api, document_id)

    api.post(
        "/api/v1/notes",
        json={"document_id": document_id, "block_id": block_id, "body_md": "删除前笔记"},
    )

    with repo_db.get_session_factory()() as session:
        block = session.get(Block, block_id)
        span = Span(
            id="span_to_delete", block_id=block_id, start=0, end=5,
            quote_hash=text_hash(block.text[:5]),
            source_role=block.source_role,
        )
        session.add(span)
        session.add(
            Memory(
                id="mem_with_evidence", memory_type="concept_card",
                payload={"concept_name": "洞穴"}, evidence=[{"span_id": "span_to_delete"}],
            )
        )
        session.commit()

    deleted = api.delete(f"/api/v1/documents/{document_id}")
    assert deleted.status_code == 200
    body = deleted.json()
    assert body["deleted"] is True
    assert body["source_deleted"] is False
    assert body["log_id"]

    with repo_db.get_session_factory()() as session:
        assert session.get(Document, document_id) is None
        assert session.query(Section).filter(Section.document_id == document_id).count() == 0
        assert session.query(Block).filter(Block.document_id == document_id).count() == 0
        assert session.query(Span).filter(Span.id == "span_to_delete").count() == 0
        memory = session.get(Memory, "mem_with_evidence")
        assert memory is not None  # 记忆本体不删
        assert memory.evidence[0]["status"] == "evidence_stale"
        note_status = session.query(Note.status).all()
        assert note_status and all(status == "source_stale" for (status,) in note_status)

    # 重复删除幂等成功
    again = api.delete(f"/api/v1/documents/{document_id}")
    assert again.status_code == 200
    assert again.json()["deleted"] is True
    assert again.json()["already_deleted"] is True


def test_delete_source_file_only_when_requested(api: TestClient, tmp_data_dir):  # noqa: ANN001
    result = _import_ready(api, ENGLISH)
    document_id = result["document_id"]
    originals = list((tmp_data_dir / "originals").glob("*.epub"))
    assert len(originals) == 1

    api.delete(f"/api/v1/documents/{document_id}?delete_source=true")
    assert not (tmp_data_dir / "originals" / originals[0].name).exists()


# ---------------------------------------------------------------------------
# 封面派生数据（M4）——样本运行时生成，仓库不跟踪书籍二进制
# ---------------------------------------------------------------------------


def test_cover_endpoint_serves_extracted_image(api: TestClient, tmp_data_dir, epub_builder):  # noqa: ANN001
    result = _import_ready(api, epub_builder.build(cover="epub2"))
    document_id = result["document_id"]

    document = api.get(f"/api/v1/documents/{document_id}").json()
    assert document["cover_url"] == f"/api/v1/documents/{document_id}/cover"
    listed = api.get("/api/v1/documents").json()["items"][0]
    assert listed["cover_url"] == document["cover_url"]

    response = api.get(f"/api/v1/documents/{document_id}/cover")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert "max-age" in response.headers.get("cache-control", "")

    stored = list((tmp_data_dir / "covers").glob("*.png"))
    assert len(stored) == 1
    assert stored[0].read_bytes() == response.content


def test_delete_document_removes_derived_cover(api: TestClient, tmp_data_dir, epub_builder):  # noqa: ANN001
    result = _import_ready(api, epub_builder.build(cover="epub3"))
    document_id = result["document_id"]
    assert api.get(f"/api/v1/documents/{document_id}/cover").status_code == 200

    api.delete(f"/api/v1/documents/{document_id}")
    assert not list((tmp_data_dir / "covers").glob("*.png"))
    # 源文件默认保留
    assert list((tmp_data_dir / "originals").glob("*.epub"))


def test_cover_endpoint_returns_404_for_book_without_cover(api: TestClient, epub_builder):  # noqa: ANN001
    result = _import_ready(api, epub_builder.build(cover="none"))
    document_id = result["document_id"]
    response = api.get(f"/api/v1/documents/{document_id}/cover")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "COVER_NOT_FOUND"


def test_documents_without_cover_report_null_cover_url(api: TestClient, epub_builder):  # noqa: ANN001
    """无封面书：payload 中 cover_url 为 null（前端据此显示占位卡）。"""
    result = _import_ready(api, epub_builder.build(cover="none"))
    document = api.get(f"/api/v1/documents/{result['document_id']}").json()
    assert document["cover_url"] is None
    assert api.get(f"/api/v1/documents/{result['document_id']}/cover").status_code == 404


# ---------------------------------------------------------------------------
# 删除与幂等
# ---------------------------------------------------------------------------


def test_read_apis_return_document_not_ready_for_failed(api: TestClient):  # noqa: ANN001
    with repo_db.get_session_factory()() as session:
        session.add(
            Document(
                id="doc_not_ready", edition_id=None, file_hash="c" * 64,
                file_format="epub", source_path="originals/c.epub", status="failed",
            )
        )
        session.commit()

    for path in (
        "/api/v1/documents/doc_not_ready/toc",
        "/api/v1/documents/doc_not_ready/position",
    ):
        response = api.get(path)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "DOCUMENT_NOT_READY"

    missing = api.get("/api/v1/documents/doc_missing")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "DOCUMENT_NOT_FOUND"


# ---------------------------------------------------------------------------
# M3.7 回归：分页、PATCH 严格性、重复上传状态码、空元数据过滤、笔记归属
# ---------------------------------------------------------------------------


def test_works_keyset_pagination_does_not_drop_rows(api: TestClient):  # noqa: ANN001
    """标题序与 ID 序相反时，keyset 分页必须不重不漏。"""
    with repo_db.get_session_factory()() as session:
        session.add(Author(id="aut_p", canonical_name="P", status="active"))
        session.add_all(
            [
                Work(id="work_m", title="A-first", author="P", author_key="p", author_id="aut_p"),
                Work(id="work_z", title="B-second", author="P", author_key="p", author_id="aut_p"),
                Work(id="work_a", title="C-third", author="P", author_key="p", author_id="aut_p"),
            ]
        )
        for index, work_id in enumerate(["work_m", "work_z", "work_a"]):
            session.add(
                Edition(id=f"ed_{index}", work_id=work_id)
            )
            session.add(
                Document(
                    id=f"doc_{index}", edition_id=f"ed_{index}", file_hash=str(index) * 64,
                    file_format="epub", source_path="x", status="ready",
                )
            )
        session.commit()

    page1 = api.get("/api/v1/works?limit=2").json()
    page2 = api.get(
        f"/api/v1/works?limit=2&cursor={page1['next_cursor']}"
    ).json()
    titles = [item["title"] for item in page1["items"] + page2["items"]]
    assert titles == ["A-first", "B-second", "C-third"]
    assert page2["next_cursor"] is None

    bad = api.get("/api/v1/works?cursor=not-a-cursor")
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "INVALID_ARGUMENTS"


def test_works_pagination_with_orphans_does_not_underfill(api: TestClient):  # noqa: ANN001
    """孤立 Work 在 SQL 层被过滤；混合场景下每一页都必须满页。"""
    with repo_db.get_session_factory()() as session:
        session.add(Author(id="aut_mix", canonical_name="M", status="active"))
        # ready 作品 A、C、E；孤立作品 B、D（夹在中间）
        for idx, (work_id, title, ready) in enumerate(
            [
                ("w_a", "Alpha", True),
                ("w_b", "Beta", False),
                ("w_c", "Charlie", True),
                ("w_d", "Delta", False),
                ("w_e", "Echo", True),
            ]
        ):
            session.add(
                Work(id=work_id, title=title, author="M", author_key="mix", author_id="aut_mix")
            )
            if ready:
                session.add(Edition(id=f"mix_ed_{idx}", work_id=work_id))
                session.add(
                    Document(
                        id=f"mix_doc_{idx}", edition_id=f"mix_ed_{idx}",
                        file_hash=str(idx) * 64, file_format="epub",
                        source_path="x", status="ready",
                    )
                )
        session.commit()

    page1 = api.get("/api/v1/works?limit=2").json()
    assert [w["title"] for w in page1["items"]] == ["Alpha", "Charlie"]
    page2 = api.get(f"/api/v1/works?limit=2&cursor={page1['next_cursor']}").json()
    assert [w["title"] for w in page2["items"]] == ["Echo"]
    assert page2["next_cursor"] is None


def test_patch_rejects_unsupported_fields(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, CHINESE)
    document_id = result["document_id"]
    response = api.patch(
        f"/api/v1/documents/{document_id}", json={"title": "新标题", "isbn": "123"}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_ARGUMENTS"


def test_duplicate_upload_while_active_returns_202(api: TestClient, monkeypatch):  # noqa: ANN001
    service = import_service.get_import_service()
    original_run = service._run_job
    gate = threading.Event()

    def blocked_run(job_id: str) -> None:  # noqa: ANN202
        gate.wait(5)
        original_run(job_id)

    monkeypatch.setattr(service, "_run_job", blocked_run)
    code1, body1 = _upload(api, ENGLISH)
    assert code1 == 202
    code2, body2 = _upload(api, ENGLISH)
    assert code2 == 202
    assert body2["duplicate"] is True
    assert body2["job_id"] == body1["job_id"]
    assert "正在导入" in (body2["message"] or "")
    gate.set()
    job = _wait_for_job(api, body1["job_id"])
    assert job["status"] == "ready"


def test_library_lists_hide_orphan_metadata(api: TestClient):  # noqa: ANN001
    with repo_db.get_session_factory()() as session:
        session.add(Author(id="aut_orphan", canonical_name="Orphan", status="active"))
        session.add(
            Work(id="work_orphan", title="Orphan Work", author="Orphan",
                 author_key="orphan", author_id="aut_orphan")
        )
        session.commit()

    works = api.get("/api/v1/works").json()["items"]
    assert all(item["id"] != "work_orphan" for item in works)
    authors = api.get("/api/v1/authors").json()["items"]
    assert all(item["id"] != "aut_orphan" for item in authors)

    # 显式 include_empty 才能看到孤立元数据（审计/清理入口）
    assert any(
        item["id"] == "work_orphan"
        for item in api.get("/api/v1/works?include_empty=true").json()["items"]
    )
    assert any(
        item["id"] == "aut_orphan"
        for item in api.get("/api/v1/authors?include_empty=true").json()["items"]
    )


def test_missing_section_returns_section_not_found(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, ENGLISH)
    response = api.get(
        f"/api/v1/documents/{result['document_id']}/sections/sec_missing/blocks"
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "SECTION_NOT_FOUND"


def test_note_work_id_is_derived_not_trusted(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, ENGLISH)
    document_id = result["document_id"]
    block_id, _ = _first_paragraph(api, document_id)
    with repo_db.get_session_factory()() as session:
        edition_id = session.get(Document, document_id).edition_id
        real_work_id = session.get(Edition, edition_id).work_id

    created = api.post(
        "/api/v1/notes",
        json={"document_id": document_id, "block_id": block_id, "body_md": "派生归属"},
    ).json()
    assert created["work_id"] == real_work_id

    forged = api.post(
        "/api/v1/notes",
        json={
            "document_id": document_id,
            "block_id": block_id,
            "work_id": "work_forged",
            "body_md": "伪造归属",
        },
    )
    assert forged.status_code == 422
    assert forged.json()["error"]["code"] == "INVALID_ARGUMENTS"


def test_retry_reuses_active_job(api: TestClient, monkeypatch):  # noqa: ANN001
    """两个并发 retry 不应排队两次解析。"""
    from app.domain.enums import ImportErrorCode
    from app.importers import epub_importer
    from app.importers.base import BookImportError

    original_parse = epub_importer.EpubImporter.parse
    fail_once = {"done": False}

    def flaky_parse(self, path, document_id=None):  # noqa: ANN001, ANN202
        if not fail_once["done"]:
            fail_once["done"] = True
            raise BookImportError(ImportErrorCode.INVALID_EPUB, "模拟失败")
        return original_parse(self, path, document_id=document_id)

    monkeypatch.setattr(epub_importer.EpubImporter, "parse", flaky_parse)
    _, body = _upload(api, CHINESE)
    failed = _wait_for_job(api, body["job_id"])
    assert failed["status"] == "failed"

    service = import_service.get_import_service()
    gate = threading.Event()
    original_run = service._run_job

    def blocked_run(job_id: str) -> None:  # noqa: ANN202
        gate.wait(5)
        original_run(job_id)

    monkeypatch.setattr(service, "_run_job", blocked_run)
    first = api.post(f"/api/v1/imports/{body['job_id']}/retry")
    second = api.post(f"/api/v1/imports/{body['job_id']}/retry")
    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json()["duplicate"] is True
    assert first.json()["job_id"] == second.json()["job_id"]

    gate.set()
    retried = _wait_for_job(api, first.json()["job_id"])
    assert retried["status"] == "ready"
    with repo_db.get_session_factory()() as session:
        attempts = session.query(ImportJob).filter(
            ImportJob.document_id == body["document_id"]
        ).count()
    assert attempts == 2  # 原 Job + 一次重试，无第三次
