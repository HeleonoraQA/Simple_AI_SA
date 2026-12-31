"""Атрибуция цитат: спикер из транскрипта и ответственный из context/stakeholders.md.

«Кому принадлежит цитата» — это Quote.attributed_to (автор реплики в источнике).
Requirement.owned_by — отдельная роль из stakeholders.md; если соответствие
неочевидно, поле остаётся null без догадок.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from app.context import CONTEXT_DIR, load_context_file

SPEAKER_RE = re.compile(
    r"\[(\d{1,2}:\d{2})\]\s*([^\(\):\[\]]+?)\s*\(([^)\]]+)\)\s*:\s*"
)
WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
STOP_WORDS = {"это", "для", "при", "или", "как", "что", "чтобы", "также", "должен", "должна"}
# Реплики-повестка/обсуждения, которые не являются требованиями.
DISCUSSION_RE = re.compile(
    r"^\s*(?:сегодня\s+|на\s+встрече\s+)?обсужда(?:ем|ли|ется)\b"
    r"|^\s*(?:давайте\s+)?обсудим\b"
    r"|^\s*повестка(?:\s+встречи)?\b"
    r"|^\s*тема\s+(?:встречи|обсуждения)\b"
    r"|^\s*вопрос\s+для\s+обсуждения\b"
    r"|\bпредлагаю\s+обсудить\b"
    r"|\bдавайте\s+обсудим\b",
    re.IGNORECASE,
)
# Маркеры требования/нормативной формулировки (для проверки, что цитата — не обсуждение).
REQUIREMENT_CUE_RE = re.compile(
    r"\b(?:должен|должна|должно|должны|нужен|нужна|нужно|нужны|обязател[а-яё]*|"
    r"требуется|требуются|требовать|необходим[а-яё]*|следует|нельзя|запрещ[а-яё]*|"
    r"разреш[а-яё]*|может|могут|поддержива[а-яё]*|обеспечива[а-яё]*|хранить|"
    r"реализовать|настроить|добавить|создать|отправлять|показывать|выгружать|"
    r"формировать)\b",
    re.IGNORECASE,
)


OPINION_RE = re.compile(
    r"\b(?:предлагаю|предлагаем|думаю|считаю|кажется|наверное|хотелось\s+бы|давайте)\b",
    re.IGNORECASE,
)


def looks_like_discussion(text: str) -> bool:
    """Похоже ли высказывание на повестку/обсуждение, а не на требование."""
    return bool(DISCUSSION_RE.search(str(text or "")))


def looks_like_opinion(text: str) -> bool:
    """Похоже ли высказывание на мнение/предложение, требующее нормализации."""
    return bool(OPINION_RE.search(str(text or "")))


def has_requirement_cue(text: str) -> bool:
    """Содержит ли высказывание маркер требования/нормативной формулировки."""
    return bool(REQUIREMENT_CUE_RE.search(str(text or "")))


def _upper_first(text: str) -> str:
    text = text.strip()
    return text[0].upper() + text[1:] if text else text


def _lower_first(text: str) -> str:
    text = text.strip()
    return text[0].lower() + text[1:] if text else text


def draft_task_phrase(quote: str) -> str:
    """Строит черновое название задачи («что нужно сделать») из дословной цитаты."""
    text = " ".join(str(quote or "").split()).strip()
    if not text:
        return ""
    text = text.rstrip(" .;:!?...")
    previous = None
    while previous != text:
        previous = text
        text = re.sub(
            r"^(?:также|далее|ещё|еще|и|при этом)\s+", "", text, flags=re.IGNORECASE
        )
    text = re.sub(r"^политика\s+доступа\s*:\s*", "", text, flags=re.IGNORECASE)
    text = text.strip(" ,;:-")
    if not text:
        return ""

    result = ""
    match = re.match(
        r"^[^,.;:]{1,60}?\s+должн[а-яё]*\s+(.+)$", text, flags=re.IGNORECASE
    )
    if match:
        result = match.group(1)
    if not result:
        match = re.match(
            r"^(?:нужен|нужна|нужно|нужны|требуется|требуются|необходим[а-яё]*|"
            r"следует|надо)\s+(.+)$",
            text,
            flags=re.IGNORECASE,
        )
        if match:
            result = match.group(1)
    if not result:
        match = re.match(
            r"^(?P<subject>для\s+[^,.;:]{1,50}?)\s+"
            r"(?P<predicate>обязател[а-яё]*|запрещ[а-яё]*|разреш[а-яё]*)\s+(?P<obj>.+)$",
            text,
            flags=re.IGNORECASE,
        )
        if match:
            result = f"{match.group('obj').strip()} {_lower_first(match.group('subject'))}"
    if not result:
        match = re.match(
            r"^(?P<object>.{1,60}?)\s+(?:предлагаю|нужно|следует|надо)\s+"
            r"(?P<action>[а-яё]+(?:ть|ти|чь)(?:ся)?)\s*(?P<rest>.*)$",
            text,
            flags=re.IGNORECASE,
        )
        if match:
            rest = match.group("rest").strip()
            result = f"{match.group('action')} {_lower_first(match.group('object'))}"
            if rest:
                result = f"{result} {rest}"
    if not result:
        result = text

    result = _upper_first(" ".join(result.split()).strip(" ,;:-"))
    if len(result) > 120:
        result = result[:117].rstrip() + "…"
    return result


def draft_formulation(quote: str) -> tuple[str, str]:
    """Возвращает черновые (title, statement) задачи для детерминированного режима."""
    task = draft_task_phrase(quote)
    if not task:
        fallback = "Требование не сформулировано"
        return fallback, fallback
    statement = task
    if not re.match(
        r"^(?:обеспечить|реализовать|настроить|добавить|создать|хранить|формировать)\b",
        task,
        flags=re.IGNORECASE,
    ):
        statement = f"Обеспечить: {_lower_first(task)}"
    if not statement.endswith("."):
        statement = f"{statement}."
    title = task if len(task) <= 80 else task[:77].rstrip() + "…"
    return title, statement


def extract_statements(text: str) -> list[dict[str, Any]]:
    """Разбивает текст на дословные реплики/строки с глобальными смещениями.

    Поддерживает transcribed-формат `[14:20] Иван (PM): ...`, в том числе
    несколько реплик на одной строке, и обычный текст без атрибуции.
    Каждый результат satisfy: text[char_start:char_end] == quote.
    """
    matches = list(SPEAKER_RE.finditer(text))
    statements: list[dict[str, Any]] = []

    for index, match in enumerate(matches):
        start = match.end()
        line_end = text.find("\n", start)
        if line_end == -1:
            line_end = len(text)
        limit = matches[index + 1].start() if index + 1 < len(matches) else line_end
        limit = min(limit, line_end)
        end = start
        while end < limit and text[end] not in "\r\n":
            end += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        if end <= start:
            continue
        statements.append(
            {
                "quote": text[start:end],
                "char_start": start,
                "char_end": end,
                "attributed_to": f"{match.group(2).strip()} ({match.group(3).strip()})",
                "timestamp": match.group(1),
            }
        )

    if matches:
        return statements

    # Источник без таймкодов/спикеров: построчно, без выдуманного автора.
    offset = 0
    for raw_line in text.splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        start = offset
        end = start + len(line.rstrip())
        offset += len(raw_line)
        if end > start:
            statements.append(
                {
                    "quote": text[start:end],
                    "char_start": start,
                    "char_end": end,
                    "attributed_to": None,
                    "timestamp": None,
                }
            )
    return statements


def load_stakeholders(context_dir: Path | None = None) -> dict[str, dict[str, str]]:
    """Читает таблицу из context/stakeholders.md: имя -> роль/ответственность."""
    text = load_context_file("stakeholders.md", context_dir) or ""
    stakeholders: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        if cells[0].lower().startswith("роль") or set(cells[0]) <= {"-", ":", " "}:
            continue
        name = cells[1]
        if not name:
            continue
        stakeholders[name] = {
            "role": cells[0],
            "responsibility": cells[2],
            "when": cells[3] if len(cells) > 3 else "",
        }
    return stakeholders


def _tokens(text: str) -> set[str]:
    return {
        word
        for word in WORD_RE.findall(text.lower())
        if len(word) >= 4 and word not in STOP_WORDS
    }


def _stems(tokens: set[str], size: int = 6) -> set[str]:
    return {token[:size] for token in tokens}


def infer_owner(
    statement: str, stakeholders: dict[str, dict[str, str]]
) -> str | None:
    """Находит ответственного по зоне ответственности из stakeholders.md."""
    words = _stems(_tokens(statement))
    if not words:
        return None
    best_name: str | None = None
    best_score = 0
    for name, info in stakeholders.items():
        area = _stems(_tokens(info.get("responsibility", "")))
        score = len(words & area)
        if score > best_score:
            best_score = score
            best_name = name
    return best_name if best_score > 0 else None
