"""Доступ к панели администратора по IP-адресу.

Список разрешённых адресов берётся из config.yaml (секция admin.allowed_ips).
Понимаются три формы записи:

  * отдельный адрес   — 192.168.0.15, ::1
  * подсеть (CIDR)    — 192.168.0.0/24
  * маска со звёздами — 192.168.0.*

Если секция admin в конфиге отсутствует или список пуст, доступ по
умолчанию есть только у localhost (127.0.0.1, ::1) — чтобы панель можно
было открыть прямо на сервере и добавить туда свой IP.

admin.deny — чёрный список (те же три формы записи). Он сильнее
allowed_ips: адрес из deny не пускают, даже если он входит в разрешённую
подсеть (например, allowed_ips: 192.168.0.0/24, deny: 192.168.0.245).
Действует и для списка «по умолчанию» (localhost).

trust_proxy: приложение стоит за обратным прокси (Nginx/NPM/Synology
Proxy), который передаёт адрес клиента в X-Forwarded-For / X-Real-IP.
По умолчанию false — адрес берётся из самого TCP-соединения.
"""
from __future__ import annotations

import ipaddress
from typing import Any

from fastapi import HTTPException, Request

DEFAULT_ALLOWED = ["127.0.0.1", "::1"]


def _parse_addr(ip: str) -> Any | None:
    """ip_address или None; учитывает вид «::ffff:192.168.0.1» и «[::1]»."""
    s = str(ip or "").strip().strip("[]")
    if s.lower().startswith("::ffff:") and ":" not in s[7:]:
        s = s[7:]                       # IPv4-адрес, завёрнутый в IPv6
    try:
        return ipaddress.ip_address(s)
    except ValueError:
        return None


def _wildcard_network(entry: str) -> Any | None:
    """«192.168.0.*» → сеть 192.168.0.0/24; None, если запись не распознана."""
    parts = entry.strip().split(".")
    if len(parts) != 4:
        return None
    fixed = 0
    for p in parts:
        if p == "*":
            break
        if not p.isdigit():
            return None
        fixed += 1
    if fixed == 0:
        return None
    base = ".".join(parts[:fixed] + ["0"] * (4 - fixed))
    try:
        return ipaddress.ip_network(f"{base}/{8 * fixed}", strict=False)
    except ValueError:
        return None


def ip_allowed(ip: str, allowed: list[str]) -> bool:
    """Входит ли адрес клиента в список разрешённых (IP / CIDR / маска)."""
    addr = _parse_addr(ip)
    if addr is None:
        return False
    for entry in allowed or []:
        e = str(entry).strip()
        if not e:
            continue
        if "*" in e:                    # маска вида 192.168.0.*
            net = _wildcard_network(e)
            if net is not None and addr.version == 4 and addr in net:
                return True
            continue
        if "/" in e:                    # CIDR
            try:
                net = ipaddress.ip_network(e, strict=False)
            except ValueError:
                continue
            if addr.version == net.version and addr in net:
                return True
            continue
        other = _parse_addr(e)          # отдельный адрес
        if other is not None and addr == other:
            return True
    return False


def admin_access(ip: str, admin_cfg: Any) -> str:
    """Решение по IP: "ok" — пускаем, "denied" — в admin.deny, "not_allowed" — нет в allowed_ips.

    Порядок: сначала deny (он главнее), затем allowed_ips (пустой = localhost).
    """
    deny = getattr(admin_cfg, "deny", None) or []
    if ip_allowed(ip, deny):
        return "denied"
    allowed = getattr(admin_cfg, "allowed_ips", None) or DEFAULT_ALLOWED
    return "ok" if ip_allowed(ip, allowed) else "not_allowed"


def client_ip(request: Request, trust_proxy: bool = False) -> str:
    """IP клиента: из заголовков прокси (если trust_proxy) или из соединения."""
    if trust_proxy:
        xff = request.headers.get("x-forwarded-for")
        if xff:
            first = xff.split(",")[0].strip()
            if first:
                return first
        xri = request.headers.get("x-real-ip")
        if xri and xri.strip():
            return xri.strip()
    return request.client.host if request.client else ""


def ensure_admin(request: Request, admin_cfg: Any) -> str:
    """Проверяет IP запроса; возвращает его или бросает HTTP 403."""
    ip = client_ip(request, getattr(admin_cfg, "trust_proxy", False))
    verdict = admin_access(ip, admin_cfg)
    if verdict == "ok":
        return ip
    if getattr(admin_cfg, "hide_403_hint", False):
        raise HTTPException(status_code=403, detail="Доступ запрещён")
    shown = ip or "не определён"
    if verdict == "denied":
        detail = (f"Доступ запрещён: ваш IP {shown} находится в списке "
                  f"admin.deny (config.yaml).")
    else:
        detail = (f"Доступ запрещён: ваш IP {shown} не входит в список "
                  f"admin.allowed_ips (config.yaml). Добавьте адрес и "
                  f"перезапустите приложение.")
    raise HTTPException(status_code=403, detail=detail)
