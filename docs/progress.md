# Прогресс выполнения плана

Журнал фактического выполнения задач из [`docs/plan.md`](./plan.md).
Обновляется после каждого завершённого шага или существенного изменения статуса.

## Текущий статус

- **Дата обновления:** 2026-12-27
- **Состояние:** базовый контур реализован; добавлена очистка памяти по кнопке (T19).
  Задачи целевого цикла Reason → Act → Observe, роутинга моделей, fallback/лимитов и
  защиты от отказов из `docs/plan.md` (T1–T18) ещё не начаты.
- **Проверка:** `python -m pytest -q tests` → **30 passed**; `compileall` без ошибок.

## Сводка по задачам плана

| ID | Задача | Статус |
|---|---|---|
| T1 | Оркестрация цикла по источникам | `[ ]` не начато |
| T2 | `read_source`: метаданные спикеров и таймкодов | `[ ]` не начато |
| T3 | `extract_requirements` как шаг/инструмент с типом кандидата | `[ ]` не начато |
| T4 | Жёсткий гейт `verify_exact_quote` во всех ветках | `[ ]` не начато |
| T5 | Пробелы (gaps) для неподтверждённых кандидатов | `[ ]` не начато |
| T6 | `dedupe_and_conflict_check` | `[ ]` не начато |
| T7 | `merge_duplicates` | `[ ]` не начато |
| T8 | `resolve_conflict` с лимитом попыток 1 | `[ ]` не начато |
| T9 | Связь конфликтов и пробелов с `open_questions` | `[ ]` не начато |
| T10 | `formulate_story` | `[ ]` не начато |
| T11 | `find_gaps_and_questions` | `[ ]` не начато |
| T12 | `build_doc` и проверка 100% трассировки | `[ ]` не начато |
| T13 | Лимиты токенов/времени и частичный результат | `[ ]` не начато |
| T14 | Наблюдаемость, артефакты и веб-клиент | `[ ]` не начато |
| T15 | Тесты, документация и итоговая проверка | `[ ]` не начато |
| T16 | Роутинг моделей по этапам | `[ ]` не начато |
| T17 | Fallback, лимиты и частичный результат | `[ ]` не начато |
| T18 | Защита от отказов: дополнительные меры | `[ ]` не начато |
| T19 | Кнопка очистки памяти в веб-клиенте | `[x]` выполнено |

## Что выполнено на текущий момент

### Реализованная функциональность

- **HTTP/SSE-сервер (`app/server.py`):** `/`, `/health`, `/sources`,
  `POST /sources`, `GET /sources/{source_id}`, `POST /sources/{source_id}/extract`,
  `GET /requirements`, `/chat/stream` (SSE с `id: <request_id>:<seq>`, replay по
  `Last-Event-ID`, heartbeat `: ping`), `/chat`, `/memory/{status,requirements,conflicts}`,
  `POST /memory/reset` (очистка графа без изменения `sources/` и индекса).
- **Агент (`app/agent_core.py`):** инструменты `list_sources`, `read_source`,
  `verify_exact_quote`, `find_conflicts`; Policy Engine (только read-only инструменты);
  SOP реакции на результат проверки; LLM tool-loop до 6 итераций; mock-режим;
  детерминированный `_stream_conflicts_events` (без LLM/ключа).
- **Детерминированная проверка цитат (`verify_exact_quote`):** подстрочный поиск,
  `char_start/char_end`, классы ошибок `not_found`, `whitespace_mismatch`,
  `source_not_found`, `file_read_error`, `validation`, `execution_failed`.
- **Контекст (`app/context.py`):** сборка system prompt с SOP, шаблоном, глоссарием,
  стейкхолдерами, манифестом источников и границей доверия; `include_context`;
  `SOURCE_CACHE` с инвалидацией по `mtime_ns + size`.
- **Память (`app/memory/`):** SQLite (`OUT_DIR/memory.sqlite`, `MEMORY_DB`),
  `source_meta`, `chunks` с глобальными `char_start/char_end`, FTS5, `HashEmbedder`
  (по умолчанию) / `OpenAIEmbedder` (`MEMORY_EMBEDDER=openai`), `rrf_merge`;
  граф `nodes`/`edges` (`Source`, `Quote`, `Requirement`, `Stakeholder`, `Term`,
  `Conflict`, `Decision`; рёбра `derived_from`, `attributed_to`, `owned_by`,
  `mentions_term`, `conflicts_with`, `supersedes`, `links`, `resolves`);
  `ConflictDetector` с проверкой обеих сторон через `verify_exact_quote`.
- **Детерминированное извлечение требований (`app/memory/extractor.py`):**
  `extract_requirements(source_id)` — каждая реплика/строка проходит
  `verify_exact_quote`, добавляется автор из транскрипта и ответственный из
  `context/stakeholders.md`, результат фиксируется в графе (`commit_requirement`).
- **Документ и артефакты:** `requirements.json` (источник истины), `requirements.md`
  (рендер по `context/template.md`), `events.jsonl`, `report.json`, `conflicts.json`;
  `normalize_requirement`, `build_requirements_from_text`.
