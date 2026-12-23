"""Воспроизводимый сценарий SSE-стриминга агента требований.

Скрипт отправляет POST /chat/stream и печатает события в порядке поступления.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request


def main() -> int:
    """Запускает воспроизводимый сценарий и печатает SSE-события."""
    parser = argparse.ArgumentParser(description="Replay SSE scenario")
    parser.add_argument("--url", default="http://127.0.0.1:8000/chat/stream", help="URL SSE-эндпоинта")
    parser.add_argument(
        "--message",
        default="извлеки требования из meeting_01.txt про авторизацию",
        help="Сообщение пользователя",
    )
    parser.add_argument("--mock", action="store_true", help="Запросить mock-режим у сервера")
    args = parser.parse_args()

    payload = {"message": args.message, "include_context": True}
    if args.mock:
        payload["mock"] = True

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        args.url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        method="POST",
    )

    print(f"POST {args.url}")
    print(f"message: {args.message}")
    print("---")

    with urllib.request.urlopen(req, timeout=120) as resp:
        event_name = None
        data_lines: list[str] = []
        for raw_line in resp:
            line = raw_line.decode("utf-8").rstrip("\n").rstrip("\r")
            if line.startswith(":"):
                print(f"comment: {line}")
            elif line.startswith("id:"):
                print(f"id: {line[len('id:'):].strip()}")
            elif line.startswith("event:"):
                event_name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].lstrip())
            elif line == "":
                if event_name is not None:
                    payload_text = "\n".join(data_lines)
                    print(f"event: {event_name}")
                    print(f"data: {payload_text}")
                    print()
                    if event_name == "done":
                        return 0
                event_name = None
                data_lines = []

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
