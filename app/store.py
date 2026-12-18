"""Хранилище расписаний: несколько xlsx-файлов, фоновая проверка обновлений, снимки в SQLite.

xlsx на NAS — источник истины. Каждый файл разбирается универсальным парсером sched2 по профилю (profiles/*.yaml),
результат фиксируется в SQLite как снимок (как коммит в git). Новая версия файла сначала проверяется
(скачивается во временный файл и разбирается) и только потом заменяет рабочую копию: битый файл не ломает расписание,
а после перезапуска данные берутся из последнего удачного снимка.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import openpyxl

from sched2 import db as D
from sched2.engine import ENGINE_VERSION, parse_workbook, txt
from sched2.profile import detect_profile, load_all
from sched2.semester import Calendar

from .config import AppConfig, ScheduleConfig
from .webdav import build_url, fetch_file


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _head_text(path: Path) -> str:
    """Текст шапки первых листов — для автоопределения профиля (detect.text_regex)."""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        parts: list[str] = []
        for ws in wb.worksheets[:2]:
            for row in ws.iter_rows(min_row=1, max_row=3, max_col=16, values_only=True):
                parts.extend(txt(v) for v in row)
        return " ".join(parts)
    finally:
        wb.close()


class ScheduleStore:
    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.calendar = cfg.calendar or Calendar()
        self._lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}   # одна проверка файла за раз (фоновый опрос и ручной reload)
        self._entries: dict[str, dict[str, Any]] = {}
        self._state_path = cfg.local_dir / ".webdav_state.json"
        self._state = self._load_state()
        cfg.local_dir.mkdir(parents=True, exist_ok=True)
        self.profiles = load_all(str(cfg.profiles_dir))
        self.db = D.DB(str(cfg.db_path))
        for s in cfg.schedules:
            self._entries[s.key] = {
                "cfg": s, "data": None, "revision": None, "state": "pending", "message": "",
                "source": "webdav" if cfg.webdav else "local", "last_checked": None,
                "last_updated": None, "local_sig": None, "parser_kind": None, "snapshot": None,
            }
            self._key_locks[s.key] = threading.Lock()
            self._load_head(s.key)

    # ------------------------------------------------- состояние на диске
    def _load_state(self) -> dict:
        try:
            return json.loads(self._state_path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps(self._state, ensure_ascii=False, indent=1), "utf-8")
        except OSError:
            pass

    # ------------------------------------------------- доступ
    def keys(self) -> list[str]:
        return [s.key for s in self.cfg.schedules]

    def entry(self, key: str) -> dict[str, Any]:
        return self._entries[key]

    def local_path(self, s: ScheduleConfig) -> Path:
        return self.cfg.local_dir / s.local_name

    def _override_version(self, key: str) -> str:
        """Метка состояния «снимок + правки + справочники»: меняется — клиенты обновляют расписание."""
        with self.db.lock:
            dv = D.dir_version(self.db.conn)
            return D.override_version(self.db.conn, key) + (f"|d{dv}" if dv != "0" else "")

    def public_status(self, key: str) -> dict[str, Any]:
        e = self._entries[key]
        s: ScheduleConfig = e["cfg"]
        rev = e["revision"]
        ov = self._override_version(key) if rev else ""
        out = {
            "key": key, "title": s.title, "file": s.local_name,
            "parser": e.get("parser_kind") or s.parser, "state": e["state"], "message": e["message"],
            "source": e["source"],
            "revision": f"{rev}.{hashlib.sha1(ov.encode()).hexdigest()[:6]}" if (rev and ov) else rev,
            "last_checked": e["last_checked"], "last_updated": e["last_updated"],
            "snapshot": e.get("snapshot"), "pinned": bool(e.get("pinned")),
        }
        if self.cfg.webdav:
            out["remote_url"] = build_url(self.cfg.webdav, s.path)
        return out

    # ------------------------------------------------- профиль и разбор
    def profile_for(self, key: str, path: Path) -> dict:
        e = self._entries[key]
        want = (e["cfg"].parser or "auto").strip().lower()
        if want in self.profiles:
            prof = self.profiles[want]
        else:
            prof = detect_profile(self.profiles, _head_text(path))
            if prof is None:
                raise ValueError("не удалось определить формат файла: добавьте профиль в profiles/ "
                                 "или укажите parser в config.yaml (доступны: " + ", ".join(self.profiles) + ")")
        e["parser_kind"] = prof["id"]
        return prof

    def _load_head(self, key: str) -> None:
        """После перезапуска данные доступны сразу из последнего снимка (даже если файл сейчас нечитаем)."""
        with self.db.lock:
            sid = D.head_of(self.db.conn, key)
            if not sid:
                return
            r = self.db.conn.execute("SELECT * FROM snapshot WHERE id=?", (sid,)).fetchone()
        e = self._entries[key]
        e.update(data={"snapshot": sid, "lessons": r["n_lessons"]}, revision=(r["file_sha"] or "")[:16],
                 snapshot=sid, state="stale", message="данные из сохранённого снимка", last_updated=r["created"],
                 parser_kind=r["profile"])
        with self.db.lock:
            pin = D.pin_get(self.db.conn, key)
        if pin:
            self._mark_pinned(key, pin)

    def _parse_file(self, key: str, path: Path):
        prof = self.profile_for(key, path)
        data = path.read_bytes()                       # один раз: и разбор, и хэш — от одних и тех же байтов,
        res = parse_workbook(io.BytesIO(data), prof, calendar=self.calendar)   # иначе файл, подменённый во время разбора, получил бы чужой хэш
        if res["stats"].get("sheets_ok", 0) == 0:
            errs = [i["message"] for i in res["issues"] if i["severity"] == "error"][:2]
            raise ValueError("ни один лист не разобран" + (": " + "; ".join(errs) if errs else ""))
        return prof, res, hashlib.sha256(data).hexdigest()

    def _register_directory(self, key: str) -> None:
        """Имена из свежего снимка → справочники. Автодобавление выключено в config.yaml — не добавляем, КРОМЕ первичного
        заполнения: пока не загружены все файлы, справочник наполняется один раз из того, что есть (иначе расписание было бы пустым)."""
        d = self.cfg.directory
        auto = {"teacher": bool(d and d.auto_add_teachers), "room": bool(d and d.auto_add_rooms)}
        with self.db.lock:
            conn = self.db.conn
            sid = D.head_of(conn, key)
            if not sid:
                return
            for kind in D.KINDS:
                seeded = D.dir_seeded(conn, kind)
                if auto[kind] or not seeded:
                    D.dir_register(conn, kind, D.dir_names_in_snapshot(conn, kind, sid))
                if not seeded and len(D.head_ids(conn)) >= len(self._entries):
                    D.dir_set_seeded(conn, kind)

    def _accept(self, key: str, prof: dict, res: dict, sha: str) -> None:
        """Новая версия файла разобрана. Если администратор откатил расписание на старый снимок и файл с тех пор не менялся —
        остаёмся на выбранном снимке; изменился файл — откат снимается и берётся новая версия."""
        with self.db.lock:
            pin = D.pin_get(self.db.conn, key)
            if pin and pin["bad_sha"] != sha:
                D.pin_clear(self.db.conn, key)
                pin = None
        if pin:
            self._mark_pinned(key, pin)
        else:
            self._commit(key, prof, res, sha)
        self._register_directory(key)

    def _mark_pinned(self, key: str, pin: dict) -> None:
        with self.db.lock:
            snap = D.snapshot_row(self.db.conn, pin["snapshot_id"])
        if not snap:                                     # снимок удалён очисткой — откат больше не имеет смысла
            with self.db.lock:
                D.pin_clear(self.db.conn, key)
            return
        with self._lock:
            self._entries[key].update(
                data={"snapshot": snap["id"], "lessons": snap["n_lessons"]}, revision=(snap["file_sha"] or "")[:16],
                snapshot=snap["id"], state="ok", pinned=True, last_updated=snap["created"],
                message=f"Показан снимок #{snap['id']} от {snap['created'].replace('T', ' ')} (откат администратора); "
                        "файл на диске с момента отката не менялся.")

    def _retention(self, key: str) -> None:
        h = self.cfg.history
        if h and h.auto:
            with self.db.lock:
                D.apply_retention(self.db.conn, key, h.keep_last, h.keep_days)

    def _commit(self, key: str, prof: dict, res: dict, sha: str) -> None:
        with self.db.lock:
            sid = D.commit(self.db.conn, key, res, sha, prof)
            head = D.head_of(self.db.conn, key)
        with self._lock:
            e = self._entries[key]
            changed = e["revision"] != sha[:16] or sid is not None
            e.update(data={"snapshot": head, "lessons": len(res["lessons"])}, revision=sha[:16], snapshot=head,
                     state="ok", message="", pinned=False)
            if changed or not e["last_updated"]:
                e["last_updated"] = _now()
        if sid is not None:
            self._retention(key)

    def _parse_into(self, key: str, path: Path) -> None:
        prof, res, sha = self._parse_file(key, path)
        self._accept(key, prof, res, sha)

    def _set_error(self, key: str, msg: str, stale: bool = False) -> None:
        with self._lock:
            e = self._entries[key]
            e["state"] = "stale" if stale else "error"
            e["message"] = msg
            e["last_checked"] = _now()

    # ------------------------------------------------- проверка одного файла
    def check_sync(self, key: str, force: bool = False) -> None:
        with self._key_locks[key]:
            self._check_sync_locked(key, force)

    def _check_sync_locked(self, key: str, force: bool = False) -> None:
        e = self._entries[key]
        s: ScheduleConfig = e["cfg"]
        path = self.local_path(s)
        wd = self.cfg.webdav
        try:
            if wd is None:  # локальный режим: следим за файлом на диске
                if not path.exists():
                    self._set_error(key, f"локальный файл не найден: {path.name}", stale=e["data"] is not None)
                    return
                st = path.stat()
                sig = (st.st_mtime_ns, st.st_size)
                if e["data"] is None or e["state"] != "ok" or force or sig != e["local_sig"]:
                    try:
                        self._parse_into(key, path)
                    except Exception as ex:
                        self._set_error(key, f"файл не разобран: {ex}. Показан последний удачный снимок.",
                                        stale=e["data"] is not None)
                with self._lock:
                    e["local_sig"] = sig
                    e["last_checked"] = _now()
                return

            if path.exists() and e["state"] not in ("ok",) and e["data"] is None:
                try:
                    self._parse_into(key, path)
                except Exception as ex:
                    self._set_error(key, f"ошибка разбора локальной копии: {ex}")
            res = fetch_file(wd, s.path, path, validators=self._state.get(key, {}), force=force, replace=False)
            with self._lock:
                e["last_checked"] = _now()
            if res.status == "updated":
                try:
                    prof, parsed, sha = self._parse_file(key, res.tmp)   # сначала проверяем скачанное…
                except Exception as ex:                                  # …битый файл рабочую копию не затирает
                    res.tmp.unlink(missing_ok=True)
                    self._set_error(key, f"новая версия файла не разобралась: {ex}. Показан последний удачный снимок.",
                                    stale=e["data"] is not None)
                    return
                os.replace(res.tmp, path)
                self._state[key] = {"etag": res.etag, "last_modified": res.last_modified, "size": res.size}
                self._save_state()
                self._accept(key, prof, parsed, sha)
            elif res.status == "not_modified":
                if (e["data"] is None or e["state"] != "ok") and path.exists():
                    self._parse_into(key, path)
                else:
                    with self._lock:
                        e["state"], e["message"] = "ok", ""
            else:
                self._set_error(key, f"{res.message}. Показан последний снимок." if e["data"] is not None else res.message,
                                stale=e["data"] is not None)
        except Exception as ex:
            if e["data"] is not None:
                self._set_error(key, f"ошибка обновления: {ex}. Показана прежняя версия.", stale=True)
            else:
                self._set_error(key, f"ошибка загрузки/разбора: {ex}")

    # ------------------------------------------------- откат к снимку и возврат к актуальному файлу
    def _disk_sha(self, key: str) -> str | None:
        path = self.local_path(self._entries[key]["cfg"])
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None

    def checkout(self, snapshot_id: int) -> dict:
        """Сделать снимок текущим. Возвращает {source, pinned}. KeyError — нет такого снимка/файла в конфигурации."""
        with self.db.lock:
            snap = D.snapshot_row(self.db.conn, snapshot_id)
        if not snap or snap["source"] not in self._entries:
            raise KeyError(snapshot_id)
        key = snap["source"]
        with self._key_locks[key]:
            with self.db.lock:
                res = D.checkout(self.db.conn, snapshot_id, self._disk_sha(key))
            if res["pinned"]:
                with self.db.lock:
                    pin = D.pin_get(self.db.conn, key)
                self._mark_pinned(key, pin)
            else:   # выбран снимок, соответствующий файлу на диске — обычное состояние
                with self._lock:
                    self._entries[key].update(
                        data={"snapshot": snap["id"], "lessons": snap["n_lessons"]}, revision=(snap["file_sha"] or "")[:16],
                        snapshot=snap["id"], state="ok", message="", pinned=False, last_updated=snap["created"])
            self._register_directory(key)
        return res

    def unpin(self, key: str) -> None:
        """Снять откат: HEAD снова соответствует актуальному файлу на диске. Если для этой версии файла уже есть снимок,
        разобранный текущим движком и профилем, возвращаемся к нему (без дубликата); иначе файл разбирается заново."""
        path = self.local_path(self._entries[key]["cfg"])
        reuse = None
        with self._key_locks[key]:
            with self.db.lock:
                D.pin_clear(self.db.conn, key)
            disk = self._disk_sha(key)
            if disk:
                try:
                    prof_sha = self.profile_for(key, path)["_sha"]
                except Exception:
                    prof_sha = None
                with self.db.lock:
                    r = self.db.conn.execute(
                        "SELECT id FROM snapshot WHERE source=? AND file_sha=? AND engine=? AND profile_sha=? ORDER BY id DESC LIMIT 1",
                        (key, disk, ENGINE_VERSION, prof_sha)).fetchone()
                reuse = r["id"] if r else None
        if reuse:
            self.checkout(reuse)
        else:
            self.check_sync(key, force=True)

    # ------------------------------------------------- жизненный цикл
    def init_sync(self) -> None:
        """Быстрый старт без сети: парсим то, что уже лежит локально."""
        for key in self.keys():
            e = self._entries[key]
            path = self.local_path(e["cfg"])
            if path.exists():
                try:
                    self._parse_into(key, path)
                except Exception as ex:
                    self._set_error(key, f"ошибка разбора локального файла: {ex}", stale=e["data"] is not None)
            elif e["data"] is None:
                with self._lock:
                    e["state"] = "pending"
                    e["message"] = "ожидается загрузка с WebDAV" if self.cfg.webdav else "файл не найден"

    async def check_all(self, force: bool = False) -> None:
        for key in self.keys():
            await asyncio.to_thread(self.check_sync, key, force)

    async def poll_loop(self) -> None:
        while True:
            try:
                await self.check_all()
            except Exception:
                pass
            await asyncio.sleep(self.cfg.check_interval)
