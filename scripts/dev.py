"""开发启动器：迁移 → 启动 FastAPI（托管已构建前端）。

用法：uv run python scripts/dev.py
开发前端时另开终端：cd frontend && npm run dev（Vite 代理 /api 到本服务）。
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        check=True,
    )
    from app.config import get_settings

    settings = get_settings()
    settings.ensure_dirs()

    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=False,
    )


if __name__ == "__main__":
    main()
