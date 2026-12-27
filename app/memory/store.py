"""Персистентное хранилище гибридного индекса и графа памяти (SQLite).

Один файл SQLite совмещает:
- source_meta — отпечатки файлов-источников (mtime_ns + size) и дата добавления;
- chunks + chunks_fts — чанки с глобальными смещениями и лексический индекс FTS5;
- nodes / edges — граф подтверждённых требований, цитат, стейкхолдеров и конфликтов.

Ни чанки, ни рёбра графа не являются доказательством требования:
факт подтверждается только verify_exact_quote() по оригинальному файлу.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from app.artifacts import utc_now

DEFAULT_DB = Path(os.getenv("MEMORY_DB", "./out/memory.sqlite"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_meta (
    source_id TEXT PRIMARY KEY,
    size_bytes INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    added_at TEXT NOT NULL,
    indexed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    char_start INTEGER NOT NULL,
    char_end INTEGER NOT NULL,
    text TEXT NOT NULL,
    vector TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    FOREIGN KEY (source_id) REFERENCES source_meta(source_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source_id);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    chunk_id UNINDEXED,
    source_id UNINDEXED,
    text,
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS nodes (
    node_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_nodes_kind ON nodes(kind);

CREATE TABLE IF NOT EXISTS edges (
    edge_id TEXT PRIMARY KEY,
    src TEXT NOT NULL,
    rel TEXT NOT NULL,
    dst TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src, rel);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst, rel);
CREATE INDEX IF NOT EXISTS idx_edges_rel ON edges(rel);
"""


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _fts_query(text: str) -> str:
    """Безопасный FTS5-запрос OR по токенам (без синтаксических инъекций)."""
    tokens: list[str] = []
    for word in text.split():
        clean = "".join(ch.lower() if ch.isalnum() else " " for ch in word).strip()
        if len(clean) >= 2:
            tokens.append('"' + clean.replace('"', '""') + '"')
    return " OR ".join(dict.fromkeys(tokens))


