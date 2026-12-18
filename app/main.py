"""FastAPI-приложение «Расписание».

Несколько файлов расписания (config.yaml), источник — WebDAV/NAS с
автоматическим отслеживанием изменений.

Единый просмотр: преподаватель ищет себя по ВСЕМ файлам сразу и выбирает
неделю (файлы объединяются, недели — по дате начала). Группы из разных
файлов образуют один список. Отдельный файл можно запросить явно через
параметр ?schedule=<key> (отладка/экспорт одного файла).

Контроль ошибок: пересечения преподавателей и аудиторий (внутри файла
и между файлами) собраны в панели администратора /admin — доступ по IP
из config.yaml, сразу ЗА ВСЕ НЕДЕЛИ. Страница расписания показывает
само расписание; конфликтные занятия помечаются бейджем пересечения
прямо на карточке (детали — при наведении). У каждого пересечения в
/admin есть галочка «больше не показывать» — скрытые конфликты (список
в hidden_conflicts.json рядом с config.yaml) не показываются нигде:
ни в панели, ни бейджами на карточках, ни в экспорте.

Кэш браузера: статика отдаётся с Cache-Control: no-cache и версией
?v=<хэш> в ссылках — после обновления приложения клиент получает свежие
app.js/style.css без «очистки кэша».

Запуск:  uvicorn app.main:app --host 0.0.0.0 --port 5000
или:     python -m app.main
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import CONFIG_PATH, load_config
from .auth import COOKIE_NAME, authenticate_ad, create_session, current_user
from . import hidden
from sched2 import db as D, effective as E, xlsx_patch as XP

from .conflicts import attach_conflicts, norm_teacher_key, public_conflicts
from .security import admin_access, client_ip, ensure_admin
from .store import ScheduleStore
from .webdav import check_credentials
from .view import ViewBuilder

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг",
            "пятница", "суббота", "воскресенье"]

store: ScheduleStore | None = None
view: ViewBuilder | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global store, view
    cfg = load_config(CONFIG_PATH)
    if cfg.webdav and cfg.schedules:
        try:
            await asyncio.to_thread(check_credentials, cfg.webdav, cfg.schedules[0].path)
        except PermissionError as exc:
            raise RuntimeError(str(exc)) from None
    hidden.init(CONFIG_PATH.parent / "hidden_conflicts.json")  # «больше не показывать»
    store = ScheduleStore(cfg)
    with store.db.lock:
        store.db.conn.execute("CREATE TABLE IF NOT EXISTS audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, username TEXT NOT NULL, ip TEXT, action TEXT NOT NULL, source TEXT, object_id TEXT, details TEXT)")
        store.db.conn.commit()
    view = ViewBuilder(store)
    await asyncio.to_thread(store.init_sync)          # быстрый старт на локальных копиях
    task = asyncio.create_task(store.poll_loop())     # проверка обновлений (сразу и далее по таймеру)
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(
    title="Расписание преподавателя и групп",
    description="Преподаватель или группа + неделя → расписание по всем файлам "
                "сразу (очное, заочное, …). Файлы загружаются с WebDAV/NAS и "
                "обновляются автоматически. /api/conflicts — пересечения "
                "преподавателей и аудиторий; /admin — панель администратора "
                "(доступ по IP).",
    version="3.2.0",
    lifespan=lifespan,
)

ALL_MARKS = {"all", "все", "*"}


def _resolve_key(schedule: str | None) -> str | None:
    """key файла или None = «все файлы вместе» (по умолчанию)."""
    keys = store.keys()
    if not keys:
        raise HTTPException(status_code=503, detail="Нет настроенных расписаний (config.yaml)")
    if schedule is None or schedule.strip().lower() in (ALL_MARKS | {""}):
        return None
    key = schedule.strip()
    if key not in keys:
        raise HTTPException(status_code=404, detail=f"Расписание «{key}» не найдено")
    return key


def _merged() -> dict[str, Any]:
    """Данные всех файлов, у которых есть снимок (снимок xlsx + правки администратора)."""
    data = view.get()
    if not data["files"]:
        raise HTTPException(
            status_code=503,
            detail="Файлы расписания ещё не загружены: "
                   + "; ".join(f"{k}: {store.entry(k)['message'] or 'ожидается'}" for k in store.keys()))
    return data


def _merged_one(key: str) -> dict[str, Any]:
    """Данные одного файла (тот же формат, что и _merged())."""
    data = view.get(key)
    if not data["files"]:
        e = store.entry(key)
        raise HTTPException(
            status_code=503,
            detail=f"Расписание «{key}» недоступно: {e['message'] or 'файл ещё не загружен'}")
    return data


def _resolve_view(schedule: str | None) -> dict[str, Any]:
    """Единый набор данных: все файлы или один (schedule=<key>)."""
    key = _resolve_key(schedule)
    return _merged() if key is None else _merged_one(key)


# ------------------------------------------------- раздача статики с кеш-бастингом

# Требование совместимости браузеров: старый app.js из кэша ломает страницу
# (ошибка «els.scheduleField is null» после обновлений). Поэтому:
#   1) index/admin.html отдаются с Cache-Control: no-cache — браузер каждый
#      раз перепроверяет их актуальность;
#   2) ссылки на CSS/JS в HTML получают ?v=<хэш файла> — новое содержимое
#      всегда новый URL, старый кэш не может «перебить» обновление.
_VER_CACHE: dict[str, tuple[tuple[int, int], str]] = {}
_VER_LOCK = threading.Lock()


def _static_version(name: str) -> str:
    """Короткий хэш содержимого файла статики (кешируется по mtime+size)."""
    path = STATIC_DIR / name
    try:
        st = path.stat()
    except OSError:
        return "0"
    key = (st.st_mtime_ns, st.st_size)
    with _VER_LOCK:
        cached = _VER_CACHE.get(name)
        if cached and cached[0] == key:
            return cached[1]
    ver = hashlib.sha1(path.read_bytes()).hexdigest()[:10]
    with _VER_LOCK:
        _VER_CACHE[name] = (key, ver)
    return ver


def _html_page(name: str) -> str:
    """HTML страницы с подставленными версиями ?v= у ссылок на статику."""
    html = (STATIC_DIR / name).read_text(encoding="utf-8")
    for asset in ("style.css", "app.js", "admin.js", "admin_tools.js", "login.js"):
        html = html.replace(f"/static/{asset}",
                            f"/static/{asset}?v={_static_version(asset)}")
    return html


def _current_week_id(weeks: list[dict]) -> str | None:
    """Неделя с сегодняшней датой; если такой в файлах нет — ближайшая
    по расстоянию до сегодня (между семестрами не прыгаем далеко)."""
    if not weeks:
        return None
    today = date.today()
    for w in weeks:
        if date.fromisoformat(w["start"]) <= today <= date.fromisoformat(w["end"]):
            return w["id"]
    best: tuple[int, str] | None = None
    for w in weeks:
        s, e = date.fromisoformat(w["start"]), date.fromisoformat(w["end"])
        d = (s - today).days if s > today else (today - e).days
        if best is None or d < best[0]:
            best = (d, w["id"])
    return best[1]


@app.get("/api/schedules", summary="Список расписаний (файлов) и их статус")
def api_schedules() -> list[dict[str, Any]]:
    return [store.public_status(k) for k in store.keys()]


@app.get("/api/meta", summary="Недели, преподаватели и группы (по всем файлам сразу)")
def api_meta(schedule: str | None = Query(
        None, description="key файла или nothing/all — все файлы")) -> dict[str, Any]:
    key = _resolve_key(schedule)
    data = _resolve_view(schedule)
    status_by_key = {s["key"]: s for s in
                     (store.public_status(k) for k in store.keys())}
    files = [{**f, **{k: status_by_key.get(f["key"], {}).get(k)
                      for k in ("state", "message", "revision",
                                "last_updated", "source")}}
             for f in data["files"]]
    return {
        "schedule": store.public_status(key) if key else None,
        "files": files,
        "weeks": data["weeks"],
        "teachers": data["teachers"],
        "groups": data["groups"],
        "rooms": data["rooms"],
        "current_week_id": _current_week_id(data["weeks"]),
        "today": date.today().isoformat(),
        "ui": {"group_source_filter": bool(store.cfg.ui and store.cfg.ui.group_source_filter)},
    }


@app.get("/api/teachers", summary="Список ФИО преподавателей (все файлы)")
def api_teachers(schedule: str | None = Query(None)) -> list[dict[str, Any]]:
    return _resolve_view(schedule)["teachers"]


@app.get("/api/groups", summary="Список учебных групп (все файлы)")
def api_groups(schedule: str | None = Query(None)) -> list[dict[str, Any]]:
    return _resolve_view(schedule)["groups"]


@app.get("/api/weeks", summary="Список недель (объединение по датам)")
def api_weeks(schedule: str | None = Query(None)) -> list[dict[str, Any]]:
    return _resolve_view(schedule)["weeks"]


def _week_conflicts(data: dict, w: dict) -> list[dict]:
    """Публичный список конфликтов недели БЕЗ скрытых (с полями key)."""
    drop = hidden.hidden_keys()
    return public_conflicts([c for c in data["conflicts"].get(w["id"], []) if c["key"] not in drop])


def _week_or_404(data: dict, week: str) -> dict:
    w = next((w for w in data["weeks"] if w["id"] == week or w["start"] == week), None)
    if w is None:
        raise HTTPException(status_code=404, detail=f"Неделя «{week}» не найдена")
    return w


def _entity_lessons(data: dict, w: dict, *, teacher: str | None = None,
                    group: str | None = None, room: str | None = None) -> tuple[dict, Any]:
    """Карточка сущности + предикат фильтра занятий недели."""
    if sum(x is not None for x in (teacher, group, room)) > 1:
        raise HTTPException(status_code=400, detail="Укажите только один параметр: teacher, group или room")

    if teacher is not None:
        teacher = teacher.strip()
        t = next((t for t in data["teachers"]
                  if norm_teacher_key(t["name"]) == norm_teacher_key(teacher)), None)
        if t is None:
            raise HTTPException(status_code=404,
                                detail=f"Преподаватель «{teacher}» не найден ни в одном файле")
        return {"kind": "teacher", "name": t["name"], "files": t.get("files")}, \
            (lambda l: t["name"] in l["teachers"])

    if group is not None:
        group = group.strip()
        g = next((g for g in data["groups"] if g["code"] == group), None)
        if g is None:
            raise HTTPException(status_code=404,
                                detail=f"Группа «{group}» не найдена ни в одном файле")
        return {"kind": "group", "code": g["code"], "spec": g["spec"]}, \
            (lambda l: any(x["code"] == group for x in l["groups"]))

    if room is not None:
        room = room.strip()
        r = next((r for r in data["rooms"] if r["name"].casefold() == room.casefold()), None)
        if r is None:
            raise HTTPException(status_code=404, detail=f"Аудитория «{room}» не найдена ни в одном файле")
        return ({"kind": "room", "name": r["name"], "files": r.get("files")},
                lambda l: any(x.casefold() == r["name"].casefold() for x in l["rooms"]))

    raise HTTPException(status_code=400, detail="Укажите параметр teacher, group или room")


def _week_for_entity(data: dict, w: dict, entity: dict) -> dict:
    """Объявления недели (например, про сменную обувь) адресованы студентам: преподавателям их не показываем,
    группе — только из её собственного файла (в других файлах такие же предупреждения могут быть про другое)."""
    if entity["kind"] in ("teacher", "room"):
        return {**w, "notices": []}
    own = {l["source_key"] for l in data["lessons"] if any(g["code"] == entity["code"] for g in l["groups"])}
    notices, seen = [], set()
    for n in w["notices"]:
        t = " ".join(str(n["text"]).lower().split())
        if n.get("source_key") in own and t not in seen:
            seen.add(t)
            notices.append(n)
    return {**w, "notices": notices}


def _build_schedule(data: dict, week: str, *, teacher: str | None = None,
                    group: str | None = None, room: str | None = None) -> dict[str, Any]:
    """Расписание сущности на объединённую неделю + метки конфликтов."""
    w = _week_or_404(data, week.strip())
    entity, pred = _entity_lessons(data, w, teacher=teacher, group=group, room=room)

    # конфликты считаются по ВСЕМ занятиям недели (все файлы), скрытые
    # («больше не показывать» в /admin) отбрасываются, затем прикрепляются
    # к копиям занятий — у конфликтного занятия будет поле conflicts
    week_lessons = [l for l in data["lessons"]
                    if l["week_start"] == w["id"] and l["active"] and not l["deleted"]]
    copies = [dict(l) for l in week_lessons]
    drop = hidden.hidden_keys()
    confs = [c for c in data["conflicts"].get(w["id"], []) if c["key"] not in drop]
    attach_conflicts(copies, confs)

    lessons = [l for l in copies if pred(l)]
    lessons.sort(key=lambda l: (l["day"], l["start_min"], l["end_min"], l["subject"]))
    start = date.fromisoformat(w["start"])
    days = []
    for d in range(7):
        day_lessons = [l for l in lessons if l["day"] == d]
        days.append({
            "date": (start + timedelta(days=d)).isoformat(),
            "weekday": WEEKDAYS[d],
            "lessons": day_lessons,
        })
    pairs = sum(l["period_end"] - l["period_start"] + 1 for l in lessons)
    return {
        "entity": entity,
        "teacher": entity.get("name"),
        "week": _week_for_entity(data, w, entity),
        "days": days,
        "total_lessons": len(lessons),
        "total_pairs": pairs,
    }


@app.get("/api/schedule",
         summary="Расписание преподавателя или группы на неделю (все файлы сразу)")
def api_schedule(
    week: str = Query(..., description="Дата начала недели (ISO), например «2026-11-23»"),
    teacher: str | None = Query(None, description="ФИО преподавателя, например «Приданникова Е.В.»"),
    group: str | None = Query(None, description="Код группы, например «НМТ-163104-КУ»"),
    room: str | None = Query(None, description="Номер или название аудитории"),
    schedule: str | None = Query(None, description="key файла; по умолчанию — все файлы"),
) -> dict[str, Any]:
    return _build_schedule(_resolve_view(schedule), week,
                           teacher=teacher, group=group, room=room)


@app.get("/api/now",
         summary="Занятия на сегодня у всех преподавателей и групп — только те, что ещё не закончились")
def api_now(
    day: str | None = Query(None, alias="date", description="Текущая дата клиента (ISO); по умолчанию — серверная"),
    minutes: int | None = Query(None, ge=0, le=1439, description="Текущее время клиента в минутах от полуночи"),
    schedule: str | None = Query(None, description="key файла; по умолчанию — все файлы"),
) -> dict[str, Any]:
    """Время берём у клиента (у вуза и у сервера могут быть разные часовые пояса); если не передано — серверное."""
    now = datetime.now()
    try:
        d = date.fromisoformat(day) if day else now.date()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Дата «{day}»: используйте формат ГГГГ-ММ-ДД")
    mins = minutes if minutes is not None else now.hour * 60 + now.minute
    iso = d.isoformat()
    data = _resolve_view(schedule)
    w = next((w for w in data["weeks"] if w["start"] <= iso <= w["end"]), None)
    shown = [l for l in data["lessons"] if l["active"] and not l["deleted"] and not l["cancelled"]]
    left = [dict(l) for l in shown if l["date"] == iso and l["end_min"] > mins]     # закончившиеся не показываем
    if w:
        drop = hidden.hidden_keys()
        attach_conflicts(left, [c for c in data["conflicts"].get(w["id"], []) if c["key"] not in drop])
    for l in left:
        if l["start_min"] <= mins:
            l["now_status"], l["ends_in"] = "now", l["end_min"] - mins
        else:
            l["starts_in"] = l["start_min"] - mins
            l["now_status"] = "soon" if l["starts_in"] <= 60 else "later"
    left.sort(key=lambda l: (l["start_min"], l["end_min"], l["subject"], [g["code"] for g in l["groups"]]))
    later_days = sorted({l["date"] for l in shown if l["date"] > iso})
    nxt = later_days[0] if left == [] and later_days else None
    return {
        "date": iso, "weekday": WEEKDAYS[d.weekday()], "now_min": mins, "now": f"{mins // 60:02d}:{mins % 60:02d}",
        "week": ({k: w[k] for k in ("id", "number", "year", "parity", "session", "semester", "start", "end")} if w else None),
        "total": len(left), "in_progress": sum(1 for l in left if l["now_status"] == "now"), "lessons": left,
        "next_date": nxt, "next_weekday": WEEKDAYS[date.fromisoformat(nxt).weekday()] if nxt else None,
    }


@app.get("/api/conflicts",
         summary="Пересечения преподавателей и аудиторий за неделю")
def api_conflicts(
    week: str = Query(..., description="Дата начала недели (ISO) или id недели"),
    schedule: str | None = Query(None, description="key файла; по умолчанию — все файлы"),
) -> dict[str, Any]:
    data = _resolve_view(schedule)
    w = _week_or_404(data, week.strip())
    week_lessons = [l for l in data["lessons"]
                    if l["week_start"] == w["id"] and l["active"] and not l["deleted"]]
    conflicts = _week_conflicts(data, w)
    return {
        "week": w,
        "files": data["files"],
        "lessons_checked": len(week_lessons),
        "total": len(conflicts),
        "conflicts": conflicts,
    }


@app.get("/api/export", summary="Скачать расписание в формате Excel (.xlsx)")
def api_export(
    week: str = Query(...),
    teacher: str | None = Query(None),
    group: str | None = Query(None),
    room: str | None = Query(None),
    schedule: str | None = Query(None),
) -> Any:
    import io
    from urllib.parse import quote

    from fastapi.responses import StreamingResponse
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    data = _resolve_view(schedule)
    key = _resolve_key(schedule)
    sched = _build_schedule(data, week, teacher=teacher, group=group, room=room)
    w = sched["week"]
    ent = sched["entity"]
    title = ent["name"] if ent["kind"] in ("teacher", "room") else ent["code"]
    sch_title = (store.entry(key)["cfg"].title if key
                 else " + ".join(f["short"] for f in data["files"]))

    wb = Workbook()
    ws = wb.active
    ws.title = f"Неделя {w['number']}"

    thin = Side(style="thin", color="C9D2E3")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    head_fill = PatternFill("solid", fgColor="2F5FD0")
    day_fill = PatternFill("solid", fgColor="E8EEFC")
    conflict_fill = PatternFill("solid", fgColor="FDECEC")
    wrap = Alignment(wrap_text=True, vertical="top")
    center = Alignment(horizontal="center", vertical="center")

    parity = "нечётная" if w["parity"] == "odd" else "чётная"
    ws.merge_cells("A1:I1")
    ws["A1"] = (f"{sch_title}: {title} — неделя {w['number']} "
                f"({w['start']} … {w['end']}), {parity}, {w['year']} уч. год")
    ws["A1"].font = Font(bold=True, size=13)
    ws["A1"].alignment = Alignment(vertical="center")
    ws.row_dimensions[1].height = 26

    headers = ["День", "Дата", "Пара", "Время", "Дисциплина", "Преподаватель",
               "Группы", "Аудитория / формат", "Источник"]
    ws.append(headers)
    for c in range(1, len(headers) + 1):
        cell = ws.cell(2, c)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = head_fill
        cell.alignment = center
        cell.border = border

    r = 3
    for day in sched["days"]:
        if not day["lessons"]:
            continue
        d = date.fromisoformat(day["date"])
        for l in day["lessons"]:
            pair = (str(l["period_start"]) if l["period_start"] == l["period_end"]
                    else f"{l['period_start']}–{l['period_end']}")
            groups = ", ".join(g["code"] for g in l["groups"])
            room = ", ".join(l["rooms"])
            extra = []
            if l["hybrid"]:
                extra.append("гибридный формат")
            elif l["online"]:
                extra.append("онлайн")
            if l.get("cancelled"):
                extra.append("ОТМЕНЕНО")
            extra += l["place_details"] + l["notes"] + [x["url"] for x in l.get("links", [])]
            if l.get("conflicts"):
                extra.append("КОНФЛИКТ: " + "; ".join(
                    (f"преподаватель занят ({c['time']})" if c["kind"] == "teacher"
                     else f"{c['entity']} занята ({c['time']})")
                    for c in l["conflicts"]))
            room_full = "; ".join(([room] if room else []) + extra)
            subj = l["subject"]
            if l["type"] and l["type_raw"] and l["type_raw"] not in subj:
                subj += f" {l['type_raw']}"
            row = [day["weekday"].capitalize(), d.strftime("%d.%m.%Y"), pair,
                   l["time"], subj, ", ".join(l["teachers"]), groups, room_full,
                   l.get("source_title") or ""]
            ws.append(row)
            conflict_row = bool(l.get("conflicts"))
            for c in range(1, len(headers) + 1):
                cell = ws.cell(r, c)
                cell.border = border
                cell.alignment = wrap if c in (5, 6, 7, 8, 9) else Alignment(vertical="top")
                if conflict_row:
                    cell.fill = conflict_fill
            ws.cell(r, 1).font = Font(bold=True)
            if not conflict_row:
                ws.cell(r, 1).fill = day_fill
            r += 1

    if r == 3:
        ws.append(["Нет занятий на этой неделе", "", "", "", "", "", "", "", ""])

    widths = [14, 12, 7, 13, 44, 22, 24, 42, 18]
    for i, wd in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = wd
    ws.freeze_panes = "A3"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    key_label = key or "all"
    safe = f"raspisanie_{key_label}_{w['number']}_{w['year'].replace('/', '-')}.xlsx"
    fname = f"Расписание_{title}_неделя{w['number']}.xlsx"
    disp = f"attachment; filename=\"{safe}\"; filename*=UTF-8''{quote(fname)}"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": disp},
    )


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    return {"status": "ok", "schedules": [store.public_status(k) for k in store.keys()]}


# ------------------------------------------------- панель администратора

_admin_cache: dict[str, Any] = {"fp": None, "report": None}
_admin_lock = threading.Lock()


def _admin_report() -> dict[str, Any]:
    """Конфликты ВСЕХ недель по объединённым данным всех файлов.

    Результат кэшируется по revision файлов: пока xlsx не менялись,
    пересчёт не выполняется.
    """
    fp = view.fingerprint()
    with _admin_lock:
        if _admin_cache["fp"] == fp and _admin_cache["report"] is not None:
            return _admin_cache["report"]

    data = _merged()
    weeks_report: list[dict[str, Any]] = []
    lessons_checked = 0
    total = 0
    for w in data["weeks"]:
        week_lessons = [l for l in data["lessons"]
                        if l["week_start"] == w["id"] and l["active"] and not l["deleted"]]
        conf = public_conflicts(data["conflicts"].get(w["id"], []))   # в отчёт входят и скрытые (hidden=true)
        lessons_checked += len(week_lessons)
        total += len(conf)
        weeks_report.append({
            "week": {"id": w["id"], "start": w["start"], "end": w["end"],
                     "number": w["number"], "year": w["year"],
                     "parity": w["parity"], "approx_dates": w["approx_dates"]},
            "lessons_checked": len(week_lessons),
            "total": len(conf),
            "conflicts": conf,
        })

    report = {
        "files": data["files"],
        "weeks_checked": len(weeks_report),
        "lessons_checked": lessons_checked,
        "weeks_with_conflicts": sum(1 for x in weeks_report if x["total"]),
        "total": total,
        "weeks": weeks_report,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    with _admin_lock:
        _admin_cache["fp"] = fp
        _admin_cache["report"] = report
    return report


def _require_admin(request: Request) -> str:
    """IP allowlist remains mandatory; an AD session is additionally required."""
    ensure_admin(request, store.cfg.admin)
    user = current_user(request, store.cfg.ldap)
    if not user:
        raise HTTPException(status_code=401, detail="Требуется вход через Active Directory")
    request.state.ad_user = user
    return str(user["sub"])


def _require_fulltime(request: Request) -> str:
    username = _require_admin(request)
    user = request.state.ad_user
    group = (store.cfg.admin.full_access_group or "rasp_wr").casefold()
    if group not in {str(x).casefold() for x in user.get("groups", [])}:
        raise HTTPException(status_code=403, detail="Операция доступна только группе с полными правами")
    return username


def _can_edit_source(user: dict, source: str) -> bool:
    full = (store.cfg.admin.full_access_group or "fulltime").casefold()
    groups = {str(x).casefold() for x in user.get("groups", [])}
    if full in groups:
        return True
    schedule = next((s for s in store.cfg.schedules if s.key == source), None)
    return bool(schedule and groups.intersection(schedule.ad_groups))


def _ensure_source_edit(request: Request, source: str) -> None:
    user = getattr(request.state, "ad_user", None) or current_user(request, store.cfg.ldap)
    if not user or not _can_edit_source(user, source):
        raise HTTPException(status_code=403, detail="Нет прав на изменение данных этого файла")


def _audit(request: Request, action: str, source: str | None = None,
           object_id: str | int | None = None, details: dict | None = None) -> None:
    user = getattr(request.state, "ad_user", None) or current_user(request, store.cfg.ldap) or {}
    username = str(user.get("sub") or "anonymous")
    ip = client_ip(request, store.cfg.admin.trust_proxy)
    with store.db.lock:
        store.db.conn.execute(
            "INSERT INTO audit_log(at,username,ip,action,source,object_id,details) VALUES(?,?,?,?,?,?,?)",
            (datetime.now().astimezone().isoformat(timespec="seconds"), username, ip, action,
             source, str(object_id) if object_id is not None else None,
             json.dumps(details or {}, ensure_ascii=False)))
        store.db.conn.commit()


@app.get("/api/admin/audit", dependencies=[Depends(_require_admin)])
def api_admin_audit(limit: int = 200) -> dict[str, Any]:
    with store.db.lock:
        rows = [dict(r) for r in store.db.conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (max(1, min(limit, 1000)),))]
    for row in rows:
        try:
            row["details"] = json.loads(row["details"] or "{}")
        except ValueError:
            row["details"] = {}
    return {"events": rows}


@app.get("/api/admin/conflicts",
         summary="Все пересечения за все недели (только с разрешённых IP)",
         dependencies=[Depends(_require_admin)])
def api_admin_conflicts(request: Request,
                        include_hidden: int = Query(
                            0, description="1 — включить скрытые конфликты "
                                           "(с флагом hidden)")) -> dict[str, Any]:
    """Отчёт по всем неделям.

    По умолчанию скрытые («больше не показывать») конфликты исключены,
    итоги пересчитаны. С include_hidden=1 они присутствуют с флагом
    hidden — панель показывает их приглушённо и даёт вернуть.
    """
    drop = hidden.hidden_keys()
    meta = hidden.hidden_meta()
    report = _admin_report()

    weeks_out: list[dict[str, Any]] = []
    visible = 0
    weeks_with = 0
    hidden_count = 0
    for wk in report["weeks"]:
        items: list[dict[str, Any]] = []
        for c in wk["conflicts"]:
            key = c["key"]
            h = key in drop
            hidden_count += h
            if h and not include_hidden:
                continue
            item = {**c, "hidden": h}
            if h:
                item["hidden_at"] = (meta.get(key) or {}).get("hidden_at")
            items.append(item)
        vis = sum(1 for c in items if not c["hidden"])
        visible += vis
        weeks_with += bool(vis)
        weeks_out.append({**wk, "conflicts": items, "total": vis})

    out = dict(report)
    out.update({
        "weeks": weeks_out,
        "total": visible,
        "weeks_with_conflicts": weeks_with,
        "hidden_count": hidden_count,
    })
    out["client_ip"] = client_ip(request, store.cfg.admin.trust_proxy)
    return out


class HideBody(BaseModel):
    key: str
    hidden: bool = True
    info: str | None = None


@app.post("/api/admin/conflicts/hide",
          summary="Скрыть или вернуть конфликт («больше не показывать»)",
          dependencies=[Depends(_require_fulltime)])
async def api_admin_hide(body: HideBody, request: Request) -> dict[str, Any]:
    key = body.key.strip()
    if not key:
        raise HTTPException(status_code=400, detail="Не указан key конфликта")
    hidden.set_hidden(key, body.hidden, body.info or "")
    _audit(request, "hide_conflict" if body.hidden else "restore_conflict", object_id=key, details={"info": body.info or ""})
    return {"status": "ok", "key": key, "hidden": body.hidden,
            "hidden_count": len(hidden.hidden_keys())}


@app.post("/api/reload", summary="Принудительно проверить и перечитать все файлы",
          dependencies=[Depends(_require_fulltime)])
async def api_reload(request: Request) -> dict[str, Any]:
    await store.check_all(force=True)
    _audit(request, "reload_all")
    with _admin_lock:
        _admin_cache["fp"] = None       # данные могли измениться — пересчитать
    return {"status": "ok", "schedules": [store.public_status(k) for k in store.keys()]}


# ------------------------------------------------- правки, проблемы разбора, история, экспорт xlsx

def _hhmm(v: str | None) -> int | None:
    if v is None or v == "":
        return None
    try:
        h, m = str(v).strip().replace(".", ":").split(":")
        h, m = int(h), int(m)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Время «{v}»: используйте формат ЧЧ:ММ")
    if not (0 <= h < 24 and 0 <= m < 60):
        raise HTTPException(status_code=400, detail=f"Некорректное время «{v}»")
    return h * 60 + m


def _split_list(v: Any) -> list[str]:
    if isinstance(v, str):
        v = [x for x in re.split(r"[\n;]+|,(?=\s*[А-ЯЁA-Z])", v)]
    return [str(x).strip() for x in (v or []) if str(x).strip()]


def _lesson_row(l: dict) -> dict[str, Any]:
    return {k: l.get(k) for k in ("id", "date", "weekday", "time", "start_min", "end_min", "subject", "type", "teachers", "rooms",
                                  "kind", "cancelled", "active", "inactive_reason", "deleted", "edited", "edit_fields", "override_id",
                                  "base", "cells", "source_key", "source_short", "raw", "notes", "week_start")} | {
        "groups": [g["code"] for g in l["groups"]]}


@app.get("/api/admin/lessons", summary="Занятия для правки (с фильтрами)", dependencies=[Depends(_require_admin)])
def api_admin_lessons(week: str | None = None, q: str | None = None, source: str | None = None, id: str | None = None,
                      edited: int = 0, inactive: int = 0, limit: int = 400) -> dict[str, Any]:
    data = _merged()
    ql = (q or "").strip().lower()
    out = []
    for l in data["lessons"]:
        if id and l["id"] != id:
            continue
        if week and l["week_start"] != week:
            continue
        if source and l["source_key"] != source:
            continue
        if edited and not l["edited"]:
            continue
        if not inactive and not l["active"]:
            continue
        if ql:
            hay = " ".join([l["subject"], *l["teachers"], *l["rooms"], *(g["code"] for g in l["groups"]), l["raw"]]).lower()
            if ql not in hay:
                continue
        out.append(l)
    out.sort(key=lambda l: (l["date"], l["start_min"], l["subject"]))
    return {"total": len(out), "lessons": [_lesson_row(l) for l in out[:max(1, min(limit, 1000))]]}


class OverrideBody(BaseModel):
    lesson_id: str
    subject: str | None = None
    teachers: list[str] | str | None = None
    rooms: list[str] | str | None = None
    start: str | None = None          # «ЧЧ:ММ»
    end: str | None = None
    cancelled: bool | None = None
    deleted: bool | None = None
    note: str | None = None


@app.post("/api/admin/overrides", summary="Сохранить правку занятия (поверх снимка xlsx)", dependencies=[Depends(_require_admin)])
def api_admin_override_set(body: OverrideBody, request: Request) -> dict[str, Any]:
    data = _merged()
    cur = next((l for l in data["lessons"] if l["id"] == body.lesson_id), None)
    if cur is None:
        raise HTTPException(status_code=404, detail="Занятие не найдено (файл мог измениться — обновите список)")
    _ensure_source_edit(request, cur["source_key"])
    base = cur.get("base") or {"subject": cur["subject"], "teachers": cur["teachers"], "rooms": cur["rooms"],
                               "start_min": cur["start_min"], "end_min": cur["end_min"], "cancelled": cur["cancelled"]}
    fields: dict[str, Any] = {}
    if body.subject is not None and body.subject.strip():
        fields["subject"] = " ".join(body.subject.split())
    if body.teachers is not None:
        fields["teachers"] = _split_list(body.teachers)
    if body.rooms is not None:
        fields["rooms"] = _split_list(body.rooms)
    a, b = _hhmm(body.start), _hhmm(body.end)
    if a is not None:
        fields["start_min"] = a
    if b is not None:
        fields["end_min"] = b
    if body.cancelled is not None:
        fields["cancelled"] = body.cancelled
    if body.deleted:
        fields["deleted"] = True
    # правка хранит только то, что реально отличается от xlsx; сравниваем в нормализованном виде
    G = view.G
    try:
        norm = {}
        if "teachers" in fields:
            norm["teachers"] = [G.parse_teacher(t)[0] for t in fields["teachers"]]
            if norm["teachers"] == [norm_teacher_key(t) for t in base["teachers"]]:
                fields.pop("teachers")
        if "rooms" in fields:
            rooms = [x for r in fields["rooms"] for x in G.parse_rooms(r)]
            if sorted(rooms) == sorted(base["rooms"]):
                fields.pop("rooms")
            else:
                fields["rooms"] = rooms
        if "subject" in fields and " ".join(fields["subject"].split()) == " ".join(base["subject"].split()):
            fields.pop("subject")
        for k in ("start_min", "end_min", "cancelled"):
            if k in fields and fields[k] == base[k]:
                fields.pop(k)
        if not fields:
            # правка вернула занятие к исходному виду → удаляем прежнюю правку, если была
            if cur.get("override_id"):
                with store.db.lock:
                    D.override_delete(store.db.conn, cur["override_id"])
                _admin_cache["fp"] = None
                _audit(request, "revert_override", cur["source_key"], cur.get("override_id"), {"lesson_id": cur["id"]})
                return {"status": "reverted", "override_id": None, "conflicts_now": []}
            raise HTTPException(status_code=400, detail="Нет отличий от исходного xlsx")
        with store.db.lock:
            bl = E.base_lessons(store.db.conn, cur["source_key"]).get(cur["id"])
        if bl is None:
            raise HTTPException(status_code=409, detail="Файл изменился — обновите список занятий")
        expected = D.lesson_hash(E.apply_override(dict(bl), fields, G), cur["source_key"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    with store.db.lock:
        oid = D.override_set(store.db.conn, cur["source_key"], cur["id"], fields, body.note or "",
                             str((getattr(request.state, "ad_user", None) or {}).get("sub") or client_ip(request, store.cfg.admin.trust_proxy)), expected)
        # имя, которое администратор вписал сам, должно быть и в справочнике (иначе при строгом режиме или после «удаления» оно бы пропало)
        user = getattr(request.state, "ad_user", {})
        full_group = (store.cfg.admin.full_access_group or "rasp_wr").casefold()
        if full_group in {str(x).casefold() for x in user.get("groups", [])}:
            for t in fields.get("teachers", []):
                k, disp = view.G.parse_teacher(t)
                D.dir_add(store.db.conn, "teacher", k, disp)
            for r in fields.get("rooms", []):
                D.dir_add(store.db.conn, "room", D.room_key(r), r)
    _admin_cache["fp"] = None
    _audit(request, "edit_lesson", cur["source_key"], oid, {"lesson_id": cur["id"], "fields": fields})
    after = view.get()
    now = [c for lst in after["conflicts"].values() for c in lst if any(r["id"] == cur["id"] for r in c["lessons"])]
    return {"status": "ok", "override_id": oid, "fields": fields,
            "conflicts_now": [{"kind": c["kind"], "entity": c["entity"], "date": c["date"], "time": c["time"]} for c in now]}


@app.delete("/api/admin/overrides/{oid}", summary="Отменить правку (вернуть как в xlsx)", dependencies=[Depends(_require_admin)])
def api_admin_override_delete(oid: int, request: Request) -> dict[str, Any]:
    with store.db.lock:
        row = store.db.conn.execute("SELECT source FROM override WHERE id=?", (oid,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Правка не найдена")
        _ensure_source_edit(request, row["source"])
        n = D.override_delete(store.db.conn, oid)
    if not n:
        raise HTTPException(status_code=404, detail="Правка не найдена")
    _admin_cache["fp"] = None
    _audit(request, "delete_override", row["source"], oid)
    return {"status": "ok"}


@app.get("/api/admin/overrides", summary="Список правок и их состояние", dependencies=[Depends(_require_admin)])
def api_admin_overrides() -> dict[str, Any]:
    data = _merged()
    by_ov = {l["override_id"]: l for l in data["lessons"] if l.get("override_id")}
    titles = {s.key: s.title for s in store.cfg.schedules}
    with store.db.lock:
        rows = D.overrides_all(store.db.conn)
    out = []
    for o in rows:
        l = by_ov.get(o["id"])
        out.append({**o, "source_title": titles.get(o["source"], o["source"]),
                    "status": "applied" if l else "stale",
                    "lesson": _lesson_row(l) if l else None})
    return {"total": len(out), "stale": sum(1 for o in out if o["status"] == "stale"), "overrides": out}


@app.get("/api/admin/issues", summary="Проблемы разбора xlsx (с адресами ячеек)", dependencies=[Depends(_require_admin)])
def api_admin_issues(severity: str = "warn,error") -> dict[str, Any]:
    want = {x.strip() for x in severity.split(",") if x.strip()}
    titles = {s.key: s.title for s in store.cfg.schedules}
    items = [{**i, "source": k, "source_title": titles.get(k, k)}
             for k, lst in _merged()["issues"].items() for i in lst if i["severity"] in want]
    items.sort(key=lambda i: (i["severity"] != "error", i["source"], i["code"], i["sheet"]))
    return {"total": len(items), "issues": items}


# ------------------------------------------------- справочники преподавателей и аудиторий

def _dir_kind(kind: str) -> str:
    if kind not in D.KINDS:
        raise HTTPException(status_code=400, detail="kind: teacher или room")
    return kind


def _dir_names(kind: str, raw: Any) -> tuple[list[tuple[str, str]], list[dict[str, str]]]:
    """Ввод администратора (строки через перевод строки / «;») → [(ключ, отображаемое имя)] и список ошибок по строкам."""
    ok, errors, seen = [], [], set()
    for line in _split_list(raw):
        try:
            if kind == "teacher":
                pairs = [view.G.parse_teacher(line)]
            else:
                pairs = [(D.room_key(r), r) for r in view.G.parse_rooms(line)]
        except ValueError as e:
            errors.append({"name": line, "error": str(e)})
            continue
        for k, d in pairs:
            if k not in seen:
                seen.add(k)
                ok.append((k, d))
    return ok, errors


@app.get("/api/admin/directory", summary="Справочники преподавателей и аудиторий (записи, использование, найденное в файлах)",
         dependencies=[Depends(_require_admin)])
def api_admin_directory() -> dict[str, Any]:
    d = view.get()["directory"]
    return {**d, "unknown_total": sum(len(d[k]["unknown"]) for k in D.KINDS)}


class DirAdd(BaseModel):
    kind: str
    names: list[str] | str


@app.post("/api/admin/directory/add", summary="Добавить преподавателей / аудитории в справочник (по одному в строке)",
          dependencies=[Depends(_require_fulltime)])
def api_admin_directory_add(body: DirAdd, request: Request) -> dict[str, Any]:
    kind = _dir_kind(body.kind)
    ok, errors = _dir_names(kind, body.names)
    res = {"added": 0, "restored": 0, "exists": 0}
    with store.db.lock:
        for k, d in ok:
            res[D.dir_add(store.db.conn, kind, k, d)] += 1
    if not ok and not errors:
        raise HTTPException(status_code=400, detail="Введите хотя бы одно имя")
    _audit(request, "directory_add", details={"kind": kind, "added": res})
    return {**res, "errors": errors}


class DirItem(BaseModel):
    kind: str
    key: str
    display: str | None = None


@app.post("/api/admin/directory/remove", summary="Удалить из справочника: имя убирается из занятий и списков, файлы его не вернут",
          dependencies=[Depends(_require_fulltime)])
def api_admin_directory_remove(body: DirItem, request: Request) -> dict[str, Any]:
    kind = _dir_kind(body.kind)
    with store.db.lock:
        n = D.dir_block(store.db.conn, kind, body.key, body.display)
    if not n:
        raise HTTPException(status_code=404, detail="Записи нет в справочнике")
    _audit(request, "directory_remove", object_id=body.key, details={"kind": kind})
    return {"status": "ok"}


@app.post("/api/admin/directory/restore", summary="Вернуть удалённую запись в справочник", dependencies=[Depends(_require_fulltime)])
def api_admin_directory_restore(body: DirItem, request: Request) -> dict[str, Any]:
    kind = _dir_kind(body.kind)
    with store.db.lock:
        row = next((e for e in D.dir_all(store.db.conn, kind) if e["key"] == body.key), None)
        if not row:
            raise HTTPException(status_code=404, detail="Записи нет в справочнике")
        D.dir_add(store.db.conn, kind, body.key, row["display"])
    _audit(request, "directory_restore", object_id=body.key, details={"kind": kind})
    return {"status": "ok"}


class DirKind(BaseModel):
    kind: str


@app.post("/api/admin/directory/import-unknown", summary="Добавить в справочник всё, что найдено в файлах, но ещё не одобрено",
          dependencies=[Depends(_require_fulltime)])
def api_admin_directory_import(body: DirKind, request: Request) -> dict[str, Any]:
    kind = _dir_kind(body.kind)
    unknown = view.get()["directory"][kind]["unknown"]
    with store.db.lock:
        n = D.dir_register(store.db.conn, kind, [(u["key"], u["display"]) for u in unknown])
    _audit(request, "directory_import", details={"kind": kind, "added": n})
    return {"status": "ok", "added": n}


def _lesson_brief(l: dict) -> dict[str, Any]:
    d = l["date"] if isinstance(l["date"], str) else str(l["date"])
    return {"date": d, "weekday": WEEKDAYS[date.fromisoformat(d).weekday()], "start_min": l["start_min"], "end_min": l["end_min"],
            "subject": l["subject"], "kind": l["kind"], "groups": l["groups"], "teachers": l["teachers"], "rooms": l["rooms"],
            "cancelled": bool(l["cancelled"]), "active": bool(l["active"])}


@app.get("/api/admin/history", summary="История снимков (как git log): метки, откат, сводки изменений",
         dependencies=[Depends(_require_admin)])
def api_admin_history() -> dict[str, Any]:
    titles = {s_.key: s_.title for s_ in store.cfg.schedules}
    h = store.cfg.history
    with store.db.lock:
        conn = store.db.conn
        budget = 25                                # сводки старых снимков считаем порциями, чтобы вкладка открывалась быстро
        for r in D.log(conn):
            if r["d_added"] is None and r["parent_id"] and budget > 0:
                D.summary_for(conn, r["id"]); budget -= 1
        snaps = D.log(conn)
        pins = {r["source"]: dict(r) for r in conn.execute("SELECT * FROM rollback")}
        size = D.db_size(conn)
    out = [{**r, "source_title": titles.get(r["source"], r["source"]), "file_sha": (r["file_sha"] or "")[:12],
            "head": bool(r["head"]), "rolled_back": bool(r["rolled_back"]), "pinned": bool(r["pinned"])} for r in snaps]
    sources = []
    for key in store.keys():
        e = store.entry(key)
        sources.append({"key": key, "title": titles[key], "snapshot": e.get("snapshot"), "state": e["state"],
                        "pinned": bool(e.get("pinned")), "message": e["message"], "rollback": pins.get(key)})
    return {"snapshots": out, "sources": sources, "db_bytes": size,
            "retention": {"keep_last": h.keep_last, "keep_days": h.keep_days, "auto": h.auto} if h else None}


def _conflict_brief(c: dict) -> dict[str, Any]:
    return {"kind": c["kind"], "entity": c["entity"], "date": c["date"],
            "time": f"{c['start'] // 60:02d}:{c['start'] % 60:02d}–{c['end'] // 60:02d}:{c['end'] % 60:02d}",
            "subjects": [x["subject"] for x in c["lessons"]]}


def _conflict_ident(c: dict) -> tuple:
    norm = lambda t: re.sub(r"[\W_]+", "", str(t).lower())
    return (c["kind"], norm(c["entity"]), c["date"], tuple(sorted((norm(x["subject"]), x["start_min"]) for x in c["lessons"])))


@app.get("/api/admin/diff", summary="Что изменилось между двумя снимками одного файла (занятия, проблемы, конфликты)",
         dependencies=[Depends(_require_admin)])
def api_admin_diff(a: int, b: int) -> dict[str, Any]:
    with store.db.lock:
        conn = store.db.conn
        sa, sb = D.snapshot_row(conn, a), D.snapshot_row(conn, b)
        if not sa or not sb:
            raise HTTPException(status_code=404, detail="Снимок не найден (возможно, удалён очисткой)")
        if sa["source"] != sb["source"]:
            raise HTTPException(status_code=400, detail="Сравнивать можно только снимки одного файла")
        d = D.diff(conn, a, b)
        iss = D.issues_delta(conn, a, b)
        ca, cb = E.snapshot_conflicts(conn, a), E.snapshot_conflicts(conn, b)
    ia, ib = {_conflict_ident(c): c for c in ca}, {_conflict_ident(c): c for c in cb}
    info = lambda r: {k: r[k] for k in ("id", "created", "n_lessons", "n_issues", "label")}
    return {
        "source": sa["source"], "a": info(sa), "b": info(sb),
        "added": [_lesson_brief(l) for l in d["added"]], "removed": [_lesson_brief(l) for l in d["removed"]],
        "changed": d["changed"], "issues": iss,
        "conflicts": {"a": len(ca), "b": len(cb),
                      "new": [_conflict_brief(c) for k, c in ib.items() if k not in ia][:30],
                      "gone": [_conflict_brief(c) for k, c in ia.items() if k not in ib][:30]},
    }


class SnapMeta(BaseModel):
    label: str | None = None
    pinned: bool | None = None


@app.post("/api/admin/history/{sid}/meta", summary="Метка и закрепление снимка (закреплённые очистка не удаляет)",
          dependencies=[Depends(_require_admin)])
def api_admin_snapshot_meta(sid: int, body: SnapMeta, request: Request) -> dict[str, Any]:
    with store.db.lock:
        snap = D.snapshot_row(store.db.conn, sid)
        if not snap:
            raise HTTPException(status_code=404, detail="Снимок не найден")
        _ensure_source_edit(request, snap["source"])
        D.set_label(store.db.conn, sid, body.label, body.pinned)
    _audit(request, "snapshot_meta", snap["source"], sid, {"label": body.label, "pinned": body.pinned})
    return {"status": "ok"}


@app.post("/api/admin/history/{sid}/checkout", summary="Сделать снимок текущим (откат / возврат вперёд)",
          dependencies=[Depends(_require_admin)])
def api_admin_checkout(sid: int, request: Request) -> dict[str, Any]:
    with store.db.lock:
        snap = D.snapshot_row(store.db.conn, sid)
    if not snap:
        raise HTTPException(status_code=404, detail="Снимок не найден")
    _ensure_source_edit(request, snap["source"])
    try:
        res = store.checkout(sid)
    except KeyError:
        raise HTTPException(status_code=404, detail="Снимок не найден или его файла нет в конфигурации")
    _audit(request, "rollback_snapshot", snap["source"], sid)
    return {"status": "ok", **res}


@app.post("/api/admin/history/unpin", summary="Снять откат: вернуться к актуальному файлу на диске",
          dependencies=[Depends(_require_admin)])
def api_admin_unpin(source: str, request: Request) -> dict[str, Any]:
    if source not in store.keys():
        raise HTTPException(status_code=404, detail=f"Расписание «{source}» не найдено")
    _ensure_source_edit(request, source)
    store.unpin(source)
    _audit(request, "unpin_snapshot", source)
    return {"status": "ok", "state": store.entry(source)["state"], "message": store.entry(source)["message"]}


def _cleanup_plan(keep_last: int, older_than_days: int, source: str | None) -> dict[str, Any]:
    if keep_last < 1 or older_than_days < 0:
        raise HTTPException(status_code=400, detail="keep_last ≥ 1 и older_than_days ≥ 0")
    with store.db.lock:
        return D.plan_cleanup(store.db.conn, keep_last, older_than_days, source)


@app.get("/api/admin/history/cleanup/preview", summary="Что удалит очистка (ничего не меняет)",
         dependencies=[Depends(_require_admin)])
def api_admin_cleanup_preview(keep_last: int = 100, older_than_days: int = 180, source: str | None = None) -> dict[str, Any]:
    plan = _cleanup_plan(keep_last, older_than_days, source)
    titles = {s_.key: s_.title for s_ in store.cfg.schedules}
    for r in plan["per_source"]:
        r["title"] = titles.get(r["source"], r["source"])
    return {"total": plan["total"], "per_source": plan["per_source"]}


class CleanupBody(BaseModel):
    keep_last: int = 100
    older_than_days: int = 180
    source: str | None = None
    vacuum: bool = True


@app.post("/api/admin/history/cleanup", summary="Очистить старые снимки (текущие, откатные и закреплённые сохраняются)",
          dependencies=[Depends(_require_admin)])
def api_admin_cleanup(body: CleanupBody, request: Request) -> dict[str, Any]:
    if body.source:
        _ensure_source_edit(request, body.source)
    else:
        _require_fulltime(request)
    plan = _cleanup_plan(body.keep_last, body.older_than_days, body.source)
    with store.db.lock:
        conn = store.db.conn
        before = D.db_size(conn)
        res = D.cleanup(conn, plan["ids"]) if plan["ids"] else {"snapshots": 0, "lessons": 0}
        if body.vacuum and res["snapshots"]:
            D.vacuum(conn)
        after = D.db_size(conn)
    _audit(request, "cleanup_history", body.source, details={"snapshots": res["snapshots"], "lessons": res["lessons"]})
    return {"status": "ok", **res, "bytes_before": before, "bytes_after": after}


def _export_fixed(source: str) -> tuple[Path, dict[str, Any], str]:
    """Исправленная копия xlsx источника: правки записываются в ячейки, затем файл проверяется повторным разбором."""
    import tempfile
    if source not in store.keys():
        raise HTTPException(status_code=404, detail=f"Расписание «{source}» не найдено")
    e = store.entry(source)
    path = store.local_path(e["cfg"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="Файл расписания на сервере не найден")
    if e.get("pinned"):
        raise HTTPException(status_code=409, detail="Сейчас показан откатанный снимок, а файл на диске новее: правки пишутся в файл на диске. "
                                                    "Верните актуальный файл (вкладка «История» → «Вернуться к актуальному файлу»)")
    if hashlib.sha256(path.read_bytes()).hexdigest()[:16] != e["revision"]:
        raise HTTPException(status_code=409, detail="Файл на диске отличается от разобранного снимка — нажмите «Проверить сейчас»")
    prof = store.profile_for(source, path)
    with store.db.lock:
        base = E.base_lessons(store.db.conn, source)
        ovs = [o for o in D.overrides_all(store.db.conn) if o["source"] == source]
    items = [(o, base[o["base_hash"]]) for o in ovs if o["base_hash"] in base]
    stale = [o["id"] for o in ovs if o["base_hash"] not in base]
    out = Path(tempfile.mkdtemp()) / f"{path.stem}_исправленное.xlsx"
    report = XP.export_corrected(str(path), str(out), source, prof, items, view.G)
    report["stale_override_ids"] = stale
    report["total"] = len(items)
    report["not_applied"] = [{"override_id": r["override_id"], "lesson": r["lesson"], "failed": r["failed"]}
                             for r in report["items"] if r["failed"]]
    return out, report, path.stem


@app.get("/api/admin/export/report", summary="Предпросмотр экспорта исправленного xlsx (отчёт о применении правок)",
         dependencies=[Depends(_require_admin)])
def api_admin_export_report(source: str) -> dict[str, Any]:
    _, report, _ = _export_fixed(source)
    return report


@app.get("/api/admin/export/xlsx", summary="Скачать исправленную копию xlsx (оригинал на NAS не меняется)",
         dependencies=[Depends(_require_admin)])
def api_admin_export_xlsx(source: str) -> Any:
    from urllib.parse import quote
    out, report, stem = _export_fixed(source)
    fname = f"{stem}_исправленное.xlsx"
    return Response(out.read_bytes(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=\"export.xlsx\"; filename*=UTF-8''{quote(fname)}",
                             "X-Verified": str(bool(report["verified"])).lower(),
                             "X-Applied": f"{report['total'] - len(report['not_applied'])}/{report['total']}"})


def _forbidden_html(ip: str, denied: bool = False, hide_hint: bool = False) -> str:
    if hide_hint:
        return """<!DOCTYPE html><html lang="ru"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Доступ запрещён</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f2f5fa;color:#1c2434;font-family:Arial,sans-serif}.box{max-width:560px;margin:24px;padding:34px 38px;background:#fff;border:1px solid #f3b9b9;border-radius:14px}h1{color:#b3261e;font-size:22px}a{color:#2f5fd0}</style></head>
