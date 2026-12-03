import hashlib
import hmac
import secrets
import threading
import time
from datetime import timedelta, timezone
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import select

from app.core.db import get_db
from app.core.errors import DomainError
from app.core.models import LoginSession, User, now


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
    return f"scrypt${salt}${digest}"


def verify_password(password, encoded):
    try:
        _, salt, expected = encoded.split("$")
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
        return hmac.compare_digest(digest, expected)
    except (ValueError, TypeError):
        return False


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(db, user, hours):
    token = secrets.token_urlsafe(32)
    db.add(LoginSession(user_id=user.id, token_hash=token_hash(token), expires_at=now() + timedelta(hours=hours)))
    db.commit()
    return token


def current_user(request: Request, db=Depends(get_db)):
    header = request.headers.get("authorization", "")
    token = header[7:] if header.startswith("Bearer ") else request.cookies.get("kb_session", "")
    session = db.scalar(select(LoginSession).where(LoginSession.token_hash == token_hash(token))) if token else None
    if not session or session.expires_at.replace(tzinfo=timezone.utc) <= now():
        raise DomainError("请先登录", 401)
    user = db.get(User, session.user_id)
    if not user:
        raise DomainError("账号不存在", 401)
    if user.disabled:
        raise DomainError("账号已停用，请联系管理员", 401, "account_disabled")
    return user


CurrentUser = Annotated[User, Depends(current_user)]


class LoginThrottle:
    """Bounded in-memory failure counter per (account, client host).

    A single-process API is the current deployment, so an in-process counter is
    enough; it is deliberately bounded so a flood of usernames cannot grow it.
    """

    def __init__(self, max_failures=5, window_seconds=300, max_keys=2048):
        self.max_failures, self.window_seconds, self.max_keys = max_failures, window_seconds, max_keys
        self._lock = threading.Lock()
        self._entries = {}

    def _key(self, username, host):
        return (username.strip().lower(), host or "")

    def _prune(self, moment):
        expired = [key for key, (_, first) in self._entries.items() if moment - first > self.window_seconds]
        for key in expired:
            self._entries.pop(key, None)

    def blocked_for(self, username, host):
        """Seconds until another attempt is allowed, or 0 when it is allowed now."""
        moment = time.monotonic()
        with self._lock:
            self._prune(moment)
            count, first = self._entries.get(self._key(username, host), (0, moment))
            if count < self.max_failures:
                return 0
            return max(1, int(self.window_seconds - (moment - first)))

    def record_failure(self, username, host):
        moment = time.monotonic()
        with self._lock:
            self._prune(moment)
            if len(self._entries) >= self.max_keys:
                self._entries.clear()
            key = self._key(username, host)
            count, first = self._entries.get(key, (0, moment))
            self._entries[key] = (count + 1, first)

    def clear(self, username, host):
        with self._lock:
            self._entries.pop(self._key(username, host), None)

    def reset(self):
        with self._lock:
            self._entries.clear()


def client_host(request):
    return request.client.host if request.client else ""
