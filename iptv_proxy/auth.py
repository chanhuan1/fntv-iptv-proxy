from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import math
import secrets
import threading
import time
from typing import Any

_MAX_TRACKED_IPS = 4096
_MAX_SESSIONS = 128
_MAX_LOCKOUT_SECONDS = 86400.0  # 24 hours cap for progressive escalation
_STALE_RECORD_TTL = 86400.0
_PBKDF2_ITERATIONS = 120_000


def hash_password(password: str) -> str:
    """Derive a salted PBKDF2-HMAC-SHA256 hash string for safe persistence in SQLite."""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), _PBKDF2_ITERATIONS)
    return f"pbkdf2:sha256:{_PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def verify_password_hash(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored pbkdf2:sha256 hash in constant time."""
    if not stored_hash or not stored_hash.startswith("pbkdf2:sha256:"):
        return False
    try:
        meta, salt, expected_hex = stored_hash.split("$", 2)
        iterations = int(meta.split(":")[2])
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), iterations)
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:
        return False


def verify_stream_token(provided: str | None, expected: str) -> bool:
    """Constant-time verification for optional subscription/stream access token."""
    if not expected:
        return True
    if not provided or not isinstance(provided, str):
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


@dataclass
class _AttemptRecord:
    consecutive_failures: int = 0
    lockout_level: int = 0
    locked_until: float = 0.0
    last_attempt: float = 0.0


