"""HTTP API агента требований со стримингом ответов по SSE."""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent_core import SOP, SYSTEM_PROMPT, stream_agent
from app.artifacts import (
    OUT_DIR,
    build_report,
    extract_verifications,
    utc_now,
    write_conflicts,
    write_events_jsonl,
    write_report,
    write_requirements_document,
)
from app.context import CONTEXT_DIR, SOURCES_DIR, build_messages, clear_source_cache, list_sources, load_source
from app.memory import ConflictDetector, GraphMemory, MemoryIndexer, MemoryStore, extract_requirements
from app.requirements_doc import build_requirements_from_text, normalize_requirement, normalize_requirements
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
    query_mode: str = Field(default="auto", description="'auto' | 'requirements' | 'conflicts'")


class SourceUploadRequest(BaseModel):
    """Загрузка нового файла-источника (meeting) в каталог sources/."""

    source_id: str = Field(..., min_length=1, description="Имя файла, например meeting_03.txt")
    content: str = Field(..., description="Текст файла в UTF-8")
    overwrite: bool = Field(default=False, description="Разрешить перезапись существующего файла")


MAX_SOURCE_CHARS = 512_000
ALLOWED_SOURCE_SUFFIXES = {".txt", ".md"}
FORBIDDEN_NAME_PARTS = (".env", ".key", ".pem", "secrets")


def _safe_source_name(raw_name: str) -> str:
    """Проверяет имя загружаемого файла: без путей, только .txt/.md, без секретов."""
    raw = str(raw_name).strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw or len(raw) > 120:
        raise HTTPException(status_code=400, detail="Недопустимое имя файла")
    name = Path(raw).name
    if not name or name.startswith("."):
        raise HTTPException(status_code=400, detail="Недопустимое имя файла")
    if Path(name).suffix.lower() not in ALLOWED_SOURCE_SUFFIXES:
        raise HTTPException(status_code=400, detail="Разрешены только файлы .txt и .md")
    lowered = name.lower()
    if any(part in lowered for part in FORBIDDEN_NAME_PARTS):
        raise HTTPException(status_code=400, detail="Имя файла запрещено политикой безопасности")
    if not all(ch.isalnum() or ch in "._- ()" for ch in name):
        raise HTTPException(status_code=400, detail="Имя файла содержит недопустимые символы")
    return name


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


@app.post("/sources")
def upload_source(request: SourceUploadRequest) -> dict[str, Any]:
    """Добавляет новый meeting-файл в sources/, сбрасывает кэш и обновляет индекс памяти."""
    source_id = _safe_source_name(request.source_id)
    if len(request.content) > MAX_SOURCE_CHARS:
        raise HTTPException(status_code=413, detail="Файл слишком большой (лимит 512 000 символов)")

    target = (SOURCES_DIR / source_id).resolve()
    if SOURCES_DIR.resolve() not in target.parents:
        raise HTTPException(status_code=400, detail="Путь выходит за пределы sources/")
    if target.exists() and not request.overwrite:
        raise HTTPException(status_code=409, detail="Файл уже существует; подтвердите перезапись")

    target.write_text(request.content, encoding="utf-8", newline="")
    clear_source_cache()
    _, indexer, _, _ = _memory_bundle()
    indexer.sync()
    stat = target.stat()
    return {
        "status": "OK",
        "source_id": source_id,
        "size_bytes": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "latest_source_id": indexer.latest_source_id(),
    }


