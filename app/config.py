"""应用配置。

环境变量命名与 DEVELOPMENT_SPEC 第 18.1 节一致（APP_* / MODEL_* / EMBEDDING_*）。
密钥只从环境读取，任何日志与 API 响应不得回显。

M21（v1.20）：`get_settings()` 在构造环境配置后应用本地覆盖文件
`{APP_DATA_DIR}/settings.json`（0600，由 `PUT /api/v1/settings` 写入）。
直接构造 `Settings(...)`（测试注入）不读取覆盖文件。
"""

import json
import logging
import os
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent

logger = logging.getLogger("app.config")

# M21：PUT /api/v1/settings 可写的覆盖键（spec 14.2 / 18.1，D128–D130）。
SETTINGS_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "calibre_converter_path",
        "model_provider",
        "model_name",
        "model_base_url",
        "model_api_key",
        "embedding_provider",
        "embedding_model",
        "embedding_base_url",
        "embedding_api_key",
        "embedding_dim",
    }
)
SETTINGS_OVERRIDES_FILENAME = "settings.json"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        protected_namespaces=(),
    )

    # 应用
    app_host: str = "127.0.0.1"  # 默认只监听本机，不开放局域网
    app_port: int = 8000
    app_data_dir: Path = PROJECT_ROOT / "data"
    app_database_url: str = ""
    app_log_level: str = "INFO"
    app_frontend_dist: Path = PROJECT_ROOT / "frontend" / "dist"
    app_cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    # 书库导入
    calibre_converter_path: str = ""
    conversion_timeout_seconds: float = Field(default=120.0, gt=0)
    upload_max_bytes: int = 100 * 1024 * 1024
    epub_max_extracted_bytes: int = 512 * 1024 * 1024
    epub_max_entries: int = 4096

    # 模型网关
    model_provider: str = ""
    model_name: str = ""
    model_api_key: str = ""
    model_base_url: str = ""

    embedding_provider: str = ""
    embedding_model: str = ""
    embedding_api_key: str = ""
    embedding_base_url: str = "https://api.openai.com/v1"
    embedding_dim: int = Field(default=1536, ge=1)
    embedding_batch_size: int = Field(default=64, ge=1, le=2048)

    # Agent / 检索约束
    agent_max_steps: int = Field(default=8, ge=1)
    agent_max_tool_failures: int = Field(default=3, ge=1)
    agent_max_repair_attempts: int = 2
    retrieval_limit: int = Field(default=8, ge=1, le=10)
    retrieval_rrf_k: int = 60
    neighbor_max_chars: int = 12000
    tool_timeout_seconds: float = 30
    tool_result_max_chars: int = Field(default=30000, ge=1)
    tool_span_max_chars: int = Field(default=2000, ge=1)
    model_timeout_seconds: float = 120
    # M12 图使用；v1.7 spec 18.1 定义，留空时落在 APP_DATA_DIR 下。
    checkpoint_path: Path | None = None
    graph_trace_path: Path | None = None
    # M12 图路径开关（spec 18.1，v1.9）：false 走 M11 直接 Loop；true 走 LangGraph 图。
    study_graph_enabled: bool = False
    # M13b 支持度 judge 抽样（spec 12.1，v1.12）：默认关闭，仅写 support_audit 审计。
    support_judge_enabled: bool = False

    @property
    def database_url(self) -> str:
        if self.app_database_url:
            return self.app_database_url
        return f"sqlite:///{(self.app_data_dir / 'app.db').resolve()}"

    @property
    def resolved_checkpoint_path(self) -> Path:
        return self.checkpoint_path or (self.app_data_dir / "checkpoints.db")

    @property
    def resolved_graph_trace_path(self) -> Path:
        return self.graph_trace_path or (self.app_data_dir / "logs" / "graph_trace.jsonl")

    @property
    def originals_dir(self) -> Path:
        return self.app_data_dir / "originals"

    @property
    def converted_dir(self) -> Path:
        return self.app_data_dir / "converted"

    @property
    def indexes_dir(self) -> Path:
        return self.app_data_dir / "indexes"

    @property
    def logs_dir(self) -> Path:
        return self.app_data_dir / "logs"

    @property
    def settings_overrides_path(self) -> Path:
        return self.app_data_dir / SETTINGS_OVERRIDES_FILENAME

    def ensure_dirs(self) -> None:
        for d in (self.app_data_dir, self.originals_dir, self.converted_dir,
                  self.indexes_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)
        for path in (self.resolved_checkpoint_path, self.resolved_graph_trace_path):
            path.parent.mkdir(parents=True, exist_ok=True)


def read_settings_overrides(path: Path) -> dict[str, Any]:
    """读取本地覆盖文件；缺失/损坏/未知键一律忽略，只返回合法可写键。"""
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("忽略损坏的本地设置覆盖文件：%s", exc)
        return {}
    if not isinstance(raw, dict):
        logger.warning("忽略格式不合法的本地设置覆盖文件")
        return {}
    unknown = sorted(set(raw) - SETTINGS_OVERRIDE_KEYS)
    if unknown:
        logger.warning("忽略本地设置覆盖文件中的未知键：%s", ",".join(unknown))
    return {key: value for key, value in raw.items() if key in SETTINGS_OVERRIDE_KEYS}


def write_settings_overrides(path: Path, overrides: dict[str, Any]) -> None:
    """原子写入覆盖文件（0600）；只保存可写键。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {key: value for key, value in overrides.items() if key in SETTINGS_OVERRIDE_KEYS}
    fd, tmp_name = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _apply_overrides(settings: Settings, overrides: dict[str, Any]) -> Settings:
    if not overrides:
        return settings
    values = settings.model_dump()
    values.update(overrides)
    try:
        return Settings.model_validate(values)
    except ValidationError as exc:
        logger.warning("忽略本地设置覆盖文件中的非法值：%s", exc.errors())
        return settings


@lru_cache
def get_settings() -> Settings:
    base = Settings()
    overrides = read_settings_overrides(base.settings_overrides_path)
    return _apply_overrides(base, overrides)


settings = get_settings()
