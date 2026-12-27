# Архитектура Requirements Agent

Документ описывает архитектуру AI-агента анализа требований (кейс 11) на основе
разделов [`README.md`](../README.md). Ключевая идея: LLM помогает извлекать и
формулировать требования, но **факт требования подтверждается только детерминированной
проверкой дословной цитаты** в исходном файле.

## 1. Назначение и принципы

- Превращает сырые материалы (`sources/`: транскрипты встреч, заметки, старые ТЗ) в
  структурированный документ требований с user stories и acceptance criteria (Given/When/Then).
- **Никаких «додуманных» требований:** каждое требование имеет трассировку
  «источник → требование» (`source_id`, `char_start`, `char_end`, дословная `quote`, `verification`).
- **Детерминированный гейт факта:** единственный источник подтверждения цитаты —
  read-only инструмент `verify_exact_quote()`; LLM, векторный поиск и граф дают только кандидатов.
- **Локальная проверка:** чтение источников, проверка цитат и поиск противоречий работают
  без сети; LLM и API-ключ нужны только для свободного извлечения/формулирования требований.
- **Наблюдаемость:** поток событий SSE, heartbeat, replay по `Last-Event-ID`, артефакты
  выполнения и эндпоинты состояния памяти.

## 2. Компоненты и структура

```text
requirements_agent.py          # CLI: demo | verify <source_id> "<quote>" | agent [--mock] "<prompt>"
app/
  server.py                    # FastAPI: HTTP-вход, SSE, загрузка источников, память, артефакты
  context.py                   # сборка system prompt/messages, SOURCE_CACHE, манифест источников
  agent_core.py                # TOOLS, execute_tool, verify_exact_quote, SOP, tool-loop, генераторы событий
  streaming.py                 # форматирование SSE-кадров (id, event, data, comment)
  artifacts.py                 # artifacts_dir, events.jsonl, report.json, conflicts.json
  requirements_doc.py          # нормализация требований, рендер Markdown по шаблону, fallback-парсер
  memory/
    store.py                   # SQLite: source_meta, chunks + FTS5, nodes/edges; rrf_merge
    embeddings.py              # HashEmbedder (по умолчанию), OpenAIEmbedder, cosine_similarity
    indexer.py                 # make_chunks, MemoryIndexer.sync, latest_source_id, statement_candidates
    attribution.py             # extract_statements, load_stakeholders, infer_owner
    graph.py                   # GraphMemory: Quote/Requirement/Conflict/Decision, commit, record_*
    conflicts.py               # ConflictDetector, contradiction_reason
    extractor.py               # детерминированное извлечение требований из одного источника
web/                           # веб-клиент: index.html, app.js, styles.css (раздаётся на /static/*)
sources/                       # динамический контекст: транскрипты/заметки (SOURCES_DIR)
context/                       # статический контекст: template.md, glossary.md, stakeholders.md (CONTEXT_DIR)
scripts/replay_scenario.py     # воспроизводимый SSE-клиент
tests/                         # pytest: сценарий потока, конфликты/память, API загрузки/извлечения
out/<request_id>/              # артефакты выполнения (OUT_DIR); out/memory.sqlite (MEMORY_DB)
```

## 3. Маршрутизация запросов

| Вход | Условие | Исполнитель | LLM |
|---|---|---|---|
| `POST /chat/stream` | `mock=true` или `MOCK_LLM=1` | `_stream_mock_events` | нет |
| `POST /chat/stream` | `query_mode=conflicts` или слово «противореч» в `message` (`auto`) | `ConflictDetector` + `_stream_conflicts_events` | нет |
| `POST /chat/stream` | иначе | OpenAI chat completions tool-loop (`_stream_agent_events_inner`) | да |
| `POST /chat` | те же три ветки | тот же `stream_agent`, ответ JSON | зависит |
| `POST /sources` | загрузка `.txt`/`.md` | запись в `sources/`, `clear_source_cache()`, `indexer.sync()` | нет |
| `POST /sources/{source_id}/extract` | кнопка «Извлечь требования» | `app/memory/extractor.py` + граф | нет |
| `GET /requirements` | просмотр сохранённых требований | `GraphMemory.confirmed_quotes()` + `normalize_requirement` | нет |
| `GET /memory/{status,requirements,conflicts}` | состояние памяти | `MemoryStore` / `GraphMemory` | нет |
| `POST /memory/reset` | кнопка «Очистить память» | `MemoryStore.clear_graph()`: удаляет узлы/рёбра графа, сохраняет схему, индекс и `sources/` | нет |
| `GET /sources`, `GET /sources/{source_id}` | манифест (`mtime_ns`, `size_bytes`) и текст источника | `app/context.py` | нет |
| CLI `agent` | без `--mock` | `stream_agent_events` (LLM tool-loop) | да |
| CLI `demo`, `verify` | — | `verify_exact_quote` | нет |

