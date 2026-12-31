"""Графовая память подтверждённых требований, цитат и противоречий.

Инвариант доверия: узел Quote и Requirement создаётся ТОЛЬКО после
verify_exact_quote() == OK по исходному файлу. Рёбра графа не дают права
выводить новые требования без повторной дословной проверки.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from pathlib import Path
from typing import Any

from app.agent_core import verify_exact_quote
from app.artifacts import utc_now
from app.memory.attribution import WORD_RE
from app.context import CONTEXT_DIR, SOURCES_DIR, load_context_file
from app.memory.attribution import infer_owner, load_stakeholders
from app.memory.store import MemoryStore


def _quote_key(text: Any) -> str:
    """Ключ сопоставления цитат при повторном извлечении и дедупликации."""
    return " ".join(str(text or "").split()).lower()


def _unverified_requirement_id(source_id: str, quote: str, statement: str) -> str:
    key = f"{source_id}|{_quote_key(quote) or _quote_key(statement)}"
    digest = hashlib.blake2b(key.encode("utf-8"), digest_size=8).hexdigest()
    return f"req:{source_id}:unverified:{digest}"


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

    def _requirement_from_node(self, node: dict[str, Any]) -> dict[str, Any]:
        """Преобразует узел графа в контракт требования/кандидата для API и артефактов."""
        data = dict(node)
        data["id"] = node.get("req_id") or node.get("node_id") or ""
        data["node_id"] = node.get("node_id")
        data["traceability"] = {
            "source_id": node.get("source_id", ""),
            "char_start": node.get("char_start"),
            "char_end": node.get("char_end"),
            "quote": node.get("quote", ""),
            "verification": node.get("verification", "OK"),
        }
        return data

    def _find_existing_requirement(
        self, source_id: str, quote: str, node_id: str
    ) -> dict[str, Any] | None:
        exact = self.store.get_node(node_id)
        if exact and exact.get("kind") == "Requirement":
            return exact
        key = _quote_key(quote)
        if not key:
            return None
        for node in self.store.nodes_by_kind("Requirement"):
            if node.get("source_id") == source_id and _quote_key(node.get("quote")) == key:
                return node
        return None

    def _store_requirement(
        self, candidate: dict[str, Any], *, allow_unverified: bool
    ) -> dict[str, Any] | None:
        """Сохраняет требование/кандидата в граф с сохранением решений человека."""
        trace = candidate.get("traceability")
        if not isinstance(trace, dict):
            trace = {}
        source_id = str(trace.get("source_id", candidate.get("source_id", "")) or "")
        quote = str(trace.get("quote", candidate.get("quote", "")) or "").strip()
        title = str(candidate.get("title") or quote or "Требование").strip()
        statement = str(candidate.get("statement") or title).strip()
        warnings = [str(item) for item in (candidate.get("warnings") or [])]
        verification_result = (
            verify_exact_quote(source_id, quote, self.sources_dir)
            if source_id and quote
            else {"status": "ERROR", "error_class": "validation"}
        )
        quote_ok = verification_result.get("status") == "OK"
        if not quote_ok and not allow_unverified:
            return None

        if quote_ok:
            char_start = int(verification_result["char_start"])
            char_end = int(verification_result["char_end"])
            verification = "OK"
            rid = _requirement_id(source_id, char_start, char_end)
        else:
            verification = str(
                verification_result.get("error_class")
                or verification_result.get("status")
                or "ERROR"
            )
            char_start = trace.get("char_start", candidate.get("char_start"))
            char_end = trace.get("char_end", candidate.get("char_end"))
            if not isinstance(char_start, int):
                char_start = None
            if not isinstance(char_end, int):
                char_end = None
            rid = _unverified_requirement_id(source_id, quote, statement)
            if not any(item.startswith("quote_verification") for item in warnings):
                warnings.append(f"quote_verification:{verification}")

        status = str(candidate.get("status") or ("verified" if quote_ok else "needs_review"))
        if not quote_ok:
            status = "needs_review"
        elif any(
            item.startswith(
                (
                    "unknown_",
                    "empty_statement",
                    "weak_formulation",
                    "title_copied_from_quote",
                    "statement_copied_from_quote",
                    "deterministic_draft",
                )
            )
            for item in warnings
        ) and status != "rejected":
            status = "needs_review"

        existing = self._find_existing_requirement(source_id, quote, rid)
        if existing:
            rid = str(existing["node_id"])
            req_id = str(existing.get("req_id") or candidate.get("id") or rid)
            existing_status = str(existing.get("status") or "")
            preserve_fields = bool(existing.get("edited")) or (
                quote_ok and existing_status in {"approved", "rejected"}
            )
            if preserve_fields and quote_ok:
                for field in (
                    "title",
                    "statement",
                    "type",
                    "domain",
                    "nfr_category",
                    "constraint_kind",
                    "derivation",
                    "confidence",
                    "rationale",
                    "user_story",
                    "acceptance_criteria",
                    "priority",
                    "attributed_to",
                    "owned_by",
                    "extraction",
                ):
                    if field in existing:
                        candidate = {**candidate, field: existing.get(field)}
                title = str(candidate.get("title") or title)
                statement = str(candidate.get("statement") or statement)
                warnings = [str(item) for item in (existing.get("warnings") or [])]
                if existing_status in {"approved", "rejected"}:
                    status = existing_status
                    review = dict(existing.get("review") or {})
                else:
                    status = "verified"
                    review = dict(existing.get("review") or {})
            else:
                review = dict(candidate.get("review") or {})
            edited = bool(existing.get("edited")) if preserve_fields else bool(candidate.get("edited", False))
        else:
            req_id = str(candidate.get("id") or rid)
            review = dict(candidate.get("review") or {})
            edited = bool(candidate.get("edited", False))

        review_payload = {
            "decided_by": review.get("decided_by"),
            "decided_at": review.get("decided_at"),
            "reason": review.get("reason"),
        }
        stakeholders = load_stakeholders(self.context_dir)
        owner = candidate.get("owned_by") or (infer_owner(quote, stakeholders) if quote else None)
        extraction = candidate.get("extraction")
        if not isinstance(extraction, dict):
            extraction = {}
        payload = {
            "req_id": req_id,
            "title": title,
            "statement": statement,
            "type": str(candidate.get("type") or "functional"),
            "domain": candidate.get("domain"),
            "nfr_category": candidate.get("nfr_category"),
            "constraint_kind": candidate.get("constraint_kind"),
            "derivation": (
                "implicit" if candidate.get("derivation") == "implicit" else "explicit"
            ),
            "confidence": candidate.get("confidence"),
            "rationale": str(candidate.get("rationale") or ""),
            "user_story": candidate.get("user_story") or {},
            "acceptance_criteria": candidate.get("acceptance_criteria") or {},
            "priority": str(candidate.get("priority") or "Must"),
            "status": status,
            "review": review_payload,
            "edited": edited,
            "warnings": warnings,
            "extraction": extraction,
            "attributed_to": candidate.get("attributed_to"),
            "owned_by": owner,
            "conflicts_with": list(candidate.get("conflicts_with") or []),
            "open_questions": list(candidate.get("open_questions") or []),
            "source_id": source_id,
            "char_start": char_start,
            "char_end": char_end,
            "quote": quote,
            "verification": verification,
        }
        self.store.upsert_node(rid, "Requirement", payload)

        if quote_ok:
            committed = self.commit_quote(
                {
                    "source_id": source_id,
                    "quote": quote,
                    "attributed_to": candidate.get("attributed_to"),
                    "owned_by": owner,
                }
            )
            if committed is not None:
                qid = _quote_id(source_id, committed["char_start"], committed["char_end"])
                self.store.add_edge(rid, "derived_from", qid)
        if owner:
            oid = f"stakeholder:{owner}"
            self.store.upsert_node(oid, "Stakeholder", {"name": owner})
            self.store.add_edge(rid, "owned_by", oid)
        stored = self.store.get_node(rid)
        return self._requirement_from_node(stored) if stored else payload

    def commit_requirement(self, requirement: dict[str, Any]) -> dict[str, Any] | None:
        """Фиксирует подтверждённое требование; источником факта остаётся verify_exact_quote."""
        return self._store_requirement(requirement, allow_unverified=False)

    def commit_candidate(self, candidate: dict[str, Any]) -> dict[str, Any] | None:
        """Сохраняет кандидата: verified с Quote, иначе needs_review без Quote/derived_from."""
        return self._store_requirement(candidate, allow_unverified=True)

    def requirements(self) -> list[dict[str, Any]]:
        """Возвращает все требования/кандидатов графа со всеми статусами."""
        items = [self._requirement_from_node(node) for node in self.store.nodes_by_kind("Requirement")]
        items.sort(
            key=lambda item: (
                str(item.get("source_id") or ""),
                int(item.get("char_start") or 0),
                str(item.get("id") or ""),
            )
        )
        return items

    def find_requirement(self, identifier: str) -> dict[str, Any] | None:
        """Находит требование по node_id или отображаемому id (REQ-...)."""
        for node in self.store.nodes_by_kind("Requirement"):
            if node.get("node_id") == identifier:
                return node
        for node in self.store.nodes_by_kind("Requirement"):
            if str(node.get("req_id") or "") == identifier:
                return node
        return None

    def get_requirement(self, identifier: str) -> dict[str, Any] | None:
        node = self.find_requirement(identifier)
        return self._requirement_from_node(node) if node else None

    def requirement_decisions(self, identifier: str) -> list[dict[str, Any]]:
        """Журнал решений по требованию (узлы Decision)."""
        node = self.find_requirement(identifier)
        if node is None:
            return []
        result: list[dict[str, Any]] = []
        for edge in self.store.edges(rel="decides", dst=node["node_id"]):
            decision = self.store.get_node(edge["src"])
            if decision:
                result.append(decision)
        result.sort(key=lambda item: str(item.get("decided_at") or ""))
        return result

    def _record_requirement_decision(
        self,
        node_id: str,
        req_id: str,
        action: str,
        description: str,
        *,
        decided_by: str | None = "user",
        changes: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        decided_at = utc_now()
        did = f"decision:req:{uuid.uuid4().hex}"
        payload = {
            "decision_id": did,
            "requirement_id": req_id,
            "node_id": node_id,
            "action": action,
            "description": description,
            "changes": changes or {},
            "reason": reason,
            "decided_by": decided_by,
            "decided_at": decided_at,
        }
        self.store.upsert_node(did, "Decision", payload)
        self.store.add_edge(did, "decides", node_id)
        if decided_by:
            sid = f"stakeholder:{decided_by}"
            self.store.upsert_node(sid, "Stakeholder", {"name": decided_by})
            self.store.add_edge(did, "approved_by", sid)
        return payload

    def update_requirement(
        self,
        identifier: str,
        updates: dict[str, Any],
        *,
        decided_by: str | None = "user",
    ) -> dict[str, Any] | None:
        """Редактирует формулировку/классификацию; цитата и источник неизменяемы."""
        node = self.find_requirement(identifier)
        if node is None:
            return None
        if node.get("status") == "rejected":
            raise ValueError("Отклонённое требование нельзя редактировать")
        allowed = {
            "title",
            "statement",
            "type",
            "domain",
            "nfr_category",
            "constraint_kind",
        }
        changes: dict[str, Any] = {}
        updated = dict(node)
        for key, value in updates.items():
            if key not in allowed:
                raise ValueError(f"Поле {key} недоступно для редактирования")
            if updated.get(key) != value:
                changes[key] = {"old": node.get(key), "new": value}
                updated[key] = value
        if not changes:
            return self._requirement_from_node(node)

        verification = str(node.get("verification") or "ERROR")
        changed_fields = set(changes)
        classification_prefixes = (
            "unknown_type:",
            "unknown_domain:",
            "unknown_nfr_category:",
            "unknown_constraint_kind:",
        )
        formulation_prefixes = (
            "deterministic_draft",
            "title_copied_from_quote",
            "statement_copied_from_quote",
            "weak_formulation",
            "empty_statement",
        )
        removable: tuple[str, ...] = ()
        if changed_fields & {"type", "domain", "nfr_category", "constraint_kind"}:
            removable += classification_prefixes
        if changed_fields & {"title", "statement"}:
            removable += formulation_prefixes
        warnings = [
            item
            for item in (node.get("warnings") or [])
            if not (removable and str(item).startswith(removable))
        ]
        quote_ok = verification == "OK"
        status = "verified" if quote_ok and not warnings else "needs_review"
        updated["warnings"] = warnings
        updated["status"] = status
        updated["edited"] = True
        updated["review"] = {"decided_by": None, "decided_at": None, "reason": None}
        self.store.upsert_node(node["node_id"], "Requirement", {
            key: value for key, value in updated.items() if key not in {"node_id", "kind"}
        })
        self._record_requirement_decision(
            node["node_id"],
            str(node.get("req_id") or node["node_id"]),
            "edit",
            "Изменены формулировка/классификация требования",
            decided_by=decided_by,
            changes=changes,
        )
        stored = self.store.get_node(node["node_id"])
        return self._requirement_from_node(stored) if stored else None

    def decide_requirement(
        self,
        identifier: str,
        action: str,
        *,
        decided_by: str | None = "user",
        reason: str | None = None,
    ) -> dict[str, Any] | None:
        """Утверждает/отклоняет требование; решения идемпотентны и обратимы."""
        node = self.find_requirement(identifier)
        if node is None:
            return None
        if action not in {"approve", "reject"}:
            raise ValueError("Неизвестное действие")
        target = "approved" if action == "approve" else "rejected"
        current = str(node.get("status") or "")
        if current == target:
            return self._requirement_from_node(node)
        if current == "needs_review":
            raise PermissionError(
                "Кандидат в статусе needs_review нельзя утвердить или отклонить до подтверждения цитаты"
            )
        verification = verify_exact_quote(
            str(node.get("source_id") or ""), str(node.get("quote") or ""), self.sources_dir
        )
        if verification.get("status") != "OK":
            raise PermissionError("Цитата не подтверждена verify_exact_quote")
        decided_at = utc_now()
        updated = dict(node)
        updated["status"] = target
        updated["review"] = {
            "decided_by": decided_by,
            "decided_at": decided_at,
            "reason": reason,
        }
        self.store.upsert_node(node["node_id"], "Requirement", {
            key: value for key, value in updated.items() if key not in {"node_id", "kind"}
        })
        self._record_requirement_decision(
            node["node_id"],
            str(node.get("req_id") or node["node_id"]),
            action,
            "Требование утверждено" if action == "approve" else "Требование отклонено",
            decided_by=decided_by,
            reason=reason,
        )
        stored = self.store.get_node(node["node_id"])
        return self._requirement_from_node(stored) if stored else None

    def approve_all_verified(
        self, *, decided_by: str | None = "user", reason: str | None = None
    ) -> dict[str, Any]:
        """Массово утверждает все verified-требования (идемпотентно)."""
        approved: list[str] = []
        skipped: list[dict[str, Any]] = []
        for node in self.store.nodes_by_kind("Requirement"):
            req_id = str(node.get("req_id") or node["node_id"])
            status = str(node.get("status") or "")
            if status == "approved":
                continue
            if status != "verified":
                skipped.append({"id": req_id, "reason": status or "unknown"})
                continue
            try:
                self.decide_requirement(
                    node["node_id"], "approve", decided_by=decided_by, reason=reason
                )
            except (PermissionError, ValueError) as exc:
                skipped.append({"id": req_id, "reason": str(exc)})
                continue
            approved.append(req_id)
        return {"approved": approved, "skipped": skipped}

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
