"""Скрытые конфликты панели администратора («больше не показывать»).

У каждого пересечения в /admin есть галочка «больше не показывать».
Отмеченные конфликты:

  * пропадают из панели администратора (по умолчанию; галочка
    «показывать скрытые» возвращает их в приглушённом виде);
  * не показываются бейджами на странице расписания и в Excel-экспорте;
  * пропадают из /api/conflicts.

Решения администратора хранятся в JSON-файле рядом с config.yaml
(hidden_conflicts.json) и переживают перезапуск приложения и обновление
файлов расписания. Идентификатор конфликта — стабильный хэш его
содержимого (см. conflicts.conflict_key): пока соответствующие занятия
в xlsx не изменились, ключ остаётся тем же при любых перечитках файлов.

Файл — словарь «ключ → {hidden_at, info}», info — краткая
человекочитаемая подпись конфликта на момент скрытия.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_PATH: Path | None = None


def init(path: Path) -> None:
    """Задать путь к файлу хранилища (вызывается при старте приложения)."""
    global _PATH
    _PATH = path


def _load() -> dict[str, Any]:
    """Прочитать файл (без блокировки — вызывается под _LOCK)."""
    if _PATH is None:
        return {"items": {}}
    try:
        raw = json.loads(_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"items": {}}
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), dict):
        return {"items": {}}
    return raw


def _save(data: dict[str, Any]) -> None:
    """Записать файл атомарно (tmp + replace), создав папку при необходимости."""
    if _PATH is None:
        return
    data.setdefault("comment", "Скрытые конфликты /admin (галочка «больше не показывать»)")
    data["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    _PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_PATH)


def hidden_keys() -> set[str]:
    """Множество ключей скрытых конфликтов."""
    with _LOCK:
        return set(_load()["items"].keys())


def hidden_meta() -> dict[str, Any]:
    """Полное содержимое хранилища (ключ → метаданные скрытия)."""
    with _LOCK:
        return dict(_load()["items"])


def set_hidden(key: str, is_hidden: bool, info: str | None = None) -> None:
    """Скрыть ключ (is_hidden=True) или вернуть конфликт в показ (False)."""
    key = str(key or "").strip()
    if not key:
        return
    with _LOCK:
        data = _load()
        items = data["items"]
        if is_hidden:
            items[key] = {
                "hidden_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "info": (info or "").strip(),
            }
        else:
            items.pop(key, None)
        _save(data)
