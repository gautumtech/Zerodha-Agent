"""Dashboard login: a login page plus a signed session cookie.

* Enabled when DASHBOARD_PASSWORD is set (required when hosted; optional locally).
* Session = "user|expiry" signed with HMAC-SHA256. The signing key comes from a
  random secret stored in DATA_DIR (so sessions survive restarts) combined with
  the password (so changing the password logs everyone out).
* Brute-force guard: 5 wrong attempts from one IP locks that IP for 10 minutes.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import os
import secrets
import threading
import time
from typing import Dict, List, Optional

from .config import SETTINGS

COOKIE = "za_session"
SESSION_TTL = 24 * 3600          # stay logged in for a day
MAX_FAILS = 5
LOCK_SECONDS = 10 * 60

_key: Optional[bytes] = None
_fails: Dict[str, List[float]] = {}
_lock = threading.Lock()


def enabled() -> bool:
    return bool(SETTINGS.dashboard_password)


def _signing_key() -> bytes:
    global _key
    if _key is None:
        path = os.path.join(SETTINGS.data_dir, "session_secret")
        try:
            with open(path, "rb") as fh:
                raw = fh.read().strip()
        except OSError:
            raw = b""
        if not raw:
            raw = secrets.token_hex(32).encode()
            os.makedirs(SETTINGS.data_dir, exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(raw)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        _key = hashlib.sha256(raw + b"|" + SETTINGS.dashboard_password.encode()).digest()
    return _key


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_session(user: str) -> str:
    payload = f"{user}|{int(time.time()) + SESSION_TTL}".encode()
    sig = hmac.new(_signing_key(), payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(sig)}"


def valid_session(token: str) -> bool:
    if not token or "." not in token:
        return False
    try:
        p64, s64 = token.split(".", 1)
        payload, sig = _unb64(p64), _unb64(s64)
    except Exception:  # noqa: BLE001
        return False
    want = hmac.new(_signing_key(), payload, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, want):
        return False
    try:
        user, exp = payload.decode().rsplit("|", 1)
        return user == SETTINGS.dashboard_user and int(exp) > time.time()
    except ValueError:
        return False


def check_credentials(user: str, pwd: str) -> bool:
    ok_user = hmac.compare_digest(user.encode(), SETTINGS.dashboard_user.encode())
    ok_pwd = hmac.compare_digest(pwd.encode(), SETTINGS.dashboard_password.encode())
    return ok_user and ok_pwd


# ---- brute-force guard ------------------------------------------------------
def locked_out(ip: str) -> bool:
    now = time.time()
    with _lock:
        recent = [t for t in _fails.get(ip, []) if now - t < LOCK_SECONDS]
        _fails[ip] = recent
        return len(recent) >= MAX_FAILS


def record_failure(ip: str) -> None:
    with _lock:
        _fails.setdefault(ip, []).append(time.time())


def clear_failures(ip: str) -> None:
    with _lock:
        _fails.pop(ip, None)


def safe_next(nxt: str) -> str:
    """Only allow local paths as a post-login redirect (no open redirects)."""
    if nxt and nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt:
        return nxt
    return "/"


# ---- login page -------------------------------------------------------------
def login_page(error: str = "", nxt: str = "/") -> str:
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Log in · Zerodha Trading Agent</title>
<style>
  :root {{ --bg:#0f1420; --panel:#171e2e; --line:#2a3346; --text:#e6ebf5; --muted:#8a96ad;
          --blue:#3498db; --red:#e74c3c; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; min-height:100vh; display:grid; place-items:center; background:var(--bg);
         color:var(--text); font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }}
  .card {{ width: min(360px, 92vw); background:var(--panel); border:1px solid var(--line);
          border-radius:12px; padding:28px 26px; }}
  h1 {{ font-size:18px; margin:0 0 4px; }}
  p.sub {{ color:var(--muted); font-size:13px; margin:0 0 20px; }}
  label {{ display:block; font-size:12px; color:var(--muted); margin:0 0 14px; }}
  input {{ display:block; width:100%; margin-top:6px; padding:10px 12px; font-size:14px;
          background:#0f1420; color:var(--text); border:1px solid var(--line); border-radius:8px; }}
  input:focus {{ outline:none; border-color:var(--blue); }}
  button {{ width:100%; margin-top:6px; padding:11px; font-size:14px; font-weight:600;
           color:#fff; background:var(--blue); border:0; border-radius:8px; cursor:pointer; }}
  button:hover {{ filter:brightness(1.1); }}
  .err {{ background:#3b1d1d; color:#ff8a80; border:1px solid #5a2626; border-radius:8px;
         padding:9px 11px; font-size:13px; margin-bottom:14px; }}
</style></head>
<body>
  <form class="card" method="post" action="/login" autocomplete="on">
    <h1>⚡ Zerodha Trading Agent</h1>
    <p class="sub">Log in to open the dashboard.</p>
    {err}
    <label>Username<input name="username" autocomplete="username" required autofocus /></label>
    <label>Password<input name="password" type="password" autocomplete="current-password" required /></label>
    <input type="hidden" name="next" value="{html.escape(safe_next(nxt))}" />
    <button type="submit">Log in</button>
  </form>
</body></html>"""
