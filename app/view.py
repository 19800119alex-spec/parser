"""Слой представления: снимки SQLite + правки администратора → данные для API в формате, который ждёт фронтенд
(недели, преподаватели, группы, занятия, конфликты). Результат кэшируется по «отпечатку»
(HEAD-снимки всех файлов + версия правок): пока ничего не менялось, пересчёта нет."""
from __future__ import annotations

import threading
import re
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml

from sched2 import db as D, effective as E
from sched2.grammar import Grammar

from .conflicts import norm_teacher_key, with_keys

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def short_title(title: str) -> str:
    t = str(title).strip()
    if "—" in t:
        tail = t.rsplit("—", 1)[1].strip()
        if tail:
            return tail
    return t


def hm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


class ViewBuilder:
    def __init__(self, store):
        self.store = store
        base = Path(store.cfg.profiles_dir) / "_defaults.yaml"
        self.G = Grammar(yaml.safe_load(base.read_text(encoding="utf-8"))["grammar"])
        self._cache: dict[str | None, tuple[Any, dict]] = {}
        self._lock = threading.Lock()

    def fingerprint(self):
        with self.store.db.lock:
            c = self.store.db.conn
            return (tuple(D.head_ids(c)), D.override_version(c), D.dir_version(c))

    def get(self, only: str | None = None) -> dict[str, Any]:
        with self._lock:
            for _ in range(2):
                fp = self.fingerprint()
                hit = self._cache.get(only)
                if hit and hit[0] == fp:
                    return hit[1]
                data = self._build(only)
                if data.pop("cleaned", False):      # сняты правки, уже учтённые в новом xlsx → пересобрать
                    continue
                self._cache[only] = (fp, data)
                return data
            return data

    # ------------------------------------------------------------------ сборка
    def _build(self, only: str | None) -> dict[str, Any]:
        store = self.store
        titles = {s.key: s.title for s in store.cfg.schedules}
        dcfg = store.cfg.directory
        auto = {"teacher": bool(dcfg and dcfg.auto_add_teachers), "room": bool(dcfg and dcfg.auto_add_rooms)}
        usage: dict[str, dict] = {"teacher": {}, "room": {}}     # что реально встречается в файлах: ключ → {n, names}

        def name_filter(l: dict) -> None:
            """Справочник: удалённое убираем; неизвестное оставляем только при включённом автодобавлении. Считаем использование."""
            def one(kind, pairs):
                kept = []
                for key, name in pairs:
                    st = dmap.get((kind, key))
                    u = usage[kind].setdefault(key, {"n": 0, "names": Counter()})
                    u["names"][name] += 1
                    if l["active"]:
                        u["n"] += 1
                    if st == "active" or (st is None and auto[kind]):
                        kept.append((key, name))
                return kept
            t = one("teacher", zip(l["teacher_keys"], l["teachers"]))
            l["teacher_keys"], l["teachers"] = [k for k, _ in t], [n for _, n in t]
            r = one("room", [(D.room_key(x), x) for x in l["rooms"]])
            l["rooms"] = [n for _, n in r]

        with store.db.lock:
            conn = store.db.conn
            dmap = D.dir_status_map(conn)
            dentries = {k: D.dir_all(conn, k) for k in D.KINDS}
            lessons, orphans = E.effective_lessons(conn, self.G, name_filter)
            heads = {r["source"]: r["snapshot_id"] for r in conn.execute("SELECT source, snapshot_id FROM ref")}
            weeks_src = {k: D.weeks_of(conn, sid) for k, sid in heads.items()}
            groups_src = {k: D.groups_of(conn, sid) for k, sid in heads.items()}
            issues = {k: D.issues_of(conn, sid) for k, sid in heads.items()}
        done = [o["id"] for o in orphans if o.get("resolved")]
        if done:
            with store.db.lock:
                for oid in done:
                    D.override_delete(store.db.conn, oid)
        keys = [k for k in titles if k in heads and (only is None or k == only)]
        lessons = [l for l in lessons if l["source_key"] in keys]
        files = [{"key": k, "title": titles[k], "short": short_title(titles[k])} for k in keys]

        # --- канонические ФИО: самый частый вариант написания
        variants: dict[str, Counter] = {}
        for l in lessons:
            for k, d in zip(l["teacher_keys"], l["teachers"]):
                variants.setdefault(k, Counter())[d] += 1
        canon = {k: sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] for k, c in variants.items()}

        g_spec: dict[str, str | None] = {}
        for k in keys:
            for code, spec in groups_src[k].items():
                if code not in g_spec or (g_spec[code] is None and spec):
                    g_spec[code] = spec

        out_lessons = [self._lesson_out(l, titles, canon, g_spec) for l in lessons]

        # --- недели: файлы-недели группируются по дате начала (понедельнику)
        wf: dict[str, list[tuple[str, dict]]] = {}
        for k in keys:
            for w in weeks_src[k]:
                wf.setdefault(w["start"], []).append((k, w))
        weeks = []
        for start, lst in sorted(wf.items()):
            cal = store.calendar
            wmon = date.fromisoformat(start)
            number = (cal.number(wmon) if cal.configured and cal.number(wmon) is not None
                      else Counter(w["number"] for _, w in lst).most_common(1)[0][0])      # календарь из config.yaml — главный
            session = cal.is_session(wmon)
            year = Counter(w["year"] for _, w in lst).most_common(1)[0][0]
            codes = sorted({l_["code"] for l in out_lessons if l["week_start"] == start for l_ in l["groups"]})
            notices, seen = [], set()
            for k, w in lst:
                for n in w["notices"]:
                    if n not in seen:
                        seen.add(n)
                        notices.append({"text": n, "source": titles[k], "source_key": k})
            weeks.append({
                "id": start, "start": start, "end": (date.fromisoformat(start) + timedelta(days=6)).isoformat(),
                "number": number, "year": year, "session": session, "semester": cal.semester_name(wmon) if cal.multi else None, "parity": None if session else "odd" if number % 2 else "even",
                "approx_dates": any(w["approx"] for _, w in lst), "notices": notices,
                "groups": [{"code": c, "spec": g_spec.get(c)} for c in sorted({c for k, w in lst for c in groups_src[k]})],
                "files": [{"key": k, "title": titles[k]} for k, _ in lst],
            })

        visible = [l for l in out_lessons if l["active"] and not l["deleted"]]
        room_counts: dict[str, dict[str, Any]] = {}
        for l in visible:
            for room in l["rooms"]:
                item = room_counts.setdefault(room, {"week_counts": {}, "files": set()})
                item["week_counts"][l["week_start"]] = item["week_counts"].get(l["week_start"], 0) + 1
                item["files"].add(l["source_title"])
        rooms = [{"name": name, "week_counts": item["week_counts"], "files": sorted(item["files"])}
                 for name, item in sorted(room_counts.items(), key=lambda x: x[0].casefold())]
        t_counts: dict[str, dict[str, int]] = {}
        t_files: dict[str, set] = {}
        g_counts: dict[str, dict[str, int]] = {}
        for l in visible:
            for name in l["teachers"]:
                nk = norm_teacher_key(name)
                t_counts.setdefault(nk, {})
                t_counts[nk][l["week_start"]] = t_counts[nk].get(l["week_start"], 0) + 1
                t_files.setdefault(nk, set()).add(l["source_title"])
            for g in l["groups"]:
                g_counts.setdefault(g["code"], {})
                g_counts[g["code"]][l["week_start"]] = g_counts[g["code"]].get(l["week_start"], 0) + 1
        by_name = {norm_teacher_key(n): n for n in canon.values()}
        teachers = [{"name": by_name[nk], "week_counts": c, "files": sorted(t_files[nk])} for nk, c in t_counts.items()]
        for e in dentries["teacher"]:     # добавленные вручную показываем в списке, даже если занятий у них пока нет
            if e["origin"] == "manual" and e["status"] == "active" and norm_teacher_key(e["display"]) not in t_counts:
                teachers.append({"name": e["display"], "week_counts": {}, "files": []})
        teachers.sort(key=lambda t: t["name"].replace("Ё", "Е"))
        groups = [{"code": c, "spec": g_spec.get(c), "week_counts": g_counts.get(c, {}),
                   "files": [k for k in keys if c in groups_src[k]]} for c in sorted(g_spec)]

        return {"cleaned": bool(done), "directory": self._directory(dentries, usage, auto), "files": files, "weeks": weeks, "teachers": teachers, "groups": groups, "rooms": rooms, "lessons": out_lessons,
                "conflicts": self._conflicts(lessons, out_lessons, canon, titles), "orphans": [o for o in orphans if not o.get("resolved")], "issues": issues}

    @staticmethod
    def _directory(dentries: dict, usage: dict, auto: dict) -> dict[str, Any]:
        """Справочники для админки: записи с числом занятий + «найдено в файлах, но нет в справочнике»."""
        def natural(key: str):
            m = re.search(r"\d+", key)
            return (int(m.group()) if m else 10**9, key)
        out = {}
        for kind in D.KINDS:
            u = usage[kind]
            entries = [{"key": e["key"], "display": e["display"], "origin": e["origin"], "status": e["status"], "created": e["created"],
                        "usage": u.get(e["key"], {}).get("n", 0)} for e in dentries[kind]]
            known = {e["key"] for e in dentries[kind]}
            unknown = [{"key": k, "display": v["names"].most_common(1)[0][0], "usage": v["n"]} for k, v in u.items() if k not in known]
            order = (lambda x: x["display"].replace("Ё", "Е")) if kind == "teacher" else (lambda x: natural(x["key"]))
            out[kind] = {"entries": sorted(entries, key=order), "unknown": sorted(unknown, key=order), "auto_add": auto[kind]}
        return out

    def _lesson_out(self, l: dict, titles: dict, canon: dict, g_spec: dict) -> dict[str, Any]:
        ws = l["week_start"].isoformat() if hasattr(l["week_start"], "isoformat") else str(l["week_start"])
        d = l["date"]
        sheet, cells = l["locs"][0] if l.get("locs") else (l.get("sheet", ""), l.get("cells", ""))
        pf, pt = l.get("slot_from") or 0, l.get("slot_to") or l.get("slot_from") or 0
        return {
            "id": l["id"], "week_id": ws, "week_start": ws, "day": d.weekday(), "weekday": WEEKDAYS[d.weekday()], "date": d.isoformat(),
            "period_start": pf, "period_end": pt, "start_min": l["start_min"], "end_min": l["end_min"], "time_src": l["time_src"],
            "time": f"{hm(l['start_min'])}–{hm(l['end_min'])}", "time_custom": l["time_src"] != "slot",
            "subject": l["subject"], "type": l["ltype"], "type_raw": l.get("type_raw"),
            "teachers": [canon.get(k, n) for k, n in zip(l["teacher_keys"], l["teachers"])], "rooms": list(l["rooms"]),
            "groups": [{"code": g, "spec": g_spec.get(g)} for g in l["groups"]],
            "online": l["online"], "hybrid": l["hybrid"], "place_details": list(l["places"]), "notes": list(l["notes"]),
            "links": [x if isinstance(x, dict) else {"url": x if str(x).startswith("http") else "https://" + str(x), "text": None} for x in l["links"]], "raw": l.get("raw", ""), "kind": l["kind"], "cancelled": l["cancelled"],
            "active": l["active"], "inactive_reason": l.get("inactive_reason"), "deleted": l["deleted"],
            "edited": l["edited"], "edit_fields": l["edit_fields"], "override_id": l.get("override_id"),
            "base": l.get("base"), "cells": f"{sheet}!{cells}", "source_key": l["source_key"], "source_title": titles[l["source_key"]],
            "source_short": short_title(titles[l["source_key"]]),
        }

    def _conflicts(self, lessons, out_lessons, canon, titles) -> dict[str, list[dict]]:
        """Пересечения по действующему расписанию → {id недели: [конфликт в формате фронтенда]}."""
        by_id = {l["id"]: l for l in out_lessons}
        res: dict[str, list[dict]] = {}
        for c in E.find_conflicts(lessons):
            ids = c["ids"]
            if not all(i in by_id for i in ids):
                continue
            refs = []
            for i in ids:
                l = by_id[i]
                refs.append({
                    "id": l["id"], "subject": l["subject"], "type": l["type"], "time": l["time"],
                    "periods": str(l["period_start"]) if l["period_start"] == l["period_end"] else f"{l['period_start']}–{l['period_end']}",
                    "groups": [g["code"] for g in l["groups"]], "teachers": list(l["teachers"]), "rooms": list(l["rooms"]),
                    "place_details": list(l["place_details"]), "online": l["online"], "hybrid": l["hybrid"],
                    "source_key": l["source_key"], "source_title": l["source_title"], "source_short": l["source_short"],
                    "date": l["date"], "day": l["day"], "edited": l["edited"], "cells": l["cells"],
                })
            first = by_id[ids[0]]
            entity = c["entity"]
            if c["kind"] == "teacher":
                try:
                    entity = canon.get(self.G.parse_teacher(entity)[0], entity)
                except ValueError:
                    pass
            conf = {"kind": c["kind"], "entity": entity, "date": first["date"], "day": first["day"], "weekday": first["weekday"],
                    "time": f"{hm(c['start'])}–{hm(c['end'])}", "lessons": refs, "soft": bool(c["soft"]),
                    "sources": sorted({r["source_title"] for r in refs})}
            res.setdefault(first["week_start"], []).append(conf)
        for wid, lst in res.items():
            with_keys(lst, wid)
            lst.sort(key=lambda x: (x["date"], x["kind"], x["entity"]))
        return res
