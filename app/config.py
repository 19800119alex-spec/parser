"""Конфигурация источников расписания (config.yaml)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from sched2.semester import Calendar
from pathlib import Path

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("SCHEDULE_CONFIG", BASE_DIR / "config.yaml"))
WEBDAV_SECRET_PATH = Path("/etc/systemd/system/parser.pass")


def _load_webdav_credentials(path: Path = WEBDAV_SECRET_PATH) -> tuple[str, str]:
    """Читает WebDAV-логин и пароль из первой строки parser.pass.

    Остальные строки файла могут содержать локальные учётные записи вида
    «group: username password» и не участвуют в авторизации WebDAV.
    """
    try:
        lines = [line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines()
                 if line.strip()]
    except OSError as exc:
        raise RuntimeError(f"Не удалось прочитать файл учётных данных WebDAV {path}: {exc}") from exc

    if not lines:
        raise RuntimeError(f"Файл учётных данных WebDAV {path} пуст")
    parts = lines[0].split(None, 1)
    if len(parts) == 2:
        return parts[0], parts[1]

    # Совместимость со старым форматом: логин и пароль на двух отдельных строках.
    if len(lines) == 2 and ":" not in lines[1]:
        return lines[0], lines[1]
    raise RuntimeError(
        f"Неверный формат {path}: первая строка должна содержать «логин пароль»"
    )


@dataclass
class WebDavConfig:
    hostname: str
    login: str = ""
    password: str = ""
    root: str = ""


@dataclass
class ScheduleConfig:
    key: str            # внутренний идентификатор (используется в API)
    title: str          # человекочитаемое название для меню
    path: str           # путь на NAS относительно webdav.root
    local_name: str     # имя файла в local_dir
    parser: str = "auto"  # id профиля из profiles/*.yaml или auto (определить по шапке файла)
    ad_groups: list[str] = field(default_factory=list)  # группы AD, которым разрешено редактировать этот источник


@dataclass
class LdapConfig:
    host: str = ""
    port: int = 636
    base_dn: str = ""
    user_search_base: str = ""
    user_bind_format: str = "{username}"
    validate_cert: bool = True
    timeout: int = 8
    session_secret: str = field(default_factory=lambda: os.environ.get("ADMIN_SESSION_SECRET", ""))
    session_ttl: int = 28800
    cookie_secure: bool = True


@dataclass
class AdminConfig:
    # Панель администратора (/admin): доступ только с этих IP.
    # Пустой список = только localhost (127.0.0.1, ::1).
    allowed_ips: list[str]
    trust_proxy: bool = False   # брать IP из X-Forwarded-For (за прокси)
    # Чёрный список: сильнее allowed_ips (запрет даже для адреса из разрешённой подсети).
    deny: list[str] = field(default_factory=list)
    hide_403_hint: bool = False  # скрыть IP и инструкции на странице 403
    full_access_group: str = "rasp_wr"


@dataclass
class HistoryConfig:
    """Хранение истории снимков: автоматически удаляем снимки, которые и старше keep_days, и не входят в keep_last последних
    (по каждому файлу). Текущие, откатные и закреплённые снимки не удаляются никогда."""
    keep_last: int = 100
    keep_days: int = 180
    auto: bool = True


@dataclass
class UiConfig:
    """Настройки интерфейса."""
    group_source_filter: bool = True   # «По группе»: галочки у файлов в строке статусов фильтруют список групп


@dataclass
class DirectoryConfig:
    """Справочники преподавателей и аудиторий (вкладка «Справочники» в админке).
    auto_add_*: true — новые имена из файлов добавляются в справочник сами; false — не добавляются: такое имя не попадает
    в расписание и показывается в админке как «найдено в файлах», пока администратор не добавит его."""
    auto_add_teachers: bool = True
    auto_add_rooms: bool = True


@dataclass
class AppConfig:
    webdav: WebDavConfig | None
    local_dir: Path
    schedules: list[ScheduleConfig]
    check_interval: int = 300
    admin: AdminConfig | None = None
    ldap: LdapConfig | None = None
    db_path: Path | None = None        # SQLite со снимками и правками (по умолчанию local_dir/schedule.db)
    profiles_dir: Path | None = None   # профили разбора xlsx (по умолчанию profiles/ рядом с config.yaml)
    history: HistoryConfig | None = None
    ui: UiConfig | None = None
    directory: DirectoryConfig | None = None
    calendar: Calendar | None = None   # календарь семестра: номера недель и сессионные недели


def load_config(path: Path | None = None) -> AppConfig:
    path = path or CONFIG_PATH
    if path.exists():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        wd_raw = raw.get("webdav") or {}
        webdav = None
        if wd_raw.get("hostname"):
            login, password = _load_webdav_credentials()
            webdav = WebDavConfig(
                hostname=str(wd_raw["hostname"]).rstrip("/"),
                login=login,
                password=password,
                root=str(wd_raw.get("root", "")),
            )
        local_dir = Path(raw.get("local_dir", "data"))
        if not local_dir.is_absolute():
            local_dir = BASE_DIR / local_dir

        schedules: list[ScheduleConfig] = []
        seen: set[str] = set()
        for s in raw.get("schedules") or []:
            key = str(s["key"]).strip()
            if key in seen:
                raise ValueError(f"config.yaml: повторяющийся key «{key}»")
            seen.add(key)
            rpath = str(s.get("path", ""))
            schedules.append(ScheduleConfig(
                key=key,
                title=str(s.get("title", key)),
                path=rpath,
                local_name=str(s.get("local_name") or Path(rpath).name),
                parser=str(s.get("parser", "auto") or "auto").strip().lower(),
                ad_groups=[str(x).strip().casefold() for x in (s.get("ad_groups") or []) if str(x).strip()],
            ))
        interval = max(15, int(raw.get("check_interval", 300)))

        adm_raw = raw.get("admin") or {}
        admin = AdminConfig(
            allowed_ips=[str(x).strip()
                         for x in (adm_raw.get("allowed_ips") or [])
                         if str(x).strip()],
            trust_proxy=bool(adm_raw.get("trust_proxy", False)),
            deny=[str(x).strip()
                  for x in (adm_raw.get("deny") or [])
                  if str(x).strip()],
            hide_403_hint=bool(adm_raw.get("hide_403_hint", False)),
            full_access_group=str(adm_raw.get("full_access_group", "rasp_wr")).strip().casefold(),
        )

        ldap_raw = raw.get("ldap") or {}
        ldap = LdapConfig(
            host=str(os.environ.get("AD_LDAP_HOST") or ldap_raw.get("host", "")),
            port=int(os.environ.get("AD_LDAP_PORT") or ldap_raw.get("port", 636)),
            base_dn=str(os.environ.get("AD_BASE_DN") or ldap_raw.get("base_dn", "")),
            user_search_base=str(ldap_raw.get("user_search_base", "")),
            user_bind_format=str(ldap_raw.get("user_bind_format", "{username}")),
            validate_cert=bool(ldap_raw.get("validate_cert", True)),
            timeout=max(2, int(ldap_raw.get("timeout", 8))),
            session_secret=os.environ.get("ADMIN_SESSION_SECRET", str(ldap_raw.get("session_secret", ""))),
            session_ttl=max(300, int(ldap_raw.get("session_ttl", 28800))),
            cookie_secure=bool(ldap_raw.get("cookie_secure", True)),
        )

        ui = UiConfig(group_source_filter=bool((raw.get("ui") or {}).get("group_source_filter", True)))
        calendar = Calendar.from_raw(raw.get("calendar"))
        d_raw = raw.get("directory") or {}
        directory = DirectoryConfig(auto_add_teachers=bool(d_raw.get("auto_add_teachers", True)),
                                    auto_add_rooms=bool(d_raw.get("auto_add_rooms", True)))
        h_raw = raw.get("history") or {}
        history = HistoryConfig(keep_last=max(1, int(h_raw.get("keep_last", 100))), keep_days=max(0, int(h_raw.get("keep_days", 180))),
                                auto=bool(h_raw.get("auto", True)))

        def _path(v, default):
            q = Path(v) if v else default
            return q if q.is_absolute() else BASE_DIR / q

        if schedules:
            return AppConfig(webdav, local_dir, schedules, interval, admin, ldap,
                             db_path=_path(raw.get("db_path"), local_dir / "schedule.db"),
                             profiles_dir=_path(raw.get("profiles_dir"), BASE_DIR / "profiles"), history=history, ui=ui, directory=directory, calendar=calendar)

    # Запасной вариант: config.yaml нет — все *.xlsx из папки data (локальный режим)
    local_dir = BASE_DIR / "data"
    schedules = [
        ScheduleConfig(key=p.stem, title=p.stem, path=p.name, local_name=p.name)
        for p in sorted(local_dir.glob("*.xlsx")) if not p.name.startswith("~$")
    ]  # parser="auto" — формат определится при разборе файла
    return AppConfig(None, local_dir, schedules, 300,
                     AdminConfig(allowed_ips=[], trust_proxy=False), LdapConfig(),
                     db_path=local_dir / "schedule.db", profiles_dir=BASE_DIR / "profiles", history=HistoryConfig(), ui=UiConfig(), directory=DirectoryConfig(), calendar=Calendar())
