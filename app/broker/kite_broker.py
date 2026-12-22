"""Live broker backed by Zerodha Kite Connect.

Sends REAL orders with REAL money. Only used when TRADING_MODE=live and valid
credentials are present. The engine treats it exactly like the paper broker.

Native exits: on entry the engine asks this broker to rest a stop-loss (SL-M)
and a target (LIMIT) order on the exchange, so your stop survives even if the
agent process dies. A fat-finger cap rejects orders above max_order_value.
"""
from __future__ import annotations

import logging
from typing import Optional

from .base import OrderResult, OrderStatus

log = logging.getLogger("kite_broker")


class KiteBroker:
    name = "live"
    supports_native_exits = True

    def __init__(self, kite, max_order_value: float = 0.0):
        # `kite` is an authenticated kiteconnect.KiteConnect instance.
        self.kite = kite
        self.max_order_value = max_order_value

    # ------------------------------------------------------------------ #
    #  guards
    # ------------------------------------------------------------------ #
    def _value_ok(self, price: float, quantity: int) -> Optional[str]:
        if self.max_order_value and price and quantity:
            value = abs(price) * abs(quantity)
            if value > self.max_order_value:
                return (f"Order value Rs.{value:,.0f} exceeds MAX_ORDER_VALUE "
                        f"Rs.{self.max_order_value:,.0f}. Rejected.")
        return None

    # ------------------------------------------------------------------ #
    #  entry / market / limit orders
    # ------------------------------------------------------------------ #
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
        guard_price = price if (order_type == "LIMIT" and price) else last_price
        err = self._value_ok(guard_price or 0.0, quantity)
        if err:
            log.warning("order rejected by value cap: %s", err)
            return OrderResult(ok=False, message=err)
        try:
            kwargs = dict(
                variety=self.kite.VARIETY_REGULAR,
                exchange=exchange,
                tradingsymbol=tradingsymbol,
                transaction_type=transaction_type,
                quantity=int(quantity),
                product=product,
                order_type=order_type,
                tag=(tag or "zagent")[:20],
            )
            if order_type == "LIMIT" and price:
                kwargs["price"] = float(price)
            order_id = self.kite.place_order(**kwargs)
            log.info("LIVE order id=%s %s %s %s x%s", order_id, transaction_type,
                     tradingsymbol, order_type, quantity)
            return OrderResult(ok=True, order_id=str(order_id),
                               avg_price=float(last_price or price or 0.0),
                               message="order submitted")
        except Exception as exc:  # noqa: BLE001
            log.exception("LIVE order failed")
            return OrderResult(ok=False, message=str(exc))

    # ------------------------------------------------------------------ #
    #  native exits: SL-M stop + LIMIT target (resting on the exchange)
    # ------------------------------------------------------------------ #
    def place_stoploss(
        self, *, exchange: str, tradingsymbol: str, transaction_type: str,
        quantity: int, product: str, trigger_price: float, tag: str = "",
    ) -> OrderResult:
        try:
            order_id = self.kite.place_order(
                variety=self.kite.VARIETY_REGULAR,
                exchange=exchange,
                tradingsymbol=tradingsymbol,
                transaction_type=transaction_type,
                quantity=int(quantity),
                product=product,
                order_type="SL-M",                 # stop-loss market
                trigger_price=float(trigger_price),
                tag=(tag or "zagent-sl")[:20],
            )
            log.info("LIVE stop-loss id=%s trigger=%s %s x%s", order_id,
                     trigger_price, tradingsymbol, quantity)
            return OrderResult(ok=True, order_id=str(order_id), message="SL resting")
        except Exception as exc:  # noqa: BLE001
            log.exception("stop-loss placement failed")
            return OrderResult(ok=False, message=str(exc))

    def place_target(
        self, *, exchange: str, tradingsymbol: str, transaction_type: str,
        quantity: int, product: str, price: float, tag: str = "",
    ) -> OrderResult:
        try:
            order_id = self.kite.place_order(
                variety=self.kite.VARIETY_REGULAR,
                exchange=exchange,
                tradingsymbol=tradingsymbol,
                transaction_type=transaction_type,
                quantity=int(quantity),
                product=product,
                order_type="LIMIT",
                price=float(price),
                tag=(tag or "zagent-tgt")[:20],
            )
            log.info("LIVE target id=%s limit=%s %s x%s", order_id, price,
                     tradingsymbol, quantity)
            return OrderResult(ok=True, order_id=str(order_id), message="target resting")
        except Exception as exc:  # noqa: BLE001
            log.exception("target placement failed")
            return OrderResult(ok=False, message=str(exc))

    def cancel_order(self, order_id: str) -> tuple[bool, str]:
        try:
            self.kite.cancel_order(variety=self.kite.VARIETY_REGULAR, order_id=order_id)
            return True, "cancelled"
        except Exception as exc:  # noqa: BLE001
            log.warning("cancel failed for %s: %s", order_id, exc)
            return False, str(exc)

    def order_status(self, order_id: str) -> OrderStatus:
        try:
            history = self.kite.order_history(order_id)
            if not history:
                return OrderStatus(status="UNKNOWN")
            last = history[-1]
            return OrderStatus(
                status=str(last.get("status", "UNKNOWN")).upper(),
                filled_quantity=int(last.get("filled_quantity", 0) or 0),
                average_price=float(last.get("average_price", 0.0) or 0.0),
                message=str(last.get("status_message") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("order_status failed for %s: %s", order_id, exc)
            return OrderStatus(status="UNKNOWN", message=str(exc))
