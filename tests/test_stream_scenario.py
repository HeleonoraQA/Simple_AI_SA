"""Тесты сборки промпта и воспроизводимого SSE-сценария."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from app.agent_core import SOP, SYSTEM_PROMPT, stream_agent_events
from app.context import CONTEXT_DIR, SOURCES_DIR, build_messages


def test_build_messages_includes_context_and_sources() -> None:
    """Системный промпт содержит SOP, проектный контекст и манифест источников."""
    messages = build_messages(
        "извлеки требования из meeting_01.txt про авторизацию",
        history=[{"role": "assistant", "content": "Уточните тему"}],
        sources_dir=SOURCES_DIR,
        context_dir=CONTEXT_DIR,
        base_prompt=SYSTEM_PROMPT,
        sop=SOP,
    )

    assert messages[0]["role"] == "system"
    system = messages[0]["content"]

    assert "## SOP" in system
    assert "## Шаблон вывода" in system
    assert "## Глоссарий" in system
    assert "## Стейкхолдеры" in system
    assert "meeting_01.txt" in system

    assert messages[1] == {"role": "assistant", "content": "Уточните тему"}
    assert messages[-1]["role"] == "user"


def test_build_messages_excludes_project_context_when_disabled() -> None:
    """При include_context=False файлы context/ не попадают в системный промпт."""
    messages = build_messages(
        "извлеки требования из meeting_01.txt про авторизацию",
        history=None,
        sources_dir=SOURCES_DIR,
        context_dir=CONTEXT_DIR,
        base_prompt=SYSTEM_PROMPT,
        sop=SOP,
        include_context=False,
    )

    system = messages[0]["content"]
    assert "## SOP" in system
    assert "## Шаблон вывода" not in system
    assert "## Глоссарий" not in system
    assert "## Стейкхолдеры" not in system
    # Манифест источников и граница доверия остаются.
    assert "meeting_01.txt" in system
    assert "## Граница доверия" in system


def test_mock_stream_scenario() -> None:
    """Воспроизводимый сценарий отдаёт события в нужном порядке."""
    messages = build_messages(
        "извлеки требования из meeting_01.txt про авторизацию",
        history=None,
        sources_dir=SOURCES_DIR,
        context_dir=CONTEXT_DIR,
        base_prompt=SYSTEM_PROMPT,
        sop=SOP,
    )
    events = list(stream_agent_events(messages, sources_dir=SOURCES_DIR, mock=True, request_id="req_test"))
    names = [e["event"] for e in events]

    assert names.count("meta") == 1
    assert names.count("done") == 1
    assert names[-1] == "done"

    first_tool_start = names.index("tool_start")
    first_tool_end = names.index("tool_end")
    first_requirements = names.index("requirements")
    first_token = names.index("token")
    assert first_tool_start < first_tool_end < first_requirements < first_token

    start_event = events[first_tool_start]
    end_event = events[first_tool_end]
    assert start_event["data"]["tool_call_id"] == end_event["data"]["tool_call_id"]
    assert start_event["data"]["name"] == "verify_exact_quote"
    assert end_event["data"]["result"]["status"] == "OK"
    assert end_event["data"]["result"]["source_id"] == "meeting_01.txt"

    requirements = events[first_requirements]["data"]["requirements"]
    assert len(requirements) == 1
    assert requirements[0]["id"] == "REQ-001"
    assert requirements[0]["title"] == "Авторизация через SSO"
    assert requirements[0]["user_story"]["role"] == "пользователь личного кабинета"
    assert requirements[0]["acceptance_criteria"]["when"] == "он выбирает вход через SSO"
    assert requirements[0]["traceability"]["char_start"] == 97
    assert requirements[0]["traceability"]["char_end"] == 152
    assert requirements[0]["traceability"]["verification"] == "OK"
    assert requirements[0]["open_questions"][0]["owner"] == "Мария (Security)"

    tokens = "".join(e["data"]["delta"] for e in events if e["event"] == "token")
    assert "REQ-001" in tokens
    assert "char_start" in tokens
    assert "verify_exact_quote" in tokens
    assert events[-1]["data"]["finish_reason"] == "stop"


def test_mock_stream_async_generator() -> None:
    """Асинхронный генератор отдаёт те же события, что и синхронный."""
    from app.agent_core import stream_agent

    messages = build_messages(
        "извлеки требования из meeting_01.txt про авторизацию",
        history=None,
        sources_dir=SOURCES_DIR,
        context_dir=CONTEXT_DIR,
        base_prompt=SYSTEM_PROMPT,
        sop=SOP,
    )

    async def collect() -> list[str]:
        return [e["event"] async for e in stream_agent(messages, sources_dir=SOURCES_DIR, mock=True, request_id="req_async")]

    names = asyncio.run(collect())
    assert names.count("meta") == 1
    assert names.count("done") == 1
    assert names.index("tool_start") < names.index("tool_end") < names.index("token")
    assert names[-1] == "done"



def test_http_sse_endpoint() -> None:
    """HTTP-эндпоинт возвращает SSE-поток с ожидаемыми событиями."""
    from fastapi.testclient import TestClient

    from app.server import app

    client = TestClient(app)
    assert client.get("/health").json() == {"status": "ok"}

    response = client.post(
        "/chat/stream",
        json={
            "message": "извлеки требования из meeting_01.txt про авторизацию",
            "mock": True,
        },
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")

    text = response.text
    assert "event: meta" in text
    assert "event: tool_start" in text
    assert "event: tool_end" in text
    assert "event: token" in text
    assert "event: done" in text
    assert text.rstrip().endswith("}")  # последнее событие — JSON в data:



def test_sse_event_ids() -> None:
    """SSE-события получают id вида <request_id>:<n>."""
    from fastapi.testclient import TestClient

    from app.server import app

    client = TestClient(app)
    response = client.post(
        "/chat/stream",
        json={
            "message": "извлеки требования из meeting_01.txt про авторизацию",
            "mock": True,
            "request_id": "req_fixed",
        },
    )
    text = response.text
    assert "id: req_fixed:1" in text
    assert "id: req_fixed:2" in text
    assert "event: done" in text


def test_sse_replay_by_last_event_id() -> None:
    """По Last-Event-ID клиент получает только пропущенные события."""
    from fastapi.testclient import TestClient

    from app.server import app

    client = TestClient(app)
    request_id = "req_replay"
    client.post(
        "/chat/stream",
        json={
            "message": "извлекиRequirements из meeting_01.txt про авторизацию",
            "mock": True,
            "request_id": request_id,
        },
    )

    response = client.post(
        "/chat/stream",
        json={"message": "reconnect", "mock": True},
        headers={"Last-Event-ID": f"{request_id}:1"},
    )
    text = response.text
    assert text.count("event:") >= 1
    assert "id: req_replay:2" in text
    assert "id: req_replay:1\n" not in text



def test_heartbeat_on_silence(monkeypatch) -> None:
    """Если события долго не приходят, асинхронный генератор отдаёт heartbeat."""
    import asyncio
    import time
    from typing import Any

    import app.agent_core as core

    async def collect() -> list[str]:
        def slow_events(*args: Any, **kwargs: Any):
            yield {"event": "meta", "data": {"request_id": "hb"}}
            time.sleep(0.05)
            yield {"event": "done", "data": {"request_id": "hb", "finish_reason": "stop"}}

        monkeypatch.setattr(core, "stream_agent_events", slow_events)
        names: list[str] = []
        async for event in core.stream_agent([], mock=False, request_id="hb", heartbeat_interval=0.01):
            names.append(event["event"])
        return names

    names = asyncio.run(collect())
    assert "heartbeat" in names



def test_web_client_is_served() -> None:
    """Корневой URL отдаёт веб-клиент, а static — его JS/CSS."""
    from fastapi.testclient import TestClient

    from app.server import app

    client = TestClient(app)
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Агент-аналитик требований" in response.text
    assert 'id="upload-file"' in response.text
    assert 'id="extract-btn"' in response.text
    assert 'id="view-btn"' in response.text
    assert 'id="stored-requirements"' in response.text
    assert 'id="event-feed"' not in response.text
    assert 'id="mock"' not in response.text
    assert 'id="request-id"' not in response.text
    assert 'src="/static/app.js"' in response.text

    js = client.get("/static/app.js")
    assert js.status_code == 200
    assert "extractRequirements" in js.text
    assert "viewStoredRequirements" in js.text
    assert "getReader()" not in js.text
    assert "event_delay_min_ms" not in js.text

    css = client.get("/static/styles.css")
    assert css.status_code == 200
    assert "mark" in css.text


def test_source_content_endpoint() -> None:
    """Веб-клиент может получить текст источника для подсветки цитаты."""
    from fastapi.testclient import TestClient

    from app.server import app

    client = TestClient(app)
    response = client.get("/sources/meeting_01.txt")
    assert response.status_code == 200
    payload = response.json()
    assert payload["source_id"] == "meeting_01.txt"
    assert "Пользователи должны проходить аутентификацию через SSO." in payload["content"]
    assert payload["total_chars"] == len(payload["content"])

    missing = client.get("/sources/no_such_file.txt")
    assert missing.status_code == 404

    traversal = client.get("/sources/%2e%2e%2fcontext%2ftemplate.md")
    assert traversal.status_code in {400, 404}


def test_mock_token_delay_option() -> None:
    """Задержка между токенами включается только по явному параметру."""
    messages = build_messages(
        "извлеки требования из meeting_01.txt про авторизацию",
        history=None,
        sources_dir=SOURCES_DIR,
        context_dir=CONTEXT_DIR,
        base_prompt=SYSTEM_PROMPT,
        sop=SOP,
    )
    events = list(
        stream_agent_events(
            messages,
            sources_dir=SOURCES_DIR,
            mock=True,
            request_id="req_delay",
            token_delay_ms=1,
        )
    )
    assert [e["event"] for e in events].count("token") > 5
    assert events[-1]["data"]["finish_reason"] == "stop"


def test_event_delay_between_all_events() -> None:
    """Медленный режим выдерживает паузу между всеми событиями, включая done."""
    messages = build_messages(
        "извлеки требования из meeting_01.txt про авторизацию",
        history=None,
        sources_dir=SOURCES_DIR,
        context_dir=CONTEXT_DIR,
        base_prompt=SYSTEM_PROMPT,
        sop=SOP,
    )
    started = time.monotonic()
    events = list(
        stream_agent_events(
            messages,
            sources_dir=SOURCES_DIR,
            mock=True,
            request_id="req_slow",
            event_delay_min_ms=5,
            event_delay_max_ms=5,
        )
    )
    elapsed = time.monotonic() - started

    names = [e["event"] for e in events]
    assert names[0] == "meta"
    assert names[-1] == "done"
    assert "requirements" in names
    # Одна пауза между каждой парой событий: 18 пауз по 5 мс.
    assert elapsed >= 0.08


def test_source_cache_refreshes_when_file_changes(tmp_path) -> None:
    """Кэш источника инвалидируется, если файл изменился на диске."""
    from app.context import clear_source_cache, load_source

    source = tmp_path / "meeting_01.txt"
    source.write_text("Версия 1: нужен SSO.", encoding="utf-8")
    clear_source_cache()

    assert load_source("meeting_01.txt", tmp_path) == "Версия 1: нужен SSO."

    # Изменяем файл: следующий вызов должен вернуть новый текст, а не кэш.
    source.write_text("Версия 2: нужен SSO и MFA.", encoding="utf-8")
    assert load_source("meeting_01.txt", tmp_path) == "Версия 2: нужен SSO и MFA."


def test_source_cache_invalidates_deleted_file(tmp_path) -> None:
    """Удаление файла очищает запись кэша и даёт FileNotFoundError."""
    import pytest

    from app.context import clear_source_cache, load_source

    source = tmp_path / "note.txt"
    source.write_text("временный текст", encoding="utf-8")
    clear_source_cache()

    assert load_source("note.txt", tmp_path) == "временный текст"
    source.unlink()

    with pytest.raises(FileNotFoundError):
        load_source("note.txt", tmp_path)


def test_build_requirements_from_text_with_verification() -> None:
    """Fallback собирает требование из финального текста и подтверждённой цитаты."""
    from app.requirements_doc import build_requirements_from_text

    text = (
        "**REQ-001 (Авторизация)**\n"
        "- User Story: Как пользователь, я хочу вход через SSO, чтобы работать.\n"
        "  - Given пользователь не авторизован\n"
        "  - When он выбирает вход через SSO\n"
        "  - Then система аутентифицирует его\n"
    )
    verification = {
        "source_id": "meeting_01.txt",
        "char_start": 97,
        "char_end": 152,
        "quote": "Пользователи должны проходить аутентификацию через SSO.",
        "verification": "OK",
    }

    requirements = build_requirements_from_text(text, [verification])
    assert len(requirements) == 1
    assert requirements[0]["id"] == "REQ-001"
    assert requirements[0]["title"] == "Авторизация"
    assert requirements[0]["user_story"]["goal"] == "вход через SSO"
    assert requirements[0]["acceptance_criteria"]["when"] == "он выбирает вход через SSO"
    assert requirements[0]["traceability"]["char_start"] == 97
    assert requirements[0]["traceability"]["verification"] == "OK"


def test_sse_stream_writes_artifacts(tmp_path, monkeypatch) -> None:
    """SSE-поток сохраняет события, структурированные требования и отчёт."""
    import json

    from fastapi.testclient import TestClient

    import app.artifacts as artifacts
    import app.server as server

    monkeypatch.setattr(artifacts, "OUT_DIR", tmp_path)
    monkeypatch.setattr(server, "OUT_DIR", tmp_path, raising=False)

    client = TestClient(server.app)
    request_id = "req_artifacts"
    response = client.post(
        "/chat/stream",
        json={
            "message": "извлеки требования из meeting_01.txt про авторизацию",
            "mock": True,
            "request_id": request_id,
        },
    )
    assert response.status_code == 200

    out = tmp_path / request_id
    assert (out / "events.jsonl").exists()
    assert (out / "requirements.json").exists()
    assert (out / "requirements.md").exists()
    assert (out / "report.json").exists()

    structured = json.loads((out / "requirements.json").read_text(encoding="utf-8"))
    assert len(structured) == 1
    assert structured[0]["id"] == "REQ-001"
    assert structured[0]["title"] == "Авторизация через SSO"
    assert structured[0]["user_story"]["goal"] == "входить через SSO"
    assert structured[0]["acceptance_criteria"]["given"] == "пользователь не авторизован"
    assert structured[0]["acceptance_criteria"]["when"] == "он выбирает вход через SSO"
    assert structured[0]["acceptance_criteria"]["then"] == (
        "система аутентифицирует его через корпоративного провайдера SSO"
    )
    assert structured[0]["traceability"]["source_id"] == "meeting_01.txt"
    assert structured[0]["traceability"]["char_start"] == 97
    assert structured[0]["traceability"]["char_end"] == 152
    assert structured[0]["traceability"]["quote"] == "Пользователи должны проходить аутентификацию через SSO."
    assert structured[0]["traceability"]["verification"] == "OK"
    assert structured[0]["priority"] == "Must"
    assert structured[0]["status"] == "verified"
    assert structured[0]["open_questions"][0]["owner"] == "Мария (Security)"

    markdown = (out / "requirements.md").read_text(encoding="utf-8")
    assert "## REQ-001: Авторизация через SSO" in markdown
    assert "- **User Story:** Как пользователь личного кабинета" in markdown
    assert "- **Given** пользователь не авторизован" in markdown
    assert "- **When** он выбирает вход через SSO" in markdown
    assert "- **Then** система аутентифицирует" in markdown
    assert "source_id: meeting_01.txt" in markdown
    assert "char_start: 97" in markdown
    assert "char_end: 152" in markdown
    assert "verification: OK" in markdown
    assert "## Открытые вопросы" in markdown
    assert "Требуется ли MFA после входа через SSO?" in markdown

    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert report["request_id"] == request_id
    assert report["finish_reason"] == "stop"
    assert len(report["requirements"]) == 1
    assert report["requirements"][0]["id"] == "REQ-001"
    assert report["requirements"][0]["traceability"]["source_id"] == "meeting_01.txt"
    # Плоские поля сохранены для совместимости.
    assert report["requirements"][0]["source_id"] == "meeting_01.txt"
    assert report["requirements"][0]["verification"] == "OK"

