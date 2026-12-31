"""重建检索索引（DEVELOPMENT_SPEC 7.4.2、8.2.1、14.4.1、v1.22）。

用法：
    uv run python scripts/reindex.py                    # 重建所有 ready 文档
    uv run python scripts/reindex.py --document doc_x   # 只重建一本
    uv run python scripts/reindex.py --dry-run          # 只列出将重建的文档
    uv run python scripts/reindex.py --exact-only       # 跳过语义索引
    uv run python scripts/reindex.py --env-file .env.embed.local  # 读取本地私有 Embedding 配置

`--env-file` 只接受本地私有 KEY=VALUE 文件（如 `.env.embed.local`，gitignored、0600），
不读取 `.env` 主文件：真实 Embedding 配置写在 `.env` 会让离线测试（假设未配置 Embedding）
失败。环境变量优先于文件值；文件中的值只用于本次进程。

精确索引失败标记 degraded 且退出码为 1；语义索引仅在配置了 Embedding 时构建，
失败同样标 degraded 但不阻断精确检索。
"""

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.smoke_common import load_env_file  # noqa: E402

EMBEDDING_ENV_KEYS = (
    "EMBEDDING_PROVIDER",
    "EMBEDDING_MODEL",
    "EMBEDDING_API_KEY",
    "EMBEDDING_BASE_URL",
    "EMBEDDING_DIM",
    "EMBEDDING_BATCH_SIZE",
)


def _apply_env_file(path: Path) -> None:
    """把文件中的 EMBEDDING_* 写入当前进程环境（已有环境变量优先）。"""
    values = load_env_file(path)
    for key in EMBEDDING_ENV_KEYS:
        value = values.get(key)
        if value is not None and not os.environ.get(key):
            os.environ[key] = value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--document", help="只重建指定 document_id")
    parser.add_argument("--dry-run", action="store_true", help="只列出，不写索引")
    parser.add_argument("--exact-only", action="store_true", help="跳过语义索引")
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="本地私有 KEY=VALUE 文件（如 .env.embed.local），只读取 EMBEDDING_*",
    )
    args = parser.parse_args(argv)

    if args.env_file is not None:
        if not args.env_file.is_file():
            print(f"找不到环境文件：{args.env_file}", file=sys.stderr)
            return 2
        _apply_env_file(args.env_file)

    from app.config import get_settings  # noqa: E402 - env-file 先于配置读取
    from app.domain.enums import DocumentStatus  # noqa: E402
    from app.repository import exact_index, vector_index  # noqa: E402
    from app.repository.db import get_session_factory, reset_engine  # noqa: E402
    from app.repository.models import Document  # noqa: E402
    from app.retrieval import embeddings  # noqa: E402

    settings = get_settings()
    settings.ensure_dirs()
    reset_engine()
    provider = None if args.exact_only else embeddings.create_embedding_provider(settings)

    sessions = get_session_factory()
    with sessions() as session:
        query = session.query(Document).filter(
            Document.status == DocumentStatus.READY.value
        )
        if args.document:
            query = query.filter(Document.id == args.document)
        documents = query.order_by(Document.id).all()
        if not documents:
            print("没有可重建的 ready 文档。")
            return 0
        if args.dry_run:
            for document in documents:
                print(f"would rebuild {document.id} ({document.file_hash[:12]})")
            return 0

        failed = 0
        for document in documents:
            try:
                meta = exact_index.rebuild_document_index(session, document)
                session.commit()
                print(f"rebuilt {document.id}: status={meta.status} rows={meta.row_count}")
            except Exception as exc:  # noqa: BLE001 - 逐本失败可诊断
                session.rollback()
                exact_index.mark_degraded(
                    session, document.id, error_code="INDEX_BUILD_FAILED"
                )
                session.commit()
                failed += 1
                print(f"FAILED {document.id}: {exc}", file=sys.stderr)
                continue

            if provider is None:
                continue
            try:
                vector_meta = vector_index.build_document_index(
                    session, document, provider, batch_size=settings.embedding_batch_size
                )
                session.commit()
                print(
                    f"  semantic {document.id}: status={vector_meta.status} "
                    f"rows={vector_meta.row_count}"
                )
            except Exception as exc:  # noqa: BLE001 - 语义失败只降级
                session.rollback()
                vector_index.mark_degraded(
                    session, document.id, error_code="INDEX_BUILD_FAILED"
                )
                session.commit()
                print(f"  semantic FAILED {document.id}: {exc}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
