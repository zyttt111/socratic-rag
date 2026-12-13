"""删除审计与幂等标记（DEVELOPMENT_SPEC 7.7）。

Document 行删除后无法再从数据库判断「已删」还是「从未存在」。用本地 JSONL
删除日志记录 `document_id → log_id`，使重复删除返回幂等成功，而不是
DOCUMENT_NOT_FOUND。日志只含 ID 与时间戳，不含书籍正文或路径。
"""

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

from app.config import Settings

_LOCK = threading.Lock()


def _log_path(settings: Settings) -> Path:
    settings.ensure_dirs()
    return settings.logs_dir / "deletions.jsonl"


def record_deletion(settings: Settings, document_id: str, log_id: str) -> None:
    entry = {
        "document_id": document_id,
        "log_id": log_id,
        "deleted_at": datetime.now(UTC).isoformat(),
    }
    with _LOCK, open(_log_path(settings), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def find_deletion(settings: Settings, document_id: str) -> dict | None:
    path = _log_path(settings)
    if not path.exists():
        return None
    with _LOCK:
        for line in reversed(path.read_text(encoding="utf-8").splitlines()):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("document_id") == document_id:
                return entry
    return None
