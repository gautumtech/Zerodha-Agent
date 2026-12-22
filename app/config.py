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
    # --- hosting (Railway etc.) ---
    data_dir: str = ""                   # where setups/strategies/trades/token are stored
    dashboard_user: str = "admin"
    dashboard_password: str = ""         # required when hosted; empty = no login (local only)
    hosted: bool = False                 # True on Railway (or HOSTED=1)

    @property
    def is_live(self) -> bool:
        return self.trading_mode.lower() == "live"

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.access_token)


def load_settings() -> Settings:
    # Railway (and most PaaS) inject PORT and expect us to listen on 0.0.0.0.
    hosted = bool(os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_PROJECT_ID")
                  or _get("HOSTED") in ("1", "true", "yes"))
    port_env = _get("PORT")
    default_data = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data"))
    return Settings(
        api_key=_get("KITE_API_KEY"),
        api_secret=_get("KITE_API_SECRET"),
        access_token=_get("KITE_ACCESS_TOKEN"),
        trading_mode=_get("TRADING_MODE", "paper").lower() or "paper",
        daily_max_loss=_get_float("DAILY_MAX_LOSS", 5000.0),
        max_open_positions=_get_int("MAX_OPEN_POSITIONS", 5),
        max_order_value=_get_float("MAX_ORDER_VALUE", 50000.0),
        dashboard_host=("0.0.0.0" if (hosted or port_env)
                        else (_get("DASHBOARD_HOST", "127.0.0.1") or "127.0.0.1")),
        dashboard_port=int(port_env) if port_env.isdigit() else _get_int("DASHBOARD_PORT", 8000),
        data_dir=_get("DATA_DIR") or default_data,
        dashboard_user=_get("DASHBOARD_USER", "admin") or "admin",
        dashboard_password=_get("DASHBOARD_PASSWORD"),
        hosted=hosted,
    )


def token_file(settings: "Settings") -> str:
    return os.path.join(settings.data_dir, "kite_token.json")


def _apply_saved_token(settings: "Settings") -> None:
    """Prefer the token saved by the daily login flow (written to DATA_DIR),
    since it is newer than any KITE_ACCESS_TOKEN env value. On hosted setups
    this is the only way the daily token reaches the app."""
    import json
    try:
        with open(token_file(settings), "r", encoding="utf-8") as fh:
            tok = (json.load(fh).get("access_token") or "").strip()
        if tok:
            settings.access_token = tok
    except (OSError, ValueError):
        pass


SETTINGS = load_settings()
_apply_saved_token(SETTINGS)
