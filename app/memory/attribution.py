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
