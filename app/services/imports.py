"""导入服务：上传、去重、Job 状态机、取消/重试/重启恢复（DEVELOPMENT_SPEC 7.1）。

执行模型：模块级单 worker 线程池。Job 行是唯一进度事实源；API 立即返回 job_id。
SQLite 是单写者，串行导入最稳，也让取消的"阶段边界检查"有明确语义。

取消语义（协作式）：单次 EPUB 解析无法中途打断，worker 在每个阶段边界检查
`cancel_requested`；命中则不落库，Job 置 cancelled。已在解析中的请求会先到
cancelling 中间态，完成后才进入 cancelled。
"""

import hashlib
import logging
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from sqlalchemy.exc import IntegrityError, OperationalError

from app.config import Settings, get_settings
from app.domain.enums import (
    ACTIVE_IMPORT_STATUSES,
    DocumentStatus,
    ImportErrorCode,
    ImportStage,
)
from app.importers.base import BookImportError, document_id_from_hash
from app.importers.epub import sniff_format
from app.importers.epub_importer import EpubImporter
from app.importers.mobi import (
    MOBI_FORMATS,
    SOURCE_EXT,
    ConversionCancelledError,
    MobiConverter,
    assert_not_drm,
)
from app.repository import books as books_repo
from app.repository.db import get_session_factory
from app.services import covers

logger = logging.getLogger("app.imports")

# 取消标记按数据库 URL 共享：即使服务实例被重建（测试/配置切换），
# 已在旧 worker 线程中运行的 Job 仍能看到同一个取消集合。
_CANCEL_REGISTRY: dict[str, tuple[threading.Lock, set[str]]] = {}
_CANCEL_REGISTRY_LOCK = threading.Lock()


def _cancel_state_for(database_url: str) -> tuple[threading.Lock, set[str]]:
    with _CANCEL_REGISTRY_LOCK:
        state = _CANCEL_REGISTRY.get(database_url)
        if state is None:
            state = (threading.Lock(), set())
            _CANCEL_REGISTRY[database_url] = state
        return state

# 阶段 → 真实进度；只在阶段边界取值，不伪造百分比（spec 7.1）。
_STAGE_PROGRESS = {
    ImportStage.UPLOADED: 0,
    ImportStage.DETECTING: 10,
    ImportStage.CONVERTING: 20,
    ImportStage.PARSING: 30,
    ImportStage.INDEXING: 80,
    ImportStage.READY: 100,
}


@dataclass
class UploadResult:
    job_id: str
    document_id: str
    status: str
    duplicate: bool
    enqueued: bool


