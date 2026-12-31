"""Тесты загрузки meeting-файлов, извлечения и просмотра требований."""

from __future__ import annotations

import json
from pathlib import Path

from app.agent_core import verify_exact_quote


def _setup(tmp_path, monkeypatch):
    import app.memory.candidate_extractor as candidate_extractor
    import app.server as server

    # По умолчанию извлечение идёт через LLM; здесь имитируем её недоступность,
    # чтобы проверить автоматический детерминированный fallback.
    monkeypatch.setattr(
        candidate_extractor,
        "_default_client",
        lambda: (_ for _ in ()).throw(RuntimeError("LLM unavailable")),
    )
    sources = tmp_path / "sources"
    sources.mkdir()
    monkeypatch.setattr(server, "SOURCES_DIR", sources)
    monkeypatch.setattr(server, "OUT_DIR", tmp_path / "out")
    monkeypatch.setenv("MEMORY_DB", str(tmp_path / "db" / "memory.sqlite"))
    from fastapi.testclient import TestClient

    return TestClient(server.app), sources


def test_upload_extract_and_view_requirements(tmp_path, monkeypatch) -> None:
    """Новый файл добавляется, из него извлекаются требования, они доступны для просмотра."""
    client, sources = _setup(tmp_path, monkeypatch)
    content = (
        "[10:00] Иван (PM): Сессию proposing хранить 12 часов бездействия.\n"
        "[10:05] Мария (Security): Политика доступа: для админов второй фактор обязателен.\n"
    )

    uploaded = client.post(
        "/sources",
        json={"source_id": "meeting_03.txt", "content": content, "overwrite": False},
    )
    assert uploaded.status_code == 200
    body = uploaded.json()
    assert body["source_id"] == "meeting_03.txt"
    assert body["size_bytes"] == len(content.encode("utf-8"))
    assert body["latest_source_id"] == "meeting_03.txt"
    assert (sources / "meeting_03.txt").read_text(encoding="utf-8") == content
    assert "meeting_03.txt" in {s["source_id"] for s in client.get("/sources").json()["sources"]}

    extracted = client.post("/sources/meeting_03.txt/extract")
    assert extracted.status_code == 200
    requirements = extracted.json()["requirements"]
    assert len(requirements) == 2
    assert [r["id"] for r in requirements] == ["REQ-001", "REQ-002"]
    assert requirements[0]["attributed_to"] == "Иван (PM)"
    assert requirements[1]["attributed_to"] == "Мария (Security)"
    assert requirements[1]["owned_by"] == "Мария (Security)"

    for req in requirements:
        trace = req["traceability"]
        assert trace["source_id"] == "meeting_03.txt"
        assert trace["verification"] == "OK"
        assert trace["quote"] in content
        assert content[trace["char_start"] : trace["char_end"]] == trace["quote"]
        assert verify_exact_quote("meeting_03.txt", trace["quote"], sources)["status"] == "OK"

    stored = client.get("/requirements").json()["requirements"]
    assert len(stored) == 2
    assert {r["traceability"]["quote"] for r in stored} == {
        r["traceability"]["quote"] for r in requirements
    }
    assert all(r["traceability"]["verification"] == "OK" for r in stored)

    # Требования извлекаются и из обычного текстового файла без атрибуции спикера.
    assert client.post(
        "/sources",
        json={"source_id": "notes.md", "content": "Резервное копирование раз в сутки.\n"},
    ).status_code == 200
    notes = client.post("/sources/notes.md/extract").json()["requirements"]
    assert len(notes) == 1
    assert notes[0]["attributed_to"] is None
    assert notes[0]["traceability"]["quote"] == "Резервное копирование раз в сутки."
    assert len(client.get("/requirements").json()["requirements"]) == 3


