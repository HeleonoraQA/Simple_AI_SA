"""Детектор противоречий: гибридный поиск кандидатов + граф + верификация обеих сторон."""

from __future__ import annotations

import re
from typing import Any

from app.agent_core import verify_exact_quote
from app.memory.attribution import _stems, _tokens
from app.memory.embeddings import Embedder, cosine_similarity
from app.memory.graph import GraphMemory
from app.memory.indexer import MemoryIndexer
from app.memory.store import MemoryStore, rrf_merge

TIME_RE = re.compile(
    r"(\d+)\s*(минут\w*|час\w*|секунд\w*|дн\w*|недел\w*)", re.IGNORECASE
)
NEG_RE = re.compile(
    r"\bне\s+(?:требуется|нужен|нужна|обязателен|обязательна|предусмотр\w*|поддерживается)\b"
    r"|\bбез\s+(?:второго\s+фактора|mfa|аутентификации)\b",
    re.IGNORECASE,
)
POS_RE = re.compile(
    r"\b(?:обязателен|обязательна|требуется|нужен|нужна|необходим\w*|обязательно)\b",
    re.IGNORECASE,
)


def _time_minutes(match: re.Match[str]) -> float | None:
    value = int(match.group(1))
    unit = match.group(2).lower()
    if unit.startswith("секунд"):
        return value / 60
    if unit.startswith("минут"):
        return float(value)
    if unit.startswith("час"):
        return value * 60
    if unit.startswith("дн"):
        return value * 24 * 60
    if unit.startswith("недел"):
        return value * 7 * 24 * 60
    return None


def _has_positive(quote: str) -> bool:
    return bool(POS_RE.search(NEG_RE.sub(" ", quote)))


def _shared_topics(a: str, b: str) -> set[str]:
    return _stems(_tokens(a)) & _stems(_tokens(b))


def contradiction_reason(new: str, old: str) -> str | None:
    """Детерминированная эвристика противоречия (не заменяет verify_exact_quote)."""
    shared = _shared_topics(new, old)
    if len(shared) < 2:
        return None

    new_times = [v for m in TIME_RE.finditer(new) if (v := _time_minutes(m)) is not None]
    old_times = [v for m in TIME_RE.finditer(old) if (v := _time_minutes(m)) is not None]
    if new_times and old_times and set(new_times) != set(old_times):
        return (
            "Разные значения длительности/таймаута для одной темы "
            f"({'/'.join(str(int(v)) + ' мин' for v in old_times)} vs "
            f"{'/'.join(str(int(v)) + ' мин' for v in new_times)})"
        )

    new_neg, old_neg = bool(NEG_RE.search(new)), bool(NEG_RE.search(old))
    new_pos, old_pos = _has_positive(new), _has_positive(old)
    if (new_neg and old_pos) or (old_neg and new_pos):
        return "Противоположные требования: одно обязывает, другое отрицает"
    return None


