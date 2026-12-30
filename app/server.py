"""HTTP API агента требований со стримингом ответов по SSE."""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import Body, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# Загружаем .env до импорта модулей, читающих переменные окружения на уровне модуля.
load_dotenv()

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
from app.classification import load_classification, validate_classification_strict
from app.context import CONTEXT_DIR, SOURCES_DIR, build_messages, clear_source_cache, list_sources, load_source
from app.memory import (
    ConflictDetector,
    GraphMemory,
    LLMExtractionError,
    MemoryIndexer,
    MemoryStore,
    extract_candidate_requirements,
    extract_requirements,
)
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


class RequirementDecisionRequest(BaseModel):
    """Решение по требованию: необязательные причина и автор."""

    reason: str | None = Field(default=None, description="Причина решения")
    decided_by: str | None = Field(default=None, description="Кто принял решение (по умолчанию user)")


class BatchApproveRequest(BaseModel):
    """Массовое утверждение verified-кандидатов."""

    ids: list[str] | None = Field(default=None, description="ID требований; пусто — все verified")
    reason: str | None = Field(default=None, description="Причина/комментарий")
    decided_by: str | None = Field(default=None, description="Кто утвердил (по умолчанию user)")


MAX_SOURCE_CHARS = 512_000
ALLOWED_SOURCE_SUFFIXES = {".txt", ".md"}
FORBIDDEN_NAME_PARTS = (".env", ".key", ".pem", "secrets")
REQUIREMENT_STATUSES = {"needs_review", "verified", "approved", "rejected"}
PATCHABLE_REQUIREMENT_FIELDS = {
    "title",
    "statement",
    "type",
    "domain",
    "nfr_category",
    "constraint_kind",
}
IMMUTABLE_REQUIREMENT_FIELDS = {
    "id",
    "node_id",
    "quote",
    "source_id",
    "char_start",
    "char_end",
    "verification",
    "traceability",
    "source",
}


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
def extract_source_requirements(
    source_id: str,
    engine: str = Query(default="deterministic", description="llm | deterministic"),
) -> dict[str, Any]:
    """Извлекает кандидатов/требования из источника: LLM с fallback на deterministic."""
    engine_name = str(engine or "deterministic").strip().lower()
    if engine_name not in {"llm", "deterministic"}:
        raise HTTPException(status_code=400, detail="engine должен быть llm или deterministic")
    try:
        load_source(source_id, SOURCES_DIR)  # проверка пути и существования
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="source not found")
    except (OSError, UnicodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _, indexer, graph, _ = _memory_bundle()
    indexer.sync()
    request_id = f"extract_{uuid.uuid4().hex[:10]}"

    if engine_name == "deterministic":
        result = extract_requirements(
            source_id, sources_dir=SOURCES_DIR, context_dir=CONTEXT_DIR, graph=graph
        )
        result["engine_requested"] = "deterministic"
        result["engine_used"] = "deterministic"
        result["fallback"] = False
        result["request_id"] = request_id
    else:
        try:
            result = extract_candidate_requirements(
                source_id,
                sources_dir=SOURCES_DIR,
                context_dir=CONTEXT_DIR,
                graph=graph,
                request_id=request_id,
            )
            result["engine_requested"] = "llm"
            result["engine_used"] = "llm"
            result["fallback"] = False
            result["request_id"] = request_id
        except Exception as exc:  # noqa: BLE001 - любой сбой LLM => fallback
            result = extract_requirements(
                source_id, sources_dir=SOURCES_DIR, context_dir=CONTEXT_DIR, graph=graph
            )
            result["engine_requested"] = "llm"
            result["engine_used"] = "deterministic"
            result["fallback"] = True
            result["model"] = None
            result["errors"] = [{"error": str(exc)}]
            result["request_id"] = request_id

    write_requirements_document(request_id, result.get("requirements") or [], out_dir=OUT_DIR)
    return result


@app.get("/classification")
def classification_reference() -> dict[str, Any]:
    """Справочник классификации требований из context/classification.json."""
    data = load_classification(CONTEXT_DIR)
    return {**data, "statuses": sorted(REQUIREMENT_STATUSES)}


@app.get("/requirements")
def stored_requirements(
    status: str | None = Query(default=None),
    type: str | None = Query(default=None),
    domain: str | None = Query(default=None),
    nfr_category: str | None = Query(default=None),
    constraint_kind: str | None = Query(default=None),
) -> dict[str, Any]:
    """Возвращает требования графа с фильтрами по статусу/типу/домену/категории."""
    _, _, graph, _ = _memory_bundle()
    all_items = [normalize_requirement(item, index) for index, item in enumerate(graph.requirements(), start=1)]
    counts = {name: 0 for name in sorted(REQUIREMENT_STATUSES)}
    for item in all_items:
        item_status = str(item.get("status") or "")
        counts[item_status] = counts.get(item_status, 0) + 1

    items = all_items
    if status:
        wanted = str(status).strip()
        items = [item for item in items if str(item.get("status") or "") == wanted]
    if type:
        wanted = str(type).strip()
        items = [item for item in items if str(item.get("type") or "") == wanted]
    if domain:
        wanted = str(domain).strip()
        items = [item for item in items if str(item.get("domain") or "") == wanted]
    if nfr_category:
        wanted = str(nfr_category).strip()
        items = [item for item in items if str(item.get("nfr_category") or "") == wanted]
    if constraint_kind:
        wanted = str(constraint_kind).strip()
        items = [item for item in items if str(item.get("constraint_kind") or "") == wanted]

    return {
        "requirements": items,
        "total": len(all_items),
        "filtered": len(items),
        "counts": counts,
    }


@app.get("/requirements/{req_id}/decisions")
def requirement_decisions(req_id: str) -> dict[str, Any]:
    """Журнал решений (Decision) по требованию."""
    _, _, graph, _ = _memory_bundle()
    requirement = graph.get_requirement(req_id)
    if requirement is None:
        raise HTTPException(status_code=404, detail="requirement not found")
    return {"requirement_id": requirement["id"], "decisions": graph.requirement_decisions(req_id)}


@app.patch("/requirements/{req_id}")
def patch_requirement(req_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Редактирует формулировку и классификацию; цитата и источник неизменяемы."""
    _, _, graph, _ = _memory_bundle()
    existing = graph.get_requirement(req_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="requirement not found")
    immutable = sorted(set(payload) & IMMUTABLE_REQUIREMENT_FIELDS)
    if immutable:
        raise HTTPException(
            status_code=409,
            detail="Неизменяемые поля цитаты/источника: " + ", ".join(immutable),
        )
    unknown = sorted(set(payload) - PATCHABLE_REQUIREMENT_FIELDS)
    if unknown:
        raise HTTPException(status_code=400, detail="Неизвестные поля: " + ", ".join(unknown))
    if not payload:
        raise HTTPException(status_code=400, detail="Нет полей для редактирования")
    if str(existing.get("status") or "") == "rejected":
        raise HTTPException(status_code=409, detail="Отклонённое требование нельзя редактировать")

    updates: dict[str, Any] = {}
    if "title" in payload:
        title = str(payload.get("title") or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="title не может быть пустым")
        updates["title"] = title
    if "statement" in payload:
        statement = str(payload.get("statement") or "").strip()
        if not statement:
            raise HTTPException(status_code=400, detail="statement не может быть пустым")
        updates["statement"] = statement

    classification_raw = {
        "type": existing.get("type"),
        "domain": existing.get("domain"),
        "nfr_category": existing.get("nfr_category"),
        "constraint_kind": existing.get("constraint_kind"),
    }
    for key in ("type", "domain", "nfr_category", "constraint_kind"):
        if key in payload:
            classification_raw[key] = payload.get(key)
    try:
        validated = validate_classification_strict(classification_raw, load_classification(CONTEXT_DIR))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    updates.update(validated)

    try:
        updated = graph.update_requirement(existing["node_id"], updates, decided_by="user")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if updated is None:
        raise HTTPException(status_code=404, detail="requirement not found")
    return {"status": "OK", "requirement": normalize_requirement(updated)}


def _decide(req_id: str, action: str, request: RequirementDecisionRequest | None) -> dict[str, Any]:
    _, _, graph, _ = _memory_bundle()
    decided_by = (request.decided_by if request else None) or "user"
    reason = request.reason if request else None
    try:
        updated = graph.decide_requirement(req_id, action, decided_by=decided_by, reason=reason)
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if updated is None:
        raise HTTPException(status_code=404, detail="requirement not found")
    return {
        "status": "OK",
        "requirement": normalize_requirement(updated),
        "decisions": graph.requirement_decisions(req_id),
    }


@app.post("/requirements/{req_id}/approve")
def approve_requirement(
    req_id: str, request: RequirementDecisionRequest | None = None
) -> dict[str, Any]:
    """Утверждает verified-кандидата; фиксирует Decision и журнал (идемпотентно)."""
    return _decide(req_id, "approve", request)


@app.post("/requirements/{req_id}/reject")
def reject_requirement(
    req_id: str, request: RequirementDecisionRequest | None = None
) -> dict[str, Any]:
    """Отклоняет verified-кандидата; решение обратимо и фиксируется в журнале."""
    return _decide(req_id, "reject", request)


@app.post("/requirements/batch_approve")
def batch_approve_requirements(request: BatchApproveRequest | None = None) -> dict[str, Any]:
    """Массово утверждает verified-кандидатов; не-verified пропускаются."""
    _, _, graph, _ = _memory_bundle()
    decided_by = (request.decided_by if request else None) or "user"
    reason = request.reason if request else None
    if request is None or not request.ids:
        result = graph.approve_all_verified(decided_by=decided_by, reason=reason)
        return {"status": "OK", **result}
    approved: list[str] = []
    skipped: list[dict[str, Any]] = []
    for identifier in request.ids:
        requirement = graph.get_requirement(identifier)
        if requirement is None:
            skipped.append({"id": identifier, "reason": "not_found"})
            continue
        if str(requirement.get("status") or "") == "approved":
            approved.append(requirement["id"])
            continue
        if str(requirement.get("status") or "") != "verified":
            skipped.append({"id": requirement["id"], "reason": str(requirement.get("status") or "unknown")})
            continue
        try:
            graph.decide_requirement(
                requirement["node_id"], "approve", decided_by=decided_by, reason=reason
            )
        except (PermissionError, ValueError) as exc:
            skipped.append({"id": requirement["id"], "reason": str(exc)})
            continue
        approved.append(requirement["id"])
    return {"status": "OK", "approved": approved, "skipped": skipped}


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