- **Веб-клиент (`web/`):** блок «Meeting-файлы и извлечение требований» — кнопки
  «Добавить файл», «Извлечь требования», «Просмотр извлечённых требований»,
  «Очистить память» (с подтверждением; удаляет требования, конфликты и решения,
  сохраняя `sources/` и индекс); карточки
  требований с трассировкой, автором/ответственным и подсветкой фрагмента; рендер
  конфликтов; чекбоксы mock/замедления по умолчанию сняты.
- **Безопасность загрузки:** `POST /sources` принимает только `.txt`/`.md` без путей,
  `..`, `.env`/`.key`/`.pem`/`secrets`, лимит 512 000 символов, перезапись только с
  `overwrite=true`, после записи — `clear_source_cache()` и `indexer.sync()`.

### Тесты и проверки

- `tests/test_stream_scenario.py`, `tests/test_conflicts.py`,
  `tests/test_sources_ui_api.py` — всего **30 passed**.
- `python -m compileall -q app tests web` — без ошибок.
- Коммиты в `main` (синхронизировано с `origin`):
  - `f404706 feat(memory): add hybrid search and graph storage`
  - `20e07a4 docs: move architecture details to docs/architecture.md`

### Документация

- `docs/architecture.md` — архитектура проекта, вынесенная из README и сверенная с
  текущим кодом.
- `README.md` — сокращён до обзора, быстрого старта и ссылки на `docs/architecture.md`.
- `AGENTS.md` — обновлены команды, архитектура, особенности репозитория и правила.
- `docs/plan.md` — план задач по целевому циклу Reason → Act → Observe, роутингу
  моделей по этапам, fallback/лимитам и защите от отказов (T1–T18).
- `docs/progress.md` — этот файл.
- `docs/agents.md` — инструкции для агентов по работе с планом и прогрессом.

### Выполненный анализ зазоров

Проведено сравнение целевого цикла Reason → Act → Observe с текущим кодом
(без внесения изменений в код):

- **Совпадает:** `read_source` (текст и позиции), `verify_exact_quote` и SOP,
  трассировка `source_id/char_start/char_end/quote/verification`,
  `requirements.json`/`requirements.md`, фиксация конфликтов с обеими цитатами,
  ручное решение через `Decision`/`supersedes`.
- **Частично:** атрибуция спикеров (не в `read_source`, а в памяти), жёсткий гейт факта
  (только в детерминированных ветках), частичный результат при лимите итераций.
- **Отсутствует:** цикл по всем источникам, `extract_requirements` как tool с типом
  кандидата, «пробелы», `dedupe_and_conflict_check`, `merge_duplicates`, автоматический
  `resolve_conflict` с лимитом 1, связь неразрешённых конфликтов с `open_questions`,
  `formulate_story`, `find_gaps_and_questions`, `build_doc` как отдельный шаг,
  проверка 100% трассировки, лимит токенов/времени и список необработанных источников.

## Журнал изменений

| Дата | Задача | Что сделано | Проверка / коммит |
|---|---|---|---|
| 2026-12-26 | — | Создан `docs/plan.md` с задачами T1–T15 по итогам анализа зазоров | — |
| 2026-12-26 | — | Создан `docs/progress.md` с текущим состоянием проекта | — |
| 2026-12-26 | — | Создан `docs/agents.md` с инструкциями ведения плана и прогресса | — |
| 2026-12-26 | T16 | Добавлена задача роутинга моделей по этапам: таблица «этап → модель», каскады, эскалация, fallback, кэширование, наблюдаемость и критерии приёмки | — |
| 2026-12-26 | T17 | Добавлена задача fallback, лимитов и частичного результата: политика fallback (пробелы, `unchecked`, нечитаемые и конфиденциальные источники), лимиты источников/итераций/токенов/времени/стоимости, защита от dead loop и контракт частичного результата | — |
| 2026-12-26 | T18 | Добавлена задача защиты от отказов: семантический grounding, валидация вывода LLM, prompt injection, изменение источника, надёжность чанкинга, backoff/очередь/circuit breaker, fail-closed конфиденциальность, качество входных данных и наблюдаемость отказов | — |
| 2026-12-27 | — | Исправлен `chunk_id`: добавлен `source_id`, чтобы одинаковые границы чанков из разных файлов не конфликтовали в SQLite; добавлена очистка legacy-чанков и изоляция тестовых источников | `app/memory/indexer.py`, `app/memory/store.py`, `tests/test_conflicts.py`; pytest 29 passed; commit `caee5cb` |
| 2026-12-27 | T19 | Добавлена очистка памяти: `MemoryStore.clear_graph()`, `POST /memory/reset`, кнопка «Очистить память» в веб-клиенте; удаляются узлы/рёбра графа, `sources/`, `source_meta` и индекс сохраняются | `app/memory/store.py`, `app/server.py`, `web/index.html`, `web/app.js`, `web/styles.css`, `tests/test_sources_ui_api.py`; pytest 30 passed; commit `caee5cb` |
