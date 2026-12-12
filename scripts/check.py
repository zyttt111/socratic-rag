"""一键检查：后端 lint + 测试，前端测试 + 构建。

用法：
    uv run python scripts/check.py            # 全部
    uv run python scripts/check.py --backend  # 只跑 ruff + pytest
    uv run python scripts/check.py --frontend # 只跑 npm test + build

任一失败即非零退出。CI 与 README 使用同一命令，避免"本地过、CI 不过"。
"""

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"


def _run(name: str, command: list[str], cwd: Path) -> tuple[bool, float]:
    print(f"\n=== {name} ===", flush=True)
    started = time.monotonic()
    result = subprocess.run(command, cwd=cwd)
    elapsed = time.monotonic() - started
    status = "PASS" if result.returncode == 0 else f"FAIL (exit {result.returncode})"
    print(f"=== {name}: {status} in {elapsed:.1f}s ===", flush=True)
    return result.returncode == 0, elapsed


def _backend_steps() -> list[tuple[str, list[str], Path]]:
    return [
        ("ruff check", [sys.executable, "-m", "ruff", "check", "."], ROOT),
        # 离线可跑；真实进程冒烟也包含在内
        ("pytest", [sys.executable, "-m", "pytest", "-q"], ROOT),
    ]


def _frontend_steps() -> list[tuple[str, list[str], Path]]:
    npm = shutil.which("npm")
    if npm is None:
        print("未找到 npm，无法运行前端检查。请安装 Node.js 或传 --backend。", file=sys.stderr)
        return []
    return [
        ("frontend npm test", [npm, "test", "--silent"], FRONTEND),
        ("frontend npm run build", [npm, "run", "build"], FRONTEND),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--backend", action="store_true", help="只跑后端")
    group.add_argument("--frontend", action="store_true", help="只跑前端")
    args = parser.parse_args(argv)

    steps: list[tuple[str, list[str], Path]] = []
    if not args.frontend:
        steps.extend(_backend_steps())
    if not args.backend:
        steps.extend(_frontend_steps())

    if not steps:
        print("没有可运行的步骤。", file=sys.stderr)
        return 2

    started = time.monotonic()
    failures: list[str] = []
    for name, command, cwd in steps:
        ok, _ = _run(name, command, cwd)
        if not ok:
            failures.append(name)

    total = time.monotonic() - started
    print(f"\n总耗时 {total:.1f}s", flush=True)
    if failures:
        print(f"失败步骤: {', '.join(failures)}", file=sys.stderr)
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
