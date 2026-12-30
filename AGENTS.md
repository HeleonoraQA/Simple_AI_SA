# AGENTS.md

## План, прогресс и документация
- Перед началом работы изучить `docs/agents.md`, `docs/plan.md`, `docs/progress.md` и при необходимости `docs/architecture.md`.
- Работать по правилам из `docs/agents.md`: перед задачей переводить её в `[~]` в `docs/plan.md` и `in_progress` в `docs/progress.md`, после выполнения — в `[x]`/`done` с записью в журнал `docs/progress.md` (дата, что сделано, файлы, проверка, коммит).
- При изменении архитектуры/контрактов обновлять `docs/architecture.md` (и при необходимости `README.md`).

## Команды
- Зависимости: `python -m pip install -r requirements.txt`
- Проверка (единственная настроенная): `python -m pytest -q tests`
- Один тест: `python -m pytest -q tests/test_stream_scenario.py::test_name`
- Сервер (mock, без API-ключа): `$env:MOCK_LLM='1'; python -m uvicorn app.server:app --host 127.0.0.1 --port 8000`
- Сервер (реальный LLM): задать `OPENAI_API_KEY` (в окружении или в `.env` — `app/server.py` и `requirements_agent.py` вызывают `load_dotenv()` до импорта app-модулей), убрать `MOCK_LLM`, запустить ту же команду uvicorn. Объект FastAPI: `app.server:app`.
- CLI/демо: `python requirements_agent.py demo` | `python requirements_agent.py verify <source_id> "<quote>"` | `python requirements_agent.py agent --mock "<prompt>"`

## Архитектура (неочевидное)
- HTTP-вход: `app/server.py` (`/`, `/health`, `/sources`, `POST /sources` загрузка meeting-файла, `/sources/{source_id}`, `POST /sources/{source_id}/extract?engine=llm|deterministic`, `GET /classification`, `GET /requirements` с фильтрами, `PATCH /requirements/{id}`, `POST /requirements/{id}/approve|reject`, `POST /requirements/batch_approve`, `GET /requirements/{id}/decisions`, `/chat/stream` SSE, `/chat` без стрима, `/memory/{status,requirements,conflicts}`, `POST /memory/reset`). `web/` раздаётся этим же сервером (`/static/*`).
- Поток: `app/context.py` собирает system prompt/messages; `app/agent_core.py` крутит tool-loop и эмитит события; `app/streaming.py` форматирует SSE; `app/artifacts.py` + `app/requirements_doc.py` нормализуют и сохраняют требования; `app/classification.py` + `context/classification.json` — справочник классификации; `app/memory/candidate_extractor.py` — LLM-извлечение кандидатов (чанкинг, JSON, `verify_exact_quote`, дедупликация, fallback на `extractor.py`).
- Данные: `sources/` (источники/доказательства, читаются инструментами) и `context/` (template/glossary/stakeholders). Переопределение: `SOURCES_DIR` / `CONTEXT_DIR`; артефакты: `OUT_DIR` (по умолчанию `./out/<request_id>/`).
- `POST /chat/stream` шлёт SSE с `id: <request_id>:<seq>` и поддерживает replay по `Last-Event-ID` (in-memory `EVENT_STORE`). Heartbeat — SSE-комментарий `: ping` после 15 с тишины.
- Память противоречий: `app/memory/` (SQLite `OUT_DIR/memory.sqlite`, переопределение `MEMORY_DB`) — гибридный индекс `source_meta` + `chunks` (глобальные `char_start/char_end`) + FTS5 и вектор `HashEmbedder`/`OpenAIEmbedder` (`MEMORY_EMBEDDER=openai`), плюс граф `nodes`/`edges` (`Quote`, `Requirement`, `Stakeholder`, `Term`, `Conflict`, `Decision`; рёбра `derived_from`, `attributed_to`, `owned_by`, `mentions_term`, `conflicts_with`, `supersedes`, `links`, `resolves`). Индекс инвалидируется по `mtime_ns + size`, последний источник определяется по `mtime_ns`. `query_mode=auto` включает поиск противоречий при слове «противореч» в запросе; SSE эмитит событие `conflicts`, артефакт — `conflicts.json`. Граф и RAG дают только кандидатов: обе цитаты проходят `verify_exact_quote()`.

