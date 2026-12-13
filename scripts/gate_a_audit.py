"""Gate A 随机抽检：核对 Span API 的 exact_text 与数据库原文切片、哈希一致。

对真实数据库与真实 uvicorn 进程运行（不是 TestClient）：

    uv run python scripts/dev.py                 # 终端 1
    uv run python scripts/gate_a_audit.py        # 终端 2

默认每个 ready Document 抽 3 个 Block（固定种子，可复现），也支持
`--document` 指定一本书、`--sample` 调整数量、`--seed` 换一组抽样。

抽检口径见 DEVELOPMENT_SPEC 14.4「Gate A 期间的 Span 来源」：Span 由本脚本按坐标物化，
坐标与 `quote_hash` 从数据库 Block 原文现算；`exact_text` 必须由 API 返回并按
同一切片逐字相等。任一不一致即以非零退出，不打印“通过”。
"""

import argparse
import random
import sys

import httpx

from app.config import get_settings
from app.domain.spans import text_hash
from app.importers.base import short_digest
from app.repository import db as repo_db
from app.repository.models import Block, Document, Span


def _ready_documents(session) -> list[Document]:  # noqa: ANN001
    return list(
        session.query(Document)
        .filter(Document.status == "ready")
        .order_by(Document.created_at)
        .all()
    )


def _materialize(session, block: Block, start: int, end: int) -> str:  # noqa: ANN001
    quote = block.text[start:end]
    span_id = f"span_gate_a_audit_{short_digest(block.id, str(start), str(end))}"
    existing = session.get(Span, span_id)
    if existing is None:
        session.add(
            Span(
                id=span_id,
                block_id=block.id,
                start=start,
                end=end,
                quote_hash=text_hash(quote),
                source_role=block.source_role,
            )
        )
        session.commit()
    return span_id


def _audit_document(
    http: httpx.Client,
    session,  # noqa: ANN001
    document: Document,
    sample: int,
    rng: random.Random,
) -> list[str]:
    blocks = list(
        session.query(Block)
        .filter(Block.document_id == document.id)
        .order_by(Block.reading_order)
        .all()
    )
    if not blocks:
        return [f"{document.id}: 没有 Block，无法抽检"]
    picked = blocks if len(blocks) <= sample else rng.sample(blocks, sample)
    failures: list[str] = []
    for block in picked:
        start, end = 0, len(block.text)
        expected = block.text[start:end]
        span_id = _materialize(session, block, start, end)
        response = http.get(f"/api/v1/spans/{span_id}")
        if response.status_code != 200:
            failures.append(
                f"{document.id}/{block.id}: Span API 返回 {response.status_code}"
            )
            continue
        body = response.json()
        checks = {
            "exact_text 与 DB 切片": body.get("exact_text") == expected,
            "quote_hash 与切片": body.get("quote_hash") == text_hash(expected),
            "block_id 归属": body.get("block_id") == block.id,
            "document_id 归属": body.get("document_id") == document.id,
            "source_locator 非空": bool(body.get("source_locator")),
        }
        failed = [name for name, ok in checks.items() if not ok]
        if failed:
            failures.append(f"{document.id}/{block.id}: 不一致项 {', '.join(failed)}")
            continue
        preview = expected[:24].replace("\n", " ")
        print(
            f"  ok  {document.id}  block={block.id}  "
            f"offset=[{start},{end})  len={end - start}  “{preview}…”"
        )
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url", default="", help="API 根地址，默认按 APP_HOST/APP_PORT 推导"
    )
    parser.add_argument("--document", action="append", default=[], help="只抽检指定 Document")
    parser.add_argument("--sample", type=int, default=3, help="每本书抽样数量（默认 3）")
    parser.add_argument("--seed", type=int, default=20261213, help="抽样种子，便于复现")
    args = parser.parse_args(argv)

    settings = get_settings()
    base = args.base_url or f"http://{settings.app_host}:{settings.app_port}"
    rng = random.Random(args.seed)

    settings.ensure_dirs()
    with repo_db.get_session_factory()() as session:
        documents = _ready_documents(session)
        if args.document:
            documents = [doc for doc in documents if doc.id in set(args.document)]
        if not documents:
            print("没有 ready Document，先导入书再抽检。", file=sys.stderr)
            return 2
        print(f"抽检 {len(documents)} 本书，每本最多 {args.sample} 个 Block，服务 {base}")
        failures: list[str] = []
        with httpx.Client(base_url=base, timeout=10) as http:
            health = http.get("/healthz")
            if health.status_code != 200:
                print(f"服务不可用：GET /healthz 返回 {health.status_code}", file=sys.stderr)
                return 2
            for document in documents:
                failures.extend(_audit_document(http, session, document, args.sample, rng))
            session.commit()

    if failures:
        print("\n抽检失败：", file=sys.stderr)
        for line in failures:
            print(f"  - {line}", file=sys.stderr)
        return 1
    print("\n抽检通过：全部 exact_text / quote_hash / 归属一致。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