class ImportService:
    """上传与 Job 编排。`create_import_service()` 每个应用实例一份。"""

    def __init__(self, settings: Settings | None = None):
        self._settings = settings or get_settings()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="import")
        self._lock, self._cancelled = _cancel_state_for(self._settings.database_url)
        self._report_persist_ms = 0

    def update_settings(self, settings: Settings) -> None:
        """M21：设置热更新后替换持有的 settings（后续 Job 使用新配置）。"""
        self._settings = settings

    # ------------------------------------------------------------------ 生命周期

    def recover_interrupted(self) -> int:
        """重启后把未到终态的 Job 置 failed（IMPORT_INTERRUPTED），关联文档置 failed。

        空库/未迁移时（例如健康检查测试）安静跳过：恢复是尽力而为，不能阻断启动。
        """
        from sqlalchemy.exc import OperationalError

        from app.repository.models import Document, ImportJob

        count = 0
        with get_session_factory()() as session:
            try:
                jobs = list(
                    session.query(ImportJob)
                    .filter(ImportJob.status.in_(tuple(ACTIVE_IMPORT_STATUSES)))
                    .all()
                )
                for job in jobs:
                    job.status = ImportStage.FAILED.value
                    job.stage = ImportStage.FAILED.value
                    job.error_code = ImportErrorCode.IMPORT_INTERRUPTED.value
                    job.error_detail = "服务重启时导入未完成，已置为 failed；请显式重试。"
                    if job.document_id:
                        document = session.get(Document, job.document_id)
                        if document and document.status in ACTIVE_IMPORT_STATUSES:
                            document.status = DocumentStatus.FAILED.value
                    count += 1
                session.commit()
            except OperationalError:
                session.rollback()
                logger.warning("import_jobs table not ready; skip recovery", exc_info=False)
                return 0
            except Exception:
                session.rollback()
                raise
        if count:
            logger.warning("recovered interrupted import jobs", extra={"count": count})
        return count

    def shutdown(self, wait: bool = True) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=False)

    # ------------------------------------------------------------------ 上传

    def submit_upload(self, stream: BinaryIO, filename: str | None = None) -> UploadResult:
        """保存上传并登记 Job；返回 202 语义（或重复文件的 200 语义）。

        `stream` 支持 `.file` 风格的二进制对象；读取大小由 `UPLOAD_MAX_BYTES` 强制。
        超过限制抛 `BookImportError(UPLOAD_TOO_LARGE)`。
        """
        settings = self._settings
        settings.ensure_dirs()
        tmp_dir = settings.originals_dir / ".tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        stamp = f"{time.time_ns()}"
        tmp_path = tmp_dir / f"upload-{stamp}.part"

        digest = hashlib.sha256()
        total = 0
        final_path: Path | None = None
        created_new_original = False
        try:
            with open(tmp_path, "wb") as dst:
                while chunk := stream.read(1024 * 1024):
                    total += len(chunk)
                    if total > settings.upload_max_bytes:
                        raise BookImportError(
                            ImportErrorCode.UPLOAD_TOO_LARGE,
                            f"上传体量超过上限 {settings.upload_max_bytes} 字节。",
                            {"max_bytes": settings.upload_max_bytes},
                        )
                    digest.update(chunk)
                    dst.write(chunk)
            file_hash = digest.hexdigest()
            fmt = sniff_format(tmp_path)
            if fmt == "epub":
                ext = ".epub"
            elif fmt in MOBI_FORMATS:
                # M16：DRM 确定性探测（只读文件头，不尝试解密）；命中直接拒绝，
                # 不创建 documents 行、不留临时文件（spec 7.1.1）。
                assert_not_drm(tmp_path)
                ext = SOURCE_EXT
            else:
                # spec 7.1.1：既不是规范 EPUB 也不是可转换 MOBI 的文件当场拒绝。
                raise BookImportError(
                    ImportErrorCode.UNSUPPORTED_FORMAT,
                    f"不支持的格式：{fmt}（支持 EPUB 与通过 Calibre 转换的 MOBI）。",
                    {"format": fmt},
                )
            final_path = settings.originals_dir / f"{file_hash}{ext}"
            if not final_path.exists():
                shutil.move(str(tmp_path), final_path)
                created_new_original = True
            else:
                tmp_path.unlink(missing_ok=True)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

        document_id = document_id_from_hash(file_hash)
        try:
            return self._register_job(
                document_id,
                file_hash,
                final_path,
                tmp_path=tmp_path,
                file_format=fmt,
            )
        except BookImportError:
            # 前置校验失败（如 CONVERTER_UNAVAILABLE）：不留临时文件；
            # 本次新移动的原文件也清理（已有同名内容寻址文件不删）。
            tmp_path.unlink(missing_ok=True)
            if created_new_original:
                final_path.unlink(missing_ok=True)
            raise

    def _register_job(
        self,
        document_id: str,
        file_hash: str,
        final_path: Path,
        *,
        tmp_path: Path,
        file_format: str = "epub",
    ) -> UploadResult:
        from app.repository.models import Document

        relative_path = str(final_path.relative_to(self._settings.originals_dir))
        with get_session_factory()() as session:
            try:
                document = session.get(Document, document_id)
                existing = books_repo.latest_job_for_document(session, document_id)

                if document is not None and document.status == DocumentStatus.READY.value:
                    result = self._duplicate_result(session, document_id, existing)
                    session.commit()
                    tmp_path.unlink(missing_ok=True)
                    return result

                if existing is not None and existing.status in ACTIVE_IMPORT_STATUSES:
                    # 不并行解析；该 job 标记为 duplicate，后台 Job 完成后进入 ready
                    existing.duplicate = True
                    session.commit()
                    tmp_path.unlink(missing_ok=True)
                    return UploadResult(
                        job_id=existing.id,
                        document_id=document_id,
                        status=existing.status,
                        duplicate=True,
                        enqueued=False,
                    )

                if file_format in MOBI_FORMATS:
                    # 只有需要新转换时才要求转换器可用；重复上传不要求 Calibre（D103）。
                    MobiConverter(self._settings).require_path()

                if document is None:
                    document = Document(
                        id=document_id,
                        edition_id=None,  # 解析成功后在 persist 事务里回填
                        file_hash=file_hash,
                        file_format=file_format,
                        source_path=relative_path,
                        status=DocumentStatus.UPLOADED.value,
                    )
                    session.add(document)
                else:
                    document.source_path = relative_path
                    document.file_format = file_format
                    document.status = DocumentStatus.UPLOADED.value
                session.flush()

                job = self._new_job(session, document_id)
                job_id = job.id
                job_status = job.status
                session.commit()
            except IntegrityError:
                # 并发同文件上传：唯一约束兜底，回查既有的 ready 文档
                session.rollback()
                with get_session_factory()() as retry:
                    existing = books_repo.latest_job_for_document(retry, document_id)
                    result = self._duplicate_result(retry, document_id, existing)
                    retry.commit()
                tmp_path.unlink(missing_ok=True)
                return result

        tmp_path.unlink(missing_ok=True)
        self._executor.submit(self._run_job, job_id)
        return UploadResult(
            job_id=job_id,
            document_id=document_id,
            status=job_status,
            duplicate=False,
            enqueued=True,
        )

    def _new_job(self, session, document_id: str):  # noqa: ANN001
        from app.repository.models import ImportJob

        job = ImportJob(
            id=f"job_{time.time_ns()}",
            document_id=document_id,
            status=ImportStage.UPLOADED.value,
            stage=ImportStage.UPLOADED.value,
            progress=_STAGE_PROGRESS[ImportStage.UPLOADED],
            cancel_requested=False,
        )
        session.add(job)
        session.flush()
        return job

    def _duplicate_result(self, session, document_id: str, existing) -> UploadResult:  # noqa: ANN001
        """重复上传：新建一条 duplicate 标记的 ready Job，附既有 document_id。

        复用原 Job 会丢失「这次请求是重复上传」的信息；独立记录便于审计。
        """
        from app.repository.models import ImportJob

        job = ImportJob(
            id=f"job_{time.time_ns()}",
            document_id=document_id,
            status=ImportStage.READY.value,
            stage=ImportStage.READY.value,
            progress=100,
            cancel_requested=False,
            duplicate=True,
        )
        session.add(job)
        session.flush()
        return UploadResult(
            job_id=job.id,
            document_id=document_id,
            status=job.status,
            duplicate=True,
            enqueued=False,
        )

    # ------------------------------------------------------------------ 取消 / 重试

    def request_cancel(self, job_id: str) -> dict:
        from app.repository.models import ImportJob

        with get_session_factory()() as session:
            job = session.get(ImportJob, job_id)
            if job is None:
                raise LookupError(job_id)
            if job.status in (ImportStage.FAILED.value, ImportStage.CANCELLED.value, ImportStage.READY.value):
                return self._job_status(job)
            with self._lock:
                self._cancelled.add(job_id)
            job.cancel_requested = True
            if job.status in ACTIVE_IMPORT_STATUSES:
                job.status = ImportStage.CANCELLING.value
                job.stage = ImportStage.CANCELLING.value
            session.commit()
            return self._job_status(job)

    def retry(self, job_id: str) -> UploadResult:
        from app.repository.models import ImportJob

        with get_session_factory()() as session:
            job = session.get(ImportJob, job_id)
            if job is None:
                raise LookupError(job_id)
            if job.status != ImportStage.FAILED.value:
                raise ValueError("only failed jobs can be retried")
            document_id = job.document_id
            if not document_id:
                raise ValueError("job has no document")
            active = books_repo.latest_job_for_document(session, document_id)
            if active is not None and active.status in ACTIVE_IMPORT_STATUSES:
                # 已有活动 Job（含并发的另一个 retry）：复用，不重复排队
                return UploadResult(
                    job_id=active.id,
                    document_id=document_id,
                    status=active.status,
                    duplicate=True,
                    enqueued=False,
                )
            new_job = self._new_job(session, document_id)
            new_job_id = new_job.id
            new_job_status = new_job.status
            session.commit()
        self._executor.submit(self._run_job, new_job_id)
        return UploadResult(
            job_id=new_job_id,
            document_id=document_id,
            status=new_job_status,
            duplicate=False,
            enqueued=True,
        )

    # ------------------------------------------------------------------ worker

    def _cancel_pending(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._cancelled

    def _set_stage(
        self, job_id: str, stage: ImportStage, *, document_status: str | None = None
    ) -> bool:
        """更新阶段；返回 False 表示 job 已被取消、不存在或无法推进。

        数据库不可写时返回 False，由调用方终结 Job（避免前端永久轮询）。
        """
        from app.repository.models import Document, ImportJob

        if self._cancel_pending(job_id):
            return False
        try:
            with get_session_factory()() as session:
                job = session.get(ImportJob, job_id)
                if job is None or job.status in (
                    ImportStage.CANCELLED.value,
                    ImportStage.FAILED.value,
                ):
                    return False
                if job.cancel_requested:
                    return False
                job.status = stage.value
                job.stage = stage.value
                job.progress = _STAGE_PROGRESS.get(stage, job.progress)
                if document_status and job.document_id:
                    document = session.get(Document, job.document_id)
                    if document is not None:
                        document.status = document_status
                session.commit()
        except OperationalError:
            logger.exception("could not advance import stage", extra={"job_id": job_id})
            return False
        return True

    def _fail_job(self, job_id: str, code: str, detail: str) -> None:
        from app.repository.models import Document, ImportJob

        with get_session_factory()() as session:
            job = session.get(ImportJob, job_id)
            if job is None:
                return
            job.status = ImportStage.FAILED.value
            job.stage = ImportStage.FAILED.value
            job.error_code = code
            job.error_detail = detail[:8000]
            if job.document_id:
                document = session.get(Document, job.document_id)
                if document is not None:
                    document.status = DocumentStatus.FAILED.value
            session.commit()

    def _cancel_job(self, job_id: str) -> None:
        from app.repository.models import Document, ImportJob

        with self._lock:
            self._cancelled.discard(job_id)
        with get_session_factory()() as session:
            job = session.get(ImportJob, job_id)
            if job is None:
                return
            job.status = ImportStage.CANCELLED.value
            job.stage = ImportStage.CANCELLED.value
            if job.document_id:
                document = session.get(Document, job.document_id)
                if document is not None and document.status != DocumentStatus.READY.value:
                    document.status = DocumentStatus.CANCELLED.value
            session.commit()

    def _run_job(self, job_id: str) -> None:
        from app.repository.models import Document, ImportJob

        def advance(stage: ImportStage, document_status: str) -> bool | None:
            """推进阶段；None 表示已取消（由调用方走 cancel 分支）。"""
            advanced = self._set_stage(job_id, stage, document_status=document_status)
            if advanced:
                return True
            if self._cancel_pending(job_id):
                return None
            # 非用户取消的推进失败（例如库写锁超时）：必须终结 Job
            logger.warning("job could not advance to %s", stage.value, extra={"job_id": job_id})
            self._fail_job(job_id, ImportErrorCode.INTERNAL_ERROR.value, "无法推进导入阶段。")
            return False

        try:
            archive_path: Path | None = None
            outcome = advance(ImportStage.DETECTING, DocumentStatus.DETECTING.value)
            if outcome is None:
                return self._cancel_job(job_id)
            if outcome is False:
                return

            with get_session_factory()() as session:
                job = session.get(ImportJob, job_id)
                if job is None:
                    return
                document = session.get(Document, job.document_id)
                if document is None:
                    raise BookImportError(
                        ImportErrorCode.INTERNAL_ERROR, "导入任务缺少 Document 行。"
                    )
                source_path = document.source_path
                file_format = document.file_format
                file_hash = document.file_hash
                absolute = self._settings.originals_dir / source_path

            # M16：MOBI 先经过 converting 阶段（Calibre 转换），转换产物是派生数据；
            # 后续解析仍复用 EpubImporter，不写第二套正文解析（spec 7.5）。
            conversion_chain: dict | None = None
            if file_format in MOBI_FORMATS:
                outcome = advance(ImportStage.CONVERTING, DocumentStatus.CONVERTING.value)
                if outcome is None:
                    return self._cancel_job(job_id)
                if outcome is False:
                    return
                try:
                    conversion = MobiConverter(self._settings).convert(
                        absolute,
                        file_hash,
                        is_cancelled=lambda: self._cancel_pending(job_id),
                    )
                except ConversionCancelledError:
                    return self._cancel_job(job_id)
                conversion_chain = conversion.chain_payload()
                archive_path = conversion.epub_path
            parse_path = archive_path if archive_path is not None else absolute

            outcome = advance(ImportStage.PARSING, DocumentStatus.PARSING.value)
            if outcome is None:
                return self._cancel_job(job_id)
            if outcome is False:
                return

            with get_session_factory()() as session:
                job = session.get(ImportJob, job_id)
                if job is None:
                    return
                parsed = EpubImporter(self._settings).parse(parse_path, document_id=job.document_id)

            if self._cancel_pending(job_id):
                return self._cancel_job(job_id)

            outcome = advance(ImportStage.INDEXING, DocumentStatus.INDEXING.value)
            if outcome is None:
                return self._cancel_job(job_id)
            if outcome is False:
                return

            # 索引阶段在 M6/M7 落地前是空操作；正文可用性不依赖索引。
            with get_session_factory()() as session:
                persist_started = time.monotonic()
                document = books_repo.persist_parsed_book(
                    session,
                    parsed,
                    source_path=source_path,
                    file_format=file_format,
                    file_hash=file_hash,
                    conversion_chain=conversion_chain,
                )
                session.commit()
                self._report_persist_ms = int((time.monotonic() - persist_started) * 1000)
                # 封面是派生数据：写入失败只记日志，不改变导入结果（spec 7.2）。
                # MOBI 的封面从转换后的 EPUB 读取（archive_path）。
                covers.store_cover(
                    self._settings,
                    document,
                    parsed.cover_href,
                    source_path,
                    archive_path=archive_path,
                )

            if self._cancel_pending(job_id):
                return self._cancel_job(job_id)

            outcome = advance(ImportStage.READY, DocumentStatus.READY.value)
            if outcome is None:
                return self._cancel_job(job_id)
        except BookImportError as exc:
            # 转换产物是派生数据：解析/落库失败时清理，失败重试会重新转换。
            if archive_path is not None:
                archive_path.unlink(missing_ok=True)
            if self._cancel_pending(job_id):
                self._cancel_job(job_id)
            else:
                self._fail_job(job_id, exc.code, f"{exc.message} {exc.details}")
            return
        except Exception as exc:  # noqa: BLE001 - 兜底：失败可诊断，堆栈只进本地日志
            if archive_path is not None:
                archive_path.unlink(missing_ok=True)
            logger.exception("import worker failed", extra={"job_id": job_id})
            if self._cancel_pending(job_id):
                self._cancel_job(job_id)
            else:
                self._fail_job(job_id, ImportErrorCode.INTERNAL_ERROR.value, repr(exc))
            return

    def _job_status(self, job) -> dict:  # noqa: ANN001
        return {
            "job_id": job.id,
            "document_id": job.document_id,
            "status": job.status,
            "stage": job.stage,
            "progress": job.progress,
            "error_code": job.error_code,
        }


_service: ImportService | None = None
_service_lock = threading.Lock()


def create_import_service(settings: Settings | None = None) -> ImportService:
    """每个应用实例（含每个测试临时库）一份服务与 worker。"""
    global _service
    with _service_lock:
        if _service is not None:
            _service.shutdown(wait=False)
        _service = ImportService(settings)
    return _service


def get_import_service() -> ImportService:
    global _service
    with _service_lock:
        if _service is None:
            _service = ImportService()
        return _service


def reset_import_service() -> None:
    global _service
    with _service_lock:
        if _service is not None:
            _service.shutdown(wait=True)
            _service = None


def delete_source_file(settings: Settings, source_path: str) -> tuple[bool, str | None]:
    """删除 originals 内的源文件；校验路径仍在 originals 目录内（防任意文件删除）。"""
    try:
        absolute = (settings.originals_dir / source_path).resolve()
    except OSError as exc:
        return False, f"路径解析失败：{exc}"
    originals = settings.originals_dir.resolve()
    if originals not in absolute.parents and absolute != originals:
        return False, "源文件路径越界，已拒绝删除。"
    if not absolute.exists():
        return True, None
    try:
        absolute.unlink()
    except OSError as exc:
        return False, f"删除源文件失败：{exc}"
    return True, None


def delete_converted_file(settings: Settings, file_hash: str) -> tuple[bool, str | None]:
    """删除派生转换产物 `converted/<file_hash>.epub`（M16）；不存在视为成功。

    与封面、索引一样属于派生数据：清理失败返回原因，由调用方记 partial/warnings，
    不阻断删除流程。
    """
    try:
        (settings.converted_dir / f"{file_hash}.epub").unlink(missing_ok=True)
    except OSError as exc:
        return False, f"删除转换产物失败：{exc}"
    return True, None
