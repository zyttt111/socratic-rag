"""结构化日志与密钥脱敏（DEVELOPMENT_SPEC 第 16.1–16.2 节）。

约定：
- 文件日志为 JSONL（`{data}/logs/app.jsonl`），每行一个 JSON 对象；
- `request_id` 与 `run_id` 通过 contextvars 注入，不靠手工传参；
- 所有 handler 输出前都经过脱敏，避免密钥出现在文件、控制台或异常堆栈；
- 本模块不读取数据库，不做业务判断，只负责格式与过滤。

启动时在 FastAPI lifespan 中调用一次；测试用 `reset_logging_for_tests()` 恢复。

线程模型说明：contextvars 会随 `asyncio` 任务传递，但**不会**自动进入裸
`ThreadPoolExecutor` 的工作线程。M9/M10 用线程池执行 Run 时，必须在 worker 内
`contextvars.copy_context().run(...)`，否则 `run_id` 不会出现在该线程的日志里。
"""

import json
import logging
import re
import threading
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from app.config import Settings

REQUEST_ID: ContextVar[str | None] = ContextVar("request_id", default=None)
RUN_ID: ContextVar[str | None] = ContextVar("run_id", default=None)

# LogRecord 的内置属性；序列化 extras 时排除，避免把 msg/level 等重复写入。
_STANDARD_ATTRS = frozenset(
    {
        "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
        "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
        "created", "msecs", "relativeCreated", "thread", "threadName",
        "processName", "process", "taskName", "message", "asctime",
    }
)

# 通用兜底：即使密钥没有出现在 Settings（例如临时环境变量、第三方库日志），也不落盘。
# 三个模式的第 1 个分组保留前缀（如 "Bearer " / "api_key="），只替换值；
# "sk-" 模式没有分组，整体替换为 REDACTION_MARK。
_GENERIC_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)((?:api[_-]?key|access[_-]?token)\s*[:=]\s*)[\"']?[^\s\"']{8,}"),
)
REDACTION_MARK = "[REDACTED]"

# 同一进程内可能反复初始化（测试、脚本）；只管理本模块添加的 handler，
# 不动 uvicorn / alembic 自己的配置。
_config_lock = threading.Lock()
_our_handlers: list[logging.Handler] = []
_configured_secrets: list[str] = []
_is_configured = False


def set_request_id(request_id: str | None) -> Token[str | None]:
    """写入当前上下文的 request_id；返回 token，供请求结束时 reset。"""
    return REQUEST_ID.set(request_id)


def set_run_id(run_id: str | None) -> Token[str | None]:
    """写入当前上下文的 run_id；M10 中每个 Run 开始时设置一次。"""
    return RUN_ID.set(run_id)


def reset_request_id(token: Token[str | None]) -> None:
    REQUEST_ID.reset(token)


def reset_run_id(token: Token[str | None]) -> None:
    RUN_ID.reset(token)


def redact(text: str, secrets: list[str] | tuple[str, ...] | None = None) -> str:
    """先按配置中的精确密钥替换，再用通用模式兜底。

    `secrets` 为空时回退到 `configure_logging` 时读入的配置密钥。
    少于 8 个字符的"密钥"不替换，避免把 "1" 之类的短值误伤全篇日志。
    """
    if not text:
        return text
    for secret in secrets or _configured_secrets:
        if secret and len(secret) >= 8:
            text = text.replace(secret, REDACTION_MARK)
    for pattern in _GENERIC_SECRET_PATTERNS:
        text = pattern.sub(
            lambda m: f"{m.group(1)}{REDACTION_MARK}" if m.lastindex else REDACTION_MARK,
            text,
        )
    return text


def _json_default(value: Any) -> str:
    """JSON 无法直接序列化的对象（Path、未知类型）降级为可读字符串。"""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    return repr(value)


def _secrets_from_settings(settings: Settings) -> list[str]:
    return [s for s in (settings.model_api_key, settings.embedding_api_key) if s]


def refresh_secrets(settings: Settings) -> None:
    """M21：设置热更新后刷新脱敏密钥表；不重建 handler。"""
    with _config_lock:
        _configured_secrets[:] = _secrets_from_settings(settings)


