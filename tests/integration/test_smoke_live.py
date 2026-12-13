"""Day 0 冒烟测试：真实服务进程 + 真实 SQLite 迁移，非 Mock。

运行：uv run pytest -m smoke -q
"""

import os
import socket
import subprocess
import sys
import time

import httpx
import pytest

from app.config import PROJECT_ROOT

pytestmark = pytest.mark.smoke


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live_server(tmp_path):
    port = _free_port()
    # 子进程继承当前解释器与 PATH，uv 提供的 venv 在 sys.executable 中
    env = dict(os.environ)
    env.update({
        "APP_DATA_DIR": str(tmp_path),
        "APP_DATABASE_URL": f"sqlite:///{tmp_path / 'smoke.db'}",
        "APP_PORT": str(port),
        "APP_HOST": "127.0.0.1",
    })
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=PROJECT_ROOT, env=env, check=True, capture_output=True,
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", f"--port={port}"],
        cwd=PROJECT_ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            httpx.get(f"{base}/healthz", timeout=1)
            break
        except httpx.HTTPError:
            time.sleep(0.2)
    else:
        proc.kill()
        pytest.fail("server did not start")
    yield base
    proc.terminate()
    proc.wait(timeout=10)


def test_live_health_reports_migrated_head(live_server):  # noqa: ANN001
    body = httpx.get(f"{live_server}/api/v1/health").json()
    assert body["status"] == "ok"
    assert body["migrations"] == "0002"


def test_live_unknown_route_returns_error_envelope(live_server):  # noqa: ANN001
    r = httpx.get(f"{live_server}/api/v1/nope")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "HTTP_ERROR"
    assert r.headers["x-request-id"].startswith("req_")