@app.post("/sources/{source_id}/extract")
def extract_source_requirements(source_id: str) -> dict[str, Any]:
    """Извлекает подтверждённые требования из одного источника и сохраняет их в граф."""
    try:
        load_source(source_id, SOURCES_DIR)  # проверка пути и существования
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="source not found")
    except (OSError, UnicodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _, indexer, graph, _ = _memory_bundle()
    indexer.sync()
    return extract_requirements(source_id, sources_dir=SOURCES_DIR, context_dir=CONTEXT_DIR, graph=graph)


@app.get("/requirements")
def stored_requirements() -> dict[str, Any]:
    """Возвращает все извлечённые и подтверждённые требования из графа памяти."""
    store, _, graph, _ = _memory_bundle()
    items: list[dict[str, Any]] = []
    for quote in graph.confirmed_quotes():
        req = store.get_node(quote.get("requirement_id") or "") if quote.get("requirement_id") else None
        req = req or {}
        items.append(
            normalize_requirement(
                {
                    "id": req.get("req_id") or "",
                    "title": req.get("title") or quote["quote"],
                    "user_story": req.get("user_story") or {},
                    "acceptance_criteria": req.get("acceptance_criteria") or {},
                    "traceability": {
                        "source_id": quote["source_id"],
                        "char_start": quote["char_start"],
                        "char_end": quote["char_end"],
                        "quote": quote["quote"],
                        "verification": "OK",
                    },
                    "priority": req.get("priority") or "Must",
                    "status": req.get("status") or "verified",
                    "attributed_to": quote.get("attributed_to") or req.get("attributed_to"),
                    "owned_by": req.get("owned_by") or quote.get("owned_by"),
                    "conflicts_with": req.get("conflicts_with") or [],
                    "open_questions": req.get("open_questions") or [],
                }
            )
        )
    items.sort(key=lambda item: (str(item["traceability"]["source_id"]), int(item["traceability"]["char_start"] or 0)))
    return {"requirements": items}


def _resolve_mock(request_mock: bool | None) -> bool:
    """Определяет, использовать ли mock-режим."""
    if request_mock is not None:
        return request_mock
    return os.getenv("MOCK_LLM", "").strip() in {"1", "true", "yes"}


def _memory_bundle() -> tuple[MemoryStore, MemoryIndexer, GraphMemory, ConflictDetector]:
    """Создаёт подключение к персистентной памяти (SQLite в OUT_DIR или MEMORY_DB)."""
    db_path = Path(os.getenv("MEMORY_DB", str(OUT_DIR / "memory.sqlite")))
    store = MemoryStore(db_path)
    indexer = MemoryIndexer(store, sources_dir=SOURCES_DIR, context_dir=CONTEXT_DIR)
    graph = GraphMemory(store, sources_dir=SOURCES_DIR, context_dir=CONTEXT_DIR)
    detector = ConflictDetector(store, indexer=indexer, graph=graph)
    return store, indexer, graph, detector


def _use_conflicts(message: str, mode: str) -> bool:
    """В auto-режиме включаем поиск противоречий по ключевому слову в запросе."""
    if mode == "conflicts":
        return True
    if mode == "requirements":
        return False
    return "противореч" in message.lower()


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

    conflicts_payload: dict[str, Any] | None = None
    memory_detector: ConflictDetector | None = None
    if _use_conflicts(message, request.query_mode):
        _, _, _, memory_detector = _memory_bundle()
        conflicts_payload = memory_detector.detect()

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
            write_events_jsonl(request_id, recorded_events, out_dir=OUT_DIR)
            final_text = "".join(final_parts)

            # requirements-событие приоритетнее; fallback собирает требования из текста.
            requirements = structured_requirements or build_requirements_from_text(
                final_text,
                extract_verifications(recorded_events),
            )
            write_requirements_document(request_id, requirements, out_dir=OUT_DIR)
            report = build_report(
                request_id=request_id,
                question=user_message,
                model=model_name,
                events=recorded_events,
                final_text=final_text,
                requirements=requirements,
                finished_at=utc_now(),
            )
            write_report(request_id, report, out_dir=OUT_DIR)
            if conflicts_payload is not None:
                write_conflicts(request_id, conflicts_payload, out_dir=OUT_DIR)
                _, _, graph, _ = _memory_bundle()
                for item in requirements:
                    if item.get("traceability", {}).get("verification") == "OK":
                        graph.commit_requirement(item)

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
                memory=memory_detector,
                conflicts_payload=conflicts_payload,
            ):
                if event["event"] == "heartbeat":
                    # Комментарий SSE: не участвует в Last-Event-ID и не буферизуется.
                    yield format_sse_comment("ping")
                    continue

                sse_text = emit(event["event"], event["data"])
                yield sse_text
                if event["event"] == "meta" and conflicts_payload is not None:
                    yield emit("conflicts", {"request_id": request_id, **conflicts_payload})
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

    conflicts_payload: dict[str, Any] | None = None
    memory_detector: ConflictDetector | None = None
    if _use_conflicts(message, request.query_mode):
        _, _, _, memory_detector = _memory_bundle()
        conflicts_payload = memory_detector.detect()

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
        memory=memory_detector,
        conflicts_payload=conflicts_payload,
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
            "conflicts": conflicts_payload,
            "tool_events": tool_events,
        }
    )


@app.get("/memory/status")
def memory_status() -> dict[str, Any]:
    """Состояние индекса и графа памяти."""
    store, indexer, _, _ = _memory_bundle()
    indexer.sync()
    return {
        "sources": store.all_source_meta(),
        "chunks": store.chunk_count(),
        "nodes": store.node_count(),
        "edges": store.edge_count(),
        "latest_source_id": indexer.latest_source_id(),
    }


@app.get("/memory/requirements")
def memory_requirements() -> dict[str, Any]:
    """Ранее подтверждённые цитаты/требования из графа (с повторной верификацией)."""
    _, _, graph, _ = _memory_bundle()
    return {"requirements": graph.confirmed_quotes()}


@app.get("/memory/conflicts")
def memory_conflicts() -> dict[str, Any]:
    """Зафиксированные в графе противоречия с цитатами обеих сторон."""
    store, _, graph, _ = _memory_bundle()
    items: list[dict[str, Any]] = []
    for conflict in graph.conflicts():
        item = dict(conflict)
        for key in ("new_quote_id", "old_quote_id"):
            node = store.get_node(conflict.get(key, ""))
            if node:
                item[key.replace("_id", "")] = node
        items.append(item)
    return {"conflicts": items}


@app.post("/memory/reset")
def memory_reset() -> dict[str, Any]:
    """Очищает требования, конфликты и решения; sources/ и индекс сохраняются."""
    store, _, _, _ = _memory_bundle()
    cleared = store.clear_graph()
    return {
        "status": "OK",
        "cleared": cleared,
        "remaining": {
            "nodes": store.node_count(),
            "edges": store.edge_count(),
            "sources": len(store.all_source_meta()),
            "chunks": store.chunk_count(),
        },
    }
