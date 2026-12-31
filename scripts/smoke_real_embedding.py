"""N1.2 真实 Embedding 与语义检索冒烟（DEVELOPMENT_SPEC v1.22）。

真实 uvicorn + 真实 Embedding 端点（OpenAI 兼容 `/v1/embeddings`，如本地 Ollama `bge-m3`）：

    导入 Fixture EPUB → POST /documents/{id}/reindex 重建语义索引 → 校验 vector_index_meta
    → POST /search/semantic 与 POST /search/hybrid（整 Block 命中、排名、RRF 双路）
    → 维度不匹配（改 EMBEDDING_DIM 不重建）返回 INDEX_NOT_READY
    → Embedding 服务不可用降级 mode=exact + degraded_reason=embedding_unavailable
    → 单书范围只召回该书（语义不跨书）

用法（密钥只从环境变量或 `--env-file` 指定的本地私有文件读取，不落盘）：

    uv run python scripts/smoke_real_embedding.py --env-file .env.embed.local
    uv run python scripts/smoke_real_embedding.py --env-file .env.embed.local --dry-run

- 默认在临时数据目录运行（不污染 data/app.db）；`--keep-data` 保留现场；
- 输出 JSON 到 `docs/eval_reports/n12_smoke_<date>_<commit>.json`：只含 provider/model/dim、
  计数、排名、延迟与错误码，不含密钥与完整原文；
- 任一断言失败（索引未 ready、语义未命中目标、维度不匹配未报 INDEX_NOT_READY、
  降级未发生、单书范围跨书召回）→ 非零退出，不打印“通过”。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.smoke_common import (  # noqa: E402
    free_port,
    git_commit,
    load_env_file,
    redact,
    wait_job,
)

FIXTURE_FILES = {
    "zhuangzi": "zhuangzi_inner_chapters_excerpt.epub",
    "plato": "plato_republic_jowett_excerpt.epub",
}
EMBEDDING_ENV_KEYS = (
    "EMBEDDING_PROVIDER",
    "EMBEDDING_MODEL",
    "EMBEDDING_API_KEY",
    "EMBEDDING_BASE_URL",
    "EMBEDDING_DIM",
    "EMBEDDING_BATCH_SIZE",
)

# 固定探测用例：query 为自然语言，target_block 来自 Fixture 人工标注（locate_001/002、
# definition_003 的 acceptable_span 所在 Block），只用于核对召回排名，不反填。
SEMANTIC_PROBES = (
    {
        "id": "zhuangzi_tianlai",
        "book": "zhuangzi",
        "query": "庄子如何界定“人籁、地籁、天籁”三者？",
        "target_block_id": "blk_c1d43c08d4f1fac4",
        "max_rank": 2,
    },
    {
        "id": "plato_shadows",
        "book": "plato",
        "query": "洞穴寓言中“真理不过是影像的影子”出现在哪一段？",
        "target_block_id": "blk_d9a92764d4daee03",
        "max_rank": 2,
    },
)
# 精确与语义两路都命中的查询：验证 RRF 的 exact_rank + semantic_rank 双路来源。
HYBRID_BOTH_PROBE = {
    "book": "zhuangzi",
    "query": "道隐于小成",
    "target_block_id": "blk_0efdedee858e45df",
}


def _semantic_query(http: httpx.Client, query: str, document_id: str, limit: int = 5) -> dict[str, Any]:
    started = time.monotonic()
    response = http.post(
        "/api/v1/search/semantic",
        json={"query": query, "scope": {"document_ids": [document_id]}, "limit": limit},
    )
    elapsed = round((time.monotonic() - started) * 1000, 1)
    body = response.json()
    return {"status": response.status_code, "elapsed_ms": elapsed, "body": body}


def _hybrid_query(http: httpx.Client, query: str, document_id: str, limit: int = 5) -> dict[str, Any]:
    started = time.monotonic()
    response = http.post(
        "/api/v1/search/hybrid",
        json={"query": query, "scope": {"document_ids": [document_id]}, "limit": limit},
    )
    elapsed = round((time.monotonic() - started) * 1000, 1)
    body = response.json()
    return {"status": response.status_code, "elapsed_ms": elapsed, "body": body}


def _item_summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "block_id": item["block_id"],
        "semantic_rank": item.get("semantic_rank"),
        "exact_rank": item.get("exact_rank"),
        "combined_score": round(float(item.get("combined_score", 0.0)), 4),
        "excerpt": str(item.get("exact_text") or "")[:60],
    }


def _rank_of(items: list[dict[str, Any]], block_id: str, key: str = "semantic_rank") -> int | None:
    for item in items:
        if item["block_id"] == block_id:
            return item.get(key)
    return None


def _check_semantic_probe(
    result: dict[str, Any], probe: dict[str, Any], document_id: str
) -> dict[str, Any]:
    body = result["body"]
    items = body.get("items") or []
    rank = _rank_of(items, probe["target_block_id"])
    whole_block_ok = all(
        item.get("match_start") == 0
        and item.get("match_end") == len(item.get("exact_text") or "")
        and item.get("span_id") is None
        for item in items
    )
    return {
        "id": probe["id"],
        "query": probe["query"],
        "status": result["status"],
        "mode": body.get("mode"),
        "elapsed_ms": result["elapsed_ms"],
        "item_count": len(items),
        "target_block_id": probe["target_block_id"],
        "target_rank": rank,
        "max_rank": probe["max_rank"],
        "rank_ok": rank is not None and rank <= probe["max_rank"],
        "whole_block_ok": whole_block_ok,
        "items": [_item_summary(item) for item in items[:3]],
        "scope_document_id": document_id,
        "scope_ok": all(item.get("document_id") == document_id for item in items),
    }


def _check_hybrid_probe(
    result: dict[str, Any], probe: dict[str, Any], document_id: str
) -> dict[str, Any]:
    body = result["body"]
    items = body.get("items") or []
    target = next((item for item in items if item["block_id"] == probe["target_block_id"]), None)
    return {
        "query": probe["query"],
        "status": result["status"],
        "mode": body.get("mode"),
        "degraded_reason": body.get("degraded_reason"),
        "elapsed_ms": result["elapsed_ms"],
        "item_count": len(items),
        "target_block_id": probe["target_block_id"],
        "target_exact_rank": target.get("exact_rank") if target else None,
        "target_semantic_rank": target.get("semantic_rank") if target else None,
        "both_ranks_ok": bool(
            target and target.get("exact_rank") is not None and target.get("semantic_rank") is not None
        ),
        "scope_ok": all(item.get("document_id") == document_id for item in items),
        "items": [_item_summary(item) for item in items[:3]],
    }


def _check_dim_mismatch(http: httpx.Client, document_id: str, dim: int) -> dict[str, Any]:
    """改 EMBEDDING_DIM 不重建：语义检索必须报 INDEX_NOT_READY，hybrid 降级 exact。"""
    http.put("/api/v1/settings", json={"embedding_dim": dim})
    semantic = http.post(
        "/api/v1/search/semantic",
        json={"query": "天籁", "scope": {"document_ids": [document_id]}, "limit": 3},
    )
    hybrid = http.post(
        "/api/v1/search/hybrid",
        json={"query": "天籁", "scope": {"document_ids": [document_id]}, "limit": 3},
    )
    # 恢复原维度（重建索引时的配置）
    http.put("/api/v1/settings", json={"embedding_dim": None})
    semantic_body = semantic.json()
    hybrid_body = hybrid.json()
    return {
        "dim": dim,
        "semantic_status": semantic.status_code,
        "semantic_code": (semantic_body.get("error") or {}).get("code"),
        "semantic_ok": semantic.status_code == 409
        and (semantic_body.get("error") or {}).get("code") == "INDEX_NOT_READY",
        "hybrid_status": hybrid.status_code,
        "hybrid_mode": hybrid_body.get("mode"),
        "hybrid_degraded_reason": hybrid_body.get("degraded_reason"),
        "hybrid_ok": hybrid.status_code == 200
        and hybrid_body.get("mode") == "exact"
        and hybrid_body.get("degraded_reason") == "semantic_index_not_ready",
    }


def _check_service_unavailable(http: httpx.Client, document_id: str) -> dict[str, Any]:
    """Embedding 端点不可达：semantic 降级 exact，hybrid 降级 exact 并标 embedding_unavailable。"""
    broken = "http://127.0.0.1:9/v1"
    original = http.get("/api/v1/settings").json().get("embedding_base_url") or ""
    http.put("/api/v1/settings", json={"embedding_base_url": broken})
    semantic = http.post(
        "/api/v1/search/semantic",
        json={"query": "天籁", "scope": {"document_ids": [document_id]}, "limit": 3},
    )
    hybrid = http.post(
        "/api/v1/search/hybrid",
        json={"query": "天籁", "scope": {"document_ids": [document_id]}, "limit": 3},
    )
    # 恢复原 base_url（可能是空串 = 回退默认，用 null 删除覆盖）
    http.put("/api/v1/settings", json={"embedding_base_url": original or None})
    semantic_body = semantic.json()
    hybrid_body = hybrid.json()
    return {
        "semantic_status": semantic.status_code,
        "semantic_mode": semantic_body.get("mode"),
        "semantic_degraded_reason": semantic_body.get("degraded_reason"),
        "semantic_ok": semantic.status_code == 200
        and semantic_body.get("mode") == "exact"
        and semantic_body.get("degraded_reason") == "embedding_unavailable"
        and any("Embedding 服务调用失败" in note for note in semantic_body.get("notes") or []),
        "hybrid_status": hybrid.status_code,
        "hybrid_mode": hybrid_body.get("mode"),
        "hybrid_degraded_reason": hybrid_body.get("degraded_reason"),
        "hybrid_ok": hybrid.status_code == 200
        and hybrid_body.get("mode") == "exact"
        and hybrid_body.get("degraded_reason") == "embedding_unavailable",
    }


def _check_cross_library(http: httpx.Client, plato_doc: str, zhuangzi_doc: str) -> dict[str, Any]:
    """单书范围：语义结果只来自该书（scope 过滤有效，不跨书）。"""
    result = http.post(
        "/api/v1/search/semantic",
        json={"query": "洞穴寓言", "scope": {"document_ids": [plato_doc]}, "limit": 5},
    ).json()
    items = result.get("items") or []
    return {
        "status": result.get("mode"),
        "item_count": len(items),
        "scope_ok": bool(items) and all(item.get("document_id") == plato_doc for item in items),
        "other_doc_skipped": zhuangzi_doc not in {item.get("document_id") for item in items},
    }


def _read_manifest(data_dir: Path) -> list[dict[str, Any]]:
    import sqlite3

    con = sqlite3.connect(str(data_dir / "app.db"))
    try:
        rows = con.execute(
            "SELECT document_id, provider, model, dim, status, row_count, error_code "
            "FROM vector_index_meta"
        ).fetchall()
    finally:
        con.close()
    return [
        {
            "document_id": row[0],
            "provider": row[1],
            "model": row[2],
            "dim": row[3],
            "status": row[4],
            "row_count": row[5],
            "error_code": row[6],
        }
        for row in rows
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="本地私有 KEY=VALUE 文件（如 .env.embed.local）；不传则只用当前环境变量",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / "docs" / "eval_reports",
    )
    parser.add_argument("--dry-run", action="store_true", help="只校验配置，不调用 Embedding")
    parser.add_argument(
        "--keep-data",
        action="store_true",
        help="保留临时数据目录（含 SQLite）用于排查，路径打印到 stderr",
    )
    args = parser.parse_args(argv)

    env: dict[str, str] = {}
    if args.env_file is not None:
        if not args.env_file.is_file():
            print(f"找不到环境文件：{args.env_file}", file=sys.stderr)
            return 2
        env = load_env_file(args.env_file)
    for key in EMBEDDING_ENV_KEYS:
        if os.environ.get(key):
            env[key] = os.environ[key]
    if not env.get("EMBEDDING_PROVIDER") or not env.get("EMBEDDING_MODEL"):
        print("EMBEDDING_PROVIDER / EMBEDDING_MODEL 未配置，无法联调。", file=sys.stderr)
        return 2
    try:
        configured_dim = int(env.get("EMBEDDING_DIM") or 0)
    except ValueError:
        print("EMBEDDING_DIM 不是整数。", file=sys.stderr)
        return 2
    if configured_dim <= 0:
        print("EMBEDDING_DIM 必须为正整数。", file=sys.stderr)
        return 2

    secrets = [env.get("EMBEDDING_API_KEY", "")]
    config_summary = {
        "embedding_provider": env["EMBEDDING_PROVIDER"],
        "embedding_model": env["EMBEDDING_MODEL"],
        "embedding_base_url": env.get("EMBEDDING_BASE_URL", ""),
        "embedding_dim": configured_dim,
        "api_key_configured": bool(env.get("EMBEDDING_API_KEY")),
    }
    if args.dry_run:
        print("dry-run：配置校验通过（不调用 Embedding）")
        print(redact(json.dumps(config_summary, ensure_ascii=False, indent=2), secrets))
        return 0

    tmp_dir = Path(tempfile.mkdtemp(prefix="n12-smoke-"))
    app_env = dict(os.environ)
    app_env.update(env)
    app_env.update(
        {
            "APP_DATA_DIR": str(tmp_dir),
            "APP_DATABASE_URL": f"sqlite:///{tmp_dir / 'app.db'}",
            "APP_HOST": "127.0.0.1",
        }
    )
    port = free_port()
    app_env["APP_PORT"] = str(port)
    base = f"http://127.0.0.1:{port}"

    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env=app_env,
        check=True,
        capture_output=True,
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", f"--port={port}"],
        cwd=ROOT,
        env=app_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    report: dict[str, Any] = {}
    try:
        with httpx.Client(base_url=base, timeout=120) as http:
            for _ in range(100):
                try:
                    if http.get("/healthz").status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.2)
            else:
                print("服务未启动", file=sys.stderr)
                return 2

            document_ids: dict[str, str] = {}
            for book, filename in FIXTURE_FILES.items():
                path = ROOT / "tests" / "fixtures" / filename
                with open(path, "rb") as handle:
                    response = http.post(
                        "/api/v1/imports",
                        files={"file": (filename, handle, "application/epub+zip")},
                    )
                response.raise_for_status()
                job = wait_job(http, response.json()["job_id"])
                if job["status"] != "ready":
                    print(f"导入 {book} 失败：{job.get('error_code')}", file=sys.stderr)
                    return 2
                document_ids[book] = response.json()["document_id"]

            # 重建语义索引（精确 + 语义）
            reindex_results: dict[str, Any] = {}
            for book, document_id in document_ids.items():
                started = time.monotonic()
                body = http.post(f"/api/v1/documents/{document_id}/reindex").json()
                reindex_results[book] = {
                    "document_id": document_id,
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                    "exact_status": body.get("status"),
                    "exact_row_count": body.get("row_count"),
                    "semantic_index_status": body.get("semantic_index_status"),
                    "semantic_row_count": body.get("semantic_row_count"),
                }

            manifest = _read_manifest(tmp_dir)
            manifest_ok = all(
                row["status"] == "ready"
                and row["provider"] == env["EMBEDDING_PROVIDER"]
                and row["model"] == env["EMBEDDING_MODEL"]
                and row["dim"] == configured_dim
                and row["row_count"] > 0
                for row in manifest
            ) and len(manifest) == len(document_ids)

            capabilities = http.get("/api/v1/capabilities").json()
            settings = http.get("/api/v1/settings").json()

            semantic_checks = []
            for probe in SEMANTIC_PROBES:
                document_id = document_ids[probe["book"]]
                result = _semantic_query(http, probe["query"], document_id)
                semantic_checks.append(_check_semantic_probe(result, probe, document_id))

            hybrid_result = _hybrid_query(
                http, HYBRID_BOTH_PROBE["query"], document_ids[HYBRID_BOTH_PROBE["book"]]
            )
            hybrid_check = _check_hybrid_probe(
                hybrid_result, HYBRID_BOTH_PROBE, document_ids[HYBRID_BOTH_PROBE["book"]]
            )
            # 语义探针的 hybrid 对照（自然语言查询没有精确命中，应只有 semantic_rank）
            natural_hybrid_result = _hybrid_query(
                http, SEMANTIC_PROBES[0]["query"], document_ids[SEMANTIC_PROBES[0]["book"]]
            )
            natural_hybrid_check = _check_hybrid_probe(
                natural_hybrid_result,
                {"query": SEMANTIC_PROBES[0]["query"], "target_block_id": SEMANTIC_PROBES[0]["target_block_id"]},
                document_ids[SEMANTIC_PROBES[0]["book"]],
            )

            dim_mismatch = _check_dim_mismatch(
                http, document_ids["zhuangzi"], configured_dim + 1
            )
            unavailable = _check_service_unavailable(http, document_ids["zhuangzi"])
            cross_library = _check_cross_library(
                http, document_ids["plato"], document_ids["zhuangzi"]
            )

            report = {
                "schema_version": "1",
                "kind": "n12_real_embedding_smoke",
                "run_at": datetime.now(UTC).isoformat(),
                "code_commit": git_commit(ROOT),
                "config": config_summary,
                "capabilities": {
                    "embedding": capabilities.get("embedding"),
                    "embedding_model": capabilities.get("embedding_model"),
                    "embedding_dim": capabilities.get("embedding_dim"),
                    "semantic_index_status": capabilities.get("semantic_index_status"),
                },
                "settings": {
                    "embedding_provider": settings.get("embedding_provider"),
                    "embedding_model": settings.get("embedding_model"),
                    "embedding_dim": settings.get("embedding_dim"),
                    "embedding_base_url": settings.get("embedding_base_url"),
                    "data_sending": settings.get("data_sending"),
                },
                "documents": document_ids,
                "reindex": reindex_results,
                "manifest": manifest,
                "manifest_ok": manifest_ok,
                "semantic_checks": semantic_checks,
                "hybrid_both": hybrid_check,
                "hybrid_natural": natural_hybrid_check,
                "dim_mismatch": dim_mismatch,
                "service_unavailable": unavailable,
                "cross_library": cross_library,
            }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if args.keep_data:
            print(f"数据目录保留在 {tmp_dir}", file=sys.stderr)

    ok = (
        report.get("manifest_ok", False)
        and all(item["rank_ok"] and item["whole_block_ok"] and item["scope_ok"] for item in report.get("semantic_checks", []))
        and report.get("hybrid_both", {}).get("both_ranks_ok", False)
        and report.get("hybrid_both", {}).get("mode") == "hybrid"
        and report.get("hybrid_natural", {}).get("mode") == "hybrid"
        and report.get("dim_mismatch", {}).get("semantic_ok", False)
        and report.get("dim_mismatch", {}).get("hybrid_ok", False)
        and report.get("service_unavailable", {}).get("semantic_ok", False)
        and report.get("service_unavailable", {}).get("hybrid_ok", False)
        and report.get("cross_library", {}).get("scope_ok", False)
    )
    report["all_ok"] = ok
    args.output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y-%m-%d")
    out_path = args.output_dir / f"n12_smoke_{stamp}_{report['code_commit']}.json"
    out_path.write_text(
        redact(json.dumps(report, ensure_ascii=False, indent=2), secrets) + "\n",
        encoding="utf-8",
    )
    print(f"报告已写入 {out_path}")
    for check in report.get("semantic_checks", []):
        print(
            f"semantic {check['id']}: mode={check['mode']} target_rank={check['target_rank']} "
            f"items={check['item_count']} elapsed={check['elapsed_ms']}ms"
        )
    print(
        f"hybrid both: mode={report.get('hybrid_both', {}).get('mode')} "
        f"exact_rank={report.get('hybrid_both', {}).get('target_exact_rank')} "
        f"semantic_rank={report.get('hybrid_both', {}).get('target_semantic_rank')}"
    )
    print(
        f"dim_mismatch: semantic={report.get('dim_mismatch', {}).get('semantic_code')} "
        f"hybrid={report.get('dim_mismatch', {}).get('hybrid_mode')}/"
        f"{report.get('dim_mismatch', {}).get('hybrid_degraded_reason')}"
    )
    print(
        f"service_unavailable: semantic={report.get('service_unavailable', {}).get('semantic_mode')}/"
        f"{report.get('service_unavailable', {}).get('semantic_degraded_reason')} "
        f"hybrid={report.get('service_unavailable', {}).get('hybrid_mode')}/"
        f"{report.get('service_unavailable', {}).get('hybrid_degraded_reason')}"
    )
    if not ok:
        print("冒烟未全部通过：见报告中的 semantic_checks / dim_mismatch / service_unavailable。", file=sys.stderr)
        return 1
    print("冒烟通过：真实 Embedding 语义/混合召回、维度不匹配 INDEX_NOT_READY 与降级均符合契约。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
