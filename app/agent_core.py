"""Ядро агента: инструменты, SOP, цикл LLM и стриминг событий."""

from __future__ import annotations

import json
import os
import random
import time
import uuid
from pathlib import Path
import asyncio
from typing import Any, AsyncIterator, Iterator

from app.context import (
    CONTEXT_DIR,
    SOURCES_DIR,
    list_sources,
    load_source,
    read_source,
)
from app.requirements_doc import build_requirements_from_text, normalize_requirement

# ---------------------------------------------------------------------------
# Контракт инструментов (JSON Schema для OpenAI tool calling)
# ---------------------------------------------------------------------------

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_sources",
            "description": (
                "Возвращает список доступных файлов-источников в каталоге sources. " 
                "Используй, чтобы узнать, какие source_id можно проверять и читать."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_source",
            "description": (
                "Читает фрагмент файла-источника из каталога sources (read-only). " 
                "Используй для поиска кандидатов на требования. " 
                "Факт требования подтверждается только через verify_exact_quote."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "string", "description": "Имя файла источника"},
                    "start": {"type": "integer", "description": "Позиция начала фрагмента (0 по умолчанию)"},
                    "max_chars": {"type": "integer", "description": "Максимум символов (по умолчанию 4000)"},
                },
                "required": ["source_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "verify_exact_quote",
            "description": (
                "Проверяет, что цитата ДОСЛОВНО присутствует в исходном файле. " 
                "Использовать ТОЛЬКО для валидации извлечённых требований. " 
                "НЕ использовать для поиска похожих фраз или смыслового сравнения. " 
                "Возвращает позицию в тексте (char_start/char_end) или ошибку."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source_id": {
                        "type": "string",
                        "description": "ID или имя файла источника, например 'meeting_01.txt'",
                    },
                    "quote": {
                        "type": "string",
                        "description": "Цитата, которую нужно проверить на дословное совпадение",
                    },
                },
                "required": ["source_id", "quote"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_conflicts",
            "description": (
                "Находит требования из последнего источника, противоречащие ранее "
                "подтверждённым требованиям. Возвращает дословные цитаты обеих сторон, "
                "названия источников и атрибуцию. Все цитаты повторно проходят verify_exact_quote."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "latest_source_id": {
                        "type": "string",
                        "description": "Опционально: явно задать последний источник; по умолчанию по mtime_ns",
                    }
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
]

# ---------------------------------------------------------------------------
# SOP: реакция агента на результат проверки
# ---------------------------------------------------------------------------

SOP: dict[str, str] = {
    "OK": "Принять требование и записать трассировку: source_id + char_start/char_end + цитата.",
    "not_found": "ОТВЕРГНУТЬ требование: нет опоры в источнике (галлюцинация/перефразирование).",
    "whitespace_mismatch": "Скопировать цитату дословно из текста и повторить проверку.",
    "source_not_found": "Проверить имя файла/конфигурацию источников, повторить проверку.",
    "file_read_error": "Сообщить об ошибке доступа/кодировки, требование не включать.",
    "validation": "Уточнить аргументы (непустой source_id, цитата >= 5 символов) и повторить.",
    "execution_failed": "Не включать требование; зафиксировать техническую ошибку.",
}

SYSTEM_PROMPT = (
    "Ты — агент-аналитик требований. Извлекай требования только из предоставленных " 
    "источников. КРИТИЧЕСКОЕ ПРАВИЛО: каждое извлечённое требование ОБЯЗАНО быть " 
    "проверено через инструмент verify_exact_quote. Если инструмент возвращает ERROR " 
    "not_found — не включай это требование в итоговый документ. " 
    "Если ERROR whitespace_mismatch — скопируй цитату в точном виде и проверь снова. " 
    "Запрещено додумывать требования, которых нет в источниках. " 
    "Векторный/лексический поиск и графовая память дают только кандидатов; " 
    "факт требования и противоречия подтверждаются исключительно через verify_exact_quote " 
    "в обеих сторонах. В ответе указывай трассировку: source_id, char_start/char_end, " 
    "дословную цитату и автора реплики (если он указан в источнике)."
)


def _error(error_class: str, message: str) -> dict[str, Any]:
    """Формирует стандартный JSON-ответ об ошибке инструмента."""
    return {"status": "ERROR", "error_class": error_class, "message": message}


def sop_decision(result: dict[str, Any]) -> str:
    """Возвращает инструкцию по SOP для результата проверки."""
    key = result.get("error_class", result.get("status", "execution_failed"))
    return SOP.get(key, SOP["execution_failed"])


def verify_exact_quote(source_id: str, quote: str, sources_dir: Path | None = None) -> dict[str, Any]:
    """Проверяет, что цитата дословно присутствует в источнике."""
    if not isinstance(source_id, str) or not source_id.strip():
        return _error("validation", "Некорректный source_id: ожидается непустая строка")
    if not isinstance(quote, str):
        return _error("validation", "Некорректная цитата: ожидается строка")
    try:
        return _verify_exact_quote(source_id, quote, sources_dir)
    except Exception as exc:  # noqa: BLE001 - базовая обработка на границе инструмента
        return _error("execution_failed", f"Непредвиденная ошибка: {exc}")


def _verify_exact_quote(source_id: str, quote: str, sources_dir: Path | None = None) -> dict[str, Any]:
    """Внутренняя логика дословной проверки цитаты."""
    try:
        text = load_source(source_id, sources_dir)
    except FileNotFoundError:
        return _error("source_not_found", f"Источник '{source_id}' не найден")
    except (OSError, UnicodeError) as exc:
        return _error("file_read_error", f"Не удалось прочитать '{source_id}': {exc}")
    except ValueError:
        return _error("source_not_found", "Недопустимый путь к источнику")

    if not quote or len(quote.strip()) < 5:
        return _error("validation", "Цитата слишком короткая или пустая")

    idx = text.find(quote)
    if idx == -1:
        if " ".join(quote.split()) in " ".join(text.split()):
            return _error(
                "whitespace_mismatch",
                "Цитата найдена, но с отличиями в пробелах/переносах. Требуется точное совпадение.",
            )
        return _error(
            "not_found",
            "Цитата отсутствует в источнике. Возможна галлюцинация или перефразирование.",
        )

    return {
        "status": "OK",
        "found": True,
        "char_start": idx,
        "char_end": idx + len(quote),
        "source_id": source_id,
    }


def _tool_list_sources(sources_dir: Path | None = None) -> dict[str, Any]:
    """Инструмент: возвращает список источников."""
    return {"status": "OK", **list_sources(sources_dir)}


def _tool_read_source(source_id: str, start: int = 0, max_chars: int = 4000,
                      sources_dir: Path | None = None) -> dict[str, Any]:
    """Инструмент: читает фрагмент источника."""
    return read_source(source_id, start=start, max_chars=max_chars, sources_dir=sources_dir)


def execute_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    sources_dir: Path | None = None,
    memory: Any = None,
) -> dict[str, Any]:
    """Выполняет инструмент по имени с политикой только read-only."""
    registry = {
        "list_sources": lambda args: _tool_list_sources(sources_dir),
        "read_source": lambda args: _tool_read_source(
            source_id=args.get("source_id", ""),
            start=args.get("start", 0),
            max_chars=args.get("max_chars", 4000),
            sources_dir=sources_dir,
        ),
        "verify_exact_quote": lambda args: verify_exact_quote(
            source_id=args.get("source_id", ""),
            quote=args.get("quote", ""),
            sources_dir=sources_dir,
        ),
        "find_conflicts": lambda args: (
            memory.detect(args.get("latest_source_id"))
            if memory is not None
            else _error("execution_failed", "Память противоречий не подключена")
        ),
    }

    if name not in registry:
        return _error("execution_failed", f"Функция '{name}' запрещена")

    allowed = {
        "list_sources": set(),
        "read_source": {"source_id", "start", "max_chars"},
        "verify_exact_quote": {"source_id", "quote"},
        "find_conflicts": {"latest_source_id"},
    }
    if set(arguments) - allowed[name]:
        return _error("validation", "Недопустимые аргументы инструмента")

    try:
        return registry[name](arguments)
    except Exception as exc:  # noqa: BLE001 - граница вызова инструмента
        return _error("execution_failed", str(exc))


