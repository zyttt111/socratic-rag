"""Embedding Provider 抽象（DEVELOPMENT_SPEC 8.2.1、18.1、附录 A.7 D14）。

- 统一 OpenAI 兼容 `/v1/embeddings` 协议，Provider 字段不进业务层；
- 未配置时 `create_embedding_provider()` 返回 None，语义检索照常降级；
- `FakeEmbeddingProvider` 供离线测试：确定性向量，不访问网络。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Protocol

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from app.config import Settings, get_settings


class EmbeddingError(Exception):
    """Embedding 调用失败；`code` 来自 spec 9.4 错误码表。"""

    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class EmbeddingProvider(Protocol):
    provider: str
    model: str
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]:
        """返回与输入等长的向量列表；空输入返回空列表。"""
        ...


@dataclass(frozen=True)
class OpenAICompatibleEmbeddingProvider:
    """OpenAI 兼容 `/v1/embeddings`；Base URL、模型、维度都来自配置。"""

    base_url: str
    api_key: str
    model: str
    dim: int
    provider: str = "openai"
    timeout: float = 30.0

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            response = self._post(texts)
        except httpx.HTTPError as exc:
            raise EmbeddingError(
                "PROVIDER_UNAVAILABLE", f"Embedding 服务不可用：{exc}", retryable=True
            ) from exc
        return self._parse(response)

    @retry(
        retry=retry_if_exception(
            lambda exc: isinstance(exc, EmbeddingError) and exc.retryable
        ),
        stop=stop_after_attempt(2),
        wait=wait_exponential(multiplier=0.2, max=2),
        reraise=True,
    )
    def _post(self, texts: list[str]) -> dict:
        with httpx.Client(timeout=self.timeout) as client:
            response = client.post(
                f"{self.base_url.rstrip('/')}/embeddings",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"model": self.model, "input": texts},
            )
        if response.status_code >= 400:
            # 5xx 与 429 限流整批重试一次；其余 4xx 多半是配置错误，直接失败交上层处理。
            raise EmbeddingError(
                "PROVIDER_UNAVAILABLE",
                f"Embedding 返回 HTTP {response.status_code}",
                retryable=(response.status_code >= 500 or response.status_code == 429),
            )
        return response.json()

    def _parse(self, payload: dict) -> list[list[float]]:
        data = payload.get("data")
        if not isinstance(data, list) or len(data) == 0:
            raise EmbeddingError("INTERNAL_ERROR", "Embedding 响应缺少 data。")
        vectors: list[list[float]] = []
        for item in data:
            embedding = item.get("embedding") if isinstance(item, dict) else None
            if not isinstance(embedding, list) or not all(
                isinstance(value, (int, float)) for value in embedding
            ):
                raise EmbeddingError("INTERNAL_ERROR", "Embedding 向量格式不合法。")
            if len(embedding) != self.dim:
                raise EmbeddingError(
                    "INDEX_NOT_READY",
                    f"Embedding 维度 {len(embedding)} 与配置 {self.dim} 不一致。",
                )
            vectors.append([float(value) for value in embedding])
        if len(vectors) != len(payload.get("data", [])):
            raise EmbeddingError("INTERNAL_ERROR", "Embedding 返回条数与输入不一致。")
        return vectors


class FakeEmbeddingProvider:
    """离线测试用：由文本哈希派生确定性向量，维度固定。

    `calls` 记录每次批量调用的大小，便于断言批量化行为。
    """

    def __init__(self, dim: int = 16, model: str = "fake-embedding", provider: str = "fake"):
        self.dim = dim
        self.model = model
        self.provider = provider
        self.calls: list[int] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(len(texts))
        vectors = []
        for text in texts:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            raw = [byte / 255.0 for byte in digest[: self.dim]]
            # 归一化，保证点积即 cosine。
            norm = sum(value * value for value in raw) ** 0.5 or 1.0
            vectors.append([value / norm for value in raw])
        return vectors


def create_embedding_provider(
    settings: Settings | None = None,
) -> EmbeddingProvider | None:
    """按配置创建 Provider；未配置 provider/model 时返回 None（语义能力降级）。"""
    settings = settings or get_settings()
    if not settings.embedding_provider or not settings.embedding_model:
        return None
    return OpenAICompatibleEmbeddingProvider(
        base_url=settings.embedding_base_url,
        api_key=settings.embedding_api_key,
        model=settings.embedding_model,
        dim=settings.embedding_dim,
        provider=settings.embedding_provider,
    )
