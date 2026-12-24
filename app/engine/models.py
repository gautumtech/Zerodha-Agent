"""Data models for trade setups and their runtime state.

A *Setup* is one rule the user defines:  "on <instrument>, when price crosses
<entry>, go <LONG/SHORT> <qty>, with stop-loss <sl> and target <tgt>."

The engine watches live price and moves a setup through its lifecycle:
    PENDING  -> (entry condition met)  -> ENTERED  -> (SL or target hit) -> CLOSED
A setup can also be CANCELLED (by user / kill-switch) or flagged ERROR.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Optional


class Direction(str, Enum):
    LONG = "LONG"     # buy to enter, sell to exit
    SHORT = "SHORT"   # sell to enter, buy to exit


class EntryCondition(str, Enum):
    # Trigger entry when last traded price crosses the entry level.
    ABOVE = "ABOVE"   # enter when LTP >= entry_price  (breakout buy / resistance)
    BELOW = "BELOW"   # enter when LTP <= entry_price  (dip buy / breakdown)
    ANY = "ANY"       # enter as soon as allowed (at entry_time if set, else at once)


class Status(str, Enum):
    PENDING = "PENDING"       # waiting for entry condition
    ENTERED = "ENTERED"       # position is open, watching SL/target
    CLOSED = "CLOSED"         # position exited
    CANCELLED = "CANCELLED"   # removed before entry
    ERROR = "ERROR"           # something went wrong (see message)


# Valid Zerodha exchange / product combinations (for basic validation + UI hints)
EXCHANGES = ["NSE", "BSE", "NFO", "MCX", "CDS", "BFO"]
PRODUCTS = ["MIS", "CNC", "NRML"]          # MIS=intraday, CNC=delivery, NRML=carry-forward
ORDER_TYPES = ["MARKET", "LIMIT"]


def _valid_hhmm(t: str) -> bool:
    try:
        h, m = (int(x) for x in t.split(":")[:2])
        return 0 <= h < 24 and 0 <= m < 60
    except (ValueError, AttributeError):
        return False


@dataclass
class Setup:
    # ---- user-defined fields ----
    name: str = "Untitled setup"
    exchange: str = "NSE"
    tradingsymbol: str = ""               # e.g. "INFY", "NIFTY24DECFUT", "CRUDEOIL24DECFUT"
    direction: str = Direction.LONG.value
    entry_condition: str = EntryCondition.ABOVE.value
    entry_price: float = 0.0
    quantity: int = 0
    multiplier: float = 1.0               # rupees per 1-point move per unit (CDS/MCX: per lot)
    product: str = "MIS"
    order_type: str = "MARKET"
    stoploss: float = 0.0                 # absolute price
    target: float = 0.0                   # absolute price
    trailing_sl_points: float = 0.0       # 0 = disabled; else trail SL by this many points
    # time and rupee rules (all optional; "" / 0 = off)
    entry_time: str = ""                  # HH:MM IST: don't enter before this
    square_off_time: str = ""             # HH:MM IST: close the position at/after this
    target_profit: float = 0.0            # Rs: close when P&L reaches +this
    max_loss: float = 0.0                 # Rs: close when P&L reaches -this
    source: str = ""                      # "watchlist" when created from the watchlist
    entered_on: str = ""                  # IST date the position was opened (carry-over square-off)
    opened_mode: str = ""                 # "paper" | "live": where the position really is
    enabled: bool = True

    # ---- identity / runtime state ----
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    instrument_token: Optional[int] = None
    status: str = Status.PENDING.value
    avg_entry_price: float = 0.0
    exit_price: float = 0.0
    last_price: float = 0.0
    pnl: float = 0.0
    exit_reason: str = ""                 # "TARGET" | "STOPLOSS" | "MANUAL" | "KILL" | ...
    entry_order_id: str = ""
    exit_order_id: str = ""
    sl_order_id: str = ""        # native stop-loss resting on the exchange (live)
    target_order_id: str = ""    # native target resting on the exchange (live)
    native_exits: bool = False   # True when SL/target live on the exchange for this setup
    message: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    # ---- helpers ----
    @property
    def units(self) -> float:
        """Quantity in rupee terms: P&L = price move x units (CDS/MCX: lots x multiplier)."""
        return self.quantity * float(self.multiplier or 1.0)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Setup":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def validate(self) -> Optional[str]:
        """Return an error string if the setup is invalid, else None."""
        if not self.tradingsymbol:
            return "Trading symbol is required."
        if self.exchange not in EXCHANGES:
            return f"Exchange must be one of {EXCHANGES}."
        if self.product not in PRODUCTS:
            return f"Product must be one of {PRODUCTS}."
        if self.order_type not in ORDER_TYPES:
            return f"Order type must be one of {ORDER_TYPES}."
        if self.direction not in (Direction.LONG.value, Direction.SHORT.value):
            return "Direction must be LONG or SHORT."
        if self.quantity <= 0:
            return "Quantity must be greater than 0."
        if self.entry_condition not in [c.value for c in EntryCondition]:
            return "Choose when to enter."
        if self.entry_condition != EntryCondition.ANY.value and self.entry_price <= 0:
            return "Enter the price that should trigger the entry."
        for label, t in (("Entry time", self.entry_time), ("Square-off time", self.square_off_time)):
            if t and not _valid_hhmm(t):
                return f"{label} must be a time like 09:30."
        if self.entry_time and self.square_off_time and self.square_off_time <= self.entry_time:
            return "Square-off time must be after the entry time."
        if self.target_profit < 0 or self.max_loss < 0:
            return "Profit and loss limits are amounts in rupees, so they can't be negative."
        if not (self.stoploss > 0 or self.target > 0 or self.target_profit > 0
                or self.max_loss > 0 or self.square_off_time):
            return ("Set at least one way to exit: a stop loss, a take profit, a target or "
                    "stop-loss price, or a square-off time.")

        # Sanity: price levels must be on the correct side of a known entry price.
        ref = self.entry_price if self.entry_condition != EntryCondition.ANY.value else 0
        if ref > 0:
            if self.direction == Direction.LONG.value:
                if self.stoploss and self.stoploss >= ref:
                    return "For a buy, the stop-loss price must be below the entry price."
                if self.target and self.target <= ref:
                    return "For a buy, the target price must be above the entry price."
            else:  # SHORT
                if self.stoploss and self.stoploss <= ref:
                    return "For a sell, the stop-loss price must be above the entry price."
                if self.target and self.target >= ref:
                    return "For a sell, the target price must be below the entry price."
        return None

    def touch(self) -> None:
        self.updated_at = time.time()
