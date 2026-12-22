"""Broker abstraction so the engine code is identical for paper and live."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol


@dataclass
class OrderResult:
    ok: bool
    order_id: str = ""
    avg_price: float = 0.0
    message: str = ""


@dataclass
class OrderStatus:
    status: str = "UNKNOWN"          # COMPLETE | OPEN | TRIGGER PENDING | CANCELLED | REJECTED | UNKNOWN
    filled_quantity: int = 0
    average_price: float = 0.0
    message: str = ""

    @property
    def is_complete(self) -> bool:
        return self.status.upper() == "COMPLETE"

    @property
    def is_dead(self) -> bool:
        return self.status.upper() in ("CANCELLED", "REJECTED")


class Broker(Protocol):
    """Minimal interface the engine needs."""

    name: str
    supports_native_exits: bool   # True -> engine rests SL/target on the exchange

    def place_order(
        self,
        *,
        exchange: str,
        tradingsymbol: str,
        transaction_type: str,   # "BUY" | "SELL"
        quantity: int,
        product: str,            # MIS | CNC | NRML
        order_type: str,         # MARKET | LIMIT
        price: Optional[float] = None,
        last_price: float = 0.0,
        tag: str = "",
    ) -> OrderResult:
        ...

    def place_stoploss(
        self, *, exchange: str, tradingsymbol: str, transaction_type: str,
        quantity: int, product: str, trigger_price: float, tag: str = "",
    ) -> OrderResult:
        ...

    def place_target(
        self, *, exchange: str, tradingsymbol: str, transaction_type: str,
        quantity: int, product: str, price: float, tag: str = "",
    ) -> OrderResult:
        ...

    def cancel_order(self, order_id: str) -> tuple[bool, str]:
        ...

    def order_status(self, order_id: str) -> OrderStatus:
        ...
