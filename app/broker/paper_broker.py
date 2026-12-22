"""Simulated broker: fills orders instantly at the current/last price.

Used in paper-trading mode. No real money, no API key required. This lets you
validate your setups and the whole pipeline before going live.
"""
from __future__ import annotations

import uuid
from typing import Optional

from .base import OrderResult, OrderStatus


class PaperBroker:
    name = "paper"
    # Paper mode uses the engine's software SL/target (works offline, fully testable).
    supports_native_exits = False

    def __init__(self) -> None:
        # order_id -> (quantity, fill price), so order_status can report the
        # fill exactly like the exchange does in live mode.
        self._fills: dict = {}

    def place_order(
        self,
        *,
        exchange: str,
        tradingsymbol: str,
        transaction_type: str,
        quantity: int,
        product: str,
        order_type: str,
        price: Optional[float] = None,
        last_price: float = 0.0,
        tag: str = "",
    ) -> OrderResult:
        # MARKET fills at last price; LIMIT fills at the limit price (optimistic).
        if order_type == "LIMIT" and price:
            fill = float(price)
        else:
            fill = float(last_price or price or 0.0)

        if fill <= 0:
            return OrderResult(ok=False, message="No price available to simulate fill.")

        order_id = "PAPER-" + uuid.uuid4().hex[:10]
        self._fills[order_id] = (int(quantity), fill)
        return OrderResult(ok=True, order_id=order_id, avg_price=fill, message="simulated fill")

    # The methods below exist only to satisfy the Broker interface. In paper
    # mode the engine manages SL/target in software and never calls these.
    def place_stoploss(self, **kwargs) -> OrderResult:
        return OrderResult(ok=True, order_id="PAPER-SL-" + uuid.uuid4().hex[:8])

    def place_target(self, **kwargs) -> OrderResult:
        return OrderResult(ok=True, order_id="PAPER-TGT-" + uuid.uuid4().hex[:8])

    def cancel_order(self, order_id: str) -> tuple[bool, str]:
        return True, "paper cancel"

    def order_status(self, order_id: str) -> OrderStatus:
        if order_id in self._fills:     # paper market/limit orders fill instantly
            qty, px = self._fills[order_id]
            return OrderStatus(status="COMPLETE", filled_quantity=qty, average_price=px)
        return OrderStatus(status="OPEN")   # resting SL/target placeholders