class MemoryStore:
    """Хранилище векторного/лексического индекса и графа в SQLite."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path or os.getenv("MEMORY_DB", str(DEFAULT_DB)))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._connect().executescript(SCHEMA).close()
        self._drop_legacy_chunks()

    def _drop_legacy_chunks(self) -> None:
        """Удаляет производные чанки старого формата chunk_id без source_id."""
        with self._connect() as conn:
            rows = conn.execute("SELECT chunk_id, source_id FROM chunks").fetchall()
            if not rows:
                return
            legacy = any(
                not str(row["chunk_id"]).startswith(f"{row['source_id']}:")
                for row in rows
            )
            if not legacy:
                return
            # Чанки и FTS — производные данные: следующий sync() переиндексирует источники.
            conn.execute("DELETE FROM chunks_fts")
            conn.execute("DELETE FROM chunks")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    # ------------------------------------------------------------------
    # Метаданные источников
    # ------------------------------------------------------------------

    def get_source_meta(self, source_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM source_meta WHERE source_id = ?", (source_id,)
            ).fetchone()
        return dict(row) if row else None

    def all_source_meta(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM source_meta ORDER BY source_id").fetchall()
        return [dict(row) for row in rows]

    def upsert_source_meta(
        self, source_id: str, size_bytes: int, mtime_ns: int
    ) -> dict[str, Any]:
        now = utc_now()
        meta = {
            "size_bytes": size_bytes,
            "mtime_ns": mtime_ns,
            "added_at": now,
            "indexed_at": now,
        }
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT added_at FROM source_meta WHERE source_id = ?", (source_id,)
            ).fetchone()
            if existing:
                meta["added_at"] = existing["added_at"]
            conn.execute(
                """
                INSERT INTO source_meta (source_id, size_bytes, mtime_ns, added_at, indexed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    size_bytes = excluded.size_bytes,
                    mtime_ns = excluded.mtime_ns,
                    indexed_at = excluded.indexed_at
                """,
                (source_id, meta["size_bytes"], meta["mtime_ns"], meta["added_at"], meta["indexed_at"]),
            )
        return {"source_id": source_id, **meta}

    def delete_source(self, source_id: str) -> None:
        """Удаляет индекс источника; графовая история при этом сохраняется."""
        with self._connect() as conn:
            conn.execute("DELETE FROM chunks_fts WHERE source_id = ?", (source_id,))
            conn.execute("DELETE FROM chunks WHERE source_id = ?", (source_id,))
            conn.execute("DELETE FROM source_meta WHERE source_id = ?", (source_id,))
            conn.execute("DELETE FROM nodes WHERE kind = 'Source' AND node_id = ?", (f"source:{source_id}",))

    def clear_graph(self) -> dict[str, int]:
        """Удаляет узлы и рёбра графа: требования, конфликты и решения.

        Схема БД, source_meta, чанки/FTS и файлы sources/ не затрагиваются.
        """
        with self._connect() as conn:
            edges = conn.execute("DELETE FROM edges").rowcount
            nodes = conn.execute("DELETE FROM nodes").rowcount
        return {"nodes": int(nodes), "edges": int(edges)}

    # ------------------------------------------------------------------
    # Чанки и поиск
    # ------------------------------------------------------------------

    def replace_chunks(self, source_id: str, chunks: list[dict[str, Any]]) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM chunks_fts WHERE source_id = ?", (source_id,))
            conn.execute("DELETE FROM chunks WHERE source_id = ?", (source_id,))
            for chunk in chunks:
                conn.execute(
                    """
                    INSERT INTO chunks (chunk_id, source_id, char_start, char_end, text, vector, fingerprint)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chunk["chunk_id"],
                        source_id,
                        chunk["char_start"],
                        chunk["char_end"],
                        chunk["text"],
                        _dumps(chunk["vector"]),
                        chunk["fingerprint"],
                    ),
                )
                conn.execute(
                    "INSERT INTO chunks_fts (chunk_id, source_id, text) VALUES (?, ?, ?)",
                    (chunk["chunk_id"], source_id, chunk["text"]),
                )

    def all_chunks(self, source_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if source_id:
                rows = conn.execute(
                    "SELECT * FROM chunks WHERE source_id = ? ORDER BY char_start", (source_id,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM chunks ORDER BY source_id, char_start").fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["vector"] = json.loads(item["vector"])
            result.append(item)
        return result

    def search_lexical(self, query: str, top_k: int = 10) -> list[tuple[str, float]]:
        """BM25-поиск по FTS5; возвращает [(chunk_id, -bm25)]."""
        fts = _fts_query(query)
        if not fts:
            return []
        with self._connect() as conn:
            try:
                rows = conn.execute(
                    "SELECT chunk_id, bm25(chunks_fts) AS score FROM chunks_fts "
                    "WHERE chunks_fts MATCH ? ORDER BY score LIMIT ?",
                    (fts, top_k),
                ).fetchall()
            except sqlite3.OperationalError:
                return []
        # bm25 в SQLite тем меньше, тем лучше; инвертируем для единой шкалы рангов.
        return [(row["chunk_id"], -float(row["score"])) for row in rows]

    def chunk_count(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])

    # ------------------------------------------------------------------
    # Граф: узлы и рёбра
    # ------------------------------------------------------------------

    def upsert_node(self, node_id: str, kind: str, payload: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO nodes (node_id, kind, payload) VALUES (?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET kind = excluded.kind, payload = excluded.payload
                """,
                (node_id, kind, _dumps(payload)),
            )

    def get_node(self, node_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
        if not row:
            return None
        return {**json.loads(row["payload"]), "node_id": row["node_id"], "kind": row["kind"]}

    def nodes_by_kind(self, kind: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM nodes WHERE kind = ? ORDER BY node_id", (kind,)).fetchall()
        return [
            {**json.loads(row["payload"]), "node_id": row["node_id"], "kind": row["kind"]}
            for row in rows
        ]

    def add_edge(
        self, src: str, rel: str, dst: str, payload: dict[str, Any] | None = None
    ) -> str:
        edge_id = f"{src}|{rel}|{dst}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO edges (edge_id, src, rel, dst, payload) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(edge_id) DO UPDATE SET payload = excluded.payload
                """,
                (edge_id, src, rel, dst, _dumps(payload or {})),
            )
        return edge_id

    def edges(
        self,
        *,
        rel: str | None = None,
        src: str | None = None,
        dst: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if rel is not None:
            clauses.append("rel = ?")
            params.append(rel)
        if src is not None:
            clauses.append("src = ?")
            params.append(src)
        if dst is not None:
            clauses.append("dst = ?")
            params.append(dst)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM edges{where} ORDER BY edge_id", params
            ).fetchall()
        return [
            {
                "edge_id": row["edge_id"],
                "src": row["src"],
                "rel": row["rel"],
                "dst": row["dst"],
                **json.loads(row["payload"]),
            }
            for row in rows
        ]

    def node_count(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])

    def edge_count(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0])


def rrf_merge(
    lexical: Iterable[tuple[str, float]],
    vector: Iterable[tuple[str, float]],
    *,
    k: int = 60,
    top_k: int = 10,
) -> list[tuple[str, float]]:
    """Reciprocal Rank Fusion: объединяет ранги лексического и векторного поиска."""
    scores: dict[str, float] = {}
    for ranked in (lexical, vector):
        for rank, (chunk_id, _score) in enumerate(ranked, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))[:top_k]
