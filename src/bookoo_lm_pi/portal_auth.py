"""Opt-in Web Portal & API password protection using salted PBKDF2-SHA256 (zero plaintext storage)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger(__name__)

AUTH_FILENAME = "auth.json"
PBKDF2_SCHEME = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 100_000
SALT_BYTES = 16
MIN_PASSWORD_LEN = 4
MAX_PASSWORD_LEN = 128

SESSION_COOKIE_NAME = "bookoo_session"
SESSION_TTL_SEC = 7 * 24 * 3600
MAX_SESSIONS = 32

MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SEC = 60.0


class AuthError(RuntimeError):
    """Raised when an authentication or password-management request fails."""

    def __init__(self, message: str, status: str = "401 Unauthorized") -> None:
        super().__init__(message)
        self.status = status


def _derive_pbkdf2(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def parse_cookies(cookie_header: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (cookie_header or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        ks = k.strip()
        if ks:
            out[ks] = v.strip()
    return out


class PortalAuthManager:
    """Manages opt-in salted PBKDF2-SHA256 portal password, session cookies, and Bearer auth."""

    def __init__(
        self,
        state_dir: Path,
        clock: Callable[[], float] = time.monotonic,
        iterations: int = PBKDF2_ITERATIONS,
    ) -> None:
        self._state_dir = state_dir
        self._auth_file = state_dir / AUTH_FILENAME
        self._clock = clock
        self._iterations = max(10_000, int(iterations))
        self._salt: Optional[bytes] = None
        self._digest: Optional[bytes] = None
        self._stored_iterations: int = self._iterations
        self._sessions: dict[str, float] = {}
        self._bearer_cache_key = secrets.token_bytes(32)
        self._verified_bearer_hmacs: set[bytes] = set()
        self._failures: dict[str, tuple[int, float]] = {}
        self._load()

    @property
    def auth_file(self) -> Path:
        return self._auth_file

    @property
    def is_enabled(self) -> bool:
        return self._salt is not None and self._digest is not None

    def _load(self) -> None:
        if not self._auth_file.exists():
            return
        try:
            raw = json.loads(self._auth_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            if raw.get("scheme") != PBKDF2_SCHEME:
                log.warning("Ignoring unknown auth scheme in %s", self._auth_file)
                return
            salt = bytes.fromhex(str(raw["salt"]))
            digest = bytes.fromhex(str(raw["digest"]))
            iters = int(raw.get("iterations") or self._iterations)
            if len(salt) < 8 or len(digest) != 32 or iters < 10_000:
                log.warning("Ignoring malformed auth record in %s", self._auth_file)
                return
            self._salt = salt
            self._digest = digest
            self._stored_iterations = iters
            log.info("Portal access lock enabled (loaded %s)", self._auth_file)
        except Exception as exc:
            log.warning("Could not load %s: %s", self._auth_file, exc)

    def _save(self, salt: bytes, digest: bytes, iterations: int) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self._state_dir, 0o700)
        except OSError:
            pass
        tmp = self._state_dir / f".{AUTH_FILENAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        payload = json.dumps(
            {
                "scheme": PBKDF2_SCHEME,
                "iterations": iterations,
                "salt": salt.hex(),
                "digest": digest.hex(),
            },
            indent=2,
        )
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload + "\n")
            os.replace(tmp, self._auth_file)
            os.chmod(self._auth_file, 0o600)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def _check_rate_limit(self, client_ip: str) -> None:
        key = client_ip or "unknown"
        entry = self._failures.get(key)
        if not entry:
            return
        count, locked_until = entry
        now = self._clock()
        if locked_until > now:
            rem = max(1, int(locked_until - now))
            raise AuthError(
                f"Too many failed attempts; try again in {rem}s",
                status="429 Too Many Requests",
            )
        if count >= MAX_FAILED_ATTEMPTS and locked_until <= now:
            self._failures.pop(key, None)

    def _record_failure(self, client_ip: str) -> None:
        key = client_ip or "unknown"
        now = self._clock()
        count, _ = self._failures.get(key, (0, 0.0))
        count += 1
        locked_until = (now + LOCKOUT_SEC) if count >= MAX_FAILED_ATTEMPTS else 0.0
        self._failures[key] = (count, locked_until)
        if len(self._failures) > 128:
            expired = [k for k, (_, lu) in self._failures.items() if lu and lu <= now]
            for k in expired:
                self._failures.pop(k, None)

    def _clear_failures(self, client_ip: str) -> None:
        self._failures.pop(client_ip or "unknown", None)

    def _prune_sessions(self) -> None:
        now = self._clock()
        expired = [tok for tok, exp in self._sessions.items() if exp <= now]
        for tok in expired:
            self._sessions.pop(tok, None)

    def _mint_session(self) -> str:
        self._prune_sessions()
        while len(self._sessions) >= MAX_SESSIONS:
            oldest = min(self._sessions, key=lambda k: self._sessions[k])
            self._sessions.pop(oldest, None)
        token = secrets.token_urlsafe(32)
        self._sessions[token] = self._clock() + SESSION_TTL_SEC
        return token

    def verify_password(self, candidate: str) -> bool:
        if not self.is_enabled or not candidate:
            return False
        assert self._salt is not None and self._digest is not None
        derived = _derive_pbkdf2(candidate, self._salt, self._stored_iterations)
        return hmac.compare_digest(derived, self._digest)

    def set_password(
        self,
        new_password: str,
        current_password: Optional[str] = None,
        client_ip: str = "",
    ) -> str:
        """Sets or updates the portal password (requires current_password when already set)."""
        if self.is_enabled:
            self._check_rate_limit(client_ip)
            if not current_password or not self.verify_password(current_password):
                self._record_failure(client_ip)
                raise AuthError("Current password is incorrect", status="403 Forbidden")
            self._clear_failures(client_ip)

        if not isinstance(new_password, str) or len(new_password) < MIN_PASSWORD_LEN:
            raise AuthError(
                f"Password must be at least {MIN_PASSWORD_LEN} characters",
                status="400 Bad Request",
            )
        if len(new_password) > MAX_PASSWORD_LEN:
            raise AuthError(
                f"Password must be at most {MAX_PASSWORD_LEN} characters",
                status="400 Bad Request",
            )

        salt = secrets.token_bytes(SALT_BYTES)
        digest = _derive_pbkdf2(new_password, salt, self._iterations)
        self._save(salt, digest, self._iterations)
        self._salt = salt
        self._digest = digest
        self._stored_iterations = self._iterations
        self._sessions.clear()
        self._verified_bearer_hmacs.clear()
        log.info("Portal access password updated (salted PBKDF2-SHA256 saved to %s)", self._auth_file)
        return self._mint_session()

    def remove_password(self, current_password: str, client_ip: str = "") -> None:
        """Removes the portal password (requires valid current_password)."""
        if not self.is_enabled:
            return
        self._check_rate_limit(client_ip)
        if not current_password or not self.verify_password(current_password):
            self._record_failure(client_ip)
            raise AuthError("Current password is incorrect", status="403 Forbidden")
        self._clear_failures(client_ip)
        self._auth_file.unlink(missing_ok=True)
        self._salt = None
        self._digest = None
        self._sessions.clear()
        self._verified_bearer_hmacs.clear()
        log.info("Portal access lock removed (deleted %s)", self._auth_file)

    def login(self, password: str, client_ip: str = "") -> str:
        """Validates password and mints a fresh session cookie token."""
        if not self.is_enabled:
            return self._mint_session()
        self._check_rate_limit(client_ip)
        if not password or not self.verify_password(password):
            self._record_failure(client_ip)
            raise AuthError("Invalid password", status="401 Unauthorized")
        self._clear_failures(client_ip)
        return self._mint_session()

    def logout(self, session_token: Optional[str]) -> None:
        if not session_token:
            return
        matched: Optional[str] = None
        for existing in list(self._sessions):
            if hmac.compare_digest(existing, session_token):
                matched = existing
        if matched is not None:
            self._sessions.pop(matched, None)

    def validate_session(self, session_token: Optional[str]) -> bool:
        if not session_token:
            return False
        self._prune_sessions()
        matched: Optional[str] = None
        for existing in list(self._sessions):
            if hmac.compare_digest(existing, session_token):
                matched = existing
        if matched is None:
            return False
        self._sessions[matched] = self._clock() + SESSION_TTL_SEC
        return True

    def validate_bearer(self, token: str) -> bool:
        if not self.is_enabled or not token:
            return False
        cache_tag = hmac.new(self._bearer_cache_key, token.encode("utf-8"), hashlib.sha256).digest()
        for cached in list(self._verified_bearer_hmacs):
            if hmac.compare_digest(cached, cache_tag):
                return True
        if self.verify_password(token):
            if len(self._verified_bearer_hmacs) >= 8:
                self._verified_bearer_hmacs.clear()
            self._verified_bearer_hmacs.add(cache_tag)
            return True
        return False

    @staticmethod
    def extract_session_cookie(headers: Optional[dict[str, str]]) -> Optional[str]:
        if not headers:
            return None
        cookies = parse_cookies(headers.get("cookie", ""))
        return cookies.get(SESSION_COOKIE_NAME)

    def is_request_authorized(self, headers: Optional[dict[str, str]]) -> bool:
        if not self.is_enabled:
            return True
        if not headers:
            return False
        cookie_tok = self.extract_session_cookie(headers)
        if cookie_tok and self.validate_session(cookie_tok):
            return True
        auth_hdr = headers.get("authorization", "").strip()
        if auth_hdr.lower().startswith("bearer "):
            bearer = auth_hdr[7:].strip()
            if bearer and self.validate_bearer(bearer):
                return True
        return False

    @staticmethod
    def build_set_cookie(token: Optional[str]) -> str:
        if token:
            return f"{SESSION_COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL_SEC}"
        return f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
