"""重建精确检索索引（DEVELOPMENT_SPEC 7.4.2、14.4.1）。

用法：
    uv run python scripts/reindex.py                 # 重建所有 ready 文档
    uv run python scripts/reindex.py --document doc_x # 只重建一本
    uv run python scripts/reindex.py --dry-run        # 只列出将重建的文档

M6 之前导入的存量文档没有 FTS 行；运行本脚本后 `/api/v1/search/exact` 才能召回。
脚本幂等：重复运行结果一致。失败文档标记 degraded，正文不受影响，退出码为 1。
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings  # noqa: E402
from app.domain.enums import DocumentStatus  # noqa: E402
from app.repository import exact_index  # noqa: E402
from app.repository.db import get_session_factory, reset_engine  # noqa: E402
from app.repository.models import Document  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--document", help="只重建指定 document_id")
    parser.add_argument("--dry-run", action="store_true", help="只列出，不写索引")
    args = parser.parse_args(argv)

    settings = get_settings()
    settings.ensure_dirs()
    reset_engine()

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
                print(
                    f"rebuilt {document.id}: status={meta.status} rows={meta.row_count}"
                )
            except Exception as exc:  # noqa: BLE001 - 逐本失败可诊断
                session.rollback()
                exact_index.mark_degraded(
                    session, document.id, error_code="INDEX_BUILD_FAILED"
                )
                session.commit()
                failed += 1
                print(f"FAILED {document.id}: {exc}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
