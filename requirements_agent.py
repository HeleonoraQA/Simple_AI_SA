"""Агент-аналитик требований (кейс 11).

Детерминированная проверка дословности цитат (custom tool `verify_exact_quote`)
и LLM-цикл, в котором модель обязана проверять каждое извлечённое требование.

Источники читаются локально с диска; никаких внешних API для самих проверок нет.
Зависимость `openai` нужна только для режима `agent` без `--mock`.

Запуск:
    python requirements_agent.py demo
    python requirements_agent.py verify meeting_01.txt "точная цитата из файла"
    python requirements_agent.py agent "проанализируй источники и извлеки требования"
    python requirements_agent.py agent --mock "извлеки требования из meeting_01.txt про авторизацию"
"""

from __future__ import annotations

import json
import sys
from typing import Any

from dotenv import load_dotenv

# Загружаем .env до импорта модулей, читающих переменные окружения на уровне модуля.
load_dotenv()

from app.agent_core import SOP, SYSTEM_PROMPT, TOOLS, execute_tool, sop_decision, verify_exact_quote
from app.context import CONTEXT_DIR, SOURCE_CACHE, SOURCES_DIR, build_messages, list_sources
from app.agent_core import run_agent_with_tools, stream_agent_events


def _error(error_class: str, message: str) -> dict[str, Any]:
    """Формирует стандартный JSON-ответ об ошибке."""
    return {"status": "ERROR", "error_class": error_class, "message": message}


def _demo() -> None:
    """Демонстрирует классы результатов verify_exact_quote без LLM."""
    import tempfile
    from pathlib import Path

    tmp_dir = Path(tempfile.mkdtemp())
    (tmp_dir / "demo_meeting.txt").write_text(
        "Иван: Нужно, чтобы отчёт формировался автоматически каждую пятницу.\n"
        "Мария: Отчёт должен выгружаться в CSV.",
        encoding="utf-8",
    )
    cases = [
        "отчёт формировался автоматически каждую пятницу",  # OK
        "отчёт формировался автоматически каждую пятницу\n",  # not_found (перенос не совпадает)
        "отчёт формируется автоматически каждую пятницу",  # not_found
        "отчёт  формировался   автоматически каждую пятницу",  # whitespace_mismatch
        "Нужно, чтобы отчёт формировался автоматически каждую субботу",  # not_found
    ]
    for quote in cases:
        result = verify_exact_quote("demo_meeting.txt", quote, sources_dir=tmp_dir)
        print(json.dumps(result, ensure_ascii=False), "->", sop_decision(result))


def main(argv: list[str]) -> int:
    """Точка входа CLI."""
    if len(argv) < 2:
        print(__doc__)
        return 0

    command = argv[1]
    try:
        if command == "demo":
            _demo()
        elif command == "verify" and len(argv) == 4:
            result = verify_exact_quote(argv[2], argv[3], sources_dir=SOURCES_DIR)
            print(json.dumps(result, ensure_ascii=False))
            print(sop_decision(result))
            return 0 if result["status"] == "OK" else 1
        elif command == "agent" and len(argv) >= 3:
            args = argv[2:]
            mock = False
            if args and args[0] == "--mock":
                mock = True
                args = args[1:]
            prompt = " ".join(args).strip()
            if not prompt:
                print(__doc__)
                return 2
            messages = build_messages(
                prompt,
                history=None,
                sources_dir=SOURCES_DIR,
                context_dir=CONTEXT_DIR,
                base_prompt=SYSTEM_PROMPT,
                sop=SOP,
            )
            # Для CLI печатаем события в читаемом виде.
            for event in stream_agent_events(messages, sources_dir=SOURCES_DIR, mock=mock):
                etype = event["event"]
                data = event["data"]
                if etype == "tool_start":
                    print(f"[tool_start] {data['name']}({json.dumps(data['arguments'], ensure_ascii=False)})")
                elif etype == "tool_end":
                    print(f"[tool_end] {data['name']} -> {json.dumps(data['result'], ensure_ascii=False)} | SOP: {data['sop']}")
                elif etype == "requirements":
                    print(f"[requirements] {len(data['requirements'])} шт.")
                elif etype == "token":
                    print(data["delta"], end="", flush=True)
                elif etype == "error":
                    print(f"\n[error] {data['message']}")
                elif etype == "done":
                    print(f"\n[done] finish_reason={data['finish_reason']}")
        else:
            print(__doc__)
            return 2
    except Exception as exc:  # noqa: BLE001 - базовая обработка на границе CLI
        print(json.dumps(_error("execution_failed", str(exc)), ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
