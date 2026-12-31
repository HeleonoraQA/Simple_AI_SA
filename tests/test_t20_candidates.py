"""Тесты T20: LLM-извлечение кандидатов, классификация, редактирование и утверждение."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest


class FakeCompletions:
    def __init__(self, payload, calls):
        self.payload = payload
        self.calls = calls

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.payload, Exception):
            raise self.payload
        content = (
            self.payload
            if isinstance(self.payload, str)
            else json.dumps(self.payload, ensure_ascii=False)
        )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
        )


class FakeClient:
    def __init__(self, payload, calls):
        self.chat = SimpleNamespace(completions=FakeCompletions(payload, calls))


def _setup(tmp_path, monkeypatch):
    import app.server as server
    from app.context import clear_source_cache

    clear_source_cache()
    sources = tmp_path / "sources"
    sources.mkdir()
    monkeypatch.setattr(server, "SOURCES_DIR", sources)
    monkeypatch.setattr(server, "OUT_DIR", tmp_path / "out")
    monkeypatch.setenv("MEMORY_DB", str(tmp_path / "db" / "memory.sqlite"))
    from fastapi.testclient import TestClient

    return TestClient(server.app), sources


def _source_text() -> str:
    return (
        "[10:00] Иван (PM): Пользователи должны входить через SSO.\n"
        "[10:01] Мария (Security): Пароли должны храниться только в виде bcrypt-хеша.\n"
        "[10:02] Иван (PM): Администратор может выгрузить отчёт в CSV.\n"
        "[10:03] Иван (PM): Хранить журнал аудита 3 года по требованию регулятора.\n"
    )


def _fake_candidates() -> list[dict]:
    return [
        {
            "title": "Вход через SSO",
            "statement": "Пользователи должны проходить аутентификацию через SSO.",
            "type": "functional",
            "domain": "auth_access",
            "source_id": "wrong-from-llm.txt",
            "char_start": 0,
            "char_end": 1,
            "quote": "Пользователи должны входить через SSO.",
            "confidence": 0.92,
            "rationale": "Явное требование к входу.",
        },
        {
            "title": "Хранение паролей",
            "statement": "Пароли должны храниться только в виде bcrypt-хеша.",
            "type": "non_functional",
            "nfr_category": "security",
            "quote": "Пароли должны храниться только в виде bcrypt-хеша.",
            "confidence": 0.88,
            "rationale": "Требование безопасности.",
        },
        {
            "title": "Выгрузка отчёта",
            "statement": "Администратор может выгрузить отчёт в CSV.",
            "type": "functional",
            "domain": "unknown_domain",
            "quote": "Администратор может выгрузить отчёт в CSV.",
            "confidence": 0.7,
            "rationale": "Функциональная возможность.",
        },
        {
            "title": "Галлюцинация",
            "statement": "Система должна поддерживать выдуманный режим.",
            "type": "functional",
            "domain": "auth_access",
            "quote": "Такой фразы в источнике нет.",
            "confidence": 0.2,
            "rationale": "Нет опоры в тексте.",
        },
        {
            "title": "Дубль SSO",
            "statement": "Дубликат требования про SSO.",
            "type": "functional",
            "domain": "auth_access",
            "quote": "Пользователи должны входить через SSO.",
            "confidence": 0.5,
            "rationale": "Дубль.",
        },
        {
            "title": "Журнал аудита",
            "statement": "Журнал аудита должен храниться 3 года.",
            "type": "constraint",
            "constraint_kind": "regulatory",
            "quote": "Хранить журнал аудита 3 года по требованию регулятора.",
            "confidence": 0.81,
            "rationale": "Регуляторное ограничение.",
        },
    ]


def test_t20_llm_candidates_classification_review_and_reextract(tmp_path, monkeypatch) -> None:
    import app.memory.candidate_extractor as candidate_extractor
    import app.server as server
    from app.agent_core import verify_exact_quote

    client, sources = _setup(tmp_path, monkeypatch)
    content = _source_text()
    assert client.post(
        "/sources",
        json={"source_id": "meeting_llm.txt", "content": content},
    ).status_code == 200

    calls: list[dict] = []
    monkeypatch.setenv("OPENAI_MODEL", "local-test-model")
    monkeypatch.setattr(
        candidate_extractor,
        "_default_client",
        lambda: FakeClient(_fake_candidates(), calls),
    )

    response = client.post("/sources/meeting_llm.txt/extract?engine=llm")
    assert response.status_code == 200
    body = response.json()
    assert body["engine_used"] == "llm"
    assert body["fallback"] is False
    assert body["model"] == "local-test-model"
    assert len(calls) == 1
    assert calls[0]["model"] == "local-test-model"
    assert calls[0]["temperature"] == 0
    prompt_text = json.dumps(calls[0]["messages"], ensure_ascii=False)
    assert "SOURCE_DATA" in prompt_text
    assert "auth_access" in prompt_text

    requirements = body["requirements"]
    # Пять уникальных кандидатов: точный дубль по цитате отброшен.
    assert len(requirements) == 5
    by_quote = {item["quote"]: item for item in requirements}

    first = by_quote["Пользователи должны входить через SSO."]
    assert first["id"].startswith("REQ-C-meeting_llm-")
    assert first["statement"] == "Пользователи должны проходить аутентификацию через SSO."
    assert first["type"] == "functional"
    assert first["domain"] == "auth_access"
    assert first["status"] == "verified"
    assert first["source_id"] == "meeting_llm.txt"
    assert first["traceability"]["source_id"] == "meeting_llm.txt"
    assert first["traceability"]["verification"] == "OK"
    assert content[first["char_start"] : first["char_end"]] == first["quote"]
    assert verify_exact_quote("meeting_llm.txt", first["quote"], sources)["status"] == "OK"
    assert first["confidence"] == 0.92
    assert first["attributed_to"] == "Иван (PM)"

    second = by_quote["Пароли должны храниться только в виде bcrypt-хеша."]
    assert second["type"] == "non_functional"
    assert second["nfr_category"] == "security"
    assert second["domain"] is None
    assert second["status"] == "verified"

    unknown_domain = by_quote["Администратор может выгрузить отчёт в CSV."]
    assert unknown_domain["domain"] == "other"
    assert unknown_domain["status"] == "needs_review"
    assert any(w.startswith("unknown_domain:") for w in unknown_domain["warnings"])

    hallucinated = by_quote["Такой фразы в источнике нет."]
    assert hallucinated["status"] == "needs_review"
    assert hallucinated["traceability"]["verification"] != "OK"
    assert hallucinated["char_start"] is None
    assert any(w.startswith("quote_verification:") for w in hallucinated["warnings"])

    audit = by_quote["Хранить журнал аудита 3 года по требованию регулятора."]
    assert audit["type"] == "constraint"
    assert audit["constraint_kind"] == "regulatory"
    assert audit["status"] == "verified"

    # Неподтверждённая цитата не получает узел Quote и ребро derived_from.
    store, _, graph, _ = server._memory_bundle()
    hallucinated_node = graph.find_requirement(hallucinated["id"])
    assert hallucinated_node is not None
    assert store.edges(rel="derived_from", src=hallucinated_node["node_id"]) == []
    verified_node = graph.find_requirement(first["id"])
    assert len(store.edges(rel="derived_from", src=verified_node["node_id"])) == 1

    # Фильтры GET /requirements.
    assert len(client.get("/requirements?status=needs_review").json()["requirements"]) == 2
    assert len(client.get("/requirements?type=non_functional").json()["requirements"]) == 1
    assert len(client.get("/requirements?domain=auth_access&status=verified").json()["requirements"]) == 1
    listed = client.get("/requirements").json()
    assert listed["total"] == 5
    assert listed["counts"]["verified"] == 3
    assert listed["counts"]["needs_review"] == 2

    classification = client.get("/classification").json()
    assert "auth_access" in classification["functional_domains"]
    assert "security" in classification["nfr_categories"]
    assert "approved" in classification["statuses"]

    # needs_review нельзя утвердить/отклонить.
    assert client.post(f"/requirements/{unknown_domain['id']}/approve", json={}).status_code == 409
    assert client.post(f"/requirements/{hallucinated['id']}/approve", json={}).status_code == 409
    assert client.post(f"/requirements/{hallucinated['id']}/reject", json={}).status_code == 409

    # Утверждение verified фиксирует Decision; повтор идемпотентен.
    approved = client.post(f"/requirements/{first['id']}/approve", json={"decided_by": "tester"})
    assert approved.status_code == 200
    assert approved.json()["requirement"]["status"] == "approved"
    assert len(approved.json()["decisions"]) == 1
    assert approved.json()["decisions"][0]["action"] == "approve"
    repeated = client.post(f"/requirements/{first['id']}/approve", json={})
    assert repeated.status_code == 200
    assert len(repeated.json()["decisions"]) == 1

    # Редактирование approved снимает утверждение; цитата/смещения неизменны.
    old_quote = first["quote"]
    old_start, old_end = first["char_start"], first["char_end"]
    edited = client.patch(
        f"/requirements/{first['id']}",
        json={
            "statement": "Пользователи входят только через корпоративный SSO.",
            "type": "functional",
            "domain": "auth_access",
        },
    )
    assert edited.status_code == 200
    edited_req = edited.json()["requirement"]
    assert edited_req["status"] == "verified"
    assert edited_req["edited"] is True
    assert edited_req["statement"] == "Пользователи входят только через корпоративный SSO."
    assert edited_req["quote"] == old_quote
    assert edited_req["source_id"] == "meeting_llm.txt"
    assert edited_req["char_start"] == old_start and edited_req["char_end"] == old_end
    assert edited_req["traceability"]["verification"] == "OK"
    decisions = client.get(f"/requirements/{first['id']}/decisions").json()["decisions"]
    assert [d["action"] for d in decisions] == ["approve", "edit"]

    # Попытка изменить цитату/источник отклоняется.
    for immutable in (
        {"quote": "другая цитата"},
        {"source_id": "other.txt"},
        {"char_start": 1},
        {"char_end": 2},
    ):
        assert client.patch(f"/requirements/{first['id']}", json=immutable).status_code == 409
    assert any(
        item["node_id"] == graph.find_requirement(first["id"])["node_id"]
        for item in store.nodes_by_kind("Requirement")
    )

    # Исправление классификации переводит needs_review (цитата OK) в verified.
    fixed = client.patch(
        f"/requirements/{unknown_domain['id']}",
        json={"type": "functional", "domain": "reporting_analytics"},
    )
    assert fixed.status_code == 200
    assert fixed.json()["requirement"]["status"] == "verified"
    assert fixed.json()["requirement"]["domain"] == "reporting_analytics"
    assert fixed.json()["requirement"]["warnings"] == []
    # Редактирование кандидата с неподтверждённой цитатой не открывает утверждение.
    still_bad = client.patch(
        f"/requirements/{hallucinated['id']}",
        json={"statement": "Уточнённая формулировка без опоры в источнике."},
    )
    assert still_bad.status_code == 200
    assert still_bad.json()["requirement"]["status"] == "needs_review"

    # Массовое утверждение: verified утверждается, needs_review пропускается.
    batch = client.post(
        "/requirements/batch_approve",
        json={"ids": [unknown_domain["id"], hallucinated["id"]], "decided_by": "tester"},
    )
    assert batch.status_code == 200
    assert unknown_domain["id"] in batch.json()["approved"]
    assert any(item["id"] == hallucinated["id"] for item in batch.json()["skipped"])

    # Отклонение verified и обратимость решения.
    rejected = client.post(f"/requirements/{second['id']}/reject", json={"reason": "Не в скоупе"})
    assert rejected.status_code == 200
    assert rejected.json()["requirement"]["status"] == "rejected"

    # Повторное извлечение не создаёт дублей и сохраняет решения/правки.
    again = client.post("/sources/meeting_llm.txt/extract?engine=llm")
    assert again.status_code == 200
    assert len(again.json()["requirements"]) == 5
    stored = {item["id"]: item for item in client.get("/requirements").json()["requirements"]}
    assert len(stored) == 5
    assert stored[first["id"]]["status"] == "verified"
    assert stored[first["id"]]["statement"] == "Пользователи входят только через корпоративный SSO."
    assert stored[first["id"]]["edited"] is True
    assert stored[unknown_domain["id"]]["status"] == "approved"
    assert stored[second["id"]]["status"] == "rejected"
    assert stored[hallucinated["id"]]["status"] == "needs_review"
    decisions_after = client.get(f"/requirements/{first['id']}/decisions").json()["decisions"]
    assert len(decisions_after) == 2

    # Артефакты извлечения записаны.
    request_id = body["request_id"]
    json_path = tmp_path / "out" / request_id / "requirements.json"
    md_path = tmp_path / "out" / request_id / "requirements.md"
    assert json_path.exists() and md_path.exists()
    artifact_items = json.loads(json_path.read_text(encoding="utf-8"))
    assert len(artifact_items) == 5
    assert all("status" in item and "type" in item for item in artifact_items)


def test_t20_llm_failure_falls_back_to_deterministic(tmp_path, monkeypatch) -> None:
    import app.memory.candidate_extractor as candidate_extractor

    client, _ = _setup(tmp_path, monkeypatch)
    content = "Система должна формировать отчёт ежедневно.\n"
    assert client.post(
        "/sources", json={"source_id": "fallback.txt", "content": content}
    ).status_code == 200
    calls: list[dict] = []
    monkeypatch.setattr(
        candidate_extractor,
        "_default_client",
        lambda: FakeClient(RuntimeError("model unavailable"), calls),
    )
    response = client.post("/sources/fallback.txt/extract")
    assert response.status_code == 200
    body = response.json()
    assert body["engine_requested"] == "llm"
    assert body["engine_used"] == "deterministic"
    assert body["fallback"] is True
    assert body["requirements"]
    assert body["requirements"][0]["traceability"]["verification"] == "OK"
    assert body["errors"]


def test_t22_default_extract_uses_llm_and_rejects_explicit_deterministic(tmp_path, monkeypatch) -> None:
    """Без engine извлечение идёт через LLM; явный engine=deterministic запрещён."""
    import app.memory.candidate_extractor as candidate_extractor

    client, _ = _setup(tmp_path, monkeypatch)
    content = "[10:00] Иван (PM): Пользователи должны входить через SSO.\n"
    assert client.post(
        "/sources", json={"source_id": "meeting_t22.txt", "content": content}
    ).status_code == 200
    calls: list[dict] = []
    payload = [
        {
            "title": "Вход через SSO",
            "statement": "Обеспечить вход пользователей через SSO.",
            "type": "functional",
            "domain": "auth_access",
            "derivation": "explicit",
            "quote": "Пользователи должны входить через SSO.",
            "confidence": 0.9,
            "rationale": "Явное требование к входу.",
        }
    ]
    monkeypatch.setattr(
        candidate_extractor,
        "_default_client",
        lambda: FakeClient(payload, calls),
    )
    response = client.post("/sources/meeting_t22.txt/extract")
    assert response.status_code == 200
    body = response.json()
    assert body["engine_requested"] == "llm"
    assert body["engine_used"] == "llm"
    assert body["fallback"] is False
    assert calls, "LLM должна вызываться по умолчанию"
    assert body["requirements"][0]["derivation"] == "explicit"

    rejected = client.post("/sources/meeting_t22.txt/extract?engine=deterministic")
    assert rejected.status_code == 400
    assert "только через LLM" in rejected.json()["detail"]


def test_t23_llm_extracts_implicit_requirement_candidates(tmp_path, monkeypatch) -> None:
    """LLM-кандидат с derivation=implicit сохраняется с цитатой, признаком и в документах."""
    import app.memory.candidate_extractor as candidate_extractor

    client, _ = _setup(tmp_path, monkeypatch)
    content = (
        "[10:00] Мария (Security): Пароли должны храниться только в виде bcrypt-хеша.\n"
        "[10:01] Иван (PM): Журнал аудита должен храниться 3 года.\n"
    )
    assert client.post(
        "/sources", json={"source_id": "meeting_t23.txt", "content": content}
    ).status_code == 200
    calls: list[dict] = []
    payload = [
        {
            "title": "Хеширование паролей",
            "statement": "Обеспечить хеширование паролей алгоритмом bcrypt.",
            "type": "non_functional",
            "nfr_category": "security",
            "derivation": "implicit",
            "quote": "Пароли должны храниться только в виде bcrypt-хеша.",
            "confidence": 0.78,
            "rationale": "Следует из требования к хранению паролей.",
        },
        {
            "title": "Хранение журнала аудита",
            "statement": "Обеспечить хранение журнала аудита 3 года.",
            "type": "constraint",
            "constraint_kind": "regulatory",
            "implicit": True,
            "quote": "Журнал аудита должен храниться 3 года.",
            "confidence": 0.72,
            "rationale": "Неявное ограничение по сроку хранения журнала.",
        },
    ]
    monkeypatch.setattr(
        candidate_extractor,
        "_default_client",
        lambda: FakeClient(payload, calls),
    )
    response = client.post("/sources/meeting_t23.txt/extract")
    assert response.status_code == 200
    body = response.json()
    assert body["engine_used"] == "llm"
    requirements = body["requirements"]
    assert len(requirements) == 2
    assert all(item["derivation"] == "implicit" for item in requirements)
    assert all(item["traceability"]["verification"] == "OK" for item in requirements)
    assert all(item["status"] == "verified" for item in requirements)
    passwords = next(
        item for item in requirements
        if item["quote"] == "Пароли должны храниться только в виде bcrypt-хеша."
    )
    assert passwords["statement"] == "Обеспечить хеширование паролей алгоритмом bcrypt."
    assert passwords["rationale"].startswith("Следует из")
    assert client.post(f"/requirements/{passwords['node_id']}/approve", json={}).status_code == 200

    stored = client.get("/requirements").json()["requirements"]
    assert {item["derivation"] for item in stored} == {"implicit"}

    request_id = body["request_id"]
    json_path = tmp_path / "out" / request_id / "requirements.json"
    md_path = tmp_path / "out" / request_id / "requirements.md"
    saved = json.loads(json_path.read_text(encoding="utf-8"))
    assert {item["derivation"] for item in saved} == {"implicit"}
    assert "**Вывод:** неявное" in md_path.read_text(encoding="utf-8")


def test_t20_requirements_md_includes_all_statuses(tmp_path) -> None:
    from app.artifacts import write_requirements_document
    from app.requirements_doc import normalize_requirement

    requirements = [
        normalize_requirement(
            {
                "id": f"REQ-C-{status}",
                "title": f"Требование {status}",
                "statement": f"Формулировка {status}",
                "type": "functional",
                "domain": "auth_access",
                "confidence": 0.75,
                "traceability": {
                    "source_id": "meeting.txt",
                    "char_start": 10,
                    "char_end": 20,
                    "quote": "цитата",
                    "verification": "OK" if status != "needs_review" else "ERROR",
                },
                "status": status,
            }
        )
        for status in ("approved", "verified", "needs_review", "rejected")
    ]
    json_path, md_path = write_requirements_document(
        "mixed_statuses", requirements, out_dir=tmp_path / "out"
    )
    stored = json.loads(json_path.read_text(encoding="utf-8"))
    assert [item["status"] for item in stored] == [
        "approved",
        "verified",
        "needs_review",
        "rejected",
    ]
    assert all(item["statement"].startswith("Формулировка") for item in stored)
    assert all(item["domain"] == "auth_access" for item in stored)
    assert all(item["confidence"] == 0.75 for item in stored)

    markdown = md_path.read_text(encoding="utf-8")
    for status in ("approved", "verified", "needs_review", "rejected"):
        assert f"REQ-C-{status}" in markdown
        assert f"Статус:** {status}" in markdown
        assert f"Формулировка {status}" in markdown


def test_t21_llm_filters_discussion_and_validates_formulation(tmp_path, monkeypatch) -> None:
    """LLM-кандидат-обсуждение отбрасывается, копия цитаты в title даёт needs_review."""
    import app.memory.candidate_extractor as candidate_extractor

    client, _ = _setup(tmp_path, monkeypatch)
    content = (
        "[09:59] Иван (PM): Сегодня обсуждаем авторизацию для личного кабинета.\n"
        "[10:00] Иван (PM): Пользователи должны входить через SSO.\n"
        "[10:01] Мария (Security): Пароли должны храниться только в виде bcrypt-хеша.\n"
        "[10:02] Олег (Dev): Сессию предлагаю хранить 30 минут бездействия.\n"
    )
    assert client.post(
        "/sources", json={"source_id": "meeting_t21.txt", "content": content}
    ).status_code == 200
    calls: list[dict] = []
    payload = [
        {
            "title": "Сегодня обсуждаем авторизацию для личного кабинета.",
            "statement": "Сегодня обсуждаем авторизацию для личного кабинета.",
            "type": "functional",
            "domain": "auth_access",
            "quote": "Сегодня обсуждаем авторизацию для личного кабинета.",
            "confidence": 0.5,
            "rationale": "Повестка встречи.",
        },
        {
            "title": "Пользователи должны входить через SSO.",
            "statement": "Обеспечить вход пользователей через SSO.",
            "type": "functional",
            "domain": "auth_access",
            "quote": "Пользователи должны входить через SSO.",
            "confidence": 0.9,
            "rationale": "Требование к входу.",
        },
        {
            "title": "Хранение паролей",
            "statement": "Обеспечить хранение паролей только в виде bcrypt-хеша.",
            "type": "non_functional",
            "nfr_category": "security",
            "quote": "Пароли должны храниться только в виде bcrypt-хеша.",
            "confidence": 0.9,
            "rationale": "Требование безопасности.",
        },
        {
            "title": "Хранение сессии 30 минут",
            "statement": "Сессию предлагаю хранить 30 минут бездействия.",
            "type": "non_functional",
            "nfr_category": "security",
            "quote": "Сессию предлагаю хранить 30 минут бездействия.",
            "confidence": 0.8,
            "rationale": "Предложение по таймауту сессии.",
        },
    ]
    monkeypatch.setattr(
        candidate_extractor,
        "_default_client",
        lambda: FakeClient(payload, calls),
    )
    response = client.post("/sources/meeting_t21.txt/extract?engine=llm")
    assert response.status_code == 200
    body = response.json()
    assert body["engine_used"] == "llm"
    requirements = body["requirements"]
    assert len(requirements) == 3
    quotes = {item["quote"] for item in requirements}
    assert "Сегодня обсуждаем авторизацию для личного кабинета." not in quotes

    copied = next(item for item in requirements if item["quote"] == "Пользователи должны входить через SSO.")
    assert copied["title"] == "Пользователи должны входить через SSO."
    assert copied["status"] == "needs_review"
    assert "title_copied_from_quote" in copied["warnings"]
    assert client.post(f"/requirements/{copied['node_id']}/approve", json={}).status_code == 409

    good = next(item for item in requirements if item["quote"] == "Пароли должны храниться только в виде bcrypt-хеша.")
    assert good["status"] == "verified"
    assert good["title"] == "Хранение паролей"
    assert good["statement"] == "Обеспечить хранение паролей только в виде bcrypt-хеша."
    assert good["statement"] != good["quote"]

    fixed = client.patch(
        f"/requirements/{copied['node_id']}",
        json={"title": "Вход через SSO"},
    )
    assert fixed.status_code == 200
    fixed_req = fixed.json()["requirement"]
    assert fixed_req["status"] == "verified"
    assert fixed_req["warnings"] == []
    assert client.post(f"/requirements/{copied['node_id']}/approve", json={}).status_code == 200

    opinion = next(item for item in requirements if item["quote"] == "Сессию предлагаю хранить 30 минут бездействия.")
    assert opinion["status"] == "needs_review"
    assert "statement_copied_from_quote" in opinion["warnings"]
    assert client.post(f"/requirements/{opinion['node_id']}/approve", json={}).status_code == 409


def test_t21_deterministic_draft_formulation_and_edit(tmp_path, monkeypatch) -> None:
    """Fallback без LLM фильтрует повестку, строит черновую задачу и needs_review."""
    import app.memory.candidate_extractor as candidate_extractor

    client, _ = _setup(tmp_path, monkeypatch)
    content = (
        "[10:00] Иван (PM): Сегодня обсуждаем авторизацию для личного кабинета.\n"
        "[10:02] Мария (Security): Пользователи должны проходить аутентификацию через SSO.\n"
        "[10:05] Иван (PM): Для админов обязателен второй фактор.\n"
    )
    assert client.post(
        "/sources", json={"source_id": "meeting_draft.txt", "content": content}
    ).status_code == 200
    monkeypatch.setattr(
        candidate_extractor,
        "_default_client",
        lambda: (_ for _ in ()).throw(RuntimeError("LLM unavailable")),
    )
    response = client.post("/sources/meeting_draft.txt/extract")
    assert response.status_code == 200
    body = response.json()
    assert body["engine_requested"] == "llm"
    assert body["engine_used"] == "deterministic"
    assert body["fallback"] is True
    requirements = body["requirements"]
    assert all(item["derivation"] == "explicit" for item in requirements)
    assert len(requirements) == 2
    assert all("обсуждаем" not in item["quote"].lower() for item in requirements)

    sso, mfa = requirements
    assert sso["title"] == "Проходить аутентификацию через SSO"
    assert sso["statement"] == "Обеспечить: проходить аутентификацию через SSO."
    assert sso["title"] != sso["quote"] and sso["statement"] != sso["quote"]
    assert sso["traceability"]["quote"] == "Пользователи должны проходить аутентификацию через SSO."
    assert sso["traceability"]["verification"] == "OK"
    assert sso["status"] == "needs_review"
    assert "deterministic_draft" in sso["warnings"]

    assert mfa["title"] == "Второй фактор для админов"
    assert mfa["statement"] == "Обеспечить: второй фактор для админов."
    assert mfa["status"] == "needs_review"

    rejected = client.post(f"/requirements/{sso['node_id']}/approve", json={})
    assert rejected.status_code == 409

    edited = client.patch(
        f"/requirements/{sso['node_id']}",
        json={
            "title": "Вход через SSO",
            "statement": "Пользователи проходят аутентификацию через SSO.",
            "type": "functional",
            "domain": "auth_access",
        },
    )
    assert edited.status_code == 200
    edited_req = edited.json()["requirement"]
    assert edited_req["status"] == "verified"
    assert edited_req["warnings"] == []
    assert edited_req["quote"] == sso["quote"]
    assert client.post(f"/requirements/{sso['node_id']}/approve", json={}).status_code == 200