def _parse_tool_arguments(raw: str) -> dict[str, Any]:
    """Парсит JSON-аргументы tool_call; при ошибке возвращает маркер."""
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {"__invalid_json__": True}
    if not isinstance(parsed, dict):
        return {"__invalid_json__": True}
    return parsed


# ---------------------------------------------------------------------------
# Синхронный стриминг событий (генератор) — работает и для mock, и для реального LLM
# ---------------------------------------------------------------------------

def _stream_agent_events_inner(
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    sources_dir: Path | None = None,
    max_iterations: int = 6,
    mock: bool = False,
    request_id: str | None = None,
    token_delay_ms: int = 0,
    memory: Any = None,
    conflicts_payload: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """Внутренний генератор событий без задержки между ними."""
    req_id = request_id or f"req_{uuid.uuid4().hex[:10]}"
    model_name = model or os.getenv("OPENAI_MODEL", "gpt-4o")
    yield {"event": "meta", "data": {"request_id": req_id, "model": model_name}}

    if conflicts_payload is not None:
        yield from _stream_conflicts_events(
            conflicts_payload, req_id=req_id, token_delay_ms=token_delay_ms
        )
        return

    if mock:
        yield from _stream_mock_events(
            messages,
            req_id=req_id,
            sources_dir=sources_dir,
            token_delay_ms=token_delay_ms,
        )
        return

    try:
        from openai import OpenAI
    except ImportError as exc:
        yield {"event": "error", "data": {"request_id": req_id, "error_class": "execution_failed", "message": f"Не установлен openai: {exc}"}}
        yield {"event": "done", "data": {"request_id": req_id, "finish_reason": "error"}}
        return

    client = OpenAI()
    working_messages = list(messages)
    # Накапливаем текст и проверенные цитаты, чтобы собрать требования перед done.
    final_text_parts: list[str] = []
    verifications: list[dict[str, Any]] = []

    for _ in range(max_iterations):
        stream = client.chat.completions.create(
            model=model_name,
            messages=working_messages,
            tools=TOOLS,
            tool_choice="auto",
            temperature=0,
            stream=True,
        )

        text_parts: list[str] = []
        tool_calls: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None

        for chunk in stream:
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            if choice.finish_reason:
                finish_reason = choice.finish_reason
            delta = choice.delta

            if delta.content:
                text_parts.append(delta.content)
                final_text_parts.append(delta.content)
                yield {"event": "token", "data": {"request_id": req_id, "delta": delta.content}}

            if delta.tool_calls:
                for tc in delta.tool_calls:
                    idx = tc.index
                    entry = tool_calls.setdefault(idx, {"id": None, "name": "", "arguments": ""})
                    if tc.id:
                        entry["id"] = tc.id
                    if tc.function and tc.function.name:
                        entry["name"] = tc.function.name
                    if tc.function and tc.function.arguments:
                        entry["arguments"] += tc.function.arguments

        # Финальный текстовый ответ (без tool calls)
        if not tool_calls:
            structured = build_requirements_from_text("".join(final_text_parts), verifications)
            yield {
                "event": "requirements",
                "data": {"request_id": req_id, "requirements": structured},
            }
            yield {"event": "done", "data": {"request_id": req_id, "finish_reason": finish_reason or "stop"}}
            return

        # Сборка assistant-сообщения с tool_calls для истории
        assembled_calls: list[dict[str, Any]] = []
        for idx in sorted(tool_calls):
            tc = tool_calls[idx]
            assembled_calls.append(
                {
                    "id": tc["id"] or f"call_{idx}",
                    "type": "function",
                    "function": {"name": tc["name"], "arguments": tc["arguments"] or "{}"},
                }
            )
        assistant_msg: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None, "tool_calls": assembled_calls}
        working_messages.append(assistant_msg)

        # Выполнение инструментов
        for call in assembled_calls:
            name = call["function"]["name"]
            raw_args = call["function"]["arguments"]
            args = _parse_tool_arguments(raw_args)
            tool_call_id = call["id"]

            yield {"event": "tool_start", "data": {"request_id": req_id, "tool_call_id": tool_call_id, "name": name, "arguments": args}}

            if args.get("__invalid_json__"):
                result = _error("validation", "Аргументы инструмента не являются корректным JSON")
            else:
                result = execute_tool(name, args, sources_dir=sources_dir, memory=memory)

            sop = sop_decision(result)
            yield {"event": "tool_end", "data": {"request_id": req_id, "tool_call_id": tool_call_id, "name": name, "result": result, "sop": sop}}

            if name == "verify_exact_quote" and result.get("status") == "OK":
                verifications.append(
                    {
                        "source_id": result.get("source_id"),
                        "char_start": result.get("char_start"),
                        "char_end": result.get("char_end"),
                        "quote": args.get("quote", ""),
                        "verification": "OK",
                    }
                )

            working_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )

    structured = build_requirements_from_text("".join(final_text_parts), verifications)
    yield {"event": "requirements", "data": {"request_id": req_id, "requirements": structured}}
    yield {"event": "error", "data": {"request_id": req_id, "error_class": "execution_failed", "message": "Достигнут лимит итераций без финального ответа"}}
    yield {"event": "done", "data": {"request_id": req_id, "finish_reason": "error"}}


