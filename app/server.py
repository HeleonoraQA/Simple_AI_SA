"""HTTP API агента требований со стримингом ответов по SSE."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent_core import SOP, SYSTEM_PROMPT, stream_agent
from app.artifacts import (
    build_report,
    extract_verifications,
    utc_now,
    write_events_jsonl,
    write_report,
    write_requirements_document,
)
from app.context import CONTEXT_DIR, SOURCES_DIR, build_messages, list_sources, load_source
from app.requirements_doc import build_requirements_from_text, normalize_requirements
from app.streaming import format_sse, format_sse_comment, make_event_id, parse_event_id, sse_done, sse_error

app = FastAPI(title="Requirements Agent", version="0.1.0")

# Простой веб-клиент: раздаём статику и отдаём HTML на корневом URL.
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


class ChatRequest(BaseModel):
    """Запрос на генерацию ответа агента."""

    message: str = Field(..., min_length=1, description="Вопрос пользователя")
    history: list[dict[str, Any]] | None = Field(default=None, description="История диалога (multi-turn)")
    source_ids: list[str] | None = Field(default=None, description="Подсказка: приоритетные источники")
    include_context: bool = Field(default=True, description="Подключать проектный контекст из ./context")
    mock: bool | None = Field(default=None, description="Принудительный mock-режим (для воспроизводимого сценария)")
    request_id: str | None = Field(default=None, description="ID запроса; используется при переподключении")
    token_delay_ms: int = Field(default=0, ge=0, le=1000, description="Задержка между токенами mock-потока для демонстрации")
    event_delay_min_ms: int = Field(default=0, ge=0, le=60000, description="Минимальная пауза между всеми событиями")
    event_delay_max_ms: int = Field(default=0, ge=0, le=60000, description="Максимальная пауза между всеми событиями")


@app.get("/health")
def health() -> dict[str, Any]:
    """Проверка работоспособности сервиса."""
    return {"status": "ok"}


@app.get("/sources")
def sources() -> dict[str, Any]:
    """Возвращает список доступных источников."""
    return list_sources(SOURCES_DIR)


@app.get("/")
def index() -> FileResponse:
    """Отдаёт простой веб-клиент для наблюдения за SSE-потоком."""
    return FileResponse(WEB_DIR / "index.html")


@app.get("/sources/{source_id}")
def source_content(source_id: str) -> dict[str, Any]:
    """Возвращает полный текст источника для подсветки трассировки в браузере."""
    try:
        content = load_source(source_id, SOURCES_DIR)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="source not found")
    except (OSError, UnicodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"source_id": source_id, "content": content, "total_chars": len(content)}


def _resolve_mock(request_mock: bool | None) -> bool:
    """Определяет, использовать ли mock-режим."""
    if request_mock is not None:
        return request_mock
    return os.getenv("MOCK_LLM", "").strip() in {"1", "true", "yes"}


# Буфер событий для переподключения: request_id -> список (sequence, SSE-строка).
EVENT_STORE: dict[str, list[tuple[int, str]]] = {}
MAX_STORED_EVENTS = 1000


def _store_event(request_id: str, sequence: int, sse_text: str) -> None:
    """Сохраняет событие в буфере для последующего replay по Last-Event-ID."""
    events = EVENT_STORE.setdefault(request_id, [])
    events.append((sequence, sse_text))
    if len(events) > MAX_STORED_EVENTS:
        del events[: len(events) - MAX_STORED_EVENTS]


def _replay_events(last_event_id: str | None) -> tuple[str | None, list[str]]:
    """Возвращает request_id и события после Last-Event-ID из буфера."""
    parsed = parse_event_id(last_event_id)
    if not parsed:
        return None, []
    rid, last_seq = parsed
    events = EVENT_STORE.get(rid)
    if not events:
        return rid, []
    return rid, [text for seq, text in events if seq > last_seq]


@app.post("/chat/stream")
async def chat_stream(request: ChatRequest, last_event_id: str | None = Header(default=None, alias="Last-Event-ID")) -> StreamingResponse:
    """Стримит ответ агента как последовательность SSE-событий."""
    message = request.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="message is empty")

    # Если пользователь указал source_ids, добавляем явную подсказку в сообщение.
    user_message = message
    if request.source_ids:
        user_message += "\n\nПриоритетные источники: " + ", ".join(request.source_ids)

    messages = build_messages(
        user_message,
        history=request.history,
        sources_dir=SOURCES_DIR,
        context_dir=CONTEXT_DIR,
        base_prompt=SYSTEM_PROMPT,
        sop=SOP,
        include_context=request.include_context,
    )

    replay_request_id, replay_texts = _replay_events(last_event_id)
    if replay_texts:
        # Клиент переподключился: сначала отдаём пропущенные события, затем завершаем.
        async def replay_stream():
            """Асинхронный генератор для replay пропущенных событий."""
            for text in replay_texts:
                yield text

        headers = {
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
        return StreamingResponse(replay_stream(), media_type="text/event-stream", headers=headers)

    request_id = request.request_id or replay_request_id or f"req_{uuid.uuid4().hex[:10]}"
    mock = _resolve_mock(request.mock)

    model_name = os.getenv("OPENAI_MODEL", "gpt-4o")
    started_at = utc_now()
    recorded_events: list[dict[str, Any]] = []
    final_parts: list[str] = []
    structured_requirements: list[dict[str, Any]] = []

    async def event_stream():
        """Асинхронный генератор SSE-строк с heartbeat, id событий и артефактами."""
        seq = 0

        def emit(name: str, data: dict[str, Any]) -> str:
            """Форматирует, нумерует, буферизует и записывает событие."""
            nonlocal seq, structured_requirements
            seq += 1
            event_id = make_event_id(request_id, seq)
            sse_text = format_sse(name, data, event_id=event_id)
            _store_event(request_id, seq, sse_text)
            recorded_events.append(
                {"id": event_id, "seq": seq, "event": name, "data": data}
            )
            if name == "token":
                final_parts.append(str(data.get("delta", "")))
            elif name == "requirements":
                # Структурированное событие — источник истины для requirements.json и.md.
                structured_requirements = normalize_requirements(data)
            return sse_text

        def finalize_artifacts() -> None:
            """Записывает events.jsonl, requirements.json, requirements.md и report.json."""
            write_events_jsonl(request_id, recorded_events)
            final_text = "".join(final_parts)

            # requirements-событие приоритетнее; fallback собирает требования из текста.
            requirements = structured_requirements or build_requirements_from_text(
                final_text,
                extract_verifications(recorded_events),
            )
            write_requirements_document(request_id, requirements)
            report = build_report(
                request_id=request_id,
                question=user_message,
                model=model_name,
                events=recorded_events,
                final_text=final_text,
                requirements=requirements,
                finished_at=utc_now(),
            )
            write_report(request_id, report)

        try:
            async for event in stream_agent(
                messages,
                sources_dir=SOURCES_DIR,
                mock=mock,
                request_id=request_id,
                heartbeat_interval=15.0,
                token_delay_ms=request.token_delay_ms,
                event_delay_min_ms=request.event_delay_min_ms,
                event_delay_max_ms=request.event_delay_max_ms,
            ):
                if event["event"] == "heartbeat":
                    # Комментарий SSE: не участвует в Last-Event-ID и не буферизуется.
                    yield format_sse_comment("ping")
                    continue

                sse_text = emit(event["event"], event["data"])
                yield sse_text
                if event["event"] == "done":
                    finalize_artifacts()
                    return
        except Exception as exc:  # noqa: BLE001 - статус 200 уже отправлен, ошибка уходит событием
            yield emit(
                "error",
                {"request_id": request_id, "error_class": "execution_failed", "message": str(exc)},
            )
            yield emit("done", {"request_id": request_id, "finish_reason": "error"})
            finalize_artifacts()

    headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }
    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)


@app.post("/chat")
async def chat(request: ChatRequest) -> JSONResponse:
    """Возвращает итоговый ответ агента без стриминга (удобно для тестов)."""
    message = request.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="message is empty")

    user_message = message
    if request.source_ids:
        user_message += "\n\nПриоритетные источники: " + ", ".join(request.source_ids)

    messages = build_messages(
        user_message,
        history=request.history,
        sources_dir=SOURCES_DIR,
        context_dir=CONTEXT_DIR,
        base_prompt=SYSTEM_PROMPT,
        sop=SOP,
        include_context=request.include_context,
    )

    request_id = f"req_{uuid.uuid4().hex[:10]}"
    mock = _resolve_mock(request.mock)

    final_parts: list[str] = []
    tool_events: list[dict[str, Any]] = []
    structured_requirements: list[dict[str, Any]] = []
    finish_reason = "error"
    async for event in stream_agent(
        messages,
        sources_dir=SOURCES_DIR,
        mock=mock,
        request_id=request_id,
        token_delay_ms=request.token_delay_ms,
        event_delay_min_ms=request.event_delay_min_ms,
        event_delay_max_ms=request.event_delay_max_ms,
    ):
        if event["event"] == "token":
            final_parts.append(event["data"]["delta"])
        elif event["event"] == "requirements":
            structured_requirements = normalize_requirements(event["data"])
        elif event["event"] in {"tool_start", "tool_end"}:
            tool_events.append(event)
        elif event["event"] == "done":
            finish_reason = event["data"]["finish_reason"]
        elif event["event"] == "error":
            return JSONResponse(status_code=500, content={"request_id": request_id, "error": event["data"]})

    return JSONResponse(
        {
            "request_id": request_id,
            "finish_reason": finish_reason,
            "text": "".join(final_parts),
            "requirements": structured_requirements,
            "tool_events": tool_events,
        }
    )
