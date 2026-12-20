"""M16 MOBI 导入集成测试（离线；伪造 ebook-convert，不依赖真实 Calibre）。

覆盖 DEVELOPMENT_SPEC 7.1.1/7.5：上传分流、DRM 拒绝、无 Calibre 降级、
converting 阶段与转换链、复用 EpubImporter、取消、超时、失败重试、删除清理转换产物。
"""

import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, get_settings
from app.domain.enums import DocumentStatus
from app.repository import db as repo_db
from app.repository.models import Block, Document, ImportJob
from app.services import imports as import_service
from tests.unit.test_mobi_converter import _make_converter, write_mobi

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001
    return client


def _wait_for_job(client: TestClient, job_id: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/api/v1/imports/{job_id}").json()
        if body["status"] in {"ready", "failed", "cancelled"}:
            return body
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not reach a terminal state")


def _upload_path(client: TestClient, path: Path, content_type: str = "application/octet-stream"):
    with open(path, "rb") as fh:
        response = client.post(
            "/api/v1/imports",
            files={"file": (path.name, fh, content_type)},
        )
    return response.status_code, response.json()


@pytest.fixture
def calibre_env(tmp_path: Path, monkeypatch):  # noqa: ANN001
    """配置伪造 ebook-convert，并让导入服务使用同一份 settings。"""

    def configure(*, mode: str = "success", converter: Path | None = None):
        script = converter or _make_converter(tmp_path)
        monkeypatch.setenv("CALIBRE_CONVERTER_PATH", str(script))
        monkeypatch.setenv("FAKE_CONVERT_MODE", mode)
        monkeypatch.setenv("FAKE_CONVERT_EPUB", str(ENGLISH))
        get_settings.cache_clear()
        import_service.reset_import_service()
        return script

    yield configure
    monkeypatch.delenv("CALIBRE_CONVERTER_PATH", raising=False)
    monkeypatch.delenv("FAKE_CONVERT_MODE", raising=False)
    monkeypatch.delenv("FAKE_CONVERT_EPUB", raising=False)
    get_settings.cache_clear()
    import_service.reset_import_service()


# ---------------------------------------------------------------------------
# 无 Calibre / DRM 拒绝
# ---------------------------------------------------------------------------


def test_mobi_without_calibre_returns_converter_unavailable_and_epub_still_works(
    api: TestClient, tmp_path: Path
):
    source = write_mobi(tmp_path / "book.mobi")
    code, body = _upload_path(api, source)
    assert code == 409, body
    assert body["error"]["code"] == "CONVERTER_UNAVAILABLE"
    assert "Traceback" not in str(body)

    # 拒绝不留下 Document/Job/原文件
    with repo_db.get_session_factory()() as session:
        assert session.query(Document).count() == 0
        assert session.query(ImportJob).count() == 0
    originals = get_settings().originals_dir
    assert not any(originals.glob("*.mobi"))
    assert not any((originals / ".tmp").glob("*.part"))

    # EPUB 不受影响
    code, body = _upload_path(api, ENGLISH, "application/epub+zip")
    assert code == 202, body
    assert _wait_for_job(api, body["job_id"])["status"] == "ready"


def test_drm_mobi_is_rejected_at_upload(api: TestClient, tmp_path: Path, calibre_env):  # noqa: ANN001
    calibre_env(mode="success")
    source = write_mobi(tmp_path / "drm.mobi", encryption_type=1)
    code, body = _upload_path(api, source)
    assert code == 400, body
    assert body["error"]["code"] == "DRM_PROTECTED"
    with repo_db.get_session_factory()() as session:
        assert session.query(Document).count() == 0
        assert session.query(ImportJob).count() == 0
    assert not any(get_settings().originals_dir.glob("*.mobi"))


def test_unsupported_format_still_rejected(api: TestClient, tmp_path: Path):
    junk = tmp_path / "junk.bin"
    junk.write_bytes(b"definitely not a book")
    code, body = _upload_path(api, junk)
    assert code == 415
    assert body["error"]["code"] == "UNSUPPORTED_FORMAT"


# ---------------------------------------------------------------------------
# 转换成功：复用 EPUB Importer、源 hash 身份、转换链
# ---------------------------------------------------------------------------


def test_mobi_convert_then_reuse_epub_importer(api: TestClient, tmp_path: Path, calibre_env):  # noqa: ANN001
    import hashlib

    calibre_env(mode="success")
    source = write_mobi(tmp_path / "republic.mobi")
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()

    code, body = _upload_path(api, source)
    assert code == 202, body
    assert body["document_id"] == f"doc_{source_hash[:16]}"

    job = _wait_for_job(api, body["job_id"])
    assert job["status"] == "ready", job

    with repo_db.get_session_factory()() as session:
        document = session.get(Document, body["document_id"])
        assert document.file_format == "mobi"
        assert document.file_hash == source_hash  # 源文件身份（D102）
        assert document.source_path == f"{source_hash}.mobi"
        # 正文由 EpubImporter 解析（与 ENGLISH fixture 相同结构）
        assert session.query(Block).filter(Block.document_id == document.id).count() == 19
        assert document.conversion_chain["converter"] == "calibre"
        assert document.conversion_chain["chain"] == [{"from": "mobi", "to": "epub"}]
        assert document.conversion_chain["converter_version"]
        # 原文件与转换产物都存在
        settings = get_settings()
        assert (settings.originals_dir / document.source_path).exists()
        assert (settings.converted_dir / f"{source_hash}.epub").exists()

    detail = api.get(f"/api/v1/documents/{body['document_id']}").json()
    assert detail["file_format"] == "mobi"
    assert detail["conversion_chain"]["converter"] == "calibre"
    assert detail["file_hash"] == source_hash

    # 目录与正文可读
    toc = api.get(f"/api/v1/documents/{body['document_id']}/toc").json()
    assert toc["nodes"][0]["title"] == "Book VII"


def test_epub_document_has_null_conversion_chain(api: TestClient):
    from tests.integration.test_import_api import _import_ready

    result = _import_ready(api, ENGLISH)
    detail = api.get(f"/api/v1/documents/{result['document_id']}").json()
    assert detail["conversion_chain"] is None
    assert detail["file_format"] == "epub"


def test_mobi_cover_is_extracted_from_converted_epub(api: TestClient, tmp_path: Path, calibre_env):  # noqa: ANN001
    calibre_env(mode="success")
    source = write_mobi(tmp_path / "book.mobi")
    code, body = _upload_path(api, source)
    assert code == 202
    assert _wait_for_job(api, body["job_id"])["status"] == "ready"

    detail = api.get(f"/api/v1/documents/{body['document_id']}").json()
    assert detail["cover_url"] == f"/api/v1/documents/{body['document_id']}/cover"
    cover = api.get(f"/api/v1/documents/{body['document_id']}/cover")
    assert cover.status_code == 200
    assert cover.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_duplicate_mobi_upload_does_not_convert_again(api: TestClient, tmp_path: Path, calibre_env):  # noqa: ANN001
    calibre_env(mode="success")
    source = write_mobi(tmp_path / "book.mobi")
    code, body = _upload_path(api, source)
    assert code == 202
    first = _wait_for_job(api, body["job_id"])
    assert first["status"] == "ready"

    code2, body2 = _upload_path(api, source)
    assert code2 == 200
    assert body2["duplicate"] is True
    assert body2["document_id"] == body["document_id"]

    with repo_db.get_session_factory()() as session:
        assert session.query(Document).count() == 1
        assert session.query(Block).count() == 19


# ---------------------------------------------------------------------------
# 失败、超时、取消、重试
# ---------------------------------------------------------------------------


def test_conversion_failure_marks_job_failed(api: TestClient, tmp_path: Path, calibre_env):  # noqa: ANN001
    calibre_env(mode="fail")
    source = write_mobi(tmp_path / "book.mobi")
    code, body = _upload_path(api, source)
    assert code == 202
    job = _wait_for_job(api, body["job_id"])
    assert job["status"] == "failed"
    assert job["error_code"] == "CONVERSION_FAILED"
    assert job["error_message"]
    with repo_db.get_session_factory()() as session:
        assert session.get(Document, body["document_id"]).status == DocumentStatus.FAILED.value
        assert session.query(Block).count() == 0


def test_conversion_timeout_marks_job_failed(api: TestClient, tmp_path: Path, monkeypatch):  # noqa: ANN001
    script = _make_converter(tmp_path)
    monkeypatch.setenv("CALIBRE_CONVERTER_PATH", str(script))
    monkeypatch.setenv("FAKE_CONVERT_MODE", "sleep")
    monkeypatch.setenv("CONVERSION_TIMEOUT_SECONDS", "0.5")
    get_settings.cache_clear()
    import_service.reset_import_service()
    try:
        source = write_mobi(tmp_path / "book.mobi")
        code, body = _upload_path(api, source)
        assert code == 202
        job = _wait_for_job(api, body["job_id"], timeout=15)
        assert job["status"] == "failed"
        assert job["error_code"] == "CONVERSION_FAILED"
    finally:
        monkeypatch.delenv("CONVERSION_TIMEOUT_SECONDS", raising=False)
        monkeypatch.delenv("CALIBRE_CONVERTER_PATH", raising=False)
        monkeypatch.delenv("FAKE_CONVERT_MODE", raising=False)
        get_settings.cache_clear()
        import_service.reset_import_service()


def test_cancel_during_conversion(api: TestClient, tmp_path: Path, calibre_env):  # noqa: ANN001
    calibre_env(mode="sleep")
    source = write_mobi(tmp_path / "book.mobi")
    code, body = _upload_path(api, source)
    assert code == 202

    # 等 worker 进入 converting（或被取消前的任意活动态）后请求取消
    cancelled = api.delete(f"/api/v1/imports/{body['job_id']}")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] in {"cancelling", "cancelled"}

    job = _wait_for_job(api, body["job_id"], timeout=15)
    assert job["status"] == "cancelled"
    with repo_db.get_session_factory()() as session:
        document = session.get(Document, body["document_id"])
        assert document.status == DocumentStatus.CANCELLED.value
        assert session.query(Block).count() == 0
    assert not list(get_settings().converted_dir.glob("*.epub"))


