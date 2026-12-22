"""Central configuration loaded from environment / .env file."""
from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _get(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _get_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _get_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


@dataclass
class Settings:
    api_key: str = ""
    api_secret: str = ""
    access_token: str = ""
    trading_mode: str = "paper"          # "paper" | "live"
    daily_max_loss: float = 5000.0
    max_open_positions: int = 5
    max_order_value: float = 50000.0     # reject live orders above this (price*qty); 0 = disabled
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8000

    @property
    def is_live(self) -> bool:
        return self.trading_mode.lower() == "live"

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.access_token)


def load_settings() -> Settings:
    return Settings(
        api_key=_get("KITE_API_KEY"),
        api_secret=_get("KITE_API_SECRET"),
        access_token=_get("KITE_ACCESS_TOKEN"),
        trading_mode=_get("TRADING_MODE", "paper").lower() or "paper",
        daily_max_loss=_get_float("DAILY_MAX_LOSS", 5000.0),
        max_open_positions=_get_int("MAX_OPEN_POSITIONS", 5),
        max_order_value=_get_float("MAX_ORDER_VALUE", 50000.0),
        dashboard_host=_get("DASHBOARD_HOST", "127.0.0.1") or "127.0.0.1",
        dashboard_port=_get_int("DASHBOARD_PORT", 8000),
    )


SETTINGS = load_settings()
