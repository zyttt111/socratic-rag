"""冒烟与维护脚本共用的小工具（DEVELOPMENT_SPEC v1.22，N1.2）。

- `load_env_file`：读取本地私有 KEY=VALUE 文件（忽略注释与空行），不打印值；
- `redact`：写盘或打印前把密钥替换为 `[REDACTED]`；
- `free_port`：为本机临时服务找空闲端口；
- `wait_job`：轮询导入任务直到终态；
- `git_commit`：读取当前短 commit，失败返回 `unknown`。
"""

from __future__ import annotations

import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def load_env_file(path: Path) -> dict[str, str]:
    """读取 KEY=VALUE 行（忽略注释与空行）；不打印值。"""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def redact(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret and len(secret) >= 8:
            text = text.replace(secret, "[REDACTED]")
    return text


def wait_job(http: httpx.Client, job_id: str, timeout: float = 60.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = http.get(f"/api/v1/imports/{job_id}").json()
        if body["status"] in {"ready", "failed", "cancelled"}:
            return body
        time.sleep(0.1)
    raise TimeoutError(f"导入任务 {job_id} 未到终态")


def git_commit(root: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=root, text=True
        ).strip()
    except Exception:  # noqa: BLE001 - 仓库外运行不阻断报告
        return "unknown"
