"""Сохранение артефактов выполнения агента требований.

Файлы пишутся в ./out/<request_id>/:
- events.jsonl — лог всех SSE-событий;
- requirements.json — структурированные требования (источник истины);
- requirements.md — документ, собранный по шаблону context/template.md;
- report.json — отчёт выполнения с инструментами, ошибками и трассировкой.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.requirements_doc import normalize_requirements, render_requirements_markdown

OUT_DIR = Path(os.getenv("OUT_DIR", "./out"))


def _safe_id(request_id: str) -> str:
    """Оставляет из request_id только безопасные для имени каталога символы."""
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in request_id)
    return safe or "request"


def artifacts_dir(request_id: str, out_dir: Path | None = None) -> Path:
    """Возвращает каталог артефактов запроса."""
    base = out_dir or OUT_DIR
    path = base / _safe_id(request_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_events_jsonl(request_id: str, events: list[dict[str, Any]], out_dir: Path | None = None) -> Path:
    """Записывает все события потока в events.jsonl."""
    path = artifacts_dir(request_id, out_dir) / "events.jsonl"
    with path.open("w", encoding="utf-8") as fh:
        for event in events:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    return path


def extract_verifications(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Достаёт из событий подтверждённые цитаты с координатами в источнике."""
    tool_starts: dict[str, dict[str, Any]] = {}
    verified: list[dict[str, Any]] = []

    for event in events:
        name = event.get("event")
        data = event.get("data", {})
        if name == "tool_start":
            tool_starts[str(data.get("tool_call_id", ""))] = data
        elif name == "tool_end":
            result = data.get("result", {})
            if data.get("name") == "verify_exact_quote" and result.get("status") == "OK":
                start = tool_starts.get(str(data.get("tool_call_id", "")), {})
                verified.append(
                    {
                        "source_id": result.get("source_id"),
                        "char_start": result.get("char_start"),
                        "char_end": result.get("char_end"),
                        "quote": start.get("arguments", {}).get("quote", ""),
                        "verification": "OK",
                    }
                )
    return verified


def build_report(
    request_id: str,
    question: str,
    model: str,
    events: list[dict[str, Any]],
    final_text: str,
    finished_at: str,
    requirements: list[dict[str, Any]] | None = None,
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Собирает отчёт выполнения из событий потока.

    Если переданы структурированные требования из события requirements,
    report.json использует их. Иначе отчёт строится из подтверждённых цитат.
    """
    tools: list[dict[str, Any]] = []
    tool_starts: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, Any]] = []
    finish_reason = "error"

    for event in events:
        name = event.get("event")
        data = event.get("data", {})
        if name == "tool_start":
            tool_starts[str(data.get("tool_call_id", ""))] = data
        elif name == "tool_end":
            start = tool_starts.get(str(data.get("tool_call_id", "")), {})
            tools.append(
                {
                    "tool_call_id": data.get("tool_call_id"),
                    "name": data.get("name"),
                    "arguments": start.get("arguments", {}),
                    "result": data.get("result", {}),
                    "sop": data.get("sop", ""),
                }
            )
        elif name == "error":
            errors.append(data)
        elif name == "done":
            finish_reason = data.get("finish_reason", "error")
            usage = data.get("usage", usage)

    structured = normalize_requirements(requirements) if requirements is not None else []
    if structured:
        report_requirements: list[dict[str, Any]] = []
        for requirement in structured:
            item = dict(requirement)
            trace = item.get("traceability", {})
            # Плоские поля оставлены для совместимости со старыми потребителями report.json.
            item.update(
                {
                    "source_id": trace.get("source_id"),
                    "char_start": trace.get("char_start"),
                    "char_end": trace.get("char_end"),
                    "quote": trace.get("quote", ""),
                    "verification": trace.get("verification", "OK"),
                }
            )
            report_requirements.append(item)
    else:
        report_requirements = extract_verifications(events)

    return {
        "request_id": request_id,
        "question": question,
        "model": model,
        "finished_at": finished_at,
        "finish_reason": finish_reason,
        "requirements": report_requirements,
        "tools": tools,
        "errors": errors,
        "usage": usage or {},
        "final_text": final_text,
    }


def write_report(request_id: str, report: dict[str, Any], out_dir: Path | None = None) -> Path:
    """Записывает report.json."""
    path = artifacts_dir(request_id, out_dir) / "report.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def write_requirements_json(
    request_id: str,
    requirements: list[dict[str, Any]],
    out_dir: Path | None = None,
) -> Path:
    """Записывает нормализованные требования в requirements.json."""
    normalized = normalize_requirements(requirements)
    path = artifacts_dir(request_id, out_dir) / "requirements.json"
    path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def write_requirements_md(request_id: str, text: str, out_dir: Path | None = None) -> Path:
    """Записывает произвольный markdown (используется для сырого ответа)."""
    path = artifacts_dir(request_id, out_dir) / "requirements.md"
    path.write_text(text.rstrip() + "\n", encoding="utf-8")
    return path


def write_requirements_document(
    request_id: str,
    requirements: list[dict[str, Any]],
    out_dir: Path | None = None,
    template_text: str | None = None,
) -> tuple[Path, Path]:
    """Сохраняет requirements.json и requirements.md по шаблону context/template.md."""
    normalized = normalize_requirements(requirements)
    json_path = write_requirements_json(request_id, normalized, out_dir)

    markdown = render_requirements_markdown(normalized, template_text=template_text)
    md_path = artifacts_dir(request_id, out_dir) / "requirements.md"
    md_path.write_text(markdown.rstrip() + "\n", encoding="utf-8")
    return json_path, md_path


def write_conflicts(
    request_id: str, conflicts_payload: dict[str, Any], out_dir: Path | None = None
) -> Path:
    """Записывает противоречия (обе цитаты, источники, атрибуция) в conflicts.json."""
    path = artifacts_dir(request_id, out_dir) / "conflicts.json"
    path.write_text(
        json.dumps(conflicts_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def utc_now() -> str:
    """Возвращает текущее время в ISO 8601 UTC."""
    return datetime.now(timezone.utc).isoformat()
