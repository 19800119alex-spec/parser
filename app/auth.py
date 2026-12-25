"""Local parser.pass authentication and signed admin sessions."""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer


COOKIE_NAME = "parser_admin"


def _serializer(secret: str) -> URLSafeTimedSerializer:
    if not secret:
        raise RuntimeError("Не задан PARSER_SESSION_SECRET")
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


def authenticate_local(username: str, password: str, path: str = "/etc/systemd/system/parser.pass") -> list[str]:
    """Проверяет локальную учётную запись из parser.pass.

    Первая строка файла зарезервирована для WebDAV. Далее идут строки
    «group: username password». Один пользователь может состоять в нескольких группах.
    """
    import hmac
    from pathlib import Path

    username = str(username or "").strip()
    if not username or not password:
        raise ValueError("Введите логин и пароль")
    try:
        lines = [line.strip() for line in Path(path).read_text(encoding="utf-8-sig").splitlines()]
    except OSError as exc:
        raise RuntimeError("Не удалось прочитать файл локальных учётных записей") from exc

    matched_groups: set[str] = set()
    for line in lines[1:]:  # первая строка — учётная запись WebDAV, не пользователь админки
        if not line or line.startswith("#") or ":" not in line:
            continue
        group, _, credentials = line.partition(":")
        parts = credentials.strip().split(None, 1)
        if len(parts) != 2:
            continue
        login, stored_password = parts
        if login.casefold() == username.casefold() and hmac.compare_digest(stored_password, password):
            if group.strip():
                matched_groups.add(group.strip().casefold())

    if not matched_groups:
        raise ValueError("Неверный логин или пароль")
    return sorted(matched_groups)

def current_user(request: Request, cfg: Any) -> dict[str, Any] | None:
    """Возвращает пользователя из подписанной cookie или None."""
    if not cfg or not cfg.secret:
        return None
    return read_session(request.cookies.get(COOKIE_NAME), cfg.secret, cfg.ttl)
