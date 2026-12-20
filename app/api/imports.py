"""导入 API（DEVELOPMENT_SPEC 7.1、14.3 节）。

- POST   /api/v1/imports                     上传（multipart），202/200
- GET    /api/v1/imports/{job_id}             阶段、进度、错误与质量报告
- POST   /api/v1/imports/{job_id}/retry       重试 failed Job
- DELETE /api/v1/imports/{job_id}             请求取消（协作式）
"""

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.api.deps import get_session, job_payload
from app.domain.enums import ImportStage
from app.importers.base import BookImportError
from app.repository import books as books_repo
from app.services import imports as import_service
from app.services.errors import ServiceError

router = APIRouter(prefix="/imports", tags=["imports"])


_ERROR_STATUS = {
    "UPLOAD_TOO_LARGE": 413,
    "UNSUPPORTED_FORMAT": 415,
    "CONVERTER_UNAVAILABLE": 409,
}


def _handle_import_error(exc: BookImportError) -> ServiceError:
    status = _ERROR_STATUS.get(exc.code, 400)
    return ServiceError(exc.code, exc.message, status, exc.details)


@router.post("", status_code=202)
def create_import(file: UploadFile = File(...)):  # noqa: B008
    service = import_service.get_import_service()
    try:
        result = service.submit_upload(file.file, file.filename)
    except BookImportError as exc:
        raise _handle_import_error(exc) from exc
    # spec 7.1：只有"已在书库（ready）"的重复上传返回 200；解析中的活动 Job 仍是 202。
    already_ready = result.duplicate and result.status == ImportStage.READY.value
    status_code = 200 if already_ready else 202
    if already_ready:
        message = "该文件已在书库中，未重复导入。"
    elif result.duplicate:
        message = "该文件正在导入中，已返回当前任务。"
    else:
        message = None
    return JSONResponse(
        status_code=status_code,
        content={
            "job_id": result.job_id,
            "document_id": result.document_id,
            "status": result.status,
            "duplicate": result.duplicate,
            "message": message,
        },
    )


@router.get("/{job_id}")
def read_import(job_id: str, session: Session = Depends(get_session)):  # noqa: B008
    job = books_repo.get_job(session, job_id)
    if job is None:
        raise ServiceError("DOCUMENT_NOT_FOUND", "导入任务不存在。", 404)
    return job_payload(session, job)


@router.post("/{job_id}/retry", status_code=202)
def retry_import(job_id: str):
    service = import_service.get_import_service()
    try:
        result = service.retry(job_id)
    except LookupError as exc:
        raise ServiceError("DOCUMENT_NOT_FOUND", "导入任务不存在。", 404) from exc
    except ValueError as exc:
        raise ServiceError("INVALID_ARGUMENTS", str(exc), 409) from exc
    return {
        "job_id": result.job_id,
        "document_id": result.document_id,
        "status": result.status,
        "duplicate": result.duplicate,
    }


@router.delete("/{job_id}")
def cancel_import(job_id: str):
    service = import_service.get_import_service()
    try:
        return service.request_cancel(job_id)
    except LookupError as exc:
        raise ServiceError("DOCUMENT_NOT_FOUND", "导入任务不存在。", 404) from exc
