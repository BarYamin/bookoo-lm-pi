"""Opt-in Web Portal & API password protection using salted PBKDF2-SHA256 and replay-proof Bookoo-HMAC.

Security model (hardened for plain HTTP LANs):
- At rest: ``auth.json`` (0600) stores only a random 16-byte salt + PBKDF2-HMAC-SHA256 digest (100k iters).
- On the wire: plaintext passwords are NEVER transmitted (not for login, not for API calls, not even when
  setting/changing/removing the password).
- Login: single-use challenge-response proving knowledge of ``K = PBKDF2(password, salt, iterations)``.
  Both client and server independently derive a per-session signing key ``session_key`` that never crosses
  the wire.
- API requests: every ``/api/*`` request requires an ``Authorization: Bookoo-HMAC`` header signing
  ``METHOD\\nPATH\\nts\\nnonce\\nSHA256(body)`` within a ±60s window and a server-tracked single-use nonce
  cache, blocking both passive credential sniffing and request replay.
- Browser cookie: the ``HttpOnly; SameSite=Strict`` cookie only gates ``GET /`` (static HTML shell);
  stealing the cookie alone grants zero access to any ``/api/*`` endpoint.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

AUTH_FILENAME = "auth.json"
PBKDF2_SCHEME = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 100_000
MIN_ITERATIONS = 10_000
MAX_ITERATIONS = 500_000
SALT_BYTES = 16
DIGEST_BYTES = 32
MIN_PASSWORD_LEN = 4
MAX_PASSWORD_LEN = 128

SESSION_COOKIE_NAME = "bookoo_session"
SESSION_TTL_SEC = 7 * 24 * 3600
MAX_SESSIONS = 32

CHALLENGE_TTL_SEC = 60.0
MAX_CHALLENGES = 128

HMAC_SCHEME = "Bookoo-HMAC"
HMAC_TIME_WINDOW_SEC = 60
HMAC_NONCE_TTL_SEC = 150.0
MAX_SEEN_NONCES = 2048

MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SEC = 60.0

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


class AuthError(RuntimeError):
    """Raised when an authentication or password-management request fails."""

    def __init__(self, message: str, status: str = "401 Unauthorized") -> None:
        super().__init__(message)
        self.status = status


def derive_pbkdf2(password: str, salt: bytes, iterations: int = PBKDF2_ITERATIONS) -> bytes:
    """Derives the 32-byte PBKDF2-HMAC-SHA256 master key from password + salt."""
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def compute_request_signature(
    key: bytes,
    method: str,
    raw_path: str,
    ts: int,
    nonce: str,
    body: bytes = b"",
) -> str:
    """Computes hex HMAC-SHA256 signature over canonical HTTP request fields."""
    body_hash = hashlib.sha256(body or b"").hexdigest()
    canonical = f"{method.upper()}\n{raw_path}\n{int(ts)}\n{nonce}\n{body_hash}".encode("utf-8")
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()


def build_hmac_header(
    key: bytes,
    method: str,
    raw_path: str,
    ts: int,
    nonce: str,
    body: bytes = b"",
    sid: Optional[str] = None,
) -> str:
    """Builds a complete ``Authorization: Bookoo-HMAC ...`` header value."""
    sig = compute_request_signature(key, method, raw_path, ts, nonce, body)
    if sid:
        return f"{HMAC_SCHEME} sid={sid}, ts={int(ts)}, nonce={nonce}, sig={sig}"
    return f"{HMAC_SCHEME} ts={int(ts)}, nonce={nonce}, sig={sig}"


def compute_login_proof(key: bytes, challenge: str, client_nonce: str) -> str:
    msg = f"login\n{challenge}\n{client_nonce}".encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def derive_session_key(key: bytes, sid: str, challenge: str, client_nonce: str) -> bytes:
    msg = f"session\n{sid}\n{challenge}\n{client_nonce}".encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).digest()


def compute_password_change_proof(
    current_key: bytes,
    challenge: str,
    client_nonce: str,
    new_salt_hex: str,
    new_digest_hex: str,
) -> str:
    msg = (
        f"password_change\n{challenge}\n{client_nonce}\n"
        f"{new_salt_hex.lower()}\n{new_digest_hex.lower()}"
    ).encode("utf-8")
    return hmac.new(current_key, msg, hashlib.sha256).hexdigest()


def compute_password_remove_proof(current_key: bytes, challenge: str, client_nonce: str) -> str:
    msg = f"password_remove\n{challenge}\n{client_nonce}".encode("utf-8")
    return hmac.new(current_key, msg, hashlib.sha256).hexdigest()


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


def parse_hmac_header(auth_header: str) -> Optional[dict[str, str]]:
    """Parses ``Bookoo-HMAC [sid=...,] ts=..., nonce=..., sig=...``."""
    raw = (auth_header or "").strip()
    prefix = HMAC_SCHEME.lower() + " "
    if not raw.lower().startswith(prefix):
        return None
    rest = raw[len(prefix):].strip()
    if not rest:
        return None
    params: dict[str, str] = {}
    for item in rest.split(","):
        part = item.strip()
        if not part or "=" not in part:
            return None
        k, v = part.split("=", 1)
        ks = k.strip().lower()
        vs = v.strip().strip('"')
        if not ks or not vs or ks in params:
            return None
        params[ks] = vs
    if not {"ts", "nonce", "sig"}.issubset(params):
        return None
    return params


def _validate_hex_bytes(value: Any, expected_len: int, field_name: str) -> bytes:
    if not isinstance(value, str):
        raise AuthError(f"Invalid {field_name}", status="400 Bad Request")
    s = value.strip().lower()
    if len(s) != expected_len * 2 or not _HEX_RE.match(s):
        raise AuthError(f"Invalid {field_name}", status="400 Bad Request")
    return bytes.fromhex(s)


def _validate_client_nonce(value: Any) -> str:
    if not isinstance(value, str) or not _NONCE_RE.match(value.strip()):
        raise AuthError("Invalid client_nonce", status="400 Bad Request")
    return value.strip()


class PortalAuthManager:
    """Manages salted PBKDF2-SHA256 portal credentials, challenge-response login, and Bookoo-HMAC."""

    def __init__(
        self,
        state_dir: Path,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        iterations: int = PBKDF2_ITERATIONS,
    ) -> None:
        self._state_dir = state_dir
        self._auth_file = state_dir / AUTH_FILENAME
        self._clock = clock
        self._wall_clock = wall_clock
        self._iterations = max(MIN_ITERATIONS, min(MAX_ITERATIONS, int(iterations)))
        self._salt: Optional[bytes] = None
        self._digest: Optional[bytes] = None
        self._stored_iterations: int = self._iterations
        # sid -> (expires_monotonic, 32-byte per-session signing key)
        self._sessions: dict[str, tuple[float, bytes]] = {}
        # challenge_hex -> expires_monotonic (single-use)
        self._challenges: dict[str, float] = {}
        # (scope, nonce) -> expires_monotonic (replay protection)
        self._seen_nonces: dict[tuple[str, str], float] = {}
        self._failures: dict[str, tuple[int, float]] = {}
        self._load()

    @property
    def auth_file(self) -> Path:
        return self._auth_file

    @property
    def is_enabled(self) -> bool:
        return self._salt is not None and self._digest is not None

    @property
    def iterations(self) -> int:
        return self._stored_iterations if self.is_enabled else self._iterations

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
            if len(salt) < 8 or len(digest) != DIGEST_BYTES or iters < MIN_ITERATIONS:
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
        expired = [sid for sid, (exp, _) in self._sessions.items() if exp <= now]
        for sid in expired:
            self._sessions.pop(sid, None)

    def _prune_challenges(self) -> None:
        now = self._clock()
        expired = [ch for ch, exp in self._challenges.items() if exp <= now]
        for ch in expired:
            self._challenges.pop(ch, None)

    def _prune_nonces(self) -> None:
        now = self._clock()
        expired = [k for k, exp in self._seen_nonces.items() if exp <= now]
        for k in expired:
            self._seen_nonces.pop(k, None)

    def _mint_session(self, master_key: bytes, challenge: str, client_nonce: str) -> str:
        self._prune_sessions()
        while len(self._sessions) >= MAX_SESSIONS:
            oldest = min(self._sessions, key=lambda s: self._sessions[s][0])
            self._sessions.pop(oldest, None)
        sid = secrets.token_hex(16)
        session_key = derive_session_key(master_key, sid, challenge, client_nonce)
        self._sessions[sid] = (self._clock() + SESSION_TTL_SEC, session_key)
        return sid

    def _consume_challenge(self, challenge: Any) -> str:
        self._prune_challenges()
        if not isinstance(challenge, str) or not challenge:
            raise AuthError("Challenge expired or invalid; please retry", status="401 Unauthorized")
        ch = challenge.strip().lower()
        matched: Optional[str] = None
        for existing in list(self._challenges):
            if hmac.compare_digest(existing, ch):
                matched = existing
        if matched is None:
            raise AuthError("Challenge expired or invalid; please retry", status="401 Unauthorized")
        self._challenges.pop(matched, None)
        return matched

    def create_challenge(self) -> dict[str, Any]:
        """Issues a public challenge payload (and single-use nonce when lock is enabled)."""
        server_time = int(self._wall_clock())
        if not self.is_enabled or self._salt is None:
            return {
                "enabled": False,
                "scheme": PBKDF2_SCHEME,
                "iterations": self._iterations,
                "server_time": server_time,
            }
        self._prune_challenges()
        while len(self._challenges) >= MAX_CHALLENGES:
            oldest = min(self._challenges, key=lambda c: self._challenges[c])
            self._challenges.pop(oldest, None)
        ch = secrets.token_hex(16)
        self._challenges[ch] = self._clock() + CHALLENGE_TTL_SEC
        return {
            "enabled": True,
            "scheme": PBKDF2_SCHEME,
            "salt": self._salt.hex(),
            "iterations": self._stored_iterations,
            "challenge": ch,
            "server_time": server_time,
        }

    def verify_password(self, password: str) -> bool:
        """Local verification helper (used in unit tests / local diagnostics only)."""
        if not self.is_enabled or self._salt is None or self._digest is None:
            return False
        if not isinstance(password, str) or not password:
            return False
        candidate = derive_pbkdf2(password, self._salt, self._stored_iterations)
        return hmac.compare_digest(candidate, self._digest)

    def login_with_proof(
        self,
        challenge: str,
        client_nonce: str,
        proof: str,
        client_ip: str = "",
    ) -> tuple[str, int]:
        """Verifies a single-use challenge-response login proof and mints a scoped session."""
        if not self.is_enabled or self._digest is None:
            raise AuthError("Portal access lock is not enabled", status="400 Bad Request")
        self._check_rate_limit(client_ip)
        cn = _validate_client_nonce(client_nonce)
        ch = self._consume_challenge(challenge)
        if not isinstance(proof, str) or len(proof.strip()) != 64:
            self._record_failure(client_ip)
            raise AuthError("Invalid password", status="401 Unauthorized")
        expected = compute_login_proof(self._digest, ch, cn)
        if not hmac.compare_digest(expected, proof.strip().lower()):
            self._record_failure(client_ip)
            raise AuthError("Invalid password", status="401 Unauthorized")
        self._clear_failures(client_ip)
        sid = self._mint_session(self._digest, ch, cn)
        return sid, int(self._wall_clock())

    def set_verifier(
        self,
        new_salt_hex: str,
        new_digest_hex: str,
        new_iterations: int,
        client_nonce: str,
        challenge: str = "",
        current_proof: str = "",
        client_ip: str = "",
    ) -> tuple[str, int]:
        """Sets or rotates the portal verifier without ever transmitting plaintext passwords."""
        cn = _validate_client_nonce(client_nonce)
        new_salt = _validate_hex_bytes(new_salt_hex, SALT_BYTES, "new_salt")
        new_digest = _validate_hex_bytes(new_digest_hex, DIGEST_BYTES, "new_digest")
        if int(new_iterations) != self._iterations:
            raise AuthError(
                f"Invalid iteration count (expected {self._iterations})",
                status="400 Bad Request",
            )

        session_challenge = "setup"
        if self.is_enabled and self._digest is not None:
            self._check_rate_limit(client_ip)
            ch = self._consume_challenge(challenge)
            if not isinstance(current_proof, str) or len(current_proof.strip()) != 64:
                self._record_failure(client_ip)
                raise AuthError("Current password is incorrect", status="403 Forbidden")
            expected = compute_password_change_proof(
                self._digest, ch, cn, new_salt.hex(), new_digest.hex()
            )
            if not hmac.compare_digest(expected, current_proof.strip().lower()):
                self._record_failure(client_ip)
                raise AuthError("Current password is incorrect", status="403 Forbidden")
            self._clear_failures(client_ip)
            session_challenge = ch

        self._save(new_salt, new_digest, self._iterations)
        self._salt = new_salt
        self._digest = new_digest
        self._stored_iterations = self._iterations
        self._sessions.clear()
        self._challenges.clear()
        self._seen_nonces.clear()
        log.info("Portal access password updated (salted PBKDF2-SHA256 saved to %s)", self._auth_file)
        sid = self._mint_session(new_digest, session_challenge, cn)
        return sid, int(self._wall_clock())

    def remove_verifier(
        self,
        challenge: str,
        client_nonce: str,
        current_proof: str,
        client_ip: str = "",
    ) -> None:
        """Removes the portal password lock after verifying a bound challenge-response proof."""
        if not self.is_enabled or self._digest is None:
            return
        self._check_rate_limit(client_ip)
        cn = _validate_client_nonce(client_nonce)
        ch = self._consume_challenge(challenge)
        if not isinstance(current_proof, str) or len(current_proof.strip()) != 64:
            self._record_failure(client_ip)
            raise AuthError("Current password is incorrect", status="403 Forbidden")
        expected = compute_password_remove_proof(self._digest, ch, cn)
        if not hmac.compare_digest(expected, current_proof.strip().lower()):
            self._record_failure(client_ip)
            raise AuthError("Current password is incorrect", status="403 Forbidden")
        self._clear_failures(client_ip)
        self._auth_file.unlink(missing_ok=True)
        self._salt = None
        self._digest = None
        self._sessions.clear()
        self._challenges.clear()
        self._seen_nonces.clear()
        log.info("Portal access lock removed (deleted %s)", self._auth_file)

    def logout(self, session_token: Optional[str]) -> None:
        if not session_token:
            return
        matched: Optional[str] = None
        for existing in list(self._sessions):
            if hmac.compare_digest(existing, session_token):
                matched = existing
        if matched is not None:
            self._sessions.pop(matched, None)

    def _lookup_session_key(self, sid: str) -> Optional[tuple[str, bytes]]:
        if not sid:
            return None
        self._prune_sessions()
        matched: Optional[str] = None
        for existing in list(self._sessions):
            if hmac.compare_digest(existing, sid):
                matched = existing
        if matched is None:
            return None
        _, key = self._sessions[matched]
        self._sessions[matched] = (self._clock() + SESSION_TTL_SEC, key)
        return matched, key

    def has_valid_session_cookie(self, headers: Optional[dict[str, str]]) -> bool:
        """Checks only whether the HttpOnly cookie matches an active session (for static GET / shell)."""
        if not self.is_enabled:
            return True
        sid = self.extract_session_cookie(headers)
        if not sid:
            return False
        return self._lookup_session_key(sid) is not None

    def verify_hmac_request(
        self,
        method: str,
        raw_path: str,
        body: bytes,
        headers: Optional[dict[str, str]],
    ) -> bool:
        """Verifies ``Authorization: Bookoo-HMAC`` signature, timestamp window, and single-use nonce."""
        if not self.is_enabled:
            return True
        if not headers or self._digest is None:
            return False
        params = parse_hmac_header(headers.get("authorization", ""))
        if not params:
            return False

        try:
            ts = int(params["ts"])
        except ValueError:
            return False
        now_wall = int(self._wall_clock())
        if abs(now_wall - ts) > HMAC_TIME_WINDOW_SEC:
            return False

        nonce = params["nonce"]
        if not _NONCE_RE.match(nonce):
            return False

        sig = params["sig"].lower()
        if len(sig) != 64 or not _HEX_RE.match(sig):
            return False

        sid = params.get("sid")
        if sid is not None:
            session_info = self._lookup_session_key(sid)
            if session_info is None:
                return False
            scope, signing_key = session_info
        else:
            scope = "master"
            signing_key = self._digest

        self._prune_nonces()
        nonce_key = (scope, nonce)
        if nonce_key in self._seen_nonces:
            return False

        expected = compute_request_signature(signing_key, method, raw_path, ts, nonce, body)
        if not hmac.compare_digest(expected, sig):
            return False

        # Record nonce ONLY after cryptographic verification succeeds
        if len(self._seen_nonces) >= MAX_SEEN_NONCES:
            oldest = min(self._seen_nonces, key=lambda k: self._seen_nonces[k])
            self._seen_nonces.pop(oldest, None)
        self._seen_nonces[nonce_key] = self._clock() + HMAC_NONCE_TTL_SEC
        return True

    @staticmethod
    def extract_session_cookie(headers: Optional[dict[str, str]]) -> Optional[str]:
        if not headers:
            return None
        cookies = parse_cookies(headers.get("cookie", ""))
        return cookies.get(SESSION_COOKIE_NAME)

    @staticmethod
    def build_set_cookie(token: Optional[str]) -> str:
        if token:
            return f"{SESSION_COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL_SEC}"
        return f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
