# Схема 1. Блок-схема агента (Mermaid)

```mermaid
flowchart TD
    U[Источники] --> P[parse_source tool]
    P --> C{Конфиденц.?}
    C -->|да| L[Локальная модель]
    C -->|нет| E[extract_requirements<br/>средняя]
    L --> E
    E --> T{Цитата есть?}
    T -->|нет| G[В пробелы]
    T -->|да| D[dedupe + conflict_check<br/>продвинутая]
    D --> DC{Дубль/конфликт?}
    DC -->|дубль| MR[Merge duplicates<br/>средняя]
    DC -->|конфликт| CR[resolve_conflict<br/>продвинутая, попытка 1]
    DC -->|нет| F
    CR --> RL{Разрешён?}
    RL -->|да| RES[Фиксация с цитатами A и B]
    RL -->|нет / лимит| OQ[Открытый вопрос<br/>с цитатами A и B]
    RES --> F[formulate_story<br/>средняя]
    MR --> F
    OQ --> F
    F --> Q[find_gaps_and_questions<br/>средняя]
    Q --> B[build_doc tool]
    G --> B
    B --> V{Трассировка 100%?}
    V -->|нет| G
    V -->|да| OUT[Документ + трассировка<br/>+ конфликты + вопросы]
```
