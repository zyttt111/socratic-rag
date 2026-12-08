"""一键导入 EPUB（Gate A 后接入 Import API）。

当前阶段：骨架占位，明确报错而不是伪装成功。
"""

import sys


def main() -> None:
    print(
        "EPUB 导入尚未实现（Gate A / 第 1 周）。届时用法："
        "uv run python scripts/import_book.py <path-to-epub>",
        file=sys.stderr,
    )
    raise SystemExit(2)


if __name__ == "__main__":
    main()
