"""服务层错误：与 app.main.AppError 同构，但避免 services → main 的反向依赖。

API 层捕获后转换为统一错误信封（code 来自 DEVELOPMENT_SPEC 9.4）。
"""


class ServiceError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}
