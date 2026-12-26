# Схема 2. Диаграмма последовательности (Sequence, Mermaid)

```mermaid
sequenceDiagram
    autonumber
    actor A as Аналитик
    participant AG as Агент
    participant T as Инструменты<br/>(parse, build_doc)
    participant M1 as Средняя модель
    participant M2 as Продвинутая модель
    participant R as Правила<br/>(трассировка, цитаты)
    participant DB as Хранилище<br/>(источники, требования)

    A->>AG: Запуск (набор источников)
    loop По каждому источнику (лимит 20)
        AG->>T: read_source(file)
        T-->>AG: текст + метаданные
        AG->>M1: extract_requirements(source)
        M1-->>AG: кандидаты (цитата, место, тип)
        AG->>R: проверка «цитата есть в источнике?»
        alt цитата не найдена
            R-->>AG: нет
            AG->>DB: кандидат → «пробелы»
        else цитата найдена
            R-->>AG: да
            AG->>DB: сохранить кандидата
        end
    end

    AG->>M2: dedupe_and_conflict_check(все кандидаты)
    M2-->>AG: дубли / конфликты / чисто
    alt дубль
        AG->>M1: merge_duplicates
        M1-->>AG: объединённое требование
        AG->>DB: сохранить объединённое
    else конфликт
        AG->>M2: resolve_conflict (попытка 1)
        alt разрешён
            M2-->>AG: решение + цитаты A и B
            AG->>DB: зафиксировать решение
        else не разрешён / лимит 1
            M2-->>AG: не разрешён
            AG->>DB: открытый вопрос (цитаты A и B)
        end
    else чисто (нет дубля/конфликта)
        M2-->>AG: без изменений
    end

    AG->>M1: formulate_story + criteria
    M1-->>AG: US + Given/When/Then
    AG->>M1: find_gaps_and_questions
    M1-->>AG: пробелы + вопросы (+ неразрешённые конфликты)
    AG->>T: build_doc(structured)
    T-->>AG: документ
    AG->>R: проверка трассировки (100%?)
    alt не 100%
        R-->>AG: нет
        AG->>DB: требования без цитаты → «пробелы»
        Note over AG,DB: документ не собирается,<br/>проблемные требования в «пробелы»
    else 100%
        R-->>AG: да
        AG-->>A: документ + трассировка + конфликты + вопросы
    end
```
