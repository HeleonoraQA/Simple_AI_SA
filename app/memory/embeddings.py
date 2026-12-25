"""Векторное представление чанков для поиска кандидатов.

По умолчанию используется детерминированный HashEmbedder без внешних зависимостей
(словесные токены + char 3-граммы, подписанное хеширование). При наличии
OPENAI_API_KEY и пакета openai можно включить OpenAIEmbedder
(text-embedding-3-small) для полноценной семантики через MEMORY_EMBEDDER=openai.

Вектор нужен ТОЛЬКО для отбора кандидатов; доказательство требования —
verify_exact_quote() по исходному файлу.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from typing import Protocol

WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Косинусная близость двух нормированных векторов."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _normalize(text: str) -> str:
    return " ".join(text.lower().split())


class Embedder(Protocol):
    """Интерфейс векторизации текста."""

    def embed(self, text: str) -> list[float]: ...
    def embed_many(self, texts: list[str]) -> list[list[float]]: ...


class HashEmbedder:
    """Локальный детерминированный эмбеддер: слова + char 3-граммы.

    Устойчив к падежным окончаниям и опечаткам за счёт char n-грамм,
    не требует моделей, сети и дополнительных пакетов.
    """

    def __init__(self, dim: int = 256, ngram: int = 3, ngram_weight: float = 0.35) -> None:
        self.dim = dim
        self.ngram = ngram
        self.ngram_weight = ngram_weight

    def _features(self, text: str) -> list[tuple[str, float]]:
        norm = _normalize(text)
        features: list[tuple[str, float]] = []
        for word in WORD_RE.findall(norm):
            if len(word) >= 2:
                features.append(("w:" + word, 1.0))
        padded = f" {norm} "
        for i in range(max(0, len(padded) - self.ngram + 1)):
            features.append(("g:" + padded[i : i + self.ngram], self.ngram_weight))
        return features

    def embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for feature, weight in self._features(text):
            digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
            value = int.from_bytes(digest, "big")
            idx = value % self.dim
            sign = 1.0 if (value >> 63) == 0 and (value & 1) == 0 else -1.0
            vec[idx] += sign * weight
        norm = math.sqrt(sum(x * x for x in vec))
        if norm > 0:
            vec = [x / norm for x in vec]
        return vec

    def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(text) for text in texts]


class OpenAIEmbedder:
    """Семантический эмбеддер через OpenAI embeddings API."""

    def __init__(self, model: str | None = None) -> None:
        self.model = model or os.getenv("MEMORY_EMBEDDING_MODEL", "text-embedding-3-small")

    def embed_many(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        from openai import OpenAI

        client = OpenAI()
        response = client.embeddings.create(model=self.model, input=texts)
        return [list(item.embedding) for item in sorted(response.data, key=lambda d: d.index)]

    def embed(self, text: str) -> list[float]:
        return self.embed_many([text])[0]


def get_embedder() -> Embedder:
    """Выбирает эмбеддер по MEMORY_EMBEDDER ('openai' или 'hash')."""
    kind = os.getenv("MEMORY_EMBEDDER", "hash").strip().lower()
    if kind == "openai":
        return OpenAIEmbedder()
    return HashEmbedder()
