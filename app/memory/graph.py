"""Графовая память подтверждённых требований, цитат и противоречий.

Инвариант доверия: узел Quote и Requirement создаётся ТОЛЬКО после
verify_exact_quote() == OK по исходному файлу. Рёбра графа не дают права
выводить новые требования без повторной дословной проверки.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from app.agent_core import verify_exact_quote
from app.memory.attribution import WORD_RE
from app.context import CONTEXT_DIR, SOURCES_DIR, load_context_file
from app.memory.attribution import infer_owner, load_stakeholders
from app.memory.store import MemoryStore


def _quote_id(source_id: str, char_start: int, char_end: int) -> str:
    return f"quote:{source_id}:{char_start}:{char_end}"


def _requirement_id(source_id: str, char_start: int, char_end: int) -> str:
    return f"req:{source_id}:{char_start}:{char_end}"


def _conflict_id(new: dict[str, Any], old: dict[str, Any]) -> str:
    key = "|".join(
        [
            new["source_id"],
            str(new["char_start"]),
            str(new["char_end"]),
            old["source_id"],
            str(old["char_start"]),
            str(old["char_end"]),
        ]
    )
    return "conflict:" + hashlib.blake2b(key.encode("utf-8"), digest_size=8).hexdigest()


def _glossary_terms(context_dir: Path | None = None) -> list[str]:
    text = load_context_file("glossary.md", context_dir) or ""
    terms: list[str] = []
    for line in text.splitlines():
        if line.startswith("- **"):
            term = line.split("**", 2)[1].strip()
            if term:
                terms.append(term)
    return terms


class GraphMemory:
    """Типизированный граф поверх SQLite-хранилища."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        sources_dir: Path | None = None,
        context_dir: Path | None = None,
    ) -> None:
        self.store = store
        self.sources_dir = Path(sources_dir or SOURCES_DIR)
        self.context_dir = Path(context_dir or CONTEXT_DIR)

    # ------------------------------------------------------------------
    # Запись подтверждённых сущностей
    # ------------------------------------------------------------------

    def commit_quote(self, quote: dict[str, Any]) -> dict[str, Any] | None:
        """Создаёт узел Quote(OK) и связи с Source/Stakeholder; при ошибке — None."""
        source_id = str(quote.get("source_id", ""))
        text = str(quote.get("quote", ""))
        result = verify_exact_quote(source_id, text, self.sources_dir)
        if result.get("status") != "OK":
            return None

        char_start, char_end = result["char_start"], result["char_end"]
        qid = _quote_id(source_id, char_start, char_end)
        payload = {
            "source_id": source_id,
            "char_start": char_start,
            "char_end": char_end,
            "quote": text,
            "attributed_to": quote.get("attributed_to"),
            "owned_by": quote.get("owned_by"),
            "verification": "OK",
        }
        self.store.upsert_node(f"source:{source_id}", "Source", {"source_id": source_id})
        self.store.upsert_node(qid, "Quote", payload)
        self.store.add_edge(qid, "derived_from", f"source:{source_id}")

        speaker = quote.get("attributed_to")
        if speaker:
            sid = f"stakeholder:{speaker}"
            self.store.upsert_node(sid, "Stakeholder", {"name": speaker})
            self.store.add_edge(qid, "attributed_to", sid)

        words = {w.lower() for w in WORD_RE.findall(text.lower())}
        for term in _glossary_terms(self.context_dir):
            for part in re.split(r"[/(]", term):
                for term_word in WORD_RE.findall(part.lower()):
                    if len(term_word) >= 3 and any(
                        w.startswith(term_word[:4]) or term_word.startswith(w[:4])
                        for w in words
                    ):
                        tid = f"term:{term}"
                        self.store.upsert_node(
                            tid, "Term", {"term": term, "source": "context/glossary.md"}
                        )
                        self.store.add_edge(qid, "mentions_term", tid)
                        break
        return payload

    def commit_requirement(self, requirement: dict[str, Any]) -> dict[str, Any] | None:
        """Фиксирует подтверждённое требование; источником факта остаётся verify_exact_quote."""
        trace = requirement.get("traceability", requirement)
        source_id = trace.get("source_id", "")
        quote = trace.get("quote", "")
        committed = self.commit_quote(
            {
                "source_id": source_id,
                "quote": quote,
                "attributed_to": requirement.get("attributed_to"),
                "owned_by": requirement.get("owned_by"),
            }
        )
        if committed is None:
            return None

        qid = _quote_id(source_id, committed["char_start"], committed["char_end"])
        rid = _requirement_id(source_id, committed["char_start"], committed["char_end"])
        stakeholders = load_stakeholders(self.context_dir)
        owner = requirement.get("owned_by") or infer_owner(quote, stakeholders)
        payload = {
            "req_id": requirement.get("id", rid),
            "title": requirement.get("title", "Требование"),
            "status": requirement.get("status", "confirmed"),
            "priority": requirement.get("priority", "Must"),
            "owned_by": owner,
            "source_id": source_id,
            "char_start": committed["char_start"],
            "char_end": committed["char_end"],
            "quote": quote,
            "verification": "OK",
        }
        self.store.upsert_node(rid, "Requirement", payload)
        self.store.add_edge(rid, "derived_from", qid)
        if owner:
            oid = f"stakeholder:{owner}"
            self.store.upsert_node(oid, "Stakeholder", {"name": owner})
            self.store.add_edge(rid, "owned_by", oid)
        return payload

    def confirmed_quotes(self) -> list[dict[str, Any]]:
        """Возвращает подтверждённые цитаты графа с ПОВТОРНОЙ проверкой по источнику."""
        result: list[dict[str, Any]] = []
        for node in self.store.nodes_by_kind("Quote"):
            verified = verify_exact_quote(
                node["source_id"], node["quote"], self.sources_dir
            )
            if verified.get("status") != "OK":
                continue  # источник изменился/удалён — старый узел не доказательство
            item = dict(node)
            item["char_start"] = verified["char_start"]
            item["char_end"] = verified["char_end"]
            item["verification"] = "OK"
            reqs = self.store.edges(rel="derived_from", dst=node["node_id"])
            item["requirement_id"] = reqs[0]["src"] if reqs else None
            result.append(item)
        return result

    # ------------------------------------------------------------------
    # Конфликты и решения
    # ------------------------------------------------------------------

    def record_conflict(
        self,
        new: dict[str, Any],
        old: dict[str, Any],
        *,
        reason: str,
        kind: str = "contradiction",
        score: float | None = None,
    ) -> dict[str, Any]:
        """Создаёт/обновляет узел Conflict и рёбра links/conflicts_with."""
        cid = _conflict_id(new, old)
        resolved = any(
            e["dst"] == cid for e in self.store.edges(rel="resolves")
        )
        payload = {
            "conflict_id": cid,
            "conflict_kind": kind,
            "reason": reason,
            "score": score,
            "status": "resolved" if resolved else "open",
            "new_quote_id": _quote_id(new["source_id"], new["char_start"], new["char_end"]),
            "old_quote_id": _quote_id(old["source_id"], old["char_start"], old["char_end"]),
        }
        self.store.upsert_node(cid, "Conflict", payload)
        self.store.add_edge(cid, "links", payload["new_quote_id"])
        self.store.add_edge(cid, "links", payload["old_quote_id"])

        new_req = self.store.get_node(
            _requirement_id(new["source_id"], new["char_start"], new["char_end"])
        )
        old_req = self.store.get_node(
            _requirement_id(old["source_id"], old["char_start"], old["char_end"])
        )
        if new_req and old_req and new_req["node_id"] != old_req["node_id"]:
            self.store.add_edge(new_req["node_id"], "conflicts_with", old_req["node_id"], {"reason": reason})
        return payload

    def record_decision(
        self,
        conflict: dict[str, Any],
        *,
        description: str,
        chosen: dict[str, Any] | None = None,
        rejected: dict[str, Any] | None = None,
        decided_by: str | None = None,
    ) -> dict[str, Any]:
        """Фиксирует решение по конфликту и ребро supersedes выбранного требования."""
        cid = conflict["conflict_id"]
        did = f"decision:{cid}"
        payload = {
            "decision_id": did,
            "conflict_id": cid,
            "description": description,
            "decided_by": decided_by,
        }
        self.store.upsert_node(did, "Decision", payload)
        self.store.add_edge(did, "resolves", cid)
        if decided_by:
            sid = f"stakeholder:{decided_by}"
            self.store.upsert_node(sid, "Stakeholder", {"name": decided_by})
            self.store.add_edge(did, "approved_by", sid)
        if chosen and rejected:
            chosen_req = _requirement_id(chosen["source_id"], chosen["char_start"], chosen["char_end"])
            rejected_req = _requirement_id(rejected["source_id"], rejected["char_start"], rejected["char_end"])
            if self.store.get_node(chosen_req) and self.store.get_node(rejected_req):
                self.store.add_edge(chosen_req, "supersedes", rejected_req, {"decision_id": did})
        self.store.upsert_node(cid, "Conflict", {**conflict, "status": "resolved"})
        return payload

    def conflicts(self, *, only_open: bool = False) -> list[dict[str, Any]]:
        items = self.store.nodes_by_kind("Conflict")
        return [item for item in items if not only_open or item.get("status") == "open"]

    def neighbors(
        self, node_id: str, *, rel: str | None = None, direction: str = "out"
    ) -> list[dict[str, Any]]:
        """Одношаговый обход графа (direction: 'out', 'in', 'both')."""
        found: list[dict[str, Any]] = []
        if direction in {"out", "both"}:
            for edge in self.store.edges(src=node_id, rel=rel):
                node = self.store.get_node(edge["dst"])
                if node:
                    found.append({"edge": edge, "node": node})
        if direction in {"in", "both"}:
            for edge in self.store.edges(dst=node_id, rel=rel):
                node = self.store.get_node(edge["src"])
                if node:
                    found.append({"edge": edge, "node": node})
        return found
