"""Simple JSON persistence for setups so they survive restarts."""
from __future__ import annotations

import json
import os
import threading
from typing import List

from ..engine.models import Setup
from ..engine.strategies import Strategy

from ..config import SETTINGS

# DATA_DIR env (e.g. a Railway volume at /data) or ./data locally
_DATA_DIR = SETTINGS.data_dir
_SETUPS_FILE = os.path.abspath(os.path.join(_DATA_DIR, "setups.json"))
_STRATEGIES_FILE = os.path.abspath(os.path.join(_DATA_DIR, "strategies.json"))
_TRADES_FILE = os.path.abspath(os.path.join(_DATA_DIR, "trades.json"))
_lock = threading.Lock()


def _ensure_dir() -> None:
    os.makedirs(os.path.abspath(_DATA_DIR), exist_ok=True)


def load_setups() -> List[Setup]:
    _ensure_dir()
    if not os.path.exists(_SETUPS_FILE):
        return []
    try:
        with open(_SETUPS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return [Setup.from_dict(d) for d in data]
    except Exception:  # noqa: BLE001 - corrupt file shouldn't crash startup
        return []


def save_setups(setups: List[Setup]) -> None:
    _ensure_dir()
    with _lock:
        tmp = _SETUPS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump([s.to_dict() for s in setups], fh, indent=2)
        os.replace(tmp, _SETUPS_FILE)


def load_strategies() -> List[Strategy]:
    _ensure_dir()
    if not os.path.exists(_STRATEGIES_FILE):
        return []
    try:
        with open(_STRATEGIES_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return [Strategy.from_dict(d) for d in data]
    except Exception:  # noqa: BLE001
        return []


def save_strategies(strategies: List[Strategy]) -> None:
    _ensure_dir()
    with _lock:
        tmp = _STRATEGIES_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump([s.to_dict() for s in strategies], fh, indent=2)
        os.replace(tmp, _STRATEGIES_FILE)


def load_trades() -> List[dict]:
    """Closed-trade ledger (plain dicts); survives restarts."""
    _ensure_dir()
    if not os.path.exists(_TRADES_FILE):
        return []
    try:
        with open(_TRADES_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


_WATCH_FILE = os.path.abspath(os.path.join(_DATA_DIR, "watchlist.json"))


def load_watchlist() -> List[dict]:
    """Watchlist entries [{exchange, symbol}], in the order they were added."""
    try:
        with open(_WATCH_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return [d for d in data if isinstance(d, dict) and d.get("symbol")] if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def save_watchlist(items: List[dict]) -> None:
    _ensure_dir()
    with _lock:
        tmp = _WATCH_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(items, fh, indent=2)
        os.replace(tmp, _WATCH_FILE)


_RISK_FILE = os.path.abspath(os.path.join(_DATA_DIR, "risk_state.json"))


def load_risk_state() -> dict:
    """Today's risk state {date, realised_pnl, killed}; {} if none/corrupt."""
    try:
        with open(_RISK_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_risk_state(state: dict) -> None:
    _ensure_dir()
    with _lock:
        tmp = _RISK_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, _RISK_FILE)


def save_trades(trades: List[dict]) -> None:
    _ensure_dir()
    with _lock:
        tmp = _TRADES_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(trades, fh, indent=2)
        os.replace(tmp, _TRADES_FILE)
