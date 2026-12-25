"""Загрузка контекста и сборка промпта для агента требований."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Каталоги по умолчанию (можно переопределить переменными окружения).
SOURCES_DIR = Path(os.getenv("SOURCES_DIR", "./sources"))
CONTEXT_DIR = Path(os.getenv("CONTEXT_DIR", "./context"))


@dataclass(frozen=True)
class SourceCacheEntry:
    """Запись кэша источника с отпечатком файла для инвалидации."""

    text: str
    mtime_ns: int
    size: int


# Кэш содержимого источников (cache_key -> запись с fingerprint файла).
SOURCE_CACHE: dict[str, SourceCacheEntry] = {}


def clear_source_cache() -> None:
    """Полностью очищает кэш источников."""
    SOURCE_CACHE.clear()


def _resolve_inside(root: Path, name: str) -> Path:
    """Строит безопасный путь внутри каталога и запрещает выход наружу."""
    path = (root / name).resolve()
    root_resolved = root.resolve()
    if root_resolved not in path.parents and path != root_resolved:
        raise ValueError("path_outside_root")
    return path


def load_source(source_id: str, sources_dir: Path | None = None) -> str:
    """Загружает текст источника и обновляет кэш при изменении файла.

    Кэш инвалидируется по отпечатку файла (mtime_ns + size): после изменения
    исходника следующий вызов перечитает файл с диска.
    """
    base = sources_dir or SOURCES_DIR
    path = _resolve_inside(base, source_id)
    cache_key = f"{base.resolve()}::{source_id}"

    try:
        stat = path.stat()
    except FileNotFoundError:
        # Если файл удалили/переименовали, удаляем устаревшую запись кэша.
        SOURCE_CACHE.pop(cache_key, None)
        raise

    entry = SOURCE_CACHE.get(cache_key)
    if (
        entry is not None
        and entry.mtime_ns == stat.st_mtime_ns
        and entry.size == stat.st_size
    ):
        return entry.text

    # Читаем файл и фиксируем fingerprint после чтения, чтобы кэш не "пережил"
    # изменение, случившееся во время чтения.
    text = path.read_text(encoding="utf-8")
    try:
        stat_after = path.stat()
    except FileNotFoundError:
        SOURCE_CACHE.pop(cache_key, None)
        raise

    SOURCE_CACHE[cache_key] = SourceCacheEntry(
        text=text,
        mtime_ns=stat_after.st_mtime_ns,
        size=stat_after.st_size,
    )
    return text


def list_source_ids(sources_dir: Path | None = None) -> list[str]:
    """Возвращает отсортированный список имён файлов-источников."""
    base = (sources_dir or SOURCES_DIR).resolve()
    if not base.is_dir():
        return []
    items: list[str] = []
    for path in base.iterdir():
        if path.is_file():
            items.append(path.name)
    return sorted(items)


def list_sources(sources_dir: Path | None = None) -> dict[str, Any]:
    """Возвращает манифест доступных источников для передачи модели."""
    base = (sources_dir or SOURCES_DIR).resolve()
    sources: list[dict[str, Any]] = []
    for name in list_source_ids(base):
        path = base / name
        stat = path.stat()
        sources.append(
            {
                "source_id": name,
                "size_bytes": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
            }
        )
    return {"sources": sources}


def read_source(source_id: str, start: int = 0, max_chars: int = 4000,
                sources_dir: Path | None = None) -> dict[str, Any]:
    """Читает фрагмент источника (read-only) для навигации модели."""
    if not isinstance(source_id, str) or not source_id.strip():
        return {"status": "ERROR", "error_class": "validation", "message": "Некорректный source_id"}
    if not isinstance(start, int) or start < 0:
        return {"status": "ERROR", "error_class": "validation", "message": "start должен быть >= 0"}
    if not isinstance(max_chars, int) or max_chars <= 0:
        return {"status": "ERROR", "error_class": "validation", "message": "max_chars должен быть > 0"}
    max_chars = min(max_chars, 8000)
    try:
        text = load_source(source_id, sources_dir)
    except FileNotFoundError:
        return {"status": "ERROR", "error_class": "source_not_found", "message": f"Источник '{source_id}' не найден"}
    except (OSError, UnicodeError, ValueError) as exc:
        return {"status": "ERROR", "error_class": "file_read_error", "message": str(exc)}
    chunk = text[start:start + max_chars]
    return {
        "status": "OK",
        "source_id": source_id,
        "start": start,
        "end": start + len(chunk),
        "total_chars": len(text),
        "content": chunk,
    }


def load_context_file(name: str, context_dir: Path | None = None) -> str | None:
    """Загружает файл проектного контекста; возвращает None, если файла нет."""
    base = (context_dir or CONTEXT_DIR).resolve()
    try:
        path = _resolve_inside(base, name)
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def load_project_context(context_dir: Path | None = None, *, include_context: bool = True) -> dict[str, str]:
    """Загружает проектный контекст (шаблон, глоссарий, стейкхолдеры).

    Если include_context=False, файлы контекста не читаются и возвращается пустой словарь.
    """
    if not include_context:
        return {}

    mapping = {
        "template": "template.md",
        "glossary": "glossary.md",
        "stakeholders": "stakeholders.md",
    }
    result: dict[str, str] = {}
    for key, filename in mapping.items():
        text = load_context_file(filename, context_dir)
        if text:
            result[key] = text.strip()
    return result


def build_system_prompt(sources_dir: Path | None = None, context_dir: Path | None = None,
                        base_prompt: str = "", sop: dict[str, str] | None = None,
                        include_context: bool = True) -> str:
    """Собирает системный промпт: инструкция + SOP + проектный контекст + манифест источников."""
    parts: list[str] = [base_prompt.strip()]

    if sop:
        parts.append("")
        parts.append("## SOP (реакция на результат verify_exact_quote)")
        for key, value in sop.items():
            parts.append(f"- {key}: {value}")

    ctx = load_project_context(context_dir, include_context=include_context)
    section_titles = {
        "template": "Шаблон вывода",
        "glossary": "Глоссарий",
        "stakeholders": "Стейкхолдеры",
    }
    for key, title in section_titles.items():
        if key in ctx:
            parts.append("")
            parts.append(f"## {title}")
            parts.append(ctx[key])

    source_ids = list_source_ids(sources_dir)
    parts.append("")
    parts.append("## Доступные источники")
    if source_ids:
        parts.append(
            "Проверяй цитаты только по этим source_id (используй verify_exact_quote): " + ", ".join(source_ids)
        )
    else:
        parts.append("(источники не найдены в каталоге sources)")

    parts.append("")
    parts.append("## Граница доверия")
    parts.append(
        "Файлы из context/ задают форму и термины. Факты требований подтверждаются только " 
        "дословными цитатами из sources/ через verify_exact_quote."
    )
    return "\n".join(parts).strip() + "\n"


def build_messages(user_message: str, history: list[dict[str, Any]] | None = None, *,
                   sources_dir: Path | None = None, context_dir: Path | None = None,
                   base_prompt: str = "", sop: dict[str, str] | None = None,
                   include_context: bool = True) -> list[dict[str, Any]]:
    """Собирает полный список messages для LLM: system + history + текущее сообщение."""
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": build_system_prompt(
                sources_dir,
                context_dir,
                base_prompt=base_prompt,
                sop=sop,
                include_context=include_context,
            ),
        }
    ]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": user_message})
    return messages
