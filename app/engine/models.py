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
        if self.entry_price <= 0:
            return "Entry price must be greater than 0."
        if self.stoploss <= 0 or self.target <= 0:
            return "Stop-loss and target prices are required."

        # Sanity: SL and target must be on the correct sides for the direction.
        if self.direction == Direction.LONG.value:
            if self.stoploss >= self.entry_price:
                return "For a LONG trade, stop-loss must be BELOW entry price."
            if self.target <= self.entry_price:
                return "For a LONG trade, target must be ABOVE entry price."
        else:  # SHORT
            if self.stoploss <= self.entry_price:
                return "For a SHORT trade, stop-loss must be ABOVE entry price."
            if self.target >= self.entry_price:
                return "For a SHORT trade, target must be BELOW entry price."
        return None

    def touch(self) -> None:
        self.updated_at = time.time()
