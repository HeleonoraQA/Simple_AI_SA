"""Формирование структурированных требований и рендер документа по шаблону."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from app.context import CONTEXT_DIR, load_context_file

# Заголовок, который используется, если шаблон отсутствует или повреждён.
FALLBACK_REQUIREMENT_TEMPLATE = """## REQ-XXX: <краткое название>
- **Формулировка:** <формулировка>
- **Классификация:** тип: <тип>; домен: <домен>; категория НФТ: <категория НФТ>; вид ограничения: <вид ограничения>
- **Вывод:** <явное/неявное>
- **User Story:** Как <роль>, я хочу <цель>, чтобы <ценность>.
- **Acceptance Criteria:**
  - **Given** <контекст>
  - **When** <действие>
  - **Then** <результат>
- **Трассировка:**
  - source_id: <имя файла>
  - char_start: <число>
  - char_end: <число>
  - quote: "<дословная цитата>"
  - verification: <OK/ERROR>
- **Приоритет:** <Must/Should/Could>
- **Статус:** <approved/verified/needs_review/rejected>
- **Уверенность:** <уверенность>
- **Обоснование:** <обоснование>
- **Замечания:** <замечания>
"""

FALLBACK_QUESTIONS_TEMPLATE = """## Открытые вопросы
- <вопрос> — **Кому:** <стейкхолдер> — **Почему:** <причина>
"""


def _to_dict(value: Any) -> dict[str, Any]:
    """Приводит значение к словарю; некорректные значения игнорируются."""
    return value if isinstance(value, dict) else {}


def _user_story_from_text(text: str) -> dict[str, str]:
    """Извлекает роль, цель и ценность из строки user story."""
    cleaned = text.strip()
    match = re.match(
        r"^Как\s+(.+?),\s*я хочу\s+(.+?),\s*чтобы\s+(.+?)[.!]?$",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if match:
        return {"role": match.group(1).strip(), "goal": match.group(2).strip(), "value": match.group(3).strip()}
    return {"role": "пользователь", "goal": cleaned or "использовать систему", "value": "получить результат"}


def _acceptance_from_items(items: Any) -> dict[str, str]:
    """Преобразует список/AC-словарь в поля Given/When/Then."""
    result = {"given": "", "when": "", "then": ""}
    if isinstance(items, dict):
        for key in ("given", "when", "then"):
            value = items.get(key) or items.get(key.upper()) or ""
            result[key] = str(value).strip()
        return result

    if isinstance(items, list):
        for item in items:
            text = str(item).strip()
            for key in ("given", "when", "then"):
                if re.match(rf"^\*{0,2}{key}\*{0,2}\b", text, flags=re.IGNORECASE):
                    result[key] = re.sub(rf"^\*{0,2}{key}\*{0,2}\s*", "", text, flags=re.IGNORECASE).strip()
                    break
    return result


def _questions_from_items(items: Any) -> list[dict[str, str]]:
    """Нормализует список открытых вопросов."""
    result: list[dict[str, str]] = []
    if not isinstance(items, list):
        return result
    for item in items:
        if isinstance(item, dict):
            result.append(
                {
                    "question": str(item.get("question", "")).strip(),
                    "owner": str(item.get("owner") or item.get("stakeholder") or "").strip(),
                    "reason": str(item.get("reason", "")).strip(),
                }
            )
        else:
            result.append({"question": str(item).strip(), "owner": "", "reason": ""})
    return result


def _confidence_value(value: Any) -> float | None:
    """Приводит уверенность кандидата к числу 0..1 или None."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(1.0, number))


