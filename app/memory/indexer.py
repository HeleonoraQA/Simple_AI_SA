"""Индексация источников: чанки с глобальными смещениями и инвалидация по fingerprint."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.agent_core import verify_exact_quote
from app.context import CONTEXT_DIR, SOURCES_DIR, list_source_ids, list_sources, load_source
from app.memory.attribution import extract_statements, infer_owner, load_stakeholders
from app.memory.embeddings import Embedder, get_embedder
from app.memory.store import MemoryStore


def make_chunks(
    text: str,
    *,
    source_id: str = "",
    chunk_size: int = 600,
    overlap: int = 120,
    fingerprint: str = "",
) -> list[dict[str, Any]]:
    """Режет текст на перекрывающиеся чанки с ГЛОБАЛЬНЫМИ char_start/char_end.

    chunk_id включает source_id, чтобы одинаковые границы фрагментов из разных
    файлов не конфликтовали в таблице chunks (глобальный PRIMARY KEY).
    """
    if not text:
        return []
    chunks: list[dict[str, Any]] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + chunk_size)
        if end < len(text):
            # Предпочитаем границу предложения/строки во второй половине окна.
            floor = start + chunk_size // 2
            boundary = max(text.rfind(". ", floor, end), text.rfind("\n", floor, end))
            if boundary != -1:
                end = boundary + 1
        piece = text[start:end]
        chunks.append(
            {
                "chunk_id": f"{source_id}:{start}:{end}" if source_id else f"{start}:{end}",
                "char_start": start,
                "char_end": end,
                "text": piece,
                "fingerprint": fingerprint,
            }
        )
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return chunks


class MemoryIndexer:
    """Синхронизирует индекс чанков с каталогом sources/."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        sources_dir: Path | None = None,
        context_dir: Path | None = None,
        embedder: Embedder | None = None,
    ) -> None:
        self.store = store
        self.sources_dir = Path(sources_dir or SOURCES_DIR)
        self.context_dir = Path(context_dir or CONTEXT_DIR)
        self.embedder = embedder or get_embedder()

    def sync(self) -> list[str]:
        """Обновляет индекс только для новых/изменённых файлов; возвращает их имена."""
        ids = set(list_source_ids(self.sources_dir))
        for meta in self.store.all_source_meta():
            if meta["source_id"] not in ids:
                self.store.delete_source(meta["source_id"])

        updated: list[str] = []
        for source_id in sorted(ids):
            path = self.sources_dir / source_id
            stat = path.stat()
            meta = self.store.get_source_meta(source_id)
            if (
                meta is not None
                and meta["mtime_ns"] == stat.st_mtime_ns
                and meta["size_bytes"] == stat.st_size
                and self.store.all_chunks(source_id)
            ):
                continue

            fingerprint = f"{stat.st_mtime_ns}:{stat.st_size}"
            text = load_source(source_id, self.sources_dir)
            chunks = make_chunks(text, source_id=source_id, fingerprint=fingerprint)
            vectors = self.embedder.embed_many([c["text"] for c in chunks])
            for chunk, vector in zip(chunks, vectors):
                chunk["vector"] = vector

            self.store.upsert_source_meta(source_id, stat.st_size, stat.st_mtime_ns)
            self.store.replace_chunks(source_id, chunks)
            updated.append(source_id)
        return updated

    def latest_source_id(self) -> str | None:
        """Возвращает последний по времени source_id (mtime_ns, затем added_at)."""
        manifest = list_sources(self.sources_dir)["sources"]
        if not manifest:
            return None
        meta_by_id = {m["source_id"]: m for m in self.store.all_source_meta()}
        ranked = sorted(
            manifest,
            key=lambda item: (
                item["mtime_ns"],
                meta_by_id.get(item["source_id"], {}).get("added_at", ""),
                item["source_id"],
            ),
        )
        return ranked[-1]["source_id"]

    def statement_candidates(
        self, source_id: str, *, context_dir: Path | None = None
    ) -> list[dict[str, Any]]:
        """Извлекает дословно подтверждённые реплики источника с атрибуцией."""
        text = load_source(source_id, self.sources_dir)
        stakeholders = load_stakeholders(context_dir or self.context_dir)
        candidates: list[dict[str, Any]] = []
        for item in extract_statements(text):
            result = verify_exact_quote(source_id, item["quote"], self.sources_dir)
            if result.get("status") != "OK":
                continue
            if (result["char_start"], result["char_end"]) != (
                item["char_start"],
                item["char_end"],
            ):
                continue
            candidates.append(
                {
                    "source_id": source_id,
                    "char_start": result["char_start"],
                    "char_end": result["char_end"],
                    "quote": item["quote"],
                    "attributed_to": item["attributed_to"],
                    "owned_by": infer_owner(item["quote"], stakeholders),
                    "timestamp": item["timestamp"],
                    "verification": "OK",
                }
            )
        return candidates