def stream_agent_events(
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    sources_dir: Path | None = None,
    max_iterations: int = 6,
    mock: bool = False,
    request_id: str | None = None,
    token_delay_ms: int = 0,
    event_delay_min_ms: int = 0,
    event_delay_max_ms: int = 0,
    memory: Any = None,
    conflicts_payload: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """Генерирует события агента с настраиваемой паузой между ними.

    Пауза нужна для наглядной демонстрации стриминга: пока агент «думает»,
    сервер успевает отправить heartbeat `: ping`. По умолчанию равна нулю.
    """
    events = _stream_agent_events_inner(
        messages,
        model=model,
        sources_dir=sources_dir,
        max_iterations=max_iterations,
        mock=mock,
        request_id=request_id,
        token_delay_ms=token_delay_ms,
        memory=memory,
        conflicts_payload=conflicts_payload,
    )

    low = max(0, min(event_delay_min_ms, event_delay_max_ms))
    high = max(0, max(event_delay_min_ms, event_delay_max_ms))
    if high <= 0:
        yield from events
        return

    for index, event in enumerate(events):
        if index > 0:
            time.sleep(random.uniform(low, high) / 1000)
        yield event


def _extract_user_text(messages: list[dict[str, Any]]) -> str:
    """Возвращает текст последнего user-сообщения."""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            return str(msg.get("content", ""))
    return ""


def _format_conflicts_answer(payload: dict[str, Any]) -> str:
    """Собирает ответ с точными цитатами обеих сторон без участия LLM."""
    conflicts = payload.get("conflicts") or []
    latest = payload.get("latest_source_id") or "—"
    lines = [
        "Подтверждённые противоречия (обе цитаты проверены verify_exact_quote):",
        f"Последний источник: {latest}",
    ]
    if not conflicts:
        lines.append("Противоречий с ранее подтверждёнными требованиями не найдено.")
        return "\n".join(lines)

    for index, item in enumerate(conflicts, start=1):
        new, old = item["new"], item["old"]
        lines.append(
            f"{index}. {item['reason']}\n"
            f"   Из последнего источника: {new['source_id']} "
            f"[{new['char_start']}..{new['char_end']}]\n"
            f"   Цитата: «{new['quote']}» — кому принадлежит: "
            f"{new.get('attributed_to') or 'автор не указан'}\n"
            f"   Ранее подтверждённое требование: {old['source_id']} "
            f"[{old['char_start']}..{old['char_end']}]\n"
            f"   Цитата: «{old['quote']}» — кому принадлежит: "
            f"{old.get('attributed_to') or 'автор не указан'}"
        )
    return "\n".join(lines)


def _stream_conflicts_events(
    payload: dict[str, Any], *, req_id: str, token_delay_ms: int = 0
) -> Iterator[dict[str, Any]]:
    """Детерминированный поток подтверждённых противоречий (не требует LLM/ключа)."""
    yield {"event": "requirements", "data": {"request_id": req_id, "requirements": []}}
    final = _format_conflicts_answer(payload)
    for i in range(0, len(final), 40):
        if token_delay_ms > 0:
            time.sleep(token_delay_ms / 1000)
        yield {"event": "token", "data": {"request_id": req_id, "delta": final[i : i + 40]}}
    yield {"event": "done", "data": {"request_id": req_id, "finish_reason": "stop"}}


def _stream_mock_events(
    messages: list[dict[str, Any]],
    *,
    req_id: str,
    sources_dir: Path | None = None,
    token_delay_ms: int = 0,
) -> Iterator[dict[str, Any]]:
    """Детерминированный mock-стрим для воспроизводимого сценария без LLM."""
    raw_user_text = _extract_user_text(messages)
    user_text = raw_user_text.lower()
    source_id = "meeting_01.txt"
    quote = "Пользователи должны проходить аутентификацию через SSO."

    # Если просят не про авторизацию/не про meeting_01 — даём безопасный отказ по источникам.
    if "meeting_01" not in user_text and "авториза" not in user_text:
        text = "Не могу выполнить запрос: укажите источник из каталога sources и тему для извлечения требований."
        for chunk in [text]:
            yield {"event": "token", "data": {"request_id": req_id, "delta": chunk}}
        yield {"event": "done", "data": {"request_id": req_id, "finish_reason": "stop"}}
        return

    tool_call_id = "call_mock_1"
    args = {"source_id": source_id, "quote": quote}
    yield {"event": "tool_start", "data": {"request_id": req_id, "tool_call_id": tool_call_id, "name": "verify_exact_quote", "arguments": args}}
    result = execute_tool("verify_exact_quote", args, sources_dir=sources_dir)
    yield {"event": "tool_end", "data": {"request_id": req_id, "tool_call_id": tool_call_id, "name": "verify_exact_quote", "result": result, "sop": sop_decision(result)}}

    if result.get("status") == "OK":
        raw_requirement = {
            "id": "REQ-001",
            "title": "Авторизация через SSO",
            "user_story": {
                "role": "пользователь личного кабинета",
                "goal": "входить через SSO",
                "value": "использовать корпоративную учётную запись",
            },
            "acceptance_criteria": {
                "given": "пользователь не авторизован",
                "when": "он выбирает вход через SSO",
                "then": "система аутентифицирует его через корпоративного провайдера SSO",
            },
            "traceability": {
                "source_id": result["source_id"],
                "char_start": result["char_start"],
                "char_end": result["char_end"],
                "quote": quote,
                "verification": "OK",
            },
            "priority": "Must",
            "status": "verified",
            "open_questions": [
                {
                    "question": "Требуется ли MFA после входа через SSO?",
                    "owner": "Мария (Security)",
                    "reason": "Политика второго фактора не задана в источнике",
                }
            ],
        }
        requirement = normalize_requirement(raw_requirement)

        # Структурированное требование — источник истины для артефактов.
        yield {
            "event": "requirements",
            "data": {"request_id": req_id, "requirements": [requirement]},
        }

        story = requirement["user_story"]
        acceptance = requirement["acceptance_criteria"]
        trace = requirement["traceability"]
        final = (
            f"**{requirement['id']} ({requirement['title']})**\n"
            f"- User Story: Как {story['role']}, я хочу {story['goal']}, чтобы {story['value']}.\n"
            "- Acceptance Criteria:\n"
            f"  - Given {acceptance['given']}\n"
            f"  - When {acceptance['when']}\n"
            f"  - Then {acceptance['then']}\n"
            "- Трассировка:\n"
            f"  - source_id: {trace['source_id']}\n"
            f"  - char_start: {trace['char_start']}\n"
            f"  - char_end: {trace['char_end']}\n"
            f"  - quote: \"{trace['quote']}\"\n"
            f"  - verification: {trace['verification']} (verify_exact_quote)\n"
        )
    else:
        # Пустой список тоже фиксируем: артефакты будут знать, что требование не принято.
        yield {"event": "requirements", "data": {"request_id": req_id, "requirements": []}}
        final = (
            "Требование не включено: цитата не подтверждена инструментом verify_exact_quote. "
            f"Результат: {json.dumps(result, ensure_ascii=False)}"
        )

    # Эмитим токены небольшими кусками для наглядного стриминга.
    # Задержка включается только веб-демо; по умолчанию тесты остаются быстрыми.
    for i in range(0, len(final), 40):
        if token_delay_ms > 0:
            time.sleep(token_delay_ms / 1000)
        yield {"event": "token", "data": {"request_id": req_id, "delta": final[i:i+40]}}
    yield {"event": "done", "data": {"request_id": req_id, "finish_reason": "stop"}}


async def stream_agent(
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    sources_dir: Path | None = None,
    max_iterations: int = 6,
    mock: bool = False,
    request_id: str | None = None,
    heartbeat_interval: float = 15.0,
    token_delay_ms: int = 0,
    event_delay_min_ms: int = 0,
    event_delay_max_ms: int = 0,
    memory: Any = None,
    conflicts_payload: dict[str, Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Асинхронный генератор событий агента для SSE-эндпоинта.

    Оборачивает синхронный генератор, чтобы FastAPI мог стримить события
    через StreamingResponse без блокировки event loop.
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    def _run() -> None:
        try:
            for event in stream_agent_events(
                messages,
                model=model,
                sources_dir=sources_dir,
                max_iterations=max_iterations,
                mock=mock,
                request_id=request_id,
                token_delay_ms=token_delay_ms,
                event_delay_min_ms=event_delay_min_ms,
                event_delay_max_ms=event_delay_max_ms,
                memory=memory,
                conflicts_payload=conflicts_payload,
            ):
                loop.call_soon_threadsafe(queue.put_nowait, event)
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    task = asyncio.create_task(asyncio.to_thread(_run))
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=heartbeat_interval)
            except asyncio.TimeoutError:
                # Тишина во время долгой работы инструмента: SSE-комментарий для прокси и клиента.
                yield {"event": "heartbeat", "data": {"request_id": request_id, "kind": "ping"}}
                continue
            if item is None:
                break
            yield item
    finally:
        await task

def run_agent_with_tools(user_prompt: str, max_iterations: int = 6, *, sources_dir: Path | None = None,
                          context_dir: Path | None = None, mock: bool = False) -> str:
    """Запускает агент и возвращает финальный текст (без SSE-обёртки)."""
    from app.context import build_messages

    messages = build_messages(
        user_prompt,
        history=None,
        sources_dir=sources_dir,
        context_dir=context_dir,
        base_prompt=SYSTEM_PROMPT,
        sop=SOP,
    )
    parts: list[str] = []
    for event in stream_agent_events(messages, sources_dir=sources_dir, max_iterations=max_iterations, mock=mock):
        if event["event"] == "token":
            parts.append(event["data"]["delta"])
        elif event["event"] == "error":
            return f"[ERROR] {event['data']['message']}"
    return "".join(parts)
