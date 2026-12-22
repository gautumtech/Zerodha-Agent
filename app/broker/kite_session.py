"""Helpers for the Kite Connect daily login flow.

Zerodha access tokens expire every day. The flow is:
  1. Open the login URL, log in, and Zerodha redirects back with a `request_token`.
  2. Exchange request_token + api_secret for an access_token (valid for the day).
  3. Store the access_token so the agent can place orders / stream data.
"""
from __future__ import annotations

import logging
import os
import re

log = logging.getLogger("kite_session")

_ENV_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))


def build_kite(api_key: str):
    from kiteconnect import KiteConnect
    return KiteConnect(api_key=api_key)


def login_url(api_key: str) -> str:
    return build_kite(api_key).login_url()


def exchange_token(api_key: str, api_secret: str, request_token: str) -> str:
    """Exchange a request_token for an access_token."""
    kite = build_kite(api_key)
    data = kite.generate_session(request_token, api_secret=api_secret)
    return data["access_token"]


def save_access_token(token: str) -> None:
    """Persist the daily access token.

    Always written to DATA_DIR/kite_token.json (survives restarts on a hosted
    volume, and is read first at startup). Locally it is also written into
    .env as KITE_ACCESS_TOKEN for backward compatibility.
    """
    import json
    import time
    from ..config import SETTINGS, token_file

    os.makedirs(SETTINGS.data_dir, exist_ok=True)
    path = token_file(SETTINGS)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"access_token": token, "saved_at": time.time()}, fh)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    log.info("access token saved to %s", path)
    if SETTINGS.hosted:
        return          # no .env on a hosted box

    lines: list[str] = []
    if os.path.exists(_ENV_PATH):
        with open(_ENV_PATH, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    found = False
    for i, line in enumerate(lines):
        if re.match(r"\s*KITE_ACCESS_TOKEN\s*=", line):
            lines[i] = f"KITE_ACCESS_TOKEN={token}"
            found = True
            break
    if not found:
        lines.append(f"KITE_ACCESS_TOKEN={token}")
    with open(_ENV_PATH, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    log.info("access token saved to .env")


def authed_kite(api_key: str, access_token: str):
    kite = build_kite(api_key)
    kite.set_access_token(access_token)
    return kite