def normalize_requirement(raw: Any, index: int = 1) -> dict[str, Any]:
    """Приводит одно требование к единой схеме requirements.json."""
    source = _to_dict(raw)
    user_story = source.get("user_story")
    if isinstance(user_story, str):
        user_story = _user_story_from_text(user_story)
    else:
        user_story = _to_dict(user_story)

    acceptance = _acceptance_from_items(source.get("acceptance_criteria"))

    traceability = _to_dict(source.get("traceability"))
    if not traceability:
        traceability = _to_dict(source.get("source"))

    source_id = traceability.get("source_id", source.get("source_id", ""))
    char_start = traceability.get("char_start", source.get("char_start"))
    char_end = traceability.get("char_end", source.get("char_end"))
    quote = traceability.get("quote", source.get("quote", ""))
    verification = traceability.get("verification", source.get("verification", "OK"))

    title = str(source.get("title") or source.get("name") or "Требование").strip()
    statement = str(source.get("statement") or title).strip()
    req_type = str(source.get("type") or "functional").strip()
    domain = source.get("domain")
    nfr_category = source.get("nfr_category")
    constraint_kind = source.get("constraint_kind")
    if req_type == "functional" and not domain:
        domain = "other"

    review = _to_dict(source.get("review"))
    extraction = _to_dict(source.get("extraction"))
    warnings = source.get("warnings")
    warning_list = [str(item) for item in warnings] if isinstance(warnings, list) else []
    derivation = str(source.get("derivation") or "explicit").strip().lower()
    if derivation not in {"explicit", "implicit"}:
        derivation = "explicit"

    normalized = {
        "id": str(source.get("id") or f"REQ-{index:03d}").strip(),
        "title": title,
        "statement": statement,
        "type": req_type,
        "domain": str(domain).strip() if domain else None,
        "nfr_category": str(nfr_category).strip() if nfr_category else None,
        "constraint_kind": str(constraint_kind).strip() if constraint_kind else None,
        "derivation": derivation,
        "confidence": _confidence_value(source.get("confidence")),
        "rationale": str(source.get("rationale") or "").strip(),
        "user_story": {
            "role": str(user_story.get("role", "")).strip(),
            "goal": str(user_story.get("goal", "")).strip(),
            "value": str(user_story.get("value", "")).strip(),
        },
        "acceptance_criteria": acceptance,
        "traceability": {
            "source_id": source_id,
            "char_start": char_start,
            "char_end": char_end,
            "quote": str(quote or "").strip(),
            "verification": str(verification or "OK").strip(),
        },
        "source_id": source_id,
        "quote": str(quote or "").strip(),
        "char_start": char_start,
        "char_end": char_end,
        "verification": str(verification or "OK").strip(),
        "priority": str(source.get("priority", "Must")).strip(),
        "status": str(source.get("status", "verified")).strip(),
        "review": {
            "decided_by": review.get("decided_by"),
            "decided_at": review.get("decided_at"),
            "reason": review.get("reason"),
        },
        "edited": bool(source.get("edited", False)),
        "warnings": warning_list,
        "extraction": extraction,
        "node_id": source.get("node_id"),
        "attributed_to": source.get("attributed_to") or None,
        "owned_by": source.get("owned_by") or None,
        "conflicts_with": list(source.get("conflicts_with") or []),
        "open_questions": _questions_from_items(source.get("open_questions")),
    }
    return normalized


def normalize_requirements(payload: Any) -> list[dict[str, Any]]:
    """Приводит событие requirements к списку нормализованных требований."""
    if isinstance(payload, dict):
        items = payload.get("requirements", [])
    else:
        items = payload
    if not isinstance(items, list):
        return []
    return [normalize_requirement(item, index) for index, item in enumerate(items, start=1)]


