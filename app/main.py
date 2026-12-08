"""统一错误结构与 FastAPI 应用装配。

错误响应遵循 DEVELOPMENT_SPEC 第 14.1 节：
{"error": {"code", "message", "request_id", "details"}}，不返回堆栈。
"""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import get_settings


class AppError(Exception):
    """业务错误；code 必须来自 DEVELOPMENT_SPEC 第 9.4 节错误码表。"""

    def __init__(self, code: str, message: str, status_code: int = 400, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


def _error_response(request_id: str, code: str, message: str, status_code: int, details: dict | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "request_id": request_id,
                "details": details or {},
            }
        },
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    settings.ensure_dirs()
    yield
    from app.repository.db import reset_engine

    reset_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="philosophy-reader", version="0.1.0", lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.app_cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):  # noqa: ANN001
        request.state.request_id = request.headers.get("x-request-id") or f"req_{uuid.uuid4().hex}"
        response = await call_next(request)
        response.headers["x-request-id"] = request.state.request_id
        return response

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError):  # noqa: ANN202
        return _error_response(
            request.state.request_id, exc.code, exc.message, exc.status_code, exc.details
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):  # noqa: ANN202
        return _error_response(
            request.state.request_id, "INVALID_ARGUMENTS", "请求参数不合法。", 422,
            {"errors": exc.errors()},
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_handler(request: Request, exc: StarletteHTTPException):  # noqa: ANN202
        return _error_response(
            request.state.request_id, "HTTP_ERROR", str(exc.detail), exc.status_code
        )

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception):  # noqa: ANN202
        return _error_response(
            request.state.request_id, "INTERNAL_ERROR", "服务内部错误，请查看本地日志。", 500
        )

    register_routes(app)
    mount_frontend(app)
    return app


def register_routes(app: FastAPI) -> None:
    from app.api import health

    app.include_router(health.router, prefix="/api/v1")
    app.include_router(health.page_router)

    @app.get("/api/v1/meta")
    async def meta():  # noqa: ANN202
        return {
            "name": "philosophy-reader",
            "version": "0.1.0",
            "spec": "DEVELOPMENT_SPEC.md",
            "time": datetime.now(UTC).isoformat(),
        }


def mount_frontend(app: FastAPI) -> None:
    """存在前端构建产物时托管静态文件；否则根路径给出可操作提示。"""
    settings = get_settings()
    dist = settings.app_frontend_dist
    if (dist / "index.html").exists():
        from fastapi.staticfiles import StaticFiles

        app.mount("/", StaticFiles(directory=dist, html=True), name="frontend")
    else:

        @app.get("/")
        async def frontend_missing():  # noqa: ANN202
            return {
                "message": "前端尚未构建。开发时在 frontend/ 运行 npm run dev；"
                "生产演示前运行 npm run build。",
                "api_docs": "/docs",
            }


app = create_app()
