"""N1.1 真实模型联调冒烟：真实 uvicorn + 真实模型端点跑 3 个 locate Run。

覆盖 DEVELOPMENT_SPEC v1.21（N1.1）：

    导入 Fixture EPUB → POST /study/runs → SSE（按 sequence 连续、Last-Event-ID 续传）
    → 终态 → final_payload 的 Citation → GET /spans/{id} 逐字相等（证据跳回）

用法（密钥只从环境变量或 `--env-file` 指定的本地私有文件读取，不落盘）：

    uv run python scripts/smoke_real_model.py --env-file .env.ark.local
    uv run python scripts/smoke_real_model.py --env-file .env.ark.local --dry-run
    uv run python scripts/smoke_real_model.py --env-file .env.ark.local --direct-loop

- 默认 `STUDY_GRAPH_ENABLED=true`（图路径有 `draft_structured_answer` 结构化兜底，
  直接 Loop 依赖 prompt 约束，真实模型常返回 Markdown 草稿 → `validated=false`）；
- 输出 JSON 到 `docs/eval_reports/n11_smoke_<date>_<commit>.json`，只含计数、耗时、
  错误码与引文摘要（前 60 字符），不含密钥与完整原文；
- 任一 Run 未完成、SSE 不连续或引文与 Span 不一致 → 非零退出，不打印“通过”。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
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

FIXTURE_FILES = {
    "plato_republic": "plato_republic_jowett_excerpt.epub",
    "zhuangzi_inner_chapters": "zhuangzi_inner_chapters_excerpt.epub",
}
DEFAULT_CASES = ("locate_001", "locate_002", "locate_005")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _load_env_file(path: Path) -> dict[str, str]:
    """读取 KEY=VALUE 行（忽略注释与空行）；不打印值。"""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _redact(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret and len(secret) >= 8:
            text = text.replace(secret, "[REDACTED]")
    return text


def _parse_sse(text: str) -> list[dict[str, str]]:
    frames: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            if current:
                frames.append(current)
                current = {}
            continue
        if line.startswith("event:"):
            current["event"] = line[len("event:"):].strip()
        elif line.startswith("id:"):
            current["id"] = line[len("id:"):].strip()
        elif line.startswith("data:"):
            current["data"] = line[len("data:"):].strip()
    if current:
        frames.append(current)
    return frames


def _case_plan(case_ids: list[str]) -> list[dict[str, Any]]:
    """从黄金 Case 读取 query/anchor/mode；期望 Span 只用于核对，不反填。"""
    from evals.schema import load_cases

    by_id = {case.id: case for case in load_cases()}
    missing = [case_id for case_id in case_ids if case_id not in by_id]
    if missing:
        raise SystemExit(f"未知 Case：{missing}")
    plans: list[dict[str, Any]] = []
    for case_id in case_ids:
        case = by_id[case_id]
        plans.append(
            {
                "id": case.id,
                "fixture_book": case.fixture_book,
                "mode": case.mode,
                "query": case.query,
                "anchor_block_id": case.anchor.block_id if case.anchor else None,
                "expected_span_ids": list(case.expected.acceptable_span_ids),
            }
        )
    return plans


def _wait_job(http: httpx.Client, job_id: str, timeout: float = 60.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = http.get(f"/api/v1/imports/{job_id}").json()
        if body["status"] in {"ready", "failed", "cancelled"}:
            return body
        time.sleep(0.1)
    raise TimeoutError(f"导入任务 {job_id} 未到终态")


def _anchor_for(http: httpx.Client, document_id: str, block_id: str) -> dict[str, Any]:
    detail = http.get(f"/api/v1/documents/{document_id}").json()
    block = http.get(f"/api/v1/blocks/{block_id}").json()
    return {
        "work_id": detail["work_id"],
        "edition_id": detail["edition_id"],
        "document_id": document_id,
        "section_id": block["section_id"],
        "block_id": block_id,
    }


def _usage_from_events(events: list[dict[str, Any]]) -> dict[str, int | float]:
    total: dict[str, int | float] = {}
    for event in events:
        if event.get("event_type") != "model.completed":
            continue
        for key, value in (event.get("payload") or {}).get("usage", {}).items():
            if isinstance(value, (int, float)):
                total[key] = total.get(key, 0) + value
    return total


def _run_case(
    http: httpx.Client,
    plan: dict[str, Any],
    document_id: str,
) -> dict[str, Any]:
    anchor = _anchor_for(http, document_id, plan["anchor_block_id"])
    session = http.post(
        "/api/v1/study/sessions",
        json={"anchor": anchor, "scope": {"document_ids": [document_id]}, "mode": plan["mode"]},
    )
    session.raise_for_status()
    session_id = session.json()["id"]

    started = time.monotonic()
    created = http.post(
        "/api/v1/study/runs",
        json={
            "session_id": session_id,
            "query": plan["query"],
            "mode": plan["mode"],
            "anchor": anchor,
        },
    )
    created.raise_for_status()
    run_id = created.json()["run_id"]
    submit_ms = (time.monotonic() - started) * 1000

    # SSE：服务端在终态后关闭流；httpx 读完整响应文本
    sse_response = http.get(f"/api/v1/study/runs/{run_id}/events", timeout=300)
    sse_response.raise_for_status()
    frames = _parse_sse(sse_response.text)
    sequences = [int(frame["id"]) for frame in frames if "id" in frame]
    continuous = sequences == list(range(len(sequences)))
    last_event = frames[-1]["event"] if frames else None
    sse_ms = (time.monotonic() - started) * 1000

    # Last-Event-ID 续传：只应收到 > len-2 的事件
    resume = http.get(
        f"/api/v1/study/runs/{run_id}/events",
        params={"after_sequence": max(len(sequences) - 2, 0)},
        timeout=60,
    )
    resume_frames = _parse_sse(resume.text)
    resume_ok = all(int(frame["id"]) >= len(sequences) - 1 for frame in resume_frames if "id" in frame)

    view = http.get(f"/api/v1/study/runs/{run_id}").json()
    final_payload = view.get("final_payload") or {}
    citations = list(final_payload.get("citations") or [])
    trace = http.get(f"/api/v1/study/runs/{run_id}/trace").json()["events"]
    tool_codes = [
        event["payload"].get("code")
        for event in trace
        if event.get("event_type") == "tool.finished" and event["payload"].get("code")
    ]

    # 证据跳回：每个 Citation 的 exact_text 必须等于 GET /spans/{span_id}
    citation_checks: list[dict[str, Any]] = []
    for citation in citations:
        span_id = citation.get("span_id")
        span = http.get(f"/api/v1/spans/{span_id}")
        exact = span.json().get("exact_text") if span.status_code == 200 else None
        citation_checks.append(
            {
                "span_id": span_id,
                "exact_match": exact == citation.get("exact_text"),
                "excerpt": str(citation.get("exact_text") or "")[:60],
            }
        )

    expected = set(plan["expected_span_ids"])
    cited = {c.get("span_id") for c in citations}
    return {
        "case_id": plan["id"],
        "mode": plan["mode"],
        "query": plan["query"],
        "run_id": run_id,
        "status": view.get("status"),
        "error_code": view.get("error_code"),
        "answer_status": final_payload.get("status"),
        "validated": bool(final_payload) and final_payload.get("status") is not None,
        "claim_count": len(final_payload.get("answer_blocks") or []),
        "citation_count": len(citations),
        "citation_span_ids": sorted(cited),
        "expected_span_hit": bool(expected & cited) if expected else None,
        "citation_checks": citation_checks,
        "tool_error_codes": tool_codes,
        "model_calls": sum(1 for e in trace if e.get("event_type") == "model.completed"),
        "usage": _usage_from_events(trace),
        "submit_ms": round(submit_ms, 1),
        "sse_total_ms": round(sse_ms, 1),
        "sse_frames": len(frames),
        "sse_continuous": continuous,
        "sse_last_event": last_event,
        "sse_resume_ok": resume_ok,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="本地私有 KEY=VALUE 文件（如 .env.ark.local）；不传则只用当前环境变量",
    )
    parser.add_argument(
        "--cases",
        default=",".join(DEFAULT_CASES),
        help=f"逗号分隔的黄金 Case ID（默认 {','.join(DEFAULT_CASES)}）",
    )
    parser.add_argument(
        "--direct-loop",
        action="store_true",
        help="关闭 STUDY_GRAPH_ENABLED（直接 Loop 路径；真实模型常返回未校验 draft）",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / "docs" / "eval_reports",
    )
    parser.add_argument("--dry-run", action="store_true", help="只校验配置，不调用模型")
    parser.add_argument(
        "--keep-data",
        action="store_true",
        help="保留临时数据目录（含 SQLite 与 trace）用于排查，路径打印到 stderr",
    )
    args = parser.parse_args(argv)

    env: dict[str, str] = {}
    if args.env_file is not None:
        if not args.env_file.is_file():
            print(f"找不到环境文件：{args.env_file}", file=sys.stderr)
            return 2
        env = _load_env_file(args.env_file)
    for key in ("MODEL_PROVIDER", "MODEL_NAME", "MODEL_API_KEY", "MODEL_BASE_URL"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    if not env.get("MODEL_PROVIDER") or not env.get("MODEL_NAME") or not env.get("MODEL_API_KEY"):
        print("MODEL_PROVIDER / MODEL_NAME / MODEL_API_KEY 未配置，无法联调。", file=sys.stderr)
        return 2
    if env.get("MODEL_PROVIDER") not in {"openai", "anthropic"}:
        print(f"不支持的 MODEL_PROVIDER：{env['MODEL_PROVIDER']}", file=sys.stderr)
        return 2

    secrets = [env.get("MODEL_API_KEY", "")]
    config_summary = {
        "model_provider": env["MODEL_PROVIDER"],
        "model_name": env["MODEL_NAME"],
        "model_base_url": env.get("MODEL_BASE_URL", ""),
        "api_key_configured": True,
        "study_graph_enabled": not args.direct_loop,
        "cases": args.cases,
    }
    if args.dry_run:
        print("dry-run：配置校验通过（不调用模型）")
        print(_redact(json.dumps(config_summary, ensure_ascii=False, indent=2), secrets))
        return 0

    plans = _case_plan(args.cases.split(","))
    tmp_dir = Path(tempfile.mkdtemp(prefix="n11-smoke-"))
    app_env = dict(os.environ)
    app_env.update(env)
    app_env.update(
        {
            "APP_DATA_DIR": str(tmp_dir),
            "APP_DATABASE_URL": f"sqlite:///{tmp_dir / 'app.db'}",
            "STUDY_GRAPH_ENABLED": "false" if args.direct_loop else "true",
            "APP_HOST": "127.0.0.1",
        }
    )
    port = _free_port()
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
    results: list[dict[str, Any]] = []
    try:
        with httpx.Client(base_url=base, timeout=60) as http:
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
                job = _wait_job(http, response.json()["job_id"])
                if job["status"] != "ready":
                    print(f"导入 {book} 失败：{job.get('error_code')}", file=sys.stderr)
                    return 2
                document_ids[book] = response.json()["document_id"]

            for plan in plans:
                result = _run_case(http, plan, document_ids[plan["fixture_book"]])
                results.append(result)
                print(
                    f"{result['case_id']}: status={result['status']} "
                    f"answer={result['answer_status']} citations={result['citation_count']} "
                    f"sse={result['sse_total_ms']}ms usage={result['usage']} "
                    f"tool_codes={result['tool_error_codes']}"
                )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if args.keep_data:
            print(f"数据目录保留在 {tmp_dir}", file=sys.stderr)

    ok = all(
        item["status"] == "completed"
        and item["validated"]
        and item["sse_continuous"]
        and item["sse_resume_ok"]
        and all(check["exact_match"] for check in item["citation_checks"])
        for item in results
    )
    commit = ""
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True
        ).strip()
    except Exception:  # noqa: BLE001
        commit = "unknown"
    report = {
        "schema_version": "1",
        "kind": "n11_real_model_smoke",
        "run_at": datetime.now(UTC).isoformat(),
        "code_commit": commit,
        "config": config_summary,
        "results": results,
        "all_ok": ok,
    }
    args.output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y-%m-%d")
    out_path = args.output_dir / f"n11_smoke_{stamp}_{commit}.json"
    out_path.write_text(
        _redact(json.dumps(report, ensure_ascii=False, indent=2), secrets) + "\n",
        encoding="utf-8",
    )
    print(f"报告已写入 {out_path}")
    if not ok:
        print("冒烟未全部通过：存在未完成、未校验、SSE 不连续或引文不一致的 Run。", file=sys.stderr)
        return 1
    print(f"冒烟通过：{len(results)} 个 locate Run 完成、引文与 Span 一致、SSE 连续且可续传。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
