"""
app/dashboard/auth.py
Login for the dashboard: one shared password, a signed session cookie.

The read API leaks code the agent read and wrote, so the dashboard is never
open. The password is DASHBOARD_PASSWORD, or AGENT_API_TOKEN when that is
unset. With neither configured the dashboard is disabled (fail-closed, like
POST /runs).

The session cookie is `<expiry>.<nonce>.<hmac>`, signed with a key derived
from the password, so changing the password logs every session out. Forms
carry a CSRF token derived from the session cookie. The cookie is also
SameSite=Lax, which already keeps it off cross-site POSTs.

No third-party packages: hmac and hashlib from the standard library.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time

COOKIE_NAME = "issueforge_session"

# Login attempts: at most LOGIN_ATTEMPTS per LOGIN_WINDOW_S, per client, per
# api process. Enough to stop a script guessing the password.
LOGIN_ATTEMPTS = 10
LOGIN_WINDOW_S = 300
_login_hits: dict[str, list[float]] = {}


def dashboard_password() -> str:
    """The configured password, or "" when the dashboard is disabled."""
    return (os.getenv("DASHBOARD_PASSWORD", "").strip()
            or os.getenv("AGENT_API_TOKEN", "").strip())


def session_hours() -> float:
    try:
        return max(0.1, float(os.getenv("DASHBOARD_SESSION_HOURS", "12") or "12"))
    except ValueError:
        return 12.0


def _key(password: str) -> bytes:
    # Domain-separated, so the cookie key is never the raw password or token.
    return hashlib.sha256(b"issueforge-dashboard-session\0" + password.encode()).digest()


def _sign(password: str, payload: str) -> str:
    return hmac.new(_key(password), payload.encode(), hashlib.sha256).hexdigest()


def check_password(presented: str) -> bool:
    expected = dashboard_password()
    if not expected or not presented:
        return False
    return hmac.compare_digest(presented.encode(), expected.encode())


def make_session(now: float | None = None) -> str:
    """A new session cookie value, valid for DASHBOARD_SESSION_HOURS."""
    password = dashboard_password()
    exp = int((now or time.time()) + session_hours() * 3600)
    payload = f"{exp}.{secrets.token_hex(8)}"
    return f"{payload}.{_sign(password, payload)}"


def valid_session(value: str | None, now: float | None = None) -> bool:
    password = dashboard_password()
    if not password or not value:
        return False
    try:
        exp_s, nonce, sig = value.split(".")
        exp = int(exp_s)
    except ValueError:
        return False
    if not hmac.compare_digest(sig, _sign(password, f"{exp_s}.{nonce}")):
        return False
    return exp > (now or time.time())


def csrf_token(session_value: str) -> str:
    """Form token bound to this session."""
    return _sign(dashboard_password(), "csrf:" + (session_value or ""))[:32]


def valid_csrf(session_value: str | None, token: str | None) -> bool:
    if not session_value or not token:
        return False
    return hmac.compare_digest(csrf_token(session_value), token)


def login_rate_ok(client: str, now: float | None = None) -> bool:
    """Record one login attempt; False once the client is over the limit."""
    t = now or time.monotonic()
    hits = [h for h in _login_hits.get(client, []) if h > t - LOGIN_WINDOW_S]
    if len(hits) >= LOGIN_ATTEMPTS:
        _login_hits[client] = hits
        return False
    hits.append(t)
    _login_hits[client] = hits
    return True


def safe_next(target: str | None) -> str:
    """Only same-site paths under /dashboard, never an open redirect."""
    if target and target.startswith("/dashboard") and not target.startswith("//"):
        return target
    return "/dashboard"