class AdminAuthManager:
    """Thread-safe password authentication with per-IP 3-strike 10-minute escalating lockout."""

    def __init__(
        self,
        password: str = "",
        *,
        password_hash: str = "",
        session_ttl: float = 604800.0,
        max_attempts: int = 3,
        lockout_seconds: float = 600.0,
    ) -> None:
        self._env_password = password
        self._password = password
        self._password_hash = password_hash if not password else ""
        self._session_ttl = max(300.0, float(session_ttl))
        self._max_attempts = max(1, int(max_attempts))
        self._lockout_seconds = max(10.0, float(lockout_seconds))
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[float, str]] = {}  # token -> (expires_mono, client_ip)
        self._attempts: dict[str, _AttemptRecord] = {}  # client_ip -> record

    @property
    def enabled(self) -> bool:
        with self._lock:
            return bool(self._password or self._password_hash)

    @property
    def env_managed(self) -> bool:
        return bool(self._env_password)

    @property
    def auth_source(self) -> str:
        with self._lock:
            if self._password:
                return "env"
            if self._password_hash:
                return "web"
            return "none"

    @property
    def max_attempts(self) -> int:
        return self._max_attempts

    @property
    def lockout_seconds(self) -> float:
        return self._lockout_seconds

    @property
    def session_ttl(self) -> float:
        return self._session_ttl

    def set_web_password(self, new_password: str, *, keep_token: str | None = None) -> str:
        """Set or clear Web-managed admin password (only when not locked by ADMIN_PASSWORD env var)."""
        if self._env_password:
            raise ValueError("管理密码由环境变量 ADMIN_PASSWORD 固定管理，请在容器配置中修改或移除该环境变量")
        new_hash = hash_password(new_password) if new_password else ""
        with self._lock:
            self._password_hash = new_hash
            if keep_token and keep_token in self._sessions:
                kept = self._sessions[keep_token]
                self._sessions = {keep_token: kept}
            else:
                self._sessions.clear()
            self._attempts.clear()
        return new_hash

    def issue_session(self, client_ip: str = "") -> tuple[str, int]:
        """Issue a new authenticated session token (used after initial wizard password setup)."""
        now = time.monotonic()
        ip = (client_ip or "unknown").strip() or "unknown"
        with self._lock:
            self._prune_locked(now)
            if len(self._sessions) >= _MAX_SESSIONS:
                oldest_tok = min(self._sessions, key=lambda t: self._sessions[t][0])
                self._sessions.pop(oldest_tok, None)
            token = secrets.token_urlsafe(32)
            self._sessions[token] = (now + self._session_ttl, ip)
            return token, int(self._session_ttl)

    def _matches_locked(self, candidate: str) -> bool:
        if self._password:
            return hmac.compare_digest(candidate.encode("utf-8"), self._password.encode("utf-8"))
        if self._password_hash:
            return verify_password_hash(candidate, self._password_hash)
        return True

    def verify_raw_password(self, candidate: str) -> bool:
        with self._lock:
            return self._matches_locked(candidate if isinstance(candidate, str) else "")

    def _prune_locked(self, now: float) -> None:
        expired_tokens = [tok for tok, (exp, _) in self._sessions.items() if exp <= now]
        for tok in expired_tokens:
            self._sessions.pop(tok, None)

        stale_ips = [
            ip
            for ip, rec in self._attempts.items()
            if rec.locked_until <= now and (now - rec.last_attempt) > _STALE_RECORD_TTL
        ]
        for ip in stale_ips:
            self._attempts.pop(ip, None)

        if len(self._attempts) > _MAX_TRACKED_IPS:
            overflow = len(self._attempts) - _MAX_TRACKED_IPS
            oldest = sorted(self._attempts.items(), key=lambda kv: kv[1].last_attempt)[:overflow]
            for ip, _ in oldest:
                self._attempts.pop(ip, None)

    def lockout_status(self, client_ip: str) -> dict[str, Any]:
        """Return current lockout & remaining-attempt status for a client IP."""
        ip = (client_ip or "unknown").strip() or "unknown"
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            rec = self._attempts.get(ip)
            if rec is None:
                return {
                    "locked": False,
                    "retry_after": 0,
                    "attempts_remaining": self._max_attempts,
                    "lockout_level": 0,
                }
            if rec.locked_until > now:
                return {
                    "locked": True,
                    "retry_after": max(1, int(math.ceil(rec.locked_until - now))),
                    "attempts_remaining": 0,
                    "lockout_level": rec.lockout_level,
                }
            rem = max(1, self._max_attempts - rec.consecutive_failures)
            return {
                "locked": False,
                "retry_after": 0,
                "attempts_remaining": rem,
                "lockout_level": rec.lockout_level,
            }

    def authenticate(self, password: str, client_ip: str) -> dict[str, Any]:
        """Verify admin password, enforce 3-strike +10m lockout, and issue a session token on success."""
        if not self.enabled:
            return {"ok": True, "token": "", "status_code": 200}

        ip = (client_ip or "unknown").strip() or "unknown"
        now = time.monotonic()

        with self._lock:
            self._prune_locked(now)
            rec = self._attempts.get(ip)
            if rec is not None and rec.locked_until > now:
                retry_after = max(1, int(math.ceil(rec.locked_until - now)))
                return {
                    "ok": False,
                    "status_code": 429,
                    "locked": True,
                    "retry_after": retry_after,
                    "attempts_remaining": 0,
                    "lockout_level": rec.lockout_level,
                    "error": f"密码错误次数过多，已锁定，请 {retry_after} 秒后再试",
                }

            candidate = password if isinstance(password, str) else ""
            matched = self._matches_locked(candidate)

            if matched:
                self._attempts.pop(ip, None)
                if len(self._sessions) >= _MAX_SESSIONS:
                    oldest_tok = min(self._sessions, key=lambda t: self._sessions[t][0])
                    self._sessions.pop(oldest_tok, None)
                token = secrets.token_urlsafe(32)
                self._sessions[token] = (now + self._session_ttl, ip)
                return {
                    "ok": True,
                    "status_code": 200,
                    "token": token,
                    "max_age": int(self._session_ttl),
                }

            if rec is None:
                rec = _AttemptRecord()
                self._attempts[ip] = rec

            rec.last_attempt = now
            rec.consecutive_failures += 1

            if rec.consecutive_failures >= self._max_attempts:
                rec.consecutive_failures = 0
                rec.lockout_level += 1
                duration = min(self._lockout_seconds * rec.lockout_level, _MAX_LOCKOUT_SECONDS)
                rec.locked_until = now + duration
                retry_after = max(1, int(math.ceil(duration)))
                mins = int(round(duration / 60.0))
                return {
                    "ok": False,
                    "status_code": 429,
                    "locked": True,
                    "retry_after": retry_after,
                    "attempts_remaining": 0,
                    "lockout_level": rec.lockout_level,
                    "error": f"连续 {self._max_attempts} 次密码错误，已锁定 {mins} 分钟",
                }

            remaining = self._max_attempts - rec.consecutive_failures
            next_mins = int(round(min(self._lockout_seconds * (rec.lockout_level + 1), _MAX_LOCKOUT_SECONDS) / 60.0))
            return {
                "ok": False,
                "status_code": 401,
                "locked": False,
                "retry_after": 0,
                "attempts_remaining": remaining,
                "lockout_level": rec.lockout_level,
                "error": f"密码错误，还剩 {remaining} 次机会（再错将锁定 {next_mins} 分钟）",
            }

    def verify_session(self, token: str | None) -> bool:
        """Return True if auth is disabled or token matches an active unexpired session."""
        if not self.enabled:
            return True
        if not token or not isinstance(token, str):
            return False
        now = time.monotonic()
        with self._lock:
            entry = self._sessions.get(token)
            if entry is None:
                return False
            exp, _ip = entry
            if exp <= now:
                self._sessions.pop(token, None)
                return False
            return True

    def revoke_session(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)