class ConflictDetector:
    """Ищет противоречия между последним источником и ранее подтверждёнными требованиями."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        indexer: MemoryIndexer | None = None,
        graph: GraphMemory | None = None,
        embedder: Embedder | None = None,
        sources_dir=None,
        context_dir=None,
    ) -> None:
        self.store = store
        self.indexer = indexer or MemoryIndexer(
            store, sources_dir=sources_dir, context_dir=context_dir
        )
        self.graph = graph or GraphMemory(
            store, sources_dir=self.indexer.sources_dir, context_dir=self.indexer.context_dir
        )
        self.embedder = embedder or self.indexer.embedder

    def detect(self, latest_source_id: str | None = None) -> dict[str, Any]:
        """Возвращает подтверждённые противоречия с точными цитатами обеих сторон."""
        self.indexer.sync()
        latest = latest_source_id or self.indexer.latest_source_id()
        if latest is None:
            return {"latest_source_id": None, "conflicts": [], "stats": {}}

        new_quotes = self.indexer.statement_candidates(latest)
        chunks = self.store.all_chunks()
        chunks_by_id = {c["chunk_id"]: c for c in chunks}

        # Ранее выявленные и подтверждённые требования: граф + дословные реплики
        # остальных источников (граф может быть ещё пустым при первом запуске).
        prior: dict[tuple[str, int, int], dict[str, Any]] = {}
        for item in self.graph.confirmed_quotes():
            if item["source_id"] != latest:
                key = (item["source_id"], item["char_start"], item["char_end"])
                prior[key] = {**item, "from_graph": True}
        for source_id in sorted({c["source_id"] for c in chunks}):
            if source_id == latest:
                continue
            for item in self.indexer.statement_candidates(source_id):
                key = (item["source_id"], item["char_start"], item["char_end"])
                if key not in prior:
                    prior[key] = {**item, "from_graph": False}

        prior_list = list(prior.values())
        conflicts: list[dict[str, Any]] = []
        seen_pairs: set[tuple[tuple[str, int, int], tuple[str, int, int]]] = set()

        for new in new_quotes:
            query = new["quote"]
            lexical = self.store.search_lexical(query, top_k=15)
            qvec = self.embedder.embed(query)
            vector = sorted(
                ((c["chunk_id"], cosine_similarity(qvec, c["vector"])) for c in chunks),
                key=lambda pair: (-pair[1], pair[0]),
            )[:15]
            fused = rrf_merge(lexical, vector, top_k=15)

            # Оценка кандидатов через глобальные смещения чанков.
            scores: dict[tuple[str, int, int], float] = {}
            for chunk_id, score in fused:
                chunk = chunks_by_id.get(chunk_id)
                if chunk is None:
                    continue
                for old in prior_list:
                    if (
                        old["source_id"] == chunk["source_id"]
                        and chunk["char_start"] <= old["char_start"]
                        and old["char_end"] <= chunk["char_end"]
                    ):
                        key = (old["source_id"], old["char_start"], old["char_end"])
                        scores[key] = max(scores.get(key, 0.0), score)

            ranked_old = sorted(
                prior_list,
                key=lambda item: (
                    -scores.get((item["source_id"], item["char_start"], item["char_end"]), 0.0),
                    -int(item.get("from_graph", False)),
                ),
            )

            for old in ranked_old[:12]:
                reason = contradiction_reason(query, old["quote"])
                if reason is None:
                    continue
                pair = (
                    (new["source_id"], new["char_start"], new["char_end"]),
                    (old["source_id"], old["char_start"], old["char_end"]),
                )
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)

                # Финальный гейт: обе цитаты повторно проверяются дословно.
                v_new = verify_exact_quote(new["source_id"], query)
                v_old = verify_exact_quote(old["source_id"], old["quote"])
                if v_new.get("status") != "OK" or v_old.get("status") != "OK":
                    continue

                new_side = {
                    "source_id": new["source_id"],
                    "char_start": v_new["char_start"],
                    "char_end": v_new["char_end"],
                    "quote": query,
                    "attributed_to": new.get("attributed_to"),
                    "owned_by": new.get("owned_by"),
                    "verification": "OK",
                }
                old_side = {
                    "source_id": old["source_id"],
                    "char_start": v_old["char_start"],
                    "char_end": v_old["char_end"],
                    "quote": old["quote"],
                    "attributed_to": old.get("attributed_to"),
                    "owned_by": old.get("owned_by"),
                    "verification": "OK",
                }
                score = scores.get(
                    (old["source_id"], old["char_start"], old["char_end"]), 0.0
                )
                # В граф попадают только верифицированные обе стороны (commit_quote
                # повторно вызывает verify_exact_quote).
                self.graph.commit_requirement(
                    {
                        "title": query,
                        "traceability": new_side,
                        "attributed_to": new.get("attributed_to"),
                        "owned_by": new.get("owned_by"),
                    }
                )
                self.graph.commit_requirement(
                    {
                        "title": old["quote"],
                        "traceability": old_side,
                        "attributed_to": old.get("attributed_to"),
                        "owned_by": old.get("owned_by"),
                    }
                )
                record = self.graph.record_conflict(
                    new_side, old_side, reason=reason, score=score
                )
                if record["status"] == "resolved":
                    continue
                conflicts.append(
                    {
                        "conflict_id": record["conflict_id"],
                        "kind": "contradiction",
                        "reason": reason,
                        "score": round(score, 6),
                        "from_graph": bool(old.get("from_graph")),
                        "new": new_side,
                        "old": old_side,
                    }
                )

        return {
            "latest_source_id": latest,
            "conflicts": conflicts,
            "stats": {
                "new_candidates": len(new_quotes),
                "prior_candidates": len(prior_list),
                "indexed_sources": len({c["source_id"] for c in chunks}),
            },
        }