Порядок событий mock-режима:
`meta → tool_start(verify_exact_quote) → tool_end(status=OK) → requirements → token… → done`.

Порядок событий запроса про противоречия (в обычном режиме `mock=false`, без ключа):
`meta → conflicts → requirements → token… → done` (`finish_reason: "stop"`).

## 4. Контракт инструмента и SOP

### `verify_exact_quote`

Детерминированная проверка подстроки (а не смысловое сравнение).

| Аргумент | Тип | Описание |
|---|---|---|
| `source_id` | `string` | ID или имя файла источника |
| `quote` | `string` | Цитата для дословной проверки |

Успешный результат:

```json
{"status": "OK", "found": true, "char_start": 1450, "char_end": 1502, "source_id": "meeting_01.txt"}
```

Классы ошибок:

| Класс | Причина |
|---|---|
| `not_found` | цитаты нет в тексте (возможна галлюцинация) |
| `whitespace_mismatch` | совпадение есть только после нормализации пробелов |
| `source_not_found` | источник не найден / путь вне каталога источников |
| `file_read_error` | ошибка чтения файла или кодировки |
| `validation` | пустая или слишком короткая цитата |
| `execution_failed` | исключение при выполнении инструмента |

Наружу исключения не выбрасываются: непредвиденные ошибки превращаются в `execution_failed`.

### Архитектура вызова инструмента

**Tool Contract** (JSON-схема) → **Schema Validator** и **Policy Engine** (разрешены
только read-only инструменты: `list_sources`, `read_source`, `verify_exact_quote`,
`find_conflicts`; лишние аргументы отклоняются) → **Executor** (локальный Python, кэш
источников) → **Result Formatter** (компактный JSON) → возврат результата в LLM.

### SOP реакции агента

| Результат проверки | Действие агента |
|---|---|
| `OK` | принять требование и записать трассировку (файл + позиции + цитата) |
| `not_found` | отвергнуть требование: нет опоры в источнике |
| `whitespace_mismatch` | скопировать цитату дословно и повторить проверку |
| `source_not_found` / `file_read_error` | проверить файл и конфигурацию, не включать требование |
| `validation` | скорректировать цитату и повторить |

## 5. Взаимодействие Runtime ↔ LLM (Contract Flow)

```text
┌─────────────┐   Request (tools + messages)    ┌──────────────┐
│   Agent     │ ──────────────────────────────▶ │     LLM      │
│  (Runtime)  │                                 │              │
└─────────────┘                                 └──────────────┘
      │                                                │
      │◀──────── Response: tool_calls ─────────────────┘
      │          (finish_reason: "tool_calls")
      ▼
┌─────────────┐
│  Executor   │  verify_exact_quote(source_id, quote)
│  (Python)   │  → {"status": "ERROR", "error_class": "not_found"}
└─────────────┘
      │
      │  Request (messages + role:"tool" с результатом)
      ▼
┌─────────────┐                                 ┌──────────────┐
│   Agent     │ ──────────────────────────────▶ │     LLM      │
│  (Runtime)  │                                 │              │
└─────────────┘                                 └──────────────┘
      │◀──────── Response: content (финал) ────────────┘
      │          (finish_reason: "stop")
```

LLM-цикл (`app/agent_core.py`): `client.chat.completions.create(..., stream=True,
temperature=0, tools=TOOLS)` до 6 итераций; модель выбирает инструменты, получает их
результаты и формирует финальный текст. Структурированные требования собираются из
текста и подтверждённых цитат (`build_requirements_from_text`), а при наличии события
`requirements` именно оно считается источником истины.

## 6. Контекст и кэширование

В каждый запрос к LLM (`build_messages()` / `build_system_prompt()` в `app/context.py`) попадают:

1. системная инструкция + SOP + запрет галлюцинаций + граница доверия;
2. проектный контекст из `./context/` (`template.md`, `glossary.md`, `stakeholders.md`);
3. манифест источников из `./sources/` (`source_id`, `size_bytes`, `mtime_ns`);
4. история диалога (`history`) и текущее сообщение пользователя.

Флаг запроса `include_context` (по умолчанию `true`) управляет только секциями
проектного контекста; SOP, манифест источников, граница доверия и source tools остаются.

### `SOURCE_CACHE`

- При каждом `load_source()` берётся fingerprint файла (`mtime_ns + size`).
- Fingerprint совпал — возвращается кэшированный текст; изменился — файл перечитывается;
  файл удалён/переименован — запись удаляется, возвращается `FileNotFoundError`.