<body><div class="box"><h1>403 — доступ запрещён</h1><p>У вас нет доступа к этой странице.</p><p><a href="/">← Вернуться к расписанию</a></p></div></body></html>"""
    shown = ip or "не определён"
    example_ips: list[str] = []
    for x in ("127.0.0.1", shown):
        if x not in example_ips:
            example_ips.append(x)
    example = "\n".join(f'    - "{x}"' for x in example_ips)
    if denied:
        body = ("<p>Этот адрес находится в списке <b>admin.deny</b> (config.yaml) — "
                "он блокируется, даже если входит в разрешённую подсеть. "
                "Чтобы снять запрет, уберите адрес из <b>admin.deny</b> и "
                "перезапустите приложение.</p>")
    else:
        body = ("<p>Добавьте его в config.yaml и перезапустите приложение:</p>"
                f"<pre>admin:\n  allowed_ips:\n{example}</pre>")
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Доступ запрещён — панель администратора</title>
<style>
  body {{ margin: 0; min-height: 100vh; display: grid; place-items: center;
         background: #f2f5fa; color: #1c2434; line-height: 1.5;
         font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
                      "Helvetica Neue", Arial, sans-serif; }}
  .box {{ max-width: 560px; margin: 24px; padding: 34px 38px;
          background: #fff; border: 1px solid #f3b9b9; border-radius: 14px;
          box-shadow: 0 6px 18px rgba(23,32,55,.06); }}
  h1 {{ margin: 0 0 6px; font-size: 22px; color: #b3261e; }}
  .ip {{ display: inline-block; margin: 10px 0; padding: 4px 12px;
         background: #fdecec; border: 1px solid #f3b9b9; border-radius: 8px;
         font-family: ui-monospace, Consolas, monospace; font-size: 15px;
         font-weight: 700; }}
  p {{ margin: 8px 0; font-size: 14.5px; }}
  pre {{ background: #f6f8fc; border: 1px solid #e3e8f2; border-radius: 10px;
         padding: 14px 16px; font-size: 13px; overflow-x: auto; }}
  a {{ color: #2f5fd0; }}
</style>
</head>
<body>
  <div class="box">
    <h1>403 — доступ запрещён</h1>
    <p>Панель администратора открыта только с адресов из списка
       <b>admin.allowed_ips</b> (config.yaml).</p>
    <p>Ваш IP: <span class="ip">{shown}</span></p>
    {body}
    <p><a href="/">← Вернуться к расписанию</a></p>
  </div>
</body>
</html>"""