def test_drm_detected_by_converter_message_marks_failed(api: TestClient, tmp_path: Path, calibre_env):  # noqa: ANN001
    calibre_env(mode="drm")
    source = write_mobi(tmp_path / "book.mobi")
    code, body = _upload_path(api, source)
    assert code == 202
    job = _wait_for_job(api, body["job_id"])
    assert job["status"] == "failed"
    assert job["error_code"] == "DRM_PROTECTED"


def test_retry_after_conversion_failure_reconverts(api: TestClient, tmp_path: Path, calibre_env):  # noqa: ANN001
    calibre_env(mode="fail")
    source = write_mobi(tmp_path / "book.mobi")
    code, body = _upload_path(api, source)
    assert code == 202
    failed = _wait_for_job(api, body["job_id"])
    assert failed["status"] == "failed"

    import os

    os.environ["FAKE_CONVERT_MODE"] = "success"
    retried = api.post(f"/api/v1/imports/{body['job_id']}/retry")
    assert retried.status_code == 202
    job = _wait_for_job(api, retried.json()["job_id"])
    assert job["status"] == "ready", job
    with repo_db.get_session_factory()() as session:
        assert session.query(Document).count() == 1
        assert session.query(Block).count() == 19


# ---------------------------------------------------------------------------
# 删除与清理
# ---------------------------------------------------------------------------


