"""Справочник классификации требований и валидация полей классификации."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from app.context import CONTEXT_DIR, load_context_file

DEFAULT_CLASSIFICATION: dict[str, dict[str, str]] = {
    "types": {
        "functional": "Функциональное требование — что система должна делать",
        "non_functional": "Нефункциональное требование — качество или ограничение поведения системы",
        "constraint": "Ограничение — бизнес-, техническое или регуляторное",
        "assumption": "Допущение",
        "open_question": "Открытый вопрос или неоднозначность",
    },
    "functional_domains": {
        "auth_access": "Аутентификация, авторизация, роли и доступ",
        "users_profiles": "Пользователи, профили, настройки",
        "catalog_search": "Каталог, поиск, фильтрация",
        "orders_payments": "Заказы, оплата, биллинг",
        "notifications": "Уведомления, рассылки",
        "integrations": "Интеграции с внешними системами и API",
        "reporting_analytics": "Отчёты, аналитика, экспорт",
        "admin": "Администрирование, справочники",
        "content_media": "Контент, файлы, медиа",
        "ui_navigation": "Интерфейс, навигация, формы",
        "data_processing": "Импорт/экспорт, обработка данных",
        "other": "Прочее — требует ручного уточнения",
    },
    "nfr_categories": {
        "performance": "Производительность",
        "scalability": "Масштабируемость",
        "reliability_availability": "Надёжность и доступность",
        "security": "Безопасность",
        "usability_accessibility": "Удобство использования и доступность",
        "compatibility": "Совместимость",
        "maintainability": "Сопровождаемость",
        "observability": "Наблюдаемость",
        "compliance_legal": "Соответствие требованиям и законодательству",
        "localization": "Локализация",
        "data_integrity_storage": "Целостность и хранение данных",
        "other": "Прочее — требует ручного уточнения",
    },
    "constraint_kinds": {
        "business": "Бизнес-ограничение",
        "technical": "Техническое ограничение",
        "regulatory": "Регуляторное ограничение",
    },
}


def load_classification(context_dir: Path | None = None) -> dict[str, dict[str, str]]:
    """Загружает справочник классификации из context/classification.json.

    При отсутствии или повреждении файла возвращается встроенный справочник.
    """
    text = load_context_file("classification.json", context_dir or CONTEXT_DIR)
    if not text:
        return copy.deepcopy(DEFAULT_CLASSIFICATION)
    try:
        loaded = json.loads(text)
    except (ValueError, TypeError):
        return copy.deepcopy(DEFAULT_CLASSIFICATION)
    if not isinstance(loaded, dict):
        return copy.deepcopy(DEFAULT_CLASSIFICATION)
    result = copy.deepcopy(DEFAULT_CLASSIFICATION)
    for key in result:
        value = loaded.get(key)
        if isinstance(value, dict) and value:
            result[key] = {str(k): str(v) for k, v in value.items()}
    return result


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    return cleaned or None


def normalize_classification(
    raw: dict[str, Any], classification: dict[str, dict[str, str]]
) -> tuple[dict[str, Any], list[str]]:
    """Нормализует классификацию кандидата.

    Возвращает поля классификации и список замечаний. Неизвестный тип,
    домен или категория не теряются молча: подставляется безопасное значение,
    а замечание переводит кандидата в needs_review.
    """
    warnings: list[str] = []
    raw_type = _clean(raw.get("type"))
    raw_domain = _clean(raw.get("domain"))
    raw_nfr = _clean(raw.get("nfr_category"))
    raw_constraint = _clean(raw.get("constraint_kind"))

    types = classification["types"]
    domains = classification["functional_domains"]
    nfr_categories = classification["nfr_categories"]
    constraint_kinds = classification["constraint_kinds"]

    if raw_type not in types:
        warnings.append(f"unknown_type:{raw_type or 'empty'}")
        req_type = "open_question"
    else:
        req_type = str(raw_type)

    fields = {
        "type": req_type,
        "domain": None,
        "nfr_category": None,
        "constraint_kind": None,
    }

    if req_type == "functional":
        if raw_domain not in domains:
            warnings.append(f"unknown_domain:{raw_domain or 'empty'}")
            fields["domain"] = "other"
        else:
            fields["domain"] = raw_domain
    elif req_type == "non_functional":
        if raw_nfr not in nfr_categories:
            warnings.append(f"unknown_nfr_category:{raw_nfr or 'empty'}")
            fields["nfr_category"] = "other"
        else:
            fields["nfr_category"] = raw_nfr
    elif req_type == "constraint":
        if raw_constraint not in constraint_kinds:
            warnings.append(f"unknown_constraint_kind:{raw_constraint or 'empty'}")
            fields["constraint_kind"] = "technical"
        else:
            fields["constraint_kind"] = raw_constraint

    return fields, warnings


def validate_classification_strict(
    raw: dict[str, Any], classification: dict[str, dict[str, str]]
) -> dict[str, Any]:
    """Строгая проверка классификации для ручного редактирования.

    Бросает ValueError при недопустимом типе или отсутствии обязательного
    домена/категории/вида ограничения.
    """
    req_type = _clean(raw.get("type"))
    types = classification["types"]
    if req_type not in types:
        raise ValueError("Недопустимый тип требования")

    fields: dict[str, Any] = {
        "type": req_type,
        "domain": None,
        "nfr_category": None,
        "constraint_kind": None,
    }
    if req_type == "functional":
        domain = _clean(raw.get("domain"))
        if domain not in classification["functional_domains"]:
            raise ValueError("Для функционального требования нужен домен из справочника")
        fields["domain"] = domain
    elif req_type == "non_functional":
        category = _clean(raw.get("nfr_category"))
        if category not in classification["nfr_categories"]:
            raise ValueError("Для нефункционального требования нужна категория из справочника")
        fields["nfr_category"] = category
    elif req_type == "constraint":
        kind = _clean(raw.get("constraint_kind"))
        if kind not in classification["constraint_kinds"]:
            raise ValueError("Для ограничения нужен вид из справочника")
        fields["constraint_kind"] = kind
    return fields