def _parse_requirement_block(block: str, fallback_id: str, verification: dict[str, Any] | None) -> dict[str, Any]:
    """Разбирает текстовый блок требования в структурированный вид."""
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    header = lines[0] if lines else f"## {fallback_id}: Требование"
    title = re.sub(r"^#{0,6}\s*\*{0,2}", "", header).strip()
    title = re.sub(r"^\s*REQ-\d+\s*[:(]?\s*", "", title).replace("**", "").strip(" )") or "Требование"

    user_story = ""
    acceptance: dict[str, str] = {}
    traceability: dict[str, Any] = _to_dict(verification)

    for line in lines:
        lower = line.lower()
        if "user story:" in lower:
            user_story = line.split(":", 1)[1].strip().lstrip("- ").strip()
        for key in ("given", "when", "then"):
            if re.search(rf"\*\*{key}\*\*|\b{key}\b", line, flags=re.IGNORECASE) and "acceptance" not in lower:
                value = re.sub(r"^[-*\s]*\*{0,2}" + key + r"\*{0,2}\s*", "", line, flags=re.IGNORECASE).strip()
                if value.lower() != key:
                    acceptance[key] = value
        if "source_id:" in lower:
            traceability["source_id"] = line.split(":", 1)[1].strip()
        if "char_start:" in lower:
            raw = line.split(":", 1)[1].strip()
            if raw.isdigit():
                traceability["char_start"] = int(raw)
        if "char_end:" in lower:
            raw = line.split(":", 1)[1].strip()
            if raw.isdigit():
                traceability["char_end"] = int(raw)
        if "quote:" in lower:
            traceability["quote"] = line.split(":", 1)[1].strip().strip('"')
        if "verification:" in lower:
            traceability["verification"] = line.split(":", 1)[1].strip()

    return normalize_requirement(
        {
            "id": fallback_id,
            "title": title,
            "user_story": user_story,
            "acceptance_criteria": acceptance,
            "traceability": traceability,
            "priority": "Must",
            "status": "verified" if traceability.get("verification", "OK") == "OK" else "proposed",
            "open_questions": [],
        }
    )


