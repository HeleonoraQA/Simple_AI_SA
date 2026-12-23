"""Формирование SSE-событий для стриминга ответа агента."""

from __future__ import annotations

import json
from typing import Any


def format_sse(event: str, data: dict[str, Any], event_id: str | None = None) -> str:
    """Форматирует одно SSE-событие в текстовом формате."""
    payload = json.dumps(data, ensure_ascii=False)
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    for line in payload.splitlines() or [""]:
        lines.append(f"data: {line}")
    lines.append("")
    lines.append("")
    return "\n".join(lines)


def sse_meta(request_id: str, model: str) -> str:
    """Создаёт событие meta с идентификатором запроса и моделью."""
    return format_sse("meta", {"request_id": request_id, "model": model})


def sse_tool_start(request_id: str, tool_call_id: str, name: str, arguments: dict[str, Any]) -> str:
    """Создаёт событие начала вызова инструмента."""
    return format_sse(
        "tool_start",
        {
            "request_id": request_id,
            "tool_call_id": tool_call_id,
            "name": name,
            "arguments": arguments,
        },
    )


def sse_tool_end(request_id: str, tool_call_id: str, name: str, result: dict[str, Any], sop: str) -> str:
    """Создаёт событие завершения вызова инструмента."""
    return format_sse(
        "tool_end",
        {
            "request_id": request_id,
            "tool_call_id": tool_call_id,
            "name": name,
            "result": result,
            "sop": sop,
        },
    )


def sse_token(request_id: str, delta: str) -> str:
    """Создаёт событие с фрагментом текстового ответа."""
    return format_sse("token", {"request_id": request_id, "delta": delta})


def sse_error(request_id: str, error_class: str, message: str) -> str:
    """Создаёт событие ошибки."""
    return format_sse(
        "error",
        {"request_id": request_id, "error_class": error_class, "message": message},
    )


def sse_done(request_id: str, finish_reason: str, usage: dict[str, Any] | None = None) -> str:
    """Создаёт финальное событие завершения стрима."""
    data: dict[str, Any] = {"request_id": request_id, "finish_reason": finish_reason}
    if usage is not None:
        data["usage"] = usage
    return format_sse("done", data)



def format_sse_comment(text: str) -> str:
    """Формирует SSE-комментарий (например, heartbeat : ping)."""
    return f": {text}\n\n"


def make_event_id(request_id: str, sequence: int) -> str:
    """Формирует стабильный id для события: <request_id>:<порядковый номер>."""
    return f"{request_id}:{sequence}"


def parse_event_id(event_id: str | None) -> tuple[str, int] | None:
    """Разбирает Last-Event-ID вида <request_id>:<номер>."""
    if not event_id or ":" not in event_id:
        return None
    request_id, raw_seq = event_id.rsplit(":", 1)
    try:
        sequence = int(raw_seq)
    except ValueError:
        return None
    if sequence < 0:
        return None
    return request_id, sequence

