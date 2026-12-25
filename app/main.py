"""统一错误结构与 FastAPI 应用装配。

错误响应遵循 DEVELOPMENT_SPEC 第 14.1 节：
{"error": {"code", "message", "request_id", "details"}}，不返回堆栈。

装配顺序（修改前先读这里）：
1. `create_app()` 注册 CORS 与 request_id 中间件；
2. `register_routes()` 挂载业务路由（当前只有 health/settings/capabilities）；
3. `mount_frontend()` 最后执行，因为 StaticFiles 挂在 "/" 会吞掉其后注册的路由。

`request_id` 生命周期：中间件写入 contextvar，成功分支 reset；异常分支故意不 reset，
留给 `unhandled_handler` 写日志后再由下一请求覆盖（ContextVar 每个请求都会重新 set）。
"""

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import PurePosixPath

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import get_settings
from app.logging import configure_logging, reset_request_id, set_request_id
from app.services.errors import ServiceError

logger = logging.getLogger("app.request")


class AppError(Exception):
    """业务错误；code 必须来自 DEVELOPMENT_SPEC 第 9.4 节错误码表。"""

    def __init__(self, code: str, message: str, status_code: int = 400, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


def _jsonable_errors(errors: list[dict]) -> list[dict]:
    """Pydantic 校验错误的 ctx 可能含 ValueError 等不可 JSON 序列化对象（M21）。"""
    cleaned: list[dict] = []
    for error in errors:
        item = {key: value for key, value in error.items() if key != "ctx"}
        if "ctx" in error and isinstance(error["ctx"], dict):
            item["ctx"] = {key: str(value) for key, value in error["ctx"].items()}
        cleaned.append(item)
    return cleaned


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
    """启动：确保数据目录存在并初始化结构化日志；关闭：释放数据库引擎。

    注意：日志初始化放在 lifespan 而非模块导入期，测试里 `create_app()` 不会
    重复注册 handler；应用启动进程只执行一次。
    """
    settings = get_settings()
    settings.ensure_dirs()
    configure_logging(settings)

    from app.services.imports import create_import_service, reset_import_service

    service = create_import_service(settings)
    # 未到终态的 Job 一律置 failed（IMPORT_INTERRUPTED），不做断点续解析。
    service.recover_interrupted()
    # 未到终态的 Run：running → failed(RUN_INTERRUPTED)、pending → cancelled、
    # awaiting_confirmation 保留（M11 起可经 resume 继续）。
    from app.harness.run_manager import create_run_manager, reset_run_manager
    from app.repository.study import recover_interrupted_runs

    recover_interrupted_runs()
    create_run_manager(settings)

    yield

    reset_run_manager()
    reset_import_service()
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
        """每个请求生成或沿用 `x-request-id`，并注入日志上下文。

        - 前端/代理传入的 `x-request-id` 原样沿用，便于跨系统关联；
        - 响应头回写，前端可在错误提示中展示；
        - 异常路径不 reset（见模块 docstring）。
        """
        request.state.request_id = request.headers.get("x-request-id") or f"req_{uuid.uuid4().hex}"
        token = set_request_id(request.state.request_id)
        try:
            response = await call_next(request)
        except Exception:
            # 异常路径由 unhandled_handler 记录日志，此时 request_id 必须仍然有效，
            # 因此在成功分支才 reset。ContextVar 每个请求都会重新 set，不会串号。
            raise
        reset_request_id(token)
        response.headers["x-request-id"] = request.state.request_id
        return response

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError):  # noqa: ANN202
        return _error_response(
            request.state.request_id, exc.code, exc.message, exc.status_code, exc.details
        )

    @app.exception_handler(ServiceError)
    async def service_error_handler(request: Request, exc: ServiceError):  # noqa: ANN202
        return _error_response(
            request.state.request_id, exc.code, exc.message, exc.status_code, exc.details
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):  # noqa: ANN202
        return _error_response(
            request.state.request_id, "INVALID_ARGUMENTS", "请求参数不合法。", 422,
            {"errors": _jsonable_errors(exc.errors())},
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_handler(request: Request, exc: StarletteHTTPException):  # noqa: ANN202
        return _error_response(
            request.state.request_id, "HTTP_ERROR", str(exc.detail), exc.status_code
        )

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception):  # noqa: ANN202
        """兜底：先写带堆栈的 JSONL 日志，再返回不含堆栈的统一错误信封。

        模型 Provider、数据库、解析器的未处理异常都会经过这里；M9 起还应把
        `run_id` 一起写入（目前 Request 级别只有 request_id）。
        """
        logger.exception(
            "unhandled exception",
            extra={"request_id": getattr(request.state, "request_id", None), "method": request.method},
        )
        return _error_response(
            request.state.request_id, "INTERNAL_ERROR", "服务内部错误，请查看本地日志。", 500
        )

    register_routes(app)
    mount_frontend(app)
    return app


def register_routes(app: FastAPI) -> None:
    """挂载业务路由。新增 API 模块时在这里 include_router，不要写进 create_app。"""
    from app.api import books, context, health, imports, memories, notes, search, study

    app.include_router(health.router, prefix="/api/v1")
    app.include_router(imports.router, prefix="/api/v1")
    app.include_router(books.router, prefix="/api/v1")
    app.include_router(context.router, prefix="/api/v1")
    app.include_router(notes.router, prefix="/api/v1")
    app.include_router(memories.router, prefix="/api/v1")
    app.include_router(search.router, prefix="/api/v1")
    app.include_router(study.router, prefix="/api/v1")
    app.include_router(health.page_router)

    @app.get("/api/v1/meta")
    async def meta():  # noqa: ANN202
        return {
            "name": "philosophy-reader",
            "version": "0.1.0",
            "spec": "DEVELOPMENT_SPEC.md",
            "time": datetime.now(UTC).isoformat(),
        }


class SpaStaticFiles(StaticFiles):
    """前端路由（如 /library、/read/xxx）刷新时回退到 index.html。

    - 带扩展名且不存在的路径仍返回 404，避免把缺失的资源请求回退成页面；
    - `/api/*`、`/docs`、`/redoc` 等非页面前缀不回退，未匹配的 API 路径必须保持
      404 错误信封（spec 14.1），不能被吞成 HTML；
    - Starlette 在文件不存在时抛 `HTTPException`（而不是返回 404 响应），两种形态都要处理。
    """

    NON_PAGE_PREFIXES = {"api", "docs", "redoc"}

    @classmethod
    def is_page_route(cls, path: str) -> bool:
        if "." in PurePosixPath(path).name:
            return False
        first = path.split("/", 1)[0]
        return first not in cls.NON_PAGE_PREFIXES

    async def get_response(self, path: str, scope):  # noqa: ANN001, ANN202
        is_page = self.is_page_route(path)
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404 or not is_page:
                raise
            return await super().get_response("index.html", scope)
        if response.status_code == 404 and is_page:
            return await super().get_response("index.html", scope)
        return response


def mount_frontend(app: FastAPI) -> None:
    """存在前端构建产物时托管静态文件；否则根路径给出可操作提示。"""
    settings = get_settings()
    dist = settings.app_frontend_dist
    if (dist / "index.html").exists():
        app.mount("/", SpaStaticFiles(directory=dist, html=True), name="frontend")
    else:

        @app.get("/")
        async def frontend_missing():  # noqa: ANN202
            return {
                "message": "前端尚未构建。开发时在 frontend/ 运行 npm run dev；"
                "生产演示前运行 npm run build。",
                "api_docs": "/docs",
            }


app = create_app()
