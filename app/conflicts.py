"""Конфликты для API: ключи («больше не показывать»), метки на карточках, публичная копия.
Сами пересечения ищет sched2.conflicts (SQL) по «действующему» расписанию (снимок xlsx + правки)."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any


def norm_teacher_key(name: str) -> str:
    """«Приданникова Е.В.» и «Приданникова Е. В.» → один ключ (без различий в пробелах и «ё»)."""
    s = re.sub(r"\s+", " ", str(name).lower().replace("ё", "е")).strip()
    return re.sub(r"\.\s+(?=[a-zа-я]\.)", ".", s)


def norm_room(room: str) -> str:
    return re.sub(r"\s+", " ", str(room).strip().lower()).replace("ё", "е")


def norm_subject(s: str) -> str:
    return re.sub(r"[\s.,;:()\-–—]+", "", str(s).lower().replace("ё", "е"))


def conflict_key(c: dict, week_id: str) -> str:
    """Стабильный идентификатор конфликта: хэш содержимого (неделя, тип, сущность, день, сигнатуры занятий).
    Косметика (написание ФИО/аудитории) ключ не меняет — скрытие переживает перечитку файлов."""
    def sig(r: dict) -> list:
        return [r["day"], r["periods"], norm_subject(r["subject"]), sorted(norm_teacher_key(t) for t in r["teachers"]),
                sorted(norm_room(x) for x in r["rooms"]), sorted(r["groups"]), r.get("source_key")]

    entity = norm_teacher_key(c["entity"]) if c["kind"] == "teacher" else norm_room(c["entity"])
    payload = {"week": week_id, "kind": c["kind"], "entity": entity, "day": c["day"],
               "lessons": sorted(sig(r) for r in c["lessons"])}
    return hashlib.sha1(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def with_keys(conflicts: list[dict], week_id: str) -> None:
    for c in conflicts:
        c["key"] = conflict_key(c, week_id)


def attach_conflicts(copies: list[dict], conflicts: list[dict]) -> None:
    """Прикрепляет к копиям занятий сведения об их конфликтах (по id занятия)."""
    by_id = {l["id"]: l for l in copies}
    for c in conflicts:
        for ref in c["lessons"]:
            l = by_id.get(ref["id"])
            if l is None:
                continue
            l.setdefault("conflicts", []).append({
                "kind": c["kind"], "entity": c["entity"], "time": c["time"], "weekday": c["weekday"],
                "soft": c.get("soft", False), "others": [r for r in c["lessons"] if r["id"] != ref["id"]],
            })


def public_conflicts(conflicts: list[dict]) -> list[dict[str, Any]]:
    return [dict(c, lessons=[dict(r) for r in c["lessons"]]) for c in conflicts]