def _sanitize(value: Any, secrets: list[str]) -> Any:
    """递归清洗 extras：嵌套 dict/list 里的字符串同样要脱敏。"""
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {k: _sanitize(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v, secrets) for v in value]
    return value


class JsonFormatter(logging.Formatter):
    """把一条 LogRecord 输出为单行 JSON。

    脱敏在 `json.dumps` 之前完成：若先序列化再按明文替换，含引号/反斜杠的密钥
    会以 JSON 转义形式出现而匹配不到。所有进入 payload 的字符串统一走 `_sanitize`。
    """

    def __init__(self, secrets: list[str] | None = None) -> None:
        super().__init__()
        self._fixed_secrets = list(secrets or [])

    def format(self, record: logging.LogRecord) -> str:
        secrets = [*self._fixed_secrets, *_configured_secrets]
        payload: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage(), secrets),
        }
        if (request_id := REQUEST_ID.get()) is not None:
            payload["request_id"] = request_id
        if (run_id := RUN_ID.get()) is not None:
            payload["run_id"] = run_id

        # LogRecord 的内置字段已在 _STANDARD_ATTRS 中排除，其余即调用方传入的 extra。
        extras = {k: v for k, v in record.__dict__.items() if k not in _STANDARD_ATTRS}
        if extras:
            payload["extra"] = _sanitize(extras, secrets)

        if record.exc_info:
            payload["exception"] = redact(self.formatException(record.exc_info), secrets)
        if record.stack_info:
            payload["stack"] = redact(record.stack_info, secrets)

        return json.dumps(payload, ensure_ascii=False, default=_json_default)


class ConsoleFormatter(logging.Formatter):
    """开发期可读格式，同样脱敏。字段顺序固定，便于 grep。"""

    def format(self, record: logging.LogRecord) -> str:
        stamp = datetime.fromtimestamp(record.created, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S")
        parts = [stamp, record.levelname, record.name]
        if (request_id := REQUEST_ID.get()) is not None:
            parts.append(f"req={request_id}")
        if (run_id := RUN_ID.get()) is not None:
            parts.append(f"run={run_id}")
        message = f"{' '.join(parts)} | {redact(record.getMessage(), _configured_secrets)}"
        if record.exc_info:
            message = f"{message}\n{redact(self.formatException(record.exc_info), _configured_secrets)}"
        return message


def configure_logging(settings: Settings, console: bool = True) -> None:
    """初始化文件与可选控制台 handler。

    - 文件 handler 固定写 `{data}/logs/app.jsonl`，10MB 轮转、保留 3 份；
    - 只向 root logger 追加 handler，不覆盖 uvicorn 等已配置的 handler；
    - 重复调用时先移除本模块上一次添加的 handler，避免重复输出。
    """
    global _is_configured
    with _config_lock:
        if _is_configured:
            _detach_handlers()

        _configured_secrets[:] = _secrets_from_settings(settings)
        level = getattr(logging, settings.app_log_level.upper(), logging.INFO)

        log_path = settings.logs_dir / "app.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path, maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(JsonFormatter(secrets=_configured_secrets))
        file_handler.setLevel(level)

        handlers: list[logging.Handler] = [file_handler]
        if console:
            console_handler = logging.StreamHandler()
            console_handler.setFormatter(ConsoleFormatter())
            console_handler.setLevel(level)
            handlers.append(console_handler)

        root = logging.getLogger()
        root.setLevel(level)
        for handler in handlers:
            root.addHandler(handler)
        _our_handlers.extend(handlers)
        _is_configured = True


def _detach_handlers() -> None:
    root = logging.getLogger()
    for handler in _our_handlers:
        root.removeHandler(handler)
        handler.close()
    _our_handlers.clear()


def reset_logging_for_tests() -> None:
    """测试专用：移除本模块添加的 handler 并清空上下文。"""
    global _is_configured
    with _config_lock:
        _detach_handlers()
        _configured_secrets.clear()
        _is_configured = False
    REQUEST_ID.set(None)
    RUN_ID.set(None)

