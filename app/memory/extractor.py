"""Детерминированное извлечение требований из одного источника без LLM.

Каждое требование строится исключительно из дословной реплики, прошедшей
verify_exact_quote() по оригинальному файлу. Автор реплики и ответственный
берутся из транскрипта и context/stakeholders.md; отсутствующие сведения
остаются пустыми, а не додумываются.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.agent_core import verify_exact_quote
from app.artifacts import utc_now
from app.context import CONTEXT_DIR, SOURCES_DIR, load_source
from app.memory.attribution import (
    draft_formulation,
    extract_statements,
    infer_owner,
    load_stakeholders,
    looks_like_discussion,
)
from app.memory.graph import GraphMemory
from app.requirements_doc import normalize_requirement


def extract_requirements(
    source_id: str,
    *,
    sources_dir: Path | None = None,
    context_dir: Path | None = None,
    graph: GraphMemory | None = None,
) -> dict[str, Any]:
    """Извлекает подтверждённые требования из источника и фиксирует их в графе."""
    src_dir = Path(sources_dir or SOURCES_DIR)
    ctx_dir = Path(context_dir or CONTEXT_DIR)
    text = load_source(source_id, src_dir)
    stakeholders = load_stakeholders(ctx_dir)
    requirements: list[dict[str, Any]] = []
    extracted_at = utc_now()

    for statement in extract_statements(text):
        verified = verify_exact_quote(source_id, statement["quote"], src_dir)
        if verified.get("status") != "OK":
            continue
        if (verified["char_start"], verified["char_end"]) != (
            statement["char_start"],
            statement["char_end"],
        ):
            continue

        quote = statement["quote"]
        if looks_like_discussion(quote):
            continue
        title, formulated = draft_formulation(quote)
        raw = {
            "id": f"REQ-{len(requirements) + 1:03d}",
            "title": title,
            "statement": formulated,
            "type": "functional",
            "domain": "other",
            "nfr_category": None,
            "constraint_kind": None,
            "derivation": "explicit",
            "confidence": None,
            "rationale": (
                "Детерминированное извлечение: черновая формулировка по дословной "
                "реплике источника; требуется проверка"
            ),
            "user_story": {"role": "", "goal": "", "value": ""},
            "acceptance_criteria": {"given": "", "when": "", "then": ""},
            "traceability": {
                "source_id": source_id,
                "char_start": verified["char_start"],
                "char_end": verified["char_end"],
                "quote": quote,
                "verification": "OK",
            },
            "priority": "Must",
            "status": "needs_review",
            "warnings": ["deterministic_draft"],
            "attributed_to": statement["attributed_to"],
            "owned_by": infer_owner(quote, stakeholders),
            "open_questions": [],
            "extraction": {
                "engine": "deterministic",
                "model": None,
                "extracted_at": extracted_at,
                "request_id": None,
            },
        }
        requirement = normalize_requirement(raw)
        if graph is not None:
            committed = graph.commit_requirement(requirement)
            if committed:
                requirement = normalize_requirement(committed)
        requirements.append(requirement)

    return {
        "source_id": source_id,
        "total_chars": len(text),
        "requirements": requirements,
    }