def test_reset_memory_clears_requirements_conflicts_and_decisions(tmp_path, monkeypatch) -> None:
    """Кнопка очистки удаляет граф (требования/конфликты/решения), не трогая sources/ и индекс."""
    client, sources = _setup(tmp_path, monkeypatch)
    import app.server as server

    first = "[10:00] Иван (PM): Сессию proposing хранить 30 минут бездействия.\n"
    second = "[10:05] Иван (PM): Сессию proposing хранить 12 часов бездействия.\n"
    for name, content in (("meeting_01.txt", first), ("meeting_02.txt", second)):
        assert client.post(
            "/sources", json={"source_id": name, "content": content}
        ).status_code == 200
        assert client.post(f"/sources/{name}/extract").status_code == 200

    store, _, graph, _ = server._memory_bundle()
    quotes = graph.confirmed_quotes()
    old = next(q for q in quotes if q["source_id"] == "meeting_01.txt")
    new = next(q for q in quotes if q["source_id"] == "meeting_02.txt")
    conflict = graph.record_conflict(new, old, reason="Разные значения таймаута", score=1.0)
    graph.record_decision(
        conflict,
        description="Оставить 30 минут",
        chosen=old,
        rejected=new,
        decided_by="Мария (Security)",
    )

    before = client.get("/memory/status").json()
    assert before["nodes"] > 0 and before["edges"] > 0
    assert before["chunks"] > 0
    assert len(client.get("/requirements").json()["requirements"]) == 2
    assert len(client.get("/memory/conflicts").json()["conflicts"]) == 1
    assert len(store.nodes_by_kind("Decision")) == 1

    reset = client.post("/memory/reset")
    assert reset.status_code == 200
    body = reset.json()
    assert body["status"] == "OK"
    assert body["cleared"]["nodes"] == before["nodes"]
    assert body["cleared"]["edges"] == before["edges"]
    assert body["remaining"]["nodes"] == 0
    assert body["remaining"]["edges"] == 0
    assert body["remaining"]["sources"] == 2
    assert body["remaining"]["chunks"] == before["chunks"]

    assert client.get("/requirements").json()["requirements"] == []
    assert client.get("/memory/conflicts").json()["conflicts"] == []
    assert client.get("/memory/requirements").json()["requirements"] == []
    assert store.nodes_by_kind("Decision") == []
    # sources/ не изменён, индекс и source_meta сохранены.
    assert (sources / "meeting_01.txt").read_text(encoding="utf-8") == first
    assert (sources / "meeting_02.txt").read_text(encoding="utf-8") == second
    assert {item["source_id"] for item in client.get("/memory/status").json()["sources"]} == {
        "meeting_01.txt",
        "meeting_02.txt",
    }

    # После очистки требования снова извлекаются из того же источника.
    extracted = client.post("/sources/meeting_01.txt/extract").json()["requirements"]
    assert len(extracted) == 1
    assert len(client.get("/requirements").json()["requirements"]) == 1


def test_upload_validation_and_overwrite_invalidates_cache(tmp_path, monkeypatch) -> None:
    """Запрещены Path Traversal и секретные имена; перезапись обновляет кэш источника."""
    client, sources = _setup(tmp_path, monkeypatch)

    for bad_name in ("../secret.txt", "sub/meeting.txt", "meeting.env", "a.key", "meeting.pdf", ".hidden.txt"):
        response = client.post("/sources", json={"source_id": bad_name, "content": "тест"})
        assert response.status_code == 400, bad_name
    assert list(sources.iterdir()) == []

    first = client.post("/sources", json={"source_id": "meeting_04.txt", "content": "Версия 1.\n"})
    assert first.status_code == 200
    assert client.get("/sources/meeting_04.txt").json()["content"] == "Версия 1.\n"

    conflict = client.post("/sources", json={"source_id": "meeting_04.txt", "content": "Версия 2.\n"})
    assert conflict.status_code == 409

    second = client.post(
        "/sources",
        json={"source_id": "meeting_04.txt", "content": "Версия 2.\n", "overwrite": True},
    )
    assert second.status_code == 200
    assert client.get("/sources/meeting_04.txt").json()["content"] == "Версия 2.\n"

    extracted = client.post("/sources/meeting_04.txt/extract").json()["requirements"]
    assert [r["traceability"]["quote"] for r in extracted] == ["Версия 2."]
    assert client.post("/sources/missing.txt/extract").status_code == 404
