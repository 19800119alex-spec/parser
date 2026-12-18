"""Active Directory authentication and signed admin sessions."""
from __future__ import annotations

import os
from datetime import timedelta
from typing import Any

from fastapi import HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer


COOKIE_NAME = "parser_admin"


def _serializer(secret: str) -> URLSafeTimedSerializer:
    if not secret:
        raise RuntimeError("Не задан ADMIN_SESSION_SECRET")
    return URLSafeTimedSerializer(secret, salt="parser-admin-session")


def create_session(username: str, groups: list[str], secret: str) -> str:
    return _serializer(secret).dumps({"sub": username, "groups": groups})


def read_session(token: str | None, secret: str, max_age: int) -> dict[str, Any] | None:
    if not token:
        return None
    try:
        data = _serializer(secret).loads(token, max_age=max_age)
        if not isinstance(data, dict) or not data.get("sub"):
            return None
        return data
    except (BadSignature, SignatureExpired):
        return None


def authenticate_ad(username: str, password: str, cfg: Any) -> list[str]:
    """Bind as the user over LDAPS, then collect direct and nested AD group CNs."""
    if not username or not password:
        raise ValueError("Введите доменный логин и пароль")
    try:
        from ldap3 import Connection, Server, Tls, SUBTREE, BASE, NONE
        from ldap3.core.exceptions import LDAPException
        from ldap3.utils.conv import escape_filter_chars
        import ssl
    except ImportError as exc:
        raise RuntimeError("Не установлена библиотека ldap3") from exc

    server = Server(cfg.host, port=cfg.port, use_ssl=True,
                    tls=Tls(validate=ssl.CERT_REQUIRED if cfg.validate_cert else ssl.CERT_NONE),
                    get_info=NONE, connect_timeout=cfg.timeout)
    bind_name = cfg.user_bind_format.format(username=username)
    conn = None
    try:
        conn = Connection(server, user=bind_name, password=password, auto_bind=True,
                          receive_timeout=cfg.timeout, raise_exceptions=True)
        login_filter = f"(&(objectCategory=person)(objectClass=user)(sAMAccountName={escape_filter_chars(username.split(chr(92))[-1].split('@')[0])}))"
        conn.search(cfg.user_search_base or cfg.base_dn, login_filter, search_scope=SUBTREE,
                    attributes=["distinguishedName", "memberOf", "sAMAccountName"])
        if len(conn.entries) != 1:
            raise ValueError("Не удалось однозначно определить доменную учётную запись")
        user = conn.entries[0]
        groups: set[str] = set()
        pending = list(user.memberOf.values) if "memberOf" in user else []
        seen: set[str] = set()
        while pending:
            dn = pending.pop()
            norm = str(dn).casefold()
            if norm in seen:
                continue
            seen.add(norm)
            conn.search(str(dn), "(objectClass=group)", search_scope=BASE,
                        attributes=["cn", "memberOf", "groupType"])
            if not conn.entries:
                continue
            entry = conn.entries[0]
            if "cn" in entry and "groupType" in entry:
                group_type = int(entry.groupType.value or 0)
                if group_type & 0x80000000:  # security-enabled AD groups only
                    groups.add(str(entry.cn.value).casefold())
            if "memberOf" in entry:
                pending.extend(entry.memberOf.values)
        return sorted(groups)
    except ValueError:
        raise
    except Exception as exc:
        # Never expose LDAP diagnostics: they may contain server/user details.
        raise ValueError("Неверный логин/пароль или Active Directory недоступен") from exc
    finally:
        if conn is not None:
            conn.unbind()


def current_user(request: Request, cfg: Any) -> dict[str, Any] | None:
    if not cfg or not cfg.session_secret:
        return None
    return read_session(request.cookies.get(COOKIE_NAME), cfg.session_secret, cfg.session_ttl)
