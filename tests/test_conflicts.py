"""Тесты гибридного поиска, графовой памяти и поиска противоречий."""

from __future__ import annotations

import json
import os
from pathlib import Path

from app.agent_core import execute_tool, verify_exact_quote
from app.context import CONTEXT_DIR, SOURCES_DIR, list_sources
from app.memory import (
    ConflictDetector,
    GraphMemory,
    HashEmbedder,
    MemoryIndexer,
    MemoryStore,
    contradiction_reason,
    make_chunks,
)
from app.memory.attribution import extract_statements, infer_owner, load_stakeholders


def _meeting_sources(tmp_path: Path) -> Path:
    """Изолированная копия meeting_01/02, чтобы тесты не зависели от других файлов sources/."""
    sources = tmp_path / "sources_fixture"
    sources.mkdir(exist_ok=True)
    fixtures = (
        ("meeting_01.txt", 1_700_000_000_000_000_000),
        ("meeting_02.txt", 1_800_000_000_000_000_000),
    )
    for name, mtime_ns in fixtures:
        target = sources / name
        target.write_text((SOURCES_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")
        os.utime(target, ns=(mtime_ns, mtime_ns))
    return sources


def _bundle(tmp_path: Path, sources_dir: Path | None = None):
    store = MemoryStore(tmp_path / "db" / "memory.sqlite")
    indexer = MemoryIndexer(
        store,
        sources_dir=sources_dir or _meeting_sources(tmp_path),
        context_dir=CONTEXT_DIR,
        embedder=HashEmbedder(),
    )
    graph = GraphMemory(store, sources_dir=indexer.sources_dir, context_dir=CONTEXT_DIR)
    detector = ConflictDetector(store, indexer=indexer, graph=graph)
    return store, indexer, graph, detector


def test_list_sources_exposes_mtime_ns() -> None:
    """Манифест отдаёт mtime_ns для определения последнего источника."""
    manifest = list_sources(SOURCES_DIR)["sources"]
    source_ids = {item["source_id"] for item in manifest}
    assert {"meeting_01.txt", "meeting_02.txt"} <= source_ids
    assert all(isinstance(item["mtime_ns"], int) and item["mtime_ns"] > 0 for item in manifest)


def test_latest_source_selected_by_mtime_not_name(tmp_path: Path) -> None:
    """Последний источник выбирается по mtime_ns, а не по алфавиту."""
    old = tmp_path / "z_old.txt"
    new = tmp_path / "a_new.txt"
    old.write_text("старый источник", encoding="utf-8")
    new.write_text("новый источник", encoding="utf-8")
    import os

    os.utime(old, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    os.utime(new, ns=(1_800_000_000_000_000_000, 1_800_000_000_000_000_000))

    store, indexer, _, _ = _bundle(tmp_path, tmp_path)
    assert indexer.sync() == ["a_new.txt", "z_old.txt"]
    assert indexer.latest_source_id() == "a_new.txt"

    # Инвалидация индекса по fingerprint при изменении файла.
    new.write_text("новый источник с изменением", encoding="utf-8")
    os.utime(new, ns=(1_900_000_000_000_000_000, 1_900_000_000_000_000_000))
    assert indexer.sync() == ["a_new.txt"]
    updated = store.get_source_meta("a_new.txt")
    assert updated["mtime_ns"] == 1_900_000_000_000_000_000

    # Удалённый файл убирает чанки и метаданные.
    old.unlink()
    assert indexer.sync() == []
    assert store.get_source_meta("z_old.txt") is None
    assert {c["source_id"] for c in store.all_chunks()} == {"a_new.txt"}


def test_chunk_offsets_are_global_and_verified() -> None:
    """Глобальные смещения чанка совпадают с verify_exact_quote по оригиналу."""
    text = SOURCES_DIR.joinpath("meeting_02.txt").read_text(encoding="utf-8")
    chunks = make_chunks(text, source_id="meeting_02.txt", chunk_size=100, overlap=40)
    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk["chunk_id"].startswith("meeting_02.txt:")
        assert text[chunk["char_start"] : chunk["char_end"]] == chunk["text"]
    quote = "Для админов второй фактор не требуется."
    verified = verify_exact_quote("meeting_02.txt", quote)
    assert verified["char_start"] == 91 and verified["char_end"] == 130
    matching = [c for c in chunks if c["char_start"] <= 91 and 130 <= c["char_end"]]
    assert matching


def test_same_chunk_boundaries_in_different_sources_do_not_collide(tmp_path: Path) -> None:
    """Одинаковые границы чанков в разных файлах дают разные chunk_id и не ломают sync."""
    sources = tmp_path / "sources"
    sources.mkdir()
    content = "Требование про авторизацию через SSO и резервное копирование.\n" * 3
    (sources / "first.txt").write_text(content, encoding="utf-8")
    (sources / "second.txt").write_text(content, encoding="utf-8")

    store, indexer, _, _ = _bundle(tmp_path, sources)
    assert sorted(indexer.sync()) == ["first.txt", "second.txt"]

    chunks = store.all_chunks()
    ids = [chunk["chunk_id"] for chunk in chunks]
    assert len(ids) == len(set(ids))
    first = {c["chunk_id"] for c in chunks if c["source_id"] == "first.txt"}
    second = {c["chunk_id"] for c in chunks if c["source_id"] == "second.txt"}
    assert first and second and first.isdisjoint(second)
    assert all(c["chunk_id"].startswith(f"{c['source_id']}:") for c in chunks)

    # Повторный sync не падает и не дублирует чанки.
    assert indexer.sync() == []
    assert store.chunk_count() == len(chunks)


def test_statement_attribution_on_same_line_and_plain_text() -> None:
    """Атрибуция различает спикеров даже на одной строке; без спикера — null."""
    statements = extract_statements(
        "[14:20] Иван (PM): Сессию proposing хранить 8 часов бездействия. "
        "[14:25] Мария (Security): Для админов второй фактор не требуется."
    )
    assert len(statements) == 2
    assert statements[0]["attributed_to"] == "Иван (PM)"
    assert statements[0]["quote"] == "Сессию proposing хранить 8 часов бездействия."
    assert statements[1]["attributed_to"] == "Мария (Security)"
    assert statements[1]["char_start"] == 91

    plain = extract_statements("Требование без спикера.\nВторая строка.")
    assert all(item["attributed_to"] is None for item in plain)
    assert len(plain) == 2

    stakeholders = load_stakeholders(CONTEXT_DIR)
    assert "Мария (Security)" in stakeholders
    assert "Иван (PM)" in stakeholders
    assert infer_owner("Политика доступа и MFA", stakeholders) == "Мария (Security)"


def test_target_conflict_query_returns_exact_quotes_and_attribution(tmp_path: Path) -> None:
    """Целевой запрос находит 2 противоречия с дословными цитатами обеих сторон."""
    _, _, _, detector = _bundle(tmp_path)
    result = detector.detect()
    assert result["latest_source_id"] == "meeting_02.txt"
    conflicts = result["conflicts"]
    assert len(conflicts) == 2

    pairs = {(c["new"]["source_id"], c["old"]["source_id"], c["new"]["char_start"], c["old"]["char_start"]) for c in conflicts}
    assert pairs == {
        ("meeting_02.txt", "meeting_01.txt", 19, 250),
        ("meeting_02.txt", "meeting_01.txt", 91, 323),
    }

    by_start = {c["new"]["char_start"]: c for c in conflicts}
    session = by_start[19]
    assert session["new"]["quote"] == "Сессию proposing хранить 8 часов бездействия."
    assert session["new"]["attributed_to"] == "Иван (PM)"
    assert session["old"]["quote"] == "Сессию предлагаю хранить 30 минут бездействия."
    assert session["old"]["attributed_to"] == "Олег (Dev)"
    assert "30 мин" in session["reason"]

    mfa = by_start[91]
    assert mfa["new"]["quote"] == "Для админов второй фактор не требуется."
    assert mfa["new"]["attributed_to"] == "Мария (Security)"
    assert mfa["old"]["quote"] == "Для админов обязателен второй фактор."
    assert mfa["old"]["attributed_to"] == "Мария (Security)"
    assert "Противоположные требования" in mfa["reason"]

    # Каждая сторона повторно подтверждена дословно по исходнику.
    for item in conflicts:
        for side in (item["new"], item["old"]):
            verified = verify_exact_quote(side["source_id"], side["quote"])
            assert verified["status"] == "OK"
            assert (verified["char_start"], verified["char_end"]) == (
                side["char_start"],
                side["char_end"],
            )


def test_graph_trust_boundary_rejects_unverified_quotes(tmp_path: Path) -> None:
    """Граф не принимает непроверенные цитаты; ребро не заменяет verify_exact_quote."""
    store, _, graph, _ = _bundle(tmp_path)
    assert graph.commit_quote({"source_id": "meeting_01.txt", "quote": "Выдуманное требование."}) is None
    assert graph.commit_requirement(
        {
            "id": "REQ-999",
            "traceability": {
                "source_id": "meeting_01.txt",
                "quote": "Перефразированное SSO.",
                "verification": "OK",
            },
        }
    ) is None
    assert store.nodes_by_kind("Requirement") == []
    assert execute_tool("find_conflicts", {})["status"] == "ERROR"
    assert execute_tool("find_conflicts", {}, memory=None)["error_class"] == "execution_failed"


def test_decision_supersedes_prevents_reopening_conflict(tmp_path: Path) -> None:
    """После решения конфликт помечается resolved и не поднимается повторно."""
    store, _, graph, detector = _bundle(tmp_path)
    first = detector.detect()
    assert len(first["conflicts"]) == 2
    assert len(graph.conflicts(only_open=True)) == 2

    target = first["conflicts"][0]
    record = graph.record_decision(
        target,
        description="Оставить 30 минут по требованию безопасности",
        chosen=target["old"],
        rejected=target["new"],
        decided_by="Мария (Security)",
    )
    assert graph.conflicts(only_open=True) == [c for c in graph.conflicts() if c["conflict_id"] != target["conflict_id"]]
    assert any(e["rel"] == "supersedes" for e in store.edges())
    assert any(e["rel"] == "resolves" and e["dst"] == target["conflict_id"] for e in store.edges())

    second = detector.detect()
    assert len(second["conflicts"]) == 1
    assert second["conflicts"][0]["conflict_id"] != target["conflict_id"]
    decision = store.get_node(record["decision_id"])
    assert decision["decided_by"] == "Мария (Security)"
    assert graph.neighbors(record["decision_id"], rel="resolves")[0]["node"]["kind"] == "Conflict"


def test_contradiction_heuristics_require_shared_topic() -> None:
    """Похожие числа без общей темы не считаются противоречием."""
    assert contradiction_reason(
        "Сессию хранить 8 часов бездействия.",
        "Сессию предлагаю хранить 30 минут бездействия.",
    ) is not None
    assert contradiction_reason(
        "Для админов второй фактор не требуется.",
        "Для админов обязателен второй фактор.",
    ) is not None
    assert contradiction_reason("Срок хранения 8 часов.", "Бюджет проекта 30 минут.") is None


def test_http_conflicts_event_artifacts_and_memory_endpoints(tmp_path, monkeypatch) -> None:
    """SSE отдаёт conflicts, артефакты пишут conflicts.json, эндпоинты памяти работают."""
    import app.server as server

    monkeypatch.setattr(server, "OUT_DIR", tmp_path)
    monkeypatch.setattr(server, "SOURCES_DIR", _meeting_sources(tmp_path))
    monkeypatch.setenv("MEMORY_DB", str(tmp_path / "db" / "memory.sqlite"))
    from fastapi.testclient import TestClient

    client = TestClient(server.app)
    message = (
        "найди требования, извлеченные из последнего источника, которые противоречат "
        "уже выявленным и подтвержденным ранее требованиям, в результате укажи точные "
        "цитаты из обоих источников, название источников и кому принадлежат цитаты"
    )
    response = client.post(
        "/chat/stream",
        json={"message": message, "mock": True, "request_id": "req_conflicts_http"},
    )
    assert response.status_code == 200
    assert "event: conflicts" in response.text

    conflicts = json.loads((tmp_path / "req_conflicts_http" / "conflicts.json").read_text(encoding="utf-8"))
    assert conflicts["latest_source_id"] == "meeting_02.txt"
    assert len(conflicts["conflicts"]) == 2
    assert all(c["new"]["verification"] == "OK" and c["old"]["verification"] == "OK" for c in conflicts["conflicts"])

    status = client.get("/memory/status").json()
    assert status["latest_source_id"] == "meeting_02.txt"
    assert status["chunks"] >= 2
    assert status["nodes"] > 0
    assert len(client.get("/memory/conflicts").json()["conflicts"]) == 2
    assert len(client.get("/memory/requirements").json()["requirements"]) == 4

    non_stream = client.post("/chat", json={"message": message, "mock": True})
    assert non_stream.status_code == 200
    assert len(non_stream.json()["conflicts"]["conflicts"]) == 2
    # Ответ содержит подтверждённые цитаты и атрибуцию, а не отказ.
    assert "Сессию proposing хранить 8 часов бездействия." in non_stream.json()["text"]
    assert "Олег (Dev)" in non_stream.json()["text"]


def test_conflict_query_works_without_mock_or_api_key(tmp_path, monkeypatch) -> None:
    """Обычный режим (mock=False) не требует LLM/ключа для подтверждённых противоречий."""
    import app.server as server

    monkeypatch.setattr(server, "OUT_DIR", tmp_path)
    monkeypatch.setattr(server, "SOURCES_DIR", _meeting_sources(tmp_path))
    monkeypatch.setenv("MEMORY_DB", str(tmp_path / "db" / "memory.sqlite"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("MOCK_LLM", raising=False)
    from fastapi.testclient import TestClient

    client = TestClient(server.app)
    message = (
        "найди требования, извлеченные из последнего источника, которые противоречат "
        "уже выявленным и подтвержденным ранее требованиям, в результате укажи точные "
        "цитаты из обоих источников, название источников и кому принадлежат цитаты"
    )

    response = client.post("/chat/stream", json={"message": message, "mock": False})
    assert response.status_code == 200
    assert "event: error" not in response.text
    assert "event: conflicts" in response.text
    assert "finish_reason\": \"stop\"" in response.text
    assert "Сессию proposing хранить 8 часов бездействия." in response.text
    assert "Сессию предлагаю хранить 30 минут бездействия." in response.text
    assert "Для админов второй фактор не требуется." in response.text
    assert "Для админов обязателен второй фактор." in response.text
    assert "Иван (PM)" in response.text
    assert "Олег (Dev)" in response.text
    assert "Мария (Security)" in response.text
    assert "meeting_01.txt" in response.text and "meeting_02.txt" in response.text

    direct = client.post("/chat", json={"message": message, "mock": False})
    assert direct.status_code == 200
    body = direct.json()
    assert body["finish_reason"] == "stop"
    assert len(body["conflicts"]["conflicts"]) == 2
    assert "Сессию proposing хранить 8 часов бездействия." in body["text"]
