"""LLM-as-judge 评测裁判（DEVELOPMENT_SPEC 17.8.7，N1.4/v1.23）。

- 三个 RAGAS 口径指标各用一条固定 judge prompt（`faithfulness` / `answer_correctness` /
  `answer_relevancy`），prompt 文本与版本号在此文件内冻结，便于校准与回归；
- judge 只返回结构化 JSON；解析失败或网关错误返回 `{"status": "error", ...}`，不猜分数；
- judge 结果与确定性指标分开存放，不改写确定性指标（17.6「不能仅用 LLM-as-Judge 自我证明」）；
- 校准：`calibration_agreement()` 用人工标注与 judge 结果算一致率；未标注返回 `not_run`。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

JUDGE_PROMPT_VERSION = "n14-v1"
JUDGE_METRICS = ("faithfulness", "answer_correctness", "answer_relevancy")

# 固定 judge prompt：占位符只允许 {question} / {context} / {history}（CLAUDE.md 第 5 条），
# 分别承载「问题」「答案/证据」「参考答案」。
JUDGE_PROMPTS: dict[str, str] = {
    "faithfulness": (
        "你是 RAG 评测裁判，只做忠实度判定。\n"
        "给定用户问题 {question}、模型答案 {context}（答案文本）与检索到的证据 {history}。\n"
        "把答案拆成若干条陈述，逐条判断是否能由证据直接支持或推出。\n"
        "只输出 JSON：{{\"statements\": [{{\"text\": \"...\", \"supported\": true|false}}]}}。\n"
        "不要使用外部知识；证据未提及即判 false。"
    ),
    "answer_correctness": (
        "你是 RAG 评测裁判，只做答案正确性判定。\n"
        "给定用户问题 {question}、模型答案 {context} 与人工参考答案 {history}。\n"
        "按语义判断模型答案是否与参考答案一致（允许措辞不同）。\n"
        "只输出 JSON：{{\"verdict\": \"correct|partial|incorrect\", \"score\": 0.0-1.0, \"reason\": \"...\"}}。"
    ),
    "answer_relevancy": (
        "你是 RAG 评测裁判，只做答案相关性判定。\n"
        "给定用户问题 {question} 与模型答案 {context}。\n"
        "判断答案是否直接回应了问题（不跑题、不空泛）。\n"
        "只输出 JSON：{{\"verdict\": \"relevant|partial|irrelevant\", \"score\": 0.0-1.0, \"reason\": \"...\"}}。"
    ),
}


@dataclass
class JudgeResult:
    metric: str
    status: str = "not_run"  # ok | error | not_run
    value: float | None = None
    verdict: str | None = None
    reason: str = ""
    statements: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    def to_metric(self) -> dict[str, Any]:
        if self.status == "ok" and self.value is not None:
            result: dict[str, Any] = {
                "status": "ok",
                "value": round(float(self.value), 4),
                "judge_prompt_version": JUDGE_PROMPT_VERSION,
            }
            if self.verdict:
                result["verdict"] = self.verdict
            if self.reason:
                result["reason"] = self.reason
            if self.statements:
                result["statements"] = self.statements
            return result
        if self.status == "error":
            return {
                "status": "error",
                "judge_prompt_version": JUDGE_PROMPT_VERSION,
                "error": self.error or "judge_error",
            }
        return {"status": "not_run", "judge_prompt_version": JUDGE_PROMPT_VERSION}


def _render(template: str, *, question: str, context: str, history: str) -> str:
    return template.format(question=question, context=context, history=history)


def _extract_json(text: str) -> Any:  # noqa: ANN401
    """从模型输出提取 JSON（容忍 ``` 代码块包裹）。"""
    content = text.strip()
    if content.startswith("```"):
        lines = content.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            content = "\n".join(lines[1:-1]).strip()
    return json.loads(content)


async def _ask_judge(
    gateway: Any,  # noqa: ANN401
    *,
    metric: str,
    question: str,
    context: str,
    history: str,
) -> Any:  # noqa: ANN401
    from app.domain.harness import ModelRequest
    from app.harness.model_gateway import GatewayError

    prompt = _render(
        JUDGE_PROMPTS[metric], question=question, context=context, history=history
    )
    response = await gateway.complete(
        ModelRequest(
            messages=[
                {"role": "system", "content": "你是严格的 RAG 评测裁判；只输出 JSON。"},
                {"role": "user", "content": prompt},
            ],
            tools=[],
        )
    )
    del GatewayError  # 仅用于说明异常来源；调用方捕获
    return _extract_json(str(response.assistant_message.get("content") or ""))