def build_requirements_from_text(final_text: str, verifications: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Собирает требования из финального текста и подтверждённых цитат."""
    blocks: list[tuple[str, str]] = []
    current_id = ""
    current_lines: list[str] = []

    for line in (final_text or "").splitlines():
        match = re.match(r"^\s*(?:##\s+)?\*{0,2}(REQ-\d+)\*{0,2}", line, flags=re.IGNORECASE)
        if match:
            if current_id and current_lines:
                blocks.append((current_id, "\n".join(current_lines)))
            current_id = match.group(1).upper()
            current_lines = [line]
        elif current_id:
            current_lines.append(line)

    if current_id and current_lines:
        blocks.append((current_id, "\n".join(current_lines)))

    result: list[dict[str, Any]] = []
    for index, (req_id, block) in enumerate(blocks):
        verification = verifications[index] if index < len(verifications) else None
        result.append(_parse_requirement_block(block, req_id, verification))

    if not result:
        for index, verification in enumerate(verifications, start=1):
            result.append(
                normalize_requirement(
                    {
                        "id": f"REQ-{index:03d}",
                        "title": "Требование из источника",
                        "user_story": final_text.strip(),
                        "traceability": verification,
                        "status": "verified",
                    },
                    index,
                )
            )
    return result


def _split_template(template_text: str) -> tuple[list[str], list[str]]:
    """Делит шаблон на блок требования и блок открытых вопросов."""
    lines = template_text.splitlines()
    question_index = next((i for i, line in enumerate(lines) if line.strip().startswith("## Открытые вопросы")), None)
    if question_index is None:
        return lines, []
    return lines[:question_index], lines[question_index:]


def _render_requirement_block(template_lines: list[str], requirement: dict[str, Any]) -> list[str]:
    """Подставляет значения требования в блок шаблона."""
    user_story = _to_dict(requirement.get("user_story"))
    acceptance = _to_dict(requirement.get("acceptance_criteria"))
    traceability = _to_dict(requirement.get("traceability"))
    rendered: list[str] = []

    for line in template_lines:
        out = line
        out = out.replace("REQ-XXX", str(requirement.get("id", "")))
        out = out.replace("<краткое название>", str(requirement.get("title", "")))
        out = out.replace("<формулировка>", str(requirement.get("statement", "")))
        out = out.replace("<тип>", str(requirement.get("type") or "—"))
        out = out.replace("<домен>", str(requirement.get("domain") or "—"))
        out = out.replace("<категория НФТ>", str(requirement.get("nfr_category") or "—"))
        out = out.replace("<вид ограничения>", str(requirement.get("constraint_kind") or "—"))
        derivation_label = "неявное" if requirement.get("derivation") == "implicit" else "явное"
        out = out.replace("<явное/неявное>", derivation_label)
        out = out.replace("<роль>", str(user_story.get("role", "")))
        out = out.replace("<цель>", str(user_story.get("goal", "")))
        out = out.replace("<ценность>", str(user_story.get("value", "")))
        out = out.replace("<контекст>", str(acceptance.get("given", "")))
        out = out.replace("<действие>", str(acceptance.get("when", "")))
        out = out.replace("<результат>", str(acceptance.get("then", "")))
        out = out.replace("<имя файла>", str(traceability.get("source_id", "")))
        out = out.replace("<дословная цитата>", str(traceability.get("quote", "")))
        out = out.replace("<OK/ERROR>", str(traceability.get("verification", "OK")))
        out = out.replace("<Must/Should/Could>", str(requirement.get("priority", "Must")))
        confidence = requirement.get("confidence")
        confidence_text = f"{confidence:.2f}" if isinstance(confidence, (int, float)) else "—"
        out = out.replace("<уверенность>", confidence_text)
        out = out.replace("<обоснование>", str(requirement.get("rationale") or "—"))
        warnings = requirement.get("warnings") or []
        out = out.replace("<замечания>", "; ".join(str(w) for w in warnings) if warnings else "—")
        status = str(requirement.get("status", "verified"))
        out = out.replace("<approved/verified/needs_review/rejected>", status)
        out = out.replace("<proposed/verified>", status)

        # Два placeholder <число> в строках char_start/char_end заполняем по порядку.
        while "<число>" in out:
            replacement = traceability.get("char_start") if out.find("<число>") >= 0 else ""
            if "char_end:" in line and traceability.get("char_end") is not None:
                replacement = traceability.get("char_end")
            out = out.replace("<число>", str(replacement or ""), 1)

        rendered.append(out)

    return rendered


def _render_questions_block(template_lines: list[str], requirements: list[dict[str, Any]]) -> list[str]:
    """Рендерит раздел открытых вопросов по шаблону."""
    heading = "## Открытые вопросы"
    question_template = next((line for line in template_lines if line.strip().startswith("- <вопрос>")), None)
    if question_template is None:
        question_template = "- <вопрос> — **Кому:** <стейкхолдер> — **Почему:** <причина>"

    rendered: list[str] = [heading]
    any_question = False
    for requirement in requirements:
        for question in requirement.get("open_questions", []):
            item = _to_dict(question)
            line = question_template
            line = line.replace("<вопрос>", str(item.get("question", "")))
            line = line.replace("<стейкхолдер>", str(item.get("owner", "")))
            line = line.replace("<причина>", str(item.get("reason", "")))
            rendered.append(line)
            any_question = True

    if not any_question:
        rendered.append("- Нет открытых вопросов.")
    return rendered


def render_requirements_markdown(
    requirements: list[dict[str, Any]],
    template_text: str | None = None,
    context_dir: Path | None = None,
) -> str:
    """Собирает документ требований по шаблону из context/template.md."""
    if template_text is None:
        template_text = load_context_file("template.md", context_dir or CONTEXT_DIR)

    if not template_text or "REQ-XXX" not in template_text:
        requirement_template = FALLBACK_REQUIREMENT_TEMPLATE.splitlines()
        questions_template = FALLBACK_QUESTIONS_TEMPLATE.splitlines()
    else:
        requirement_template, questions_template = _split_template(template_text)
        selected: list[str] = []
        started = False
        for line in requirement_template:
            if "REQ-XXX" in line:
                started = True
            if started and (line.strip().startswith("- ") or "REQ-XXX" in line):
                selected.append(line)
        requirement_template = selected
        if not requirement_template:
            requirement_template = FALLBACK_REQUIREMENT_TEMPLATE.splitlines()

    parts: list[str] = ["# Документ требований", ""]
    normalized = [normalize_requirement(item, index) for index, item in enumerate(requirements, start=1)]

    if not normalized:
        parts.append("Требования не извлечены: нет подтверждённых цитат из источников.")
        parts.append("")
    else:
        for requirement in normalized:
            parts.extend(_render_requirement_block(requirement_template, requirement))
            parts.append("")

    parts.extend(_render_questions_block(questions_template, normalized))
    parts.append("")
    return "\n".join(parts)