- `context/*.md` не кэшируются и читаются при каждой сборке промпта.
- Ручной сброс — `clear_source_cache()`.

## 7. SSE-транспорт

`POST /chat/stream` возвращает `text/event-stream`. Основные события:

```text
event: meta
data: {"request_id":"...","model":"gpt-4o"}

event: tool_start
data: {"request_id":"...","tool_call_id":"...","name":"verify_exact_quote","arguments":{...}}

event: tool_end
data: {"request_id":"...","tool_call_id":"...","name":"verify_exact_quote","result":{...},"sop":"..."}

event: requirements
data: {"request_id":"...","requirements":[...]}

event: conflicts
data: {"request_id":"...","latest_source_id":"...","conflicts":[...],"stats":{...}}

event: token
data: {"request_id":"...","delta":"..."}

event: done
data: {"request_id":"...","finish_reason":"stop"}
```

Надёжность транспорта:

- финальное событие `done` всегда последнее; при ошибке добавляются `error` и `done(finish_reason="error")`;
- heartbeat — SSE-комментарий `: ping` после 15 с тишины;
- все события имеют `id: <request_id>:<n>`; переподключение с `Last-Event-ID` отдаёт
  пропущенные события из in-memory буфера `EVENT_STORE`;
- параметры замедления: `event_delay_min_ms`/`event_delay_max_ms` — пауза между всеми
  событиями, `token_delay_ms` — только между токенами.

## 8. Память: гибридный индекс и граф

Контур `app/memory/` ищет противоречия между последним источником и ранее подтверждёнными
требованиями.

1. **Последний источник** определяется по `mtime_ns` из `list_sources()` (не по имени файла).
2. **Гибридный индекс** (SQLite + FTS5 + вектор, RRF):
   - `source_meta` — fingerprint источников (`mtime_ns + size`);
   - `chunks` — перекрывающиеся чанки с **глобальными** `char_start/char_end`;
   - `chunks_fts` — лексический поиск BM25;
   - вектор: по умолчанию локальный детерминированный `HashEmbedder` (слова + char 3-граммы),
     опционально `OpenAIEmbedder` (`MEMORY_EMBEDDER=openai`, `MEMORY_EMBEDDING_MODEL`,
     по умолчанию `text-embedding-3-small`);
   - результаты лексики и вектора объединяются `rrf_merge` (Reciprocal Rank Fusion);
   - индекс инвалидируется по fingerprint `mtime_ns + size`.
3. **Графовая память** (`nodes`/`edges` в том же SQLite):
   - узлы: `Source`, `Quote`, `Requirement`, `Stakeholder`, `Term`, `Conflict`, `Decision`;
   - рёбра: `derived_from`, `attributed_to`, `owned_by`, `mentions_term`, `conflicts_with`,
     `supersedes`, `links`, `resolves`;
   - `Quote.attributed_to` — спикер реплики (`[14:20] Иван (PM): …`);
   - `Requirement.owned_by` — ответственный из `context/stakeholders.md`, иначе `null`.
4. **Гейт факта:** индекс и граф дают только кандидатов; обе стороны конфликта проходят
   `verify_exact_quote()`, а `contradiction_reason()` проверяет общую тему и разные
   значения/противоположную полярность. Узел `Requirement` не создаётся без `OK`.
5. **Разрешение конфликтов:** `Decision` + рёбра `resolves`/`supersedes` помечают конфликт
   `resolved`, и он не поднимается повторно.

Режим поиска противоречий включается в `POST /chat/stream` и `POST /chat` автоматически
при слове «противореч» (`query_mode=auto`) либо явно `query_mode=conflicts` /
`query_mode=requirements`. Поскольку все факты подтверждены детерминированно, запрос
работает при `mock=false` без `OPENAI_API_KEY` и без пакета `openai`.

Детерминированное извлечение требований из одного источника (`POST /sources/{source_id}/extract`)
использует те же принципы: `extract_statements()` → `verify_exact_quote()` для каждой
реплики → `infer_owner()` → `normalize_requirement()` → `GraphMemory.commit_requirement()`.

Служебные эндпоинты: `GET /memory/status`, `GET /memory/requirements`,
`GET /memory/conflicts`, `POST /memory/reset`, `GET /requirements`. `POST /memory/reset`
удаляет узлы и рёбра графа (требования, цитаты, конфликты, решения и связанные
сущности), не затрагивая схему БД, `source_meta`, чанки/FTS и файлы `sources/`.
База по умолчанию `OUT_DIR/memory.sqlite`,
переопределяется `MEMORY_DB`. Интерфейсы `MemoryStore`/`Embedder` позволяют заменить
SQLite-бэкенд на Qdrant + Neo4j без изменения агента.