@app.get("/login", include_in_schema=False)
def login_page(request: Request) -> Response:
    try:
        ensure_admin(request, store.cfg.admin)
    except HTTPException:
        return HTMLResponse(_forbidden_html(client_ip(request, store.cfg.admin.trust_proxy),
                                            hide_hint=bool(getattr(store.cfg.admin, "hide_403_hint", False))), status_code=403)
    user = current_user(request, store.cfg.ldap)
    if user:
        return RedirectResponse("/admin", status_code=303)
    return Response(_html_page("login.html"), media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-cache"})


class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/login", include_in_schema=False)
def api_login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
    ensure_admin(request, store.cfg.admin)
    ldap = store.cfg.ldap
    if not ldap or not ldap.host or not ldap.base_dn or not ldap.session_secret:
        raise HTTPException(status_code=503, detail="AD не настроен: проверьте ldap.host, ldap.base_dn и ADMIN_SESSION_SECRET")
    username = body.username.strip()
    try:
        groups = authenticate_ad(username, body.password, ldap)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    # Only members of configured security groups may enter the admin UI.
    allowed_groups = {
        str(store.cfg.admin.full_access_group or "rasp_wr").casefold()
    }
    for schedule in store.cfg.schedules:
        allowed_groups.update(str(group).casefold() for group in schedule.ad_groups)
    if not allowed_groups.intersection(str(group).casefold() for group in groups):
        raise HTTPException(status_code=403, detail="Доступ в админку разрешён только участникам настроенных групп безопасности")
    token = create_session(username, groups, ldap.session_secret)
    response.set_cookie(COOKIE_NAME, token, max_age=ldap.session_ttl, httponly=True,
                        secure=ldap.cookie_secure, samesite="lax", path="/")
    request.state.ad_user = {"sub": username, "groups": groups}
    _audit(request, "login", details={"groups": groups})
    return {"status": "ok", "username": username, "groups": groups}


@app.post("/api/logout", include_in_schema=False)
def api_logout(request: Request, response: Response) -> dict[str, str]:
    user = current_user(request, store.cfg.ldap)
    if user:
        request.state.ad_user = user
        _audit(request, "logout")
    response.delete_cookie(COOKIE_NAME, path="/", httponly=True, secure=store.cfg.ldap.cookie_secure, samesite="lax")
    return {"status": "ok"}


@app.get("/admin", include_in_schema=False)
def admin_page(request: Request) -> Response:
    ip = client_ip(request, store.cfg.admin.trust_proxy)
    verdict = admin_access(ip, store.cfg.admin)
    if verdict != "ok":
        return HTMLResponse(_forbidden_html(ip, denied=(verdict == "denied"),
                                            hide_hint=bool(getattr(store.cfg.admin, "hide_403_hint", False))), status_code=403,
                            headers={"Cache-Control": "no-cache"})
    if not current_user(request, store.cfg.ldap):
        return RedirectResponse("/login", status_code=303)
    return Response(_html_page("admin.html"), media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-cache"})


@app.get("/", include_in_schema=False)
def index() -> Response:
    return Response(_html_page("index.html"), media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-cache"})


class NoCacheStaticFiles(StaticFiles):
    """Статика всегда перепроверяется браузером (вместо «вечной» кэшируемости)."""

    async def get_response(self, path: str, scope):
        resp = await super().get_response(path, scope)
        resp.headers.setdefault("Cache-Control", "no-cache")
        return resp


app.mount("/static", NoCacheStaticFiles(directory=STATIC_DIR), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=5000)
