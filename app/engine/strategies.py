"""Multi-leg options strategies (e.g. calendar straddle).

Unlike a single-leg Setup, a Strategy holds several legs that are entered and
exited together as one basket, and is managed on the *combined* net P&L rather
than one price crossing a level.

Lifecycle (mirrors Setup):
    PENDING -> (user starts / auto) -> ENTERED -> (exit rule hit) -> CLOSED
    plus CANCELLED / ERROR.

Exit rules (any that are set, whichever triggers first):
  * target_profit : close the whole basket once net P&L >= this many rupees
  * max_loss      : close once net P&L <= -max_loss rupees
  * square_off_date: close on/after this date (YYYY-MM-DD) e.g. near expiry

Combined P&L and exits are managed in software (the engine watches each leg's
LTP). Per-leg native exchange SL doesn't map to a basket's net P&L, so baskets
are watched in-app in both paper and live mode.
"""
from __future__ import annotations

import datetime as _dt
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import List, Optional


class LegAction(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class StrategyStatus(str, Enum):
    PENDING = "PENDING"
    ENTERED = "ENTERED"
    CLOSED = "CLOSED"
    CANCELLED = "CANCELLED"
    ERROR = "ERROR"


STRATEGY_KINDS = ["calendar_straddle", "short_straddle", "stock_basket", "custom"]


@dataclass
class Leg:
    tradingsymbol: str = ""
    exchange: str = "NFO"
    action: str = LegAction.BUY.value      # BUY | SELL
    lots: int = 1
    lot_size: int = 1                       # contract multiplier (e.g. NIFTY=75)
    product: str = "NRML"
    role: str = ""                          # human label, e.g. "near call (sell)"
    # runtime
    instrument_token: Optional[int] = None
    entry_price: float = 0.0
    last_price: float = 0.0
    exit_price: float = 0.0
    multiplier: float = 1.0       # rupees per 1-point move per unit of quantity (CDS/MCX: per lot)
    exit_filled: int = 0          # quantity already closed (a partial square-off is resumed, never repeated)
    exit_value: float = 0.0       # sum of qty x price of those closing fills
    entry_order_id: str = ""
    exit_order_id: str = ""

    @property
    def quantity(self) -> int:
        """Order quantity as Kite expects it (units on NSE/BSE, lots on CDS/MCX)."""
        return int(self.lots) * int(self.lot_size)

    @property
    def units(self) -> float:
        """Quantity in rupee terms: P&L = price move x units."""
        return self.quantity * float(self.multiplier or 1.0)

    def leg_pnl(self, price: Optional[float] = None) -> float:
        # A leg with an exit price is closed: its P&L is fixed at the exit,
        # not at the live price that keeps moving afterwards.
        if price is None:
            px = self.exit_price if self.exit_price > 0 else self.last_price
        else:
            px = price
        if self.entry_price <= 0 or px <= 0:
            return 0.0
        if self.action == LegAction.BUY.value:
            return (px - self.entry_price) * self.units
        return (self.entry_price - px) * self.units

    def to_dict(self) -> dict:
        d = asdict(self)
        d["quantity"] = self.quantity
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "Leg":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class Strategy:
    name: str = "Untitled strategy"
    kind: str = "calendar_straddle"
    underlying: str = "NIFTY"
    order_type: str = "MARKET"              # MARKET | LIMIT (limit uses each leg price)
    legs: List[Leg] = field(default_factory=list)

    # exit rules (0 / "" = disabled)
    target_profit: float = 0.0
    max_loss: float = 0.0
    square_off_date: str = ""               # YYYY-MM-DD (close on/after this date)
    enabled: bool = True

    # time schedule (IST, "HH:MM"; "" = disabled)
    entry_time: str = ""                    # enter only at/after this time of day
    square_off_time: str = ""
    opened_mode: str = ""         # "paper" | "live": where the legs really are
    entered_on: str = ""          # IST date the basket was entered (carry-over square-off)               # force-close at/after this time of day

    # identity / runtime
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    status: str = StrategyStatus.PENDING.value
    pnl: float = 0.0
    entry_cost: float = 0.0                 # net debit(+)/credit(-) at entry
    exit_reason: str = ""
    message: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    # ---- helpers ----
    def to_dict(self) -> dict:
        d = asdict(self)
        d["legs"] = [l.to_dict() for l in self.legs]
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "Strategy":
        legs = [Leg.from_dict(l) for l in data.get("legs", [])]
        known = {k: v for k, v in data.items()
                 if k in cls.__dataclass_fields__ and k != "legs"}
        return cls(legs=legs, **known)

    def touch(self) -> None:
        self.updated_at = time.time()

    def recompute_pnl(self) -> float:
        self.pnl = round(sum(l.leg_pnl() for l in self.legs), 2)
        return self.pnl

    def compute_entry_cost(self) -> float:
        cost = 0.0
        for l in self.legs:
            if l.action == LegAction.BUY.value:
                cost += l.entry_price * l.units
            else:
                cost -= l.entry_price * l.units
        self.entry_cost = round(cost, 2)
        return self.entry_cost

    def should_exit(self) -> Optional[str]:
        """Return an exit reason if a rule is met, else None."""
        if self.target_profit and self.pnl >= self.target_profit:
            return "TARGET"
        if self.max_loss and self.pnl <= -abs(self.max_loss):
            return "MAXLOSS"
        # Date-based square-off is only a fallback. When a square_off_time is
        # set, the engine's intraday time-gate owns the square-off, so we must
        # NOT fire here (otherwise a square_off_date of "today" would exit the
        # basket the instant it enters, ignoring the chosen time).
        if self.square_off_date and not self.square_off_time:
            try:
                d = _dt.date.fromisoformat(self.square_off_date)
                if _dt.date.today() >= d:
                    return "SQUAREOFF"
            except ValueError:
                pass
        return None

    def validate(self) -> Optional[str]:
        if not self.legs:
            return "A strategy needs at least one leg."
        if len(self.legs) < 4 and self.kind == "calendar_straddle":
            return "A calendar straddle needs four legs."
        if len(self.legs) != 2 and self.kind == "short_straddle":
            return "A short straddle needs two legs (CE + PE)."
        if self.kind == "stock_basket":
            syms = [(l.exchange, l.tradingsymbol) for l in self.legs]
            if len(set(syms)) != len(syms):
                return "Each stock can appear only once in a basket."
            if len(self.legs) > 20:
                return "A basket can hold at most 20 stocks."
        for i, l in enumerate(self.legs, 1):
            if not l.tradingsymbol:
                return f"Leg {i}: trading symbol is required."
            if l.action not in (LegAction.BUY.value, LegAction.SELL.value):
                return f"Leg {i}: action must be BUY or SELL."
            if l.lots <= 0 or l.lot_size <= 0:
                return f"Leg {i}: lots and lot size must be greater than 0."
        return None


# --------------------------------------------------------------------------- #
#  Builders
# --------------------------------------------------------------------------- #
def build_calendar_straddle(params: dict) -> Strategy:
    """Build a long calendar straddle from four user-supplied option symbols.

    A long calendar straddle at one ATM strike:
        SELL near-expiry CALL, SELL near-expiry PUT   (collect faster decay)
        BUY  far-expiry  CALL, BUY  far-expiry  PUT   (slower decay, long vega)

    The user provides the exact tradingsymbols for each leg (they already know
    their strike and expiries); this avoids brittle symbol construction.
    """
    exchange = params.get("exchange", "NFO")
    lots = int(params.get("lots", 1))
    lot_size = int(params.get("lot_size", 1))
    product = params.get("product", "NRML")

    def leg(symbol_key: str, action: str, role: str) -> Leg:
        return Leg(
            tradingsymbol=str(params.get(symbol_key, "")).upper().strip(),
            exchange=exchange, action=action, lots=lots, lot_size=lot_size,
            product=product, role=role,
        )

    legs = [
        leg("near_call", LegAction.SELL.value, "near call (sell)"),
        leg("near_put", LegAction.SELL.value, "near put (sell)"),
        leg("far_call", LegAction.BUY.value, "far call (buy)"),
        leg("far_put", LegAction.BUY.value, "far put (buy)"),
    ]
    return Strategy(
        name=params.get("name") or f"{params.get('underlying', 'NIFTY')} calendar straddle",
        kind="calendar_straddle",
        underlying=params.get("underlying", "NIFTY"),
        order_type=params.get("order_type", "MARKET"),
        legs=legs,
        target_profit=float(params.get("target_profit", 0) or 0),
        max_loss=float(params.get("max_loss", 0) or 0),
        square_off_date=params.get("square_off_date", "") or "",
        entry_time=(params.get("entry_time", "") or "").strip(),
        square_off_time=(params.get("square_off_time", "") or "").strip(),
    )


def build_short_straddle(params: dict) -> Strategy:
    """Build a short straddle: SELL CALL + SELL PUT, same strike, same expiry.

    Collects both premiums; profits if the underlying stays near the strike
    and volatility falls. Risk is unlimited on a big move either way, so a
    max-loss and/or square-off time is strongly recommended.
    Uses the form's near_call / near_put symbols.
    """
    exchange = params.get("exchange", "NFO")
    lots = int(params.get("lots", 1))
    lot_size = int(params.get("lot_size", 1))
    product = params.get("product", "NRML")

    def leg(symbol_key: str, role: str) -> Leg:
        return Leg(
            tradingsymbol=str(params.get(symbol_key, "")).upper().strip(),
            exchange=exchange, action=LegAction.SELL.value, lots=lots,
            lot_size=lot_size, product=product, role=role,
        )

    return Strategy(
        name=params.get("name") or f"{params.get('underlying', 'NIFTY')} short straddle",
        kind="short_straddle",
        underlying=params.get("underlying", "NIFTY"),
        order_type=params.get("order_type", "MARKET"),
        legs=[leg("near_call", "call (sell)"), leg("near_put", "put (sell)")],
        target_profit=float(params.get("target_profit", 0) or 0),
        max_loss=float(params.get("max_loss", 0) or 0),
        square_off_date=params.get("square_off_date", "") or "",
        entry_time=(params.get("entry_time", "") or "").strip(),
        square_off_time=(params.get("square_off_time", "") or "").strip(),
    )


def build_stock_basket(params: dict) -> Strategy:
    """A basket of stocks traded together as one strategy.

    params["stocks"] = [{"exchange", "symbol", "side": "BUY"|"SELL", "qty"}].
    Every stock has its own side and quantity; the basket shares one product
    (MIS intraday / CNC delivery) and one set of rules: entry time, square-off
    time, and take-profit / stop-loss on the COMBINED P&L of all its stocks.
    """
    product = params.get("product", "MIS")
    legs = []
    for st in params.get("stocks") or []:
        sym = str(st.get("symbol", "")).upper().strip()
        if not sym:
            continue
        side = LegAction.SELL.value if str(st.get("side", "BUY")).upper() == "SELL" else LegAction.BUY.value
        try:
            qty = int(float(st.get("qty") or 0))
        except (TypeError, ValueError):
            qty = 0
        legs.append(Leg(tradingsymbol=sym, exchange=str(st.get("exchange", "NSE")).upper(),
                        action=side, lots=qty, lot_size=1, product=product,
                        role=f"{sym} ({'buy' if side == LegAction.BUY.value else 'sell'})"))
    return Strategy(
        name=(params.get("name") or "").strip() or f"Basket of {len(legs)} stocks",
        kind="stock_basket",
        underlying=", ".join(l.tradingsymbol for l in legs[:4]) + ("…" if len(legs) > 4 else ""),
        order_type="MARKET",
        legs=legs,
        target_profit=float(params.get("target_profit", 0) or 0),
        max_loss=float(params.get("max_loss", 0) or 0),
        square_off_date=params.get("square_off_date", "") or "",
        entry_time=(params.get("entry_time", "") or "").strip(),
        square_off_time=(params.get("square_off_time", "") or "").strip(),
    )
