"""Минимальный WebDAV/HTTP-клиент: скачивание файла с условным GET.

Изменения определяются по ETag / Last-Modified (заголовки If-None-Match /
If-Modified-Since): сервер отвечает 304, если файл не менялся. Работает с
Synology WebDAV Server и любым WebDAV/HTTP-сервером с Basic-авторизацией.
Зависимостей нет — только стандартная библиотека.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .config import WebDavConfig


@dataclass
class FetchResult:
    status: str                     # updated | not_modified | error
    message: str = ""
    etag: str | None = None
    last_modified: str | None = None
    size: int | None = None
    tmp: Path | None = None         # скачанный файл ждёт проверки (replace=False)


def build_url(wd: WebDavConfig, path: str) -> str:
    parts = [p for p in ([wd.root] + path.split("/")) if p and p.strip("/")]
    encoded = "/".join(quote(p.strip("/"), safe="") for p in parts)
    return f"{wd.hostname.rstrip('/')}/{encoded}"


def fetch_file(wd: WebDavConfig, path: str, dest: Path,
               validators: dict | None = None,
               timeout: float = 12, force: bool = False,
               replace: bool = True) -> FetchResult:
    """Скачивает файл, если он изменился. replace=True — атомарно заменяет dest; replace=False — оставляет
    скачанное во временный файл рядом (<имя>.download.xlsx), и вызывающий сам заменит dest после проверки (битый файл не затирает рабочий)."""
    url = build_url(wd, path)
    req = Request(url, method="GET")
    if wd.login or wd.password:
        token = base64.b64encode(f"{wd.login}:{wd.password}".encode("utf-8")).decode()
        req.add_header("Authorization", f"Basic {token}")
    v = validators or {}
    if not force:
        if v.get("etag"):
            req.add_header("If-None-Match", v["etag"])
        if v.get("last_modified"):
            req.add_header("If-Modified-Since", v["last_modified"])
    try:
        with urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            etag = resp.headers.get("ETag")
            lm = resp.headers.get("Last-Modified")
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(f"{dest.stem}.download{dest.suffix}")   # расширение сохраняем: openpyxl определяет формат по нему
            tmp.write_bytes(body)
            if replace:
                tmp.replace(dest)
            return FetchResult("updated", etag=etag, last_modified=lm, size=len(body),
                               tmp=None if replace else tmp)
    except HTTPError as e:
        if e.code == 304:
            return FetchResult("not_modified", etag=v.get("etag"),
                               last_modified=v.get("last_modified"))
        if e.code in (401, 403):
            return FetchResult("error", f"доступ запрещён (HTTP {e.code}) — проверьте логин/пароль")
        if e.code == 404:
            return FetchResult("error", "файл не найден на сервере (HTTP 404) — проверьте путь")
        return FetchResult("error", f"HTTP {e.code}: {e.reason}")
    except (URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        return FetchResult("error", f"сервер недоступен: {reason}")



def check_credentials(wd: WebDavConfig, path: str, timeout: float = 8) -> None:
    """Проверяет WebDAV-авторизацию лёгким GET до запуска приложения."""
    req = Request(build_url(wd, path), method="GET")
    token = base64.b64encode(f"{wd.login}:{wd.password}".encode("utf-8")).decode("ascii")
    req.add_header("Authorization", f"Basic {token}")
    try:
        with urlopen(req, timeout=timeout) as resp:
            resp.read(1)
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise PermissionError(
                f"WebDAV отклонил логин/пароль (HTTP {exc.code}); запуск отменён"
            ) from None
        # 404 и прочие HTTP-ответы означают, что сервер ответил; состояние
        # файла обработает обычный опрос.
    except (URLError, TimeoutError, OSError):
        # Недоступность NAS не равна неверному паролю: используем локальный снимок.
        return
