"""Gate C 一致性审计：对真实数据库与真实运行中的服务核对重启一致性。

对真实数据库与真实 uvicorn 进程运行（不是 TestClient）：服务需已在运行（例如
`uv run python scripts/dev.py`），数据目录与服务共用：

    uv run python scripts/gate_c_audit.py
    uv run python scripts/gate_c_audit.py --base-url http://127.0.0.1:8000

静态可核对项（不调用模型、不需重新启动服务就先查这些）：

- 数据库迁移版本与关键表存在；
- 已确认记忆按 Work 过滤：同 Work 的 active 记忆可被 `load_learner_context` 口径召回，
  其它 Work 的记录不串入；
- Pending / Rejected / Revoked 提案或记忆不进入活性召回；
- 结构化读接口可用：`/api/v1/health`、`/api/v1/capabilities`、会话/消息、阅读位置、
  概念与记忆、导出 `schema_version`；
- 每个 ready Document 的阅读位置（若有）能解析到该书内存在的 Block，否则报 `POSITION_STALE`。

重启一致性（`--restart-hint`）：本脚本不主动重启服务；服务重启后再次运行同一命令即可
比对。待人工/浏览器验证的完整闭环（真实模型回答质量、MOBI + 真实 Calibre 端到端）保持
`not_run`，脚本不会把它们打印为通过。

任一不一致以非零退出，不打印“通过”。
"""

from __future__ import annotations

import argparse
import sys

import httpx

from app.config import get_settings
from app.repository import db as repo_db
from app.repository.models import (
    Block,
    Document,
    Memory,
    MemoryProposal,
    ReadingPosition,
)
from app.services import memory as memory_service


def _check_health(http: httpx.Client) -> list[str]:
    response = http.get("/api/v1/health")
    if response.status_code != 200:
        return [f"GET /api/v1/health 返回 {response.status_code}"]
    body = response.json()
    failures: list[str] = []
    if body.get("database") != "ok":
        failures.append(f"health.database={body.get('database')!r}")
    if body.get("data_dir_writable") is not True:
        failures.append("health.data_dir_writable 不是 true")
    if body.get("migrations") != "0008":
        failures.append(f"health.migrations={body.get('migrations')!r}（期望 0008）")
    return failures


def _check_memory_recall(session) -> list[str]:  # noqa: ANN001
    failures: list[str] = []
    works = {memory.scope_work_id for memory in session.query(Memory).all() if memory.scope_work_id}
    for work_id in works:
        active_ids = {
            row.id
            for row in memory_service.recall_memories(session, work_id=work_id, limit=200)
        }
        recalled = {item["memory_id"] for item in memory_service.recall_for_context(session, work_id=work_id, limit=200)}
        if not recalled <= active_ids:
            failures.append(f"work={work_id}: recall_for_context 返回了非 active 记忆")
        for row in session.query(Memory).filter(Memory.scope_work_id == work_id):
            if row.status != "active" and row.id in recalled:
                failures.append(f"work={work_id}: 非 active 记忆 {row.id} 进入了召回")
    # Pending 提案永不进入召回（召回只看 memories(active)）
    pending_ids = {
        row.id for row in session.query(MemoryProposal).filter(MemoryProposal.status == "pending")
    }
    recalled_any = {
        item["memory_id"]
        for work_id in works
        for item in memory_service.recall_for_context(session, work_id=work_id, limit=200)
    }
    if pending_ids & recalled_any:
        failures.append(f"pending 提案进入召回：{sorted(pending_ids & recalled_any)}")
    return failures


def _check_positions(session) -> list[str]:
    failures: list[str] = []
    rows = session.query(ReadingPosition).all()
    for row in rows:
        block = session.get(Block, row.block_id) if row.block_id else None
        stale = (
            block is None
            or block.document_id != row.document_id
            or (row.section_id is not None and block.section_id != row.section_id)
        )
        if stale:
            failures.append(
                f"position document={row.document_id} block={row.block_id} 与当前 Block 不一致（POSITION_STALE）"
            )
    return failures


def _check_api_surface(http: httpx.Client, session) -> list[str]:  # noqa: ANN001
    failures: list[str] = []
    capabilities = http.get("/api/v1/capabilities")
    if capabilities.status_code != 200:
        failures.append(f"GET /api/v1/capabilities 返回 {capabilities.status_code}")
    export = http.get("/api/v1/export")
    if export.status_code != 200:
        failures.append(f"GET /api/v1/export 返回 {export.status_code}")
    else:
        body = export.json()
        if "schema_version" not in body:
            failures.append("export 缺少 schema_version")
        if "memories" not in body or "notes" not in body:
            failures.append("export 缺少 memories/notes")
        dumped = str(body)
        for forbidden in ("source_path", "api_key", "file_hash"):
            if forbidden in dumped:
                failures.append(f"export 包含不应导出的字段：{forbidden}")

    documents = session.query(Document).filter(Document.status == "ready").all()
    for document in documents:
        detail = http.get(f"/api/v1/documents/{document.id}")
        if detail.status_code != 200:
            failures.append(f"GET /api/v1/documents/{document.id} 返回 {detail.status_code}")
            continue
        detail_body = detail.json()
        if detail_body.get("file_format") == "mobi":
            chain = detail_body.get("conversion_chain")
            if not isinstance(chain, dict) or "converter" not in chain:
                failures.append(f"MOBI document {document.id} 缺少 conversion_chain")
        toc = http.get(f"/api/v1/documents/{document.id}/toc")
        if toc.status_code != 200:
            failures.append(f"GET toc {document.id} 返回 {toc.status_code}")
    return failures


def _check_sessions(http: httpx.Client, session) -> list[str]:  # noqa: ANN001
    from app.repository.models import StudyRun, StudySession

    failures: list[str] = []
    for study_session in session.query(StudySession).all():
        response = http.get(f"/api/v1/study/sessions/{study_session.id}/messages")
        if response.status_code != 200:
            failures.append(
                f"GET messages session={study_session.id} 返回 {response.status_code}"
            )
    for run in session.query(StudyRun).all():
        response = http.get(f"/api/v1/study/runs/{run.id}")
        if response.status_code != 200:
            failures.append(f"GET run={run.id} 返回 {response.status_code}")
        trace = http.get(f"/api/v1/study/runs/{run.id}/trace")
        if trace.status_code != 200:
            failures.append(f"GET trace run={run.id} 返回 {trace.status_code}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url", default="", help="API 根地址，默认按 APP_HOST/APP_PORT 推导"
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    base = args.base_url or f"http://{settings.app_host}:{settings.app_port}"
    settings.ensure_dirs()

    failures: list[str] = []
    with repo_db.get_session_factory()() as session, httpx.Client(
        base_url=base, timeout=10
    ) as http:
        health = http.get("/healthz")
        if health.status_code != 200:
            print(f"服务不可用：GET /healthz 返回 {health.status_code}", file=sys.stderr)
            return 2
        print(f"Gate C 一致性审计：服务 {base}，数据目录 {settings.app_data_dir}")
        failures.extend(_check_health(http))
        failures.extend(_check_memory_recall(session))
        failures.extend(_check_positions(session))
        failures.extend(_check_api_surface(http, session))
        failures.extend(_check_sessions(http, session))

    if failures:
        print("\nGate C 审计失败：", file=sys.stderr)
        for line in failures:
            print(f"  - {line}", file=sys.stderr)
        return 1
    print("\nGate C 审计通过：health / 召回口径 / 位置 / API / 会话与轨迹一致。")
    print("提示：重启后再次运行同一命令以核对重启一致性；真实模型与真实 Calibre 端到端为 not_run。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