## Особенности репозитория
- Тексты источников кэшируются в памяти (`app/context.py:SOURCE_CACHE`), но инвалидируются при каждом `load_source()` по fingerprint файла (`mtime_ns + size`); удалённый файл удаляет запись кэша. `context/*.md` читаются при каждой сборке промпта (не кэшируются). Для изоляции тестов использовать `clear_source_cache()`.
- `include_context` (флаг запроса, по умолчанию `true`) управляет только секциями проектного контекста (`template/glossary/stakeholders`). Он **не** отключает SOP, манифест источников, границу доверия и source tools. В коде передавать `include_context=...`; `context_dir=None` по-прежнему означает «каталог контекста по умолчанию».
- Mock детерминирован (`MOCK_LLM=1` или `"mock": true`). Ожидаемый порядок: `meta -> tool_start(verify_exact_quote) -> tool_end(status=OK) -> requirements -> token... -> done`. `event_delay_min_ms/max_ms` — пауза между всеми событиями; `token_delay_ms` — только между mock-токенами.
- Запрос про противоречия (`_use_conflicts`) не вызывает LLM и работает при `mock=false` без `OPENAI_API_KEY`: `_stream_conflicts_events` эмитит `requirements -> token... -> done`, а `conflicts` эмитит сервер после `meta`. В веб-клиенте `mock` и замедление по умолчанию выключены.
- Загрузка meeting-файла (`POST /sources`, JSON `{source_id, content, overwrite}`) принимает только `.txt`/`.md` без путей и секретных имён, сбрасывает `SOURCE_CACHE` и вызывает `indexer.sync()`. `POST /sources/{source_id}/extract?engine=llm` запускает LLM-извлечение кандидатов с классификацией (при сбое LLM — fallback `engine_used=deterministic`); вызов без `engine` или `engine=deterministic` использует `app/memory/extractor.py` (каждая реплика проходит `verify_exact_quote`, без LLM). Кандидат получает `needs_review`, если цитата не подтверждена или классификация вне справочника; утверждать/отклонять можно только `verified`, правка `approved` снимает утверждение (`→ verified`), цитата/`source_id`/`char_start`/`char_end` неизменяемы (`PATCH` → `409`). Решения/правки пишутся узлами `Decision` и сохраняются при повторном извлечении; в веб-клиенте есть кнопки «Добавить файл», «Извлечь требования (LLM)», «Извлечь (детерм.)», «Просмотр извлеченных требований», «Очистить память» (`POST /memory/reset`), фильтры, карточки с классификацией/подсветкой, форма редактирования и массовое утверждение.
- Артефакты пишутся при финализации (`done`/ошибка): `events.jsonl`, `requirements.json` (структурированный источник истины), `requirements.md` (рендер из `context/template.md`), `report.json`, а при поиске противоречий — `conflicts.json`. Если события `requirements` нет, fallback — разбор финального текста + подтверждённые цитаты.
- В репо нет lint/typecheck/CI-конфига; проверенная команда — pytest из корня. Часть тестов monkeypatch-ит `app.artifacts.OUT_DIR` и использует `fastapi.testclient.TestClient`.

## Правила работы
- **Секреты и чувствительные файлы:** `.env`, `.env.*`, `*.key`, `*.pem`, `secrets/` — не читать и не изменять. Перед файловыми операциями проверять, что путь не попадает под запрет. В `opencode.json` это зафиксировано через `permissions`/`policies` (deny на чтение `.env`/`.env.*`; `git push` запрещён).
- **Файловые операции:** создание, правка и удаление файлов — только с явным подтверждением пользователя.
- **Shell:** по умолчанию команды требуют подтверждения (`ask`). Без подтверждения допустимы только безопасные команды чтения/проверки (`git status|diff|log`, `ls`/`Get-ChildItem`, `Get-Content`) и команды проекта (`python *`, `python -m pip *`, `python -m pytest *`). `git push` и любые команды, не входящие в разрешённый набор, требуют явного подтверждения.
- **Безопасность:** не коммитить секреты, ключи, `.env`, `__pycache__` и артефакты сборки/запуска.
- **Границы:** не изменять файлы вне проекта.
- **Опасные команды:** команды, меняющие удалённый репозиторий (`git push` и т.п.) или потенциально деструктивные, выполнять только после явного подтверждения.