async def judge_faithfulness(
    gateway: Any,  # noqa: ANN401
    *,
    question: str,
    answer: str,
    evidence: str,
) -> JudgeResult:
    """Faithfulness = 答案陈述中被证据支持的比例（RAGAS 口径）。"""
    from app.harness.model_gateway import GatewayError

    if not answer.strip():
        return JudgeResult(metric="faithfulness", status="not_run", reason="empty_answer")
    try:
        parsed = await _ask_judge(
            gateway,
            metric="faithfulness",
            question=question,
            context=answer,
            history=evidence,
        )
    except (GatewayError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return JudgeResult(metric="faithfulness", status="error", error=f"{type(exc).__name__}: {exc}")
    statements = parsed.get("statements") if isinstance(parsed, dict) else None
    if not isinstance(statements, list) or not statements:
        return JudgeResult(metric="faithfulness", status="error", error="judge_no_statements")
    normalized: list[dict[str, Any]] = []
    supported = 0
    for item in statements:
        if not isinstance(item, dict):
            continue
        is_supported = bool(item.get("supported"))
        supported += 1 if is_supported else 0
        normalized.append(
            {"text": str(item.get("text") or ""), "supported": is_supported}
        )
    if not normalized:
        return JudgeResult(metric="faithfulness", status="error", error="judge_no_statements")
    return JudgeResult(
        metric="faithfulness",
        status="ok",
        value=supported / len(normalized),
        statements=normalized,
    )


async def judge_answer_correctness(
    gateway: Any,  # noqa: ANN401
    *,
    question: str,
    answer: str,
    reference: str,
) -> JudgeResult:
    """Answer Correctness = judge 对「答案 vs 人工参考答案」的 0–1 语义一致分。"""
    from app.harness.model_gateway import GatewayError

    if not reference.strip():
        return JudgeResult(metric="answer_correctness", status="not_run", reason="no_reference")
    if not answer.strip():
        return JudgeResult(metric="answer_correctness", status="not_run", reason="empty_answer")
    try:
        parsed = await _ask_judge(
            gateway,
            metric="answer_correctness",
            question=question,
            context=answer,
            history=reference,
        )
    except (GatewayError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return JudgeResult(
            metric="answer_correctness", status="error", error=f"{type(exc).__name__}: {exc}"
        )
    if not isinstance(parsed, dict):
        return JudgeResult(metric="answer_correctness", status="error", error="judge_bad_shape")
    verdict = str(parsed.get("verdict") or "")
    score = parsed.get("score")
    if not isinstance(score, (int, float)) or not 0.0 <= float(score) <= 1.0:
        return JudgeResult(metric="answer_correctness", status="error", error="judge_bad_score")
    return JudgeResult(
        metric="answer_correctness",
        status="ok",
        value=float(score),
        verdict=verdict,
        reason=str(parsed.get("reason") or ""),
    )


async def judge_answer_relevancy(
    gateway: Any,  # noqa: ANN401
    *,
    question: str,
    answer: str,
) -> JudgeResult:
    """Answer Relevancy = judge 对「答案是否直接回应问题」的 0–1 分。"""
    from app.harness.model_gateway import GatewayError

    if not answer.strip():
        return JudgeResult(metric="answer_relevancy", status="not_run", reason="empty_answer")
    try:
        parsed = await _ask_judge(
            gateway,
            metric="answer_relevancy",
            question=question,
            context=answer,
            history="",
        )
    except (GatewayError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return JudgeResult(metric="answer_relevancy", status="error", error=f"{type(exc).__name__}: {exc}")
    if not isinstance(parsed, dict):
        return JudgeResult(metric="answer_relevancy", status="error", error="judge_bad_shape")
    verdict = str(parsed.get("verdict") or "")
    score = parsed.get("score")
    if not isinstance(score, (int, float)) or not 0.0 <= float(score) <= 1.0:
        return JudgeResult(metric="answer_relevancy", status="error", error="judge_bad_score")
    return JudgeResult(
        metric="answer_relevancy",
        status="ok",
        value=float(score),
        verdict=verdict,
        reason=str(parsed.get("reason") or ""),
    )


async def judge_case(
    gateway: Any,  # noqa: ANN401
    *,
    question: str,
    answer: str,
    evidence: str,
    reference: str | None,
) -> dict[str, dict[str, Any]]:
    """一个 Case 的三项 judge 指标；缺数据时各自 `not_run`。"""
    faithfulness = await judge_faithfulness(
        gateway, question=question, answer=answer, evidence=evidence
    )
    correctness = await judge_answer_correctness(
        gateway, question=question, answer=answer, reference=reference or ""
    )
    relevancy = await judge_answer_relevancy(gateway, question=question, answer=answer)
    return {
        "faithfulness": faithfulness.to_metric(),
        "answer_correctness": correctness.to_metric(),
        "answer_relevancy": relevancy.to_metric(),
    }


def calibration_agreement(
    human: list[dict[str, Any]],
    judged: list[dict[str, Any]],
    *,
    key: str = "case_id",
    field_name: str = "verdict",
) -> dict[str, Any]:
    """人工标注与 judge 输出的一致率（N1.4 校准；未标注返回 not_run）。"""
    human_by_key = {str(item.get(key)): item for item in human if item.get(key)}
    pairs: list[bool] = []
    for item in judged:
        case_id = str(item.get(key) or "")
        if case_id not in human_by_key:
            continue
        expected = str(human_by_key[case_id].get(field_name) or "").strip()
        actual = str(item.get(field_name) or "").strip()
        if expected and actual:
            pairs.append(expected == actual)
    if not pairs:
        return {"status": "not_run", "agreement": None, "compared": 0}
    return {
        "status": "ok",
        "agreement": round(sum(1 for ok in pairs if ok) / len(pairs), 4),
        "compared": len(pairs),
    }


__all__ = [
    "JUDGE_METRICS",
    "JUDGE_PROMPTS",
    "JUDGE_PROMPT_VERSION",
    "JudgeResult",
    "calibration_agreement",
    "judge_answer_correctness",
    "judge_answer_relevancy",
    "judge_case",
    "judge_faithfulness",
]
