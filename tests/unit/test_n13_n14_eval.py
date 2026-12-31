"""N1.3 / N1.4 评测基线补齐测试（离线，不访问网络）。

覆盖：
- N1.3 Naive RAG：固定字符切块跨 Block 边界、chunk 记录覆盖 Block、向量 top-k 排名、
  provider 失败记 error、retrieved_block_ids 来自 top-k chunk、framework_only 不调模型；
- N1.4 judge：三项 judge prompt 固定、占位符白名单、固定 judge 输出解析、非法输出记 error、
  缺数据 not_run、judge_case 组合、校准一致率；
- metrics：judge 指标接入 evaluate_outcome / aggregate_metrics，未启用为 not_run；
- evidence_recall 的 Block 级近似口径；
- 报告：--judge 缺省时 judge 指标 not_run，Markdown 含三项新列。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.domain.harness import ModelResponse
from app.harness.model_gateway import FakeModelGateway
from evals.baselines.runners import (
    NAIVE_TOP_K,
    CaseRunContext,
    _naive_chunks,
    _naive_context,
    _naive_rank_chunks,
    run_naive_rag,
)
from evals.judges import (
    JUDGE_METRICS,
    JUDGE_PROMPT_VERSION,
    JUDGE_PROMPTS,
    calibration_agreement,
    judge_answer_correctness,
    judge_answer_relevancy,
    judge_case,
    judge_faithfulness,
)
from evals.metrics import RunOutcome, aggregate_metrics, evaluate_outcome, evidence_recall
from evals.schema import load_cases, load_fixture_document


def _case(case_id: str):
    return next(case for case in load_cases() if case.id == case_id)


def _ctx() -> CaseRunContext:
    plato = load_fixture_document("plato_republic")
    zhuang = load_fixture_document("zhuangzi_inner_chapters")
    block_text_by_book = {
        "plato_republic": {block.id: block.text for block in plato.blocks.values()},
        "zhuangzi_inner_chapters": {block.id: block.text for block in zhuang.blocks.values()},
    }
    block_section_by_id = {
        block.id: block.section_id
        for doc in (plato, zhuang)
        for block in doc.blocks.values()
    }
    return CaseRunContext(
        document_id_by_book={
            "plato_republic": plato.document_id,
            "zhuangzi_inner_chapters": zhuang.document_id,
        },
        first_block_id_by_book={
            "plato_republic": next(iter(block_text_by_book["plato_republic"])),
            "zhuangzi_inner_chapters": next(iter(block_text_by_book["zhuangzi_inner_chapters"])),
        },
        first_section_id_by_book={},
        block_text_by_book=block_text_by_book,
        block_section_by_id=block_section_by_id,
    )


def _scripted_judge(content: str) -> FakeModelGateway:
    return FakeModelGateway(
        responses=[
            ModelResponse(
                assistant_message={"role": "assistant", "content": content},
                finish_reason="stop",
                usage={},
            )
        ]
    )


# ---------------------------------------------------------------------------
# N1.3 Naive RAG
# ---------------------------------------------------------------------------


def test_naive_chunks_are_fixed_size_and_cross_block_boundaries():
    case = _case("locate_001")
    ctx = _ctx()
    chunks = _naive_chunks(case, ctx, chunk_chars=50)
    assert chunks, "应产生 chunk"
    assert all(len(chunk.text) <= 50 for chunk in chunks)
    # 固定切块：至少有一个 chunk 覆盖多个 Block（跨 Block 边界）
    assert any(len(chunk.block_ids) > 1 for chunk in chunks)
    # 除最后一个外，每个 chunk 长度都等于固定大小
    assert all(len(chunk.text) == 50 for chunk in chunks[:-1])
    assert all(chunk.document_id == ctx.document_id_by_book["plato_republic"] for chunk in chunks)


def test_naive_rank_chunks_returns_top_k_in_score_order():
    from app.retrieval.embeddings import FakeEmbeddingProvider

    case = _case("locate_001")
    ctx = _ctx()
    chunks = _naive_chunks(case, ctx, chunk_chars=80)
    provider = FakeEmbeddingProvider(dim=16)
    ranked = _naive_rank_chunks(case.query, chunks, provider, top_k=3)
    assert len(ranked) == min(3, len(chunks))
    scores = [score for _, score in ranked]
    assert scores == sorted(scores, reverse=True)


def test_naive_context_returns_top_k_chunks_and_blocks():
    from app.retrieval.embeddings import FakeEmbeddingProvider

    case = _case("locate_001")
    ctx = _ctx()
    context, chunks = _naive_context(
        case, ctx, FakeEmbeddingProvider(dim=16), top_k=NAIVE_TOP_K
    )
    assert len(chunks) <= NAIVE_TOP_K
    assert context
    assert all(chunk.text in context for chunk in chunks)


def test_run_naive_rag_uses_top_k_blocks_and_records_context():
    case = _case("locate_001")
    ctx = _ctx()
    gateway = FakeModelGateway(
        responses=[
            ModelResponse(
                assistant_message={"role": "assistant", "content": "回答文本"},
                finish_reason="stop",
                usage={"input_tokens": 1},
            )
        ]
    )

    async def run():
        return await run_naive_rag(
            case, ctx, gateway, settings=None, framework_only=False
        )

    # 未配置真实 Embedding 时 runner 自动用 FakeEmbeddingProvider
    outcome = asyncio.run(run())
    assert outcome.status == "ok"
    assert outcome.text == "回答文本"
    assert outcome.context_text
    assert outcome.retrieved_block_ids
    assert len(outcome.retrieved_block_ids) <= NAIVE_TOP_K * 10
    # 只调用一次模型（生成），不产生引文
    assert len(gateway.requests) == 1
    assert outcome.citations == []


def test_run_naive_rag_framework_only_uses_scripted_gateway():
    case = _case("locate_001")
    ctx = _ctx()
    outcome = asyncio.run(run_naive_rag(case, ctx, None, framework_only=True))
    assert outcome.status == "framework_only"
    assert outcome.text.startswith("[framework_only]")
    assert outcome.context_text


def test_run_naive_rag_provider_error_is_recorded(monkeypatch):
    from app.retrieval import embeddings as embedding_module

    class _Boom:
        provider = "boom"
        model = "boom"
        dim = 16

        def embed(self, texts):
            raise embedding_module.EmbeddingError(
                "PROVIDER_UNAVAILABLE", "boom", retryable=True
            )

    monkeypatch.setattr(
        embedding_module, "create_embedding_provider", lambda settings=None: _Boom()
    )
    case = _case("locate_001")
    ctx = _ctx()
    gateway = FakeModelGateway(responses=[])
    outcome = asyncio.run(run_naive_rag(case, ctx, gateway, framework_only=False))
    assert outcome.status == "error"
    assert "PROVIDER_UNAVAILABLE" in (outcome.error or "")
    assert gateway.requests == []


def test_evidence_recall_block_level_approximation():
    case = _case("locate_001")
    span_id = case.expected.acceptable_span_ids[0]
    outcome = RunOutcome(
        runner="naive_rag",
        case_id=case.id,
        status="ok",
        retrieved_block_ids=["blk_d9a92764d4daee03"],
    )
    metric = evidence_recall(
        outcome, case, span_block_map={span_id: "blk_d9a92764d4daee03"}
    )
    assert metric["status"] == "ok"
    assert metric["value"] == 1.0
    assert "Block 级近似" in metric["note"]

    miss = RunOutcome(
        runner="naive_rag", case_id=case.id, status="ok", retrieved_block_ids=["blk_other"]
    )
    assert evidence_recall(
        miss, case, span_block_map={span_id: "blk_d9a92764d4daee03"}
    )["value"] == 0.0
    # 无映射时保持 not_run（不编造）
    assert evidence_recall(outcome, case)["status"] == "not_run"


# ---------------------------------------------------------------------------
# N1.4 LLM-as-judge
# ---------------------------------------------------------------------------


def test_judge_prompts_are_frozen_with_allowed_placeholders():
    import re

    assert set(JUDGE_PROMPTS) == set(JUDGE_METRICS)
    assert JUDGE_PROMPT_VERSION == "n14-v1"
    for name, template in JUDGE_PROMPTS.items():
        placeholders = set(re.findall(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", template))
        assert placeholders <= {"question", "context", "history"}, name
        # 三个占位符都必须可用（format 不报 KeyError）
        assert template.format(question="q", context="c", history="h")


def test_judge_faithfulness_scores_supported_statements():
    gateway = _scripted_judge(
        json.dumps(
            {
                "statements": [
                    {"text": "a", "supported": True},
                    {"text": "b", "supported": False},
                    {"text": "c", "supported": True},
                ]
            }
        )
    )
    result = asyncio.run(
        judge_faithfulness(gateway, question="q", answer="a b c", evidence="ev")
    )
    metric = result.to_metric()
    assert metric["status"] == "ok"
    assert metric["value"] == pytest.approx(2 / 3, abs=1e-4)
    assert metric["judge_prompt_version"] == JUDGE_PROMPT_VERSION
    assert len(metric["statements"]) == 3
    # prompt 占位符被替换
    user_message = gateway.requests[0].messages[-1]["content"]
    assert "q" in user_message and "ev" in user_message


def test_judge_faithfulness_bad_json_is_error_not_guess():
    gateway = _scripted_judge("这不是 JSON")
    result = asyncio.run(
        judge_faithfulness(gateway, question="q", answer="a", evidence="ev")
    )
    assert result.to_metric()["status"] == "error"


def test_judge_faithfulness_empty_answer_is_not_run():
    result = asyncio.run(
        judge_faithfulness(_scripted_judge("{}"), question="q", answer="", evidence="ev")
    )
    assert result.to_metric()["status"] == "not_run"


def test_judge_answer_correctness_parses_score_and_verdict():
    gateway = _scripted_judge(
        json.dumps({"verdict": "partial", "score": 0.5, "reason": "一半一致"})
    )
    metric = asyncio.run(
        judge_answer_correctness(
            gateway, question="q", answer="ans", reference="ref"
        )
    ).to_metric()
    assert metric["status"] == "ok"
    assert metric["value"] == 0.5
    assert metric["verdict"] == "partial"


def test_judge_answer_correctness_rejects_out_of_range_score():
    gateway = _scripted_judge(json.dumps({"verdict": "correct", "score": 2.0}))
    metric = asyncio.run(
        judge_answer_correctness(gateway, question="q", answer="ans", reference="ref")
    ).to_metric()
    assert metric["status"] == "error"


def test_judge_answer_correctness_without_reference_is_not_run():
    metric = asyncio.run(
        judge_answer_correctness(_scripted_judge("{}"), question="q", answer="ans", reference="")
    ).to_metric()
    assert metric["status"] == "not_run"


def test_judge_answer_relevancy_and_gateway_error():
    ok = asyncio.run(
        judge_answer_relevancy(
            _scripted_judge(json.dumps({"verdict": "relevant", "score": 1.0})),
            question="q",
            answer="ans",
        )
    ).to_metric()
    assert ok["status"] == "ok" and ok["value"] == 1.0

    from app.harness.model_gateway import GatewayError

    failing = FakeModelGateway(responses=[GatewayError("PROVIDER_UNAVAILABLE", "down")])
    err = asyncio.run(
        judge_answer_relevancy(failing, question="q", answer="ans")
    ).to_metric()
    assert err["status"] == "error"


def test_judge_case_combines_three_metrics_and_skips_missing_reference():
    gateway = FakeModelGateway(
        responses=[
            ModelResponse(
                assistant_message={
                    "role": "assistant",
                    "content": json.dumps(
                        {"statements": [{"text": "a", "supported": True}]}
                    ),
                },
                finish_reason="stop",
            ),
            ModelResponse(
                assistant_message={
                    "role": "assistant",
                    "content": json.dumps({"verdict": "relevant", "score": 1.0}),
                },
                finish_reason="stop",
            ),
        ]
    )
    metrics = asyncio.run(
        judge_case(gateway, question="q", answer="a", evidence="ev", reference=None)
    )
    assert metrics["faithfulness"]["status"] == "ok"
    assert metrics["answer_correctness"]["status"] == "not_run"
    assert metrics["answer_relevancy"]["status"] == "ok"
    assert len(gateway.requests) == 2


def test_calibration_agreement_compares_human_and_judge():
    human = [{"case_id": "c1", "verdict": "correct"}, {"case_id": "c2", "verdict": "partial"}]
    judged = [
        {"case_id": "c1", "verdict": "correct"},
        {"case_id": "c2", "verdict": "incorrect"},
    ]
    result = calibration_agreement(human, judged)
    assert result["status"] == "ok"
    assert result["agreement"] == 0.5
    assert result["compared"] == 2
    assert calibration_agreement([], judged)["status"] == "not_run"


def test_judge_metrics_wired_into_evaluate_and_aggregate():
    case = _case("locate_001")
    outcome = RunOutcome(runner="full_system", case_id=case.id, status="ok", text="答案")
    judged = {
        "faithfulness": {"status": "ok", "value": 0.5},
        "answer_correctness": {"status": "ok", "value": 1.0},
        "answer_relevancy": {"status": "not_run"},
    }
    per_case = evaluate_outcome(outcome, case, judge_metrics=judged)
    assert per_case["metrics"]["faithfulness"]["value"] == 0.5
    assert per_case["metrics"]["answer_correctness"]["value"] == 1.0
    assert per_case["metrics"]["answer_relevancy"]["status"] == "not_run"

    plain = evaluate_outcome(outcome, case)
    for name in JUDGE_METRICS:
        assert plain["metrics"][name]["status"] == "not_run"
    summary = aggregate_metrics([per_case])
    assert summary["faithfulness"]["value"] == 0.5
    assert summary["answer_relevancy"]["status"] == "not_run"


def test_fake_eval_report_has_judge_columns_not_run(tmp_path):
    from evals.run_eval import run_all

    report = asyncio.run(run_all(model_mode="fake", report_dir=tmp_path, report=True))
    for name in ("direct_llm", "naive_rag", "full_system"):
        metrics = report["runners"][name]["metrics"]
        for judge_name in JUDGE_METRICS:
            assert metrics[judge_name]["status"] == "not_run"
    markdown = next(tmp_path.glob("eval_*.md")).read_text(encoding="utf-8")
    for column in ("faithfulness", "answer_correctness", "answer_relevancy"):
        assert column in markdown
