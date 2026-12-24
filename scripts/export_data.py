"""导出学习数据（元数据、概念、笔记、记忆与非敏感设置；默认不含原书文件与密钥）。

用法：
    uv run python scripts/export_data.py                                   # JSON 写到 stdout
    uv run python scripts/export_data.py --format markdown                 # Markdown 写到 stdout
    uv run python scripts/export_data.py --format markdown --output out.md # 写文件
    uv run python scripts/export_data.py --include-history                 # 含历史版本与提案

导出走与 `GET /api/v1/export` 相同的 `app.services.export`；默认不导出原书文件、源文件
路径与密钥，`settings` 只含非敏感配置。
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings  # noqa: E402
from app.repository.db import get_session_factory, reset_engine  # noqa: E402
from app.services import export as export_service  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--format",
        choices=export_service.SUPPORTED_EXPORT_FORMATS,
        default="json",
        help="导出格式（默认 json）",
    )
    parser.add_argument(
        "--include-history",
        action="store_true",
        help="包含 superseded／revoked 记忆与全部提案",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="输出文件路径；省略时写到 stdout",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    settings.ensure_dirs()
    reset_engine()
    with get_session_factory()() as session:
        payload = export_service.export_payload(session, include_history=args.include_history)

    if args.format == "markdown":
        text = export_service.render_markdown(payload, include_history=args.include_history)
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
        print(
            f"exported schema_version={payload['schema_version']} "
            f"memories={len(payload['memories'])} notes={len(payload['notes'])} "
            f"-> {args.output}",
            file=sys.stderr,
        )
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