## 9. Артефакты выполнения

После финализации (`done` или ошибка) сервер пишет в `./out/<request_id>/` (каталог
переопределяется `OUT_DIR`):

- `events.jsonl` — все события потока (`meta/tool_start/tool_end/requirements/conflicts/token/done/error`);
- `requirements.json` — структурированные требования (источник истины);
- `requirements.md` — документ по шаблону `context/template.md` (`## REQ-001`, User Story,
  Given/When/Then, трассировка, открытые вопросы);
- `report.json` — отчёт выполнения: вопрос, модель, `finish_reason`, инструменты, ошибки, требования;
- `conflicts.json` — при поиске противоречий: обе дословные цитаты, источники, атрибуция и причина.

Схема требования в `requirements.json`:

```json
{
  "id": "REQ-001",
  "title": "Авторизация через SSO",
  "user_story": {"role": "...", "goal": "...", "value": "..."},
  "acceptance_criteria": {"given": "...", "when": "...", "then": "..."},
  "traceability": {
    "source_id": "meeting_01.txt",
    "char_start": 97,
    "char_end": 152,
    "quote": "Пользователи должны проходить аутентификацию через SSO.",
    "verification": "OK"
  },
  "priority": "Must",
  "status": "verified",
  "attributed_to": null,
  "owned_by": null,
  "conflicts_with": [],
  "open_questions": []
}
```

Если события `requirements` нет, требования собираются из финального текста и
подтверждённых цитат (`build_requirements_from_text`).

## 10. Веб-клиент

`web/` раздаётся сервером (`/`, `/static/*`):

- **Meeting-файлы и извлечение требований:**
  - «Добавить файл» → `POST /sources` (`{source_id, content, overwrite}`): проверка имени
    (только `.txt`/`.md`, без путей и `.env`/`.key`/`.pem`/`secrets`), запись в `sources/`,
    сброс `SOURCE_CACHE`, `indexer.sync()`;
  - «Извлечь требования» → `POST /sources/{source_id}/extract` (LLM не нужен);
  - «Просмотр извлечённых требований» → `GET /requirements`;
  - «Очистить память» → `POST /memory/reset` (с подтверждением): удаляет требования,
    конфликты и решения из графа, `sources/` и индекс остаются; затем можно заново
    извлечь требования.
- **Поток:** `POST /chat/stream` через `fetch` + `response.body.getReader()`, разбор
  SSE-кадров по мере поступления, `event:` в ленте, `token.delta` в области «Ответ».
- **Карточки:** `requirements` — требования с подсветкой `char_start…char_end` и сверкой
  с цитатой; `conflicts` — пары противоречий с обеими цитатами, источниками и атрибуцией.
- Текст источника для подсветки берётся из `GET /sources/{source_id}`.
- Чекбоксы `mock-режим` и замедление по умолчанию сняты.

## 11. Конфигурация (переменные окружения)

| Переменная | Назначение | По умолчанию |
|---|---|---|
| `SOURCES_DIR` | каталог источников | `./sources` |
| `CONTEXT_DIR` | каталог проектного контекста | `./context` |
| `OUT_DIR` | каталог артефактов | `./out` |
| `MEMORY_DB` | файл SQLite памяти | `OUT_DIR/memory.sqlite` |
| `MEMORY_EMBEDDER` | `hash` или `openai` | `hash` |
| `MEMORY_EMBEDDING_MODEL` | модель эмбеддингов для `openai` | `text-embedding-3-small` |
| `MOCK_LLM` | `1`/`true`/`yes` — детерминированный mock без LLM | не задано |
| `OPENAI_API_KEY` | ключ OpenAI-совместимого API (нужен для LLM-ветки) | — |
| `OPENAI_BASE_URL` | базовый URL OpenAI-совместимого API | SDK-дефолт OpenAI |
| `OPENAI_MODEL` | модель для chat completions | `gpt-4o` |

## 12. Проверка и git-хуки

```bash
python -m pip install -r requirements.txt
python -m pytest -q tests
```

Тесты (`tests/`) покрывают: сборку промпта и контекста, mock/async SSE-сценарий,
heartbeat и replay, поиск противоречий и графовую память, запрос про противоречия без
`mock`/ключей, загрузку файлов и детерминированное извлечение требований.

Хуки `.husky/` (включаются `git config core.hooksPath .husky`): `pre-commit` и `pre-push`
запрещают коммит/пуш `.env`, `.env.*`, `*.key`, `*.pem`, `secrets/`; `commit-msg`
проверяет Conventional Commits.