def test_delete_mobi_document_cleans_converted_artifact(api: TestClient, tmp_path: Path, calibre_env):  # noqa: ANN001
    calibre_env(mode="success")
    source = write_mobi(tmp_path / "book.mobi")
    code, body = _upload_path(api, source)
    assert code == 202
    assert _wait_for_job(api, body["job_id"])["status"] == "ready"

    settings = get_settings()
    converted = list(settings.converted_dir.glob("*.epub"))
    assert len(converted) == 1

    deleted = api.delete(f"/api/v1/documents/{body['document_id']}")
    assert deleted.status_code == 200
    assert not list(settings.converted_dir.glob("*.epub"))
    # delete_source 默认 false：原文件保留
    assert list(settings.originals_dir.glob("*.mobi"))

    deleted = api.delete(f"/api/v1/documents/{body['document_id']}")  # 幂等
    assert deleted.status_code == 200


def test_converted_artifact_removed_on_parse_failure(api: TestClient, tmp_path: Path, calibre_env, monkeypatch):  # noqa: ANN001
    """转换成功但后续解析失败：孤立转换产物被清理，失败可重试。"""
    from app.domain.enums import ImportErrorCode
    from app.importers import epub_importer
    from app.importers.base import BookImportError

    calibre_env(mode="success")
    original_parse = epub_importer.EpubImporter.parse

    def flaky_parse(self, path, document_id=None):  # noqa: ANN001, ANN202
        if str(get_settings().converted_dir) in str(path):
            raise BookImportError(ImportErrorCode.INVALID_EPUB, "模拟解析失败")
        return original_parse(self, path, document_id=document_id)

    monkeypatch.setattr(epub_importer.EpubImporter, "parse", flaky_parse)
    source = write_mobi(tmp_path / "book.mobi")
    code, body = _upload_path(api, source)
    assert code == 202
    job = _wait_for_job(api, body["job_id"])
    assert job["status"] == "failed"
    assert job["error_code"] == "INVALID_EPUB"
    assert not list(get_settings().converted_dir.glob("*.epub"))

    monkeypatch.setattr(epub_importer.EpubImporter, "parse", original_parse)
    retried = api.post(f"/api/v1/imports/{body['job_id']}/retry")
    job = _wait_for_job(api, retried.json()["job_id"])
    assert job["status"] == "ready", job


# ---------------------------------------------------------------------------
# 能力探测
# ---------------------------------------------------------------------------


def test_capabilities_reports_mobi_only_when_executable(api: TestClient, tmp_path: Path, monkeypatch):  # noqa: ANN001
    monkeypatch.delenv("CALIBRE_CONVERTER_PATH", raising=False)
    get_settings.cache_clear()
    assert api.get("/api/v1/capabilities").json()["mobi"] is False

    script = _make_converter(tmp_path)
    monkeypatch.setenv("CALIBRE_CONVERTER_PATH", str(script))
    get_settings.cache_clear()
    caps = api.get("/api/v1/capabilities").json()
    assert caps["mobi"] is True
    assert caps["calibre_path_configured"] is True

    non_exec = tmp_path / "not-exec"
    non_exec.write_text("#!/bin/sh\n")
    non_exec.chmod(0o644)
    monkeypatch.setenv("CALIBRE_CONVERTER_PATH", str(non_exec))
    get_settings.cache_clear()
    caps = api.get("/api/v1/capabilities").json()
    assert caps["mobi"] is False
    assert caps["calibre_path_configured"] is True


def test_fake_converter_script_is_python(tmp_path: Path):
    script = _make_converter(tmp_path)
    assert script.read_text(encoding="utf-8").startswith(f"#!{sys.executable}")
