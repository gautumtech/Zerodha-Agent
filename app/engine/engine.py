"""The trading engine.

Responsibilities:
  * hold the list of user setups
  * on every price tick, move each setup through its lifecycle
      PENDING -> ENTERED -> CLOSED   (plus CANCELLED / ERROR)
  * enforce risk controls: global kill-switch, daily max loss, max open positions
  * compute live P&L

Entry / stop-loss / target are managed in software (the engine watches the LTP
and acts). This is simple and works identically for paper and live, but note:
if the agent process dies while a live position is open, the software stop-loss
is NOT protecting you. See README "Software vs native stop-loss".
"""
from __future__ import annotations

import datetime as _dt
import logging
import queue
import threading
import time
from collections import deque
from typing import Deque, Dict, List, Optional

from ..broker.base import Broker, OrderResult
from ..market import hours
from ..market.instruments import InstrumentResolver
from ..store import storage
from . import charges as charges_mod
from .models import Direction, EntryCondition, Setup, Status
from .strategies import LegAction, Strategy, StrategyStatus

log = logging.getLogger("engine")

# Persisted on a strategy while its orders are in flight (see restart check).
PLACING_ENTRY = "Placing entry orders"
PLACING_EXIT = "Placing exit orders"
FILL_TIMEOUT = 10.0          # seconds to wait for the exchange to fill an order
LIVE_LIMIT_BUFFER = 0.03     # live: limit 3% through the LTP, fills like a market order


class TradingEngine:
    def __init__(
        self,
        broker: Broker,
        resolver: InstrumentResolver,
        ticker,
        *,
        daily_max_loss: float,
        max_open_positions: int,
        mode: str,
    ):
        self.broker = broker
        self.resolver = resolver
        self.ticker = ticker
        self.daily_max_loss = daily_max_loss
        self.max_open_positions = max_open_positions
        self.mode = mode

        self._lock = threading.RLock()
        self._setups: Dict[str, Setup] = {}
        self._by_token: Dict[int, List[str]] = {}   # token -> [setup_id,...]
        self._prices: Dict[int, float] = {}

        # multi-leg option strategies (e.g. calendar straddle)
        self._strategies: Dict[str, Strategy] = {}
        self._strat_by_token: Dict[int, List[tuple[str, int]]] = {}  # token -> [(strat_id, leg_idx)]

        # charting history
        self._price_hist: Dict[int, Deque[tuple]] = {}            # token -> deque[(ts, price)]
        self._marks: Dict[str, List[dict]] = {}                   # id -> [{ts, price, kind, reason}]
        self._equity: Deque[dict] = deque(maxlen=1800)            # [{ts, realised, open, total}]
        self._strat_pnl_hist: Dict[str, Deque[tuple]] = {}        # strat_id -> deque[(ts, pnl)]
        self._strat_leg_hist: Dict[str, Deque[tuple]] = {}        # strat_id -> deque[(ts, [leg_pnl,...])]
        self._hist_max = 1800                                     # ~30 min at 1s per token
        self._candle_interval = 5                                 # seconds per OHLC candle

        # risk / control state
        self.running = False          # is the engine acting on ticks?
        self.killed = False           # hard stop for the day
        self.enforce_market_hours = True   # only act during real session hours (IST)
        self.live_instruments = False      # using the real contract master?
        self.live_prices = False           # using real quotes/ticks? (else simulated)
        # Zerodha cancels every login at ~06:00 IST. While the saved login is
        # dead no new trade is entered (exits still run).
        self.kite_login_expired = False
        self._paper_broker = None             # closes paper-opened trades when the agent is live
        self._batch_depth = 0                 # >0 while a tick batch is being applied
        self._dirty_strats: set = set()       # strategies to re-check at the batch end
        self.realised_pnl = 0.0
        self.events: List[dict] = []  # recent activity log for the dashboard
        self.trades: List[dict] = storage.load_trades()  # closed-trade ledger (newest first)

        # Restore today's risk state, so a restart, redeploy or Kite reconnect
        # can't reset the daily loss counter or lift a tripped kill-switch.
        rs = storage.load_risk_state()
        if rs.get("date") == self._ist_date():
            self.realised_pnl = float(rs.get("realised_pnl") or 0.0)
            self.killed = bool(rs.get("killed"))

        # Does the broker rest SL/target on the exchange? (live Kite = yes)
        self.native_exits = bool(getattr(broker, "supports_native_exits", False))

        # load persisted setups
        for s in storage.load_setups():
            self._register(s)
        # load persisted strategies
        for st in storage.load_strategies():
            self._register_strategy(st)

        # Background reconciler: watches native exit orders on the exchange and
        # applies fills / OCO-cancels the sibling. Only runs in native mode.
        self._recon_stop = threading.Event()
        if self.native_exits:
            t = threading.Thread(target=self._reconcile_loop, daemon=True)
            t.start()

        # Equity-curve sampler (records total P&L over time for the chart).
        self._sampler_stop = threading.Event()
        threading.Thread(target=self._equity_loop, daemon=True).start()

        # Time rules run on a 1-second timer, not only when a price ticks: a
        # flat or thinly traded contract can go minutes without a tick.
        self._last_tick: Dict[int, float] = {}       # token -> time of its last price tick
        threading.Thread(target=self._schedule_loop, daemon=True).start()

        # Watchlist: stocks whose live price is tracked even without a trade.
        self._watch: Dict[tuple, int] = {}          # (exchange, symbol) -> instrument token
        self._watch_tokens: set = set()
        for w in storage.load_watchlist():
            tok = self.resolver.resolve(w["exchange"], w["symbol"])
            if tok is not None:
                self._watch[(w["exchange"].upper(), w["symbol"].upper())] = tok
                self._watch_tokens.add(tok)
        if self._watch_tokens:
            self.ticker.subscribe(list(self._watch_tokens))

        # Order worker: every entry/exit runs here, one job at a time, so the
        # engine never blocks while waiting for the exchange to confirm a fill,
        # and two jobs can never trade the same instrument at once.
        self._busy: set = set()                     # ids with an order job in flight
        self._jobs: "queue.Queue" = queue.Queue()
        threading.Thread(target=self._order_worker, daemon=True).start()

        # A restart while orders were being placed leaves the outcome unknown:
        # stop that basket and ask for a check in Kite instead of guessing.
        for st in self._strategies.values():
            if st.message.startswith(PLACING_ENTRY) and st.status == StrategyStatus.PENDING.value:
                st.status = StrategyStatus.ERROR.value
                st.message = ("The agent restarted while placing entry orders. Check your "
                              "positions in Kite before deleting or re-adding this strategy.")
                st.enabled = False
            elif st.message.startswith(PLACING_EXIT):
                st.message = ("The agent restarted during square-off. It will retry the legs "
                              "not yet closed. Check your positions in Kite.")
        self._persist_strategies()

    @staticmethod
    def _ist_date() -> str:
        return hours.now_ist().date().isoformat()

    def _persist_risk(self) -> None:
        try:
            storage.save_risk_state({"date": self._ist_date(),
                                     "realised_pnl": self.realised_pnl,
                                     "killed": self.killed})
        except Exception:  # noqa: BLE001
            log.exception("could not save risk state")

    def adopt_runtime_state(self, old: "TradingEngine", was_running: bool) -> None:
        """Carry the in-memory session over from the engine this one replaces
        (same-process Kite reconnect): running flag, activity log and chart
        history. Risk state is restored from disk in __init__ already."""
        with self._lock, old._lock:
            self.events = list(old.events)
            self._equity = old._equity
            self._marks = old._marks
            self._strat_pnl_hist = old._strat_pnl_hist
            self._strat_leg_hist = old._strat_leg_hist
            if old.live_instruments == self.live_instruments:   # same token space
                self._price_hist = old._price_hist
            if was_running and not self.killed:
                self.running = True
                self._log_event("START", "Engine kept running across Kite reconnect.")

    # ------------------------------------------------------------------ #
    #  order worker + fill confirmation
    # ------------------------------------------------------------------ #
    def _order_worker(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            try:
                job()
            except Exception:  # noqa: BLE001
                log.exception("order job failed")

    def _submit(self, owner_id: str, fn) -> None:
        """Queue an order job; while it runs the owner is skipped by on_tick."""
        self._busy.add(owner_id)

        def run() -> None:
            try:
                fn()
            finally:
                with self._lock:
                    self._busy.discard(owner_id)
        self._jobs.put(run)

    def wait_idle(self, timeout: float = 60.0) -> bool:
        end = time.time() + timeout
        while self._busy and time.time() < end:
            time.sleep(0.2)
        return not self._busy

    def _fill_order(self, *, exchange: str, tradingsymbol: str, txn: str, qty: int,
                    product: str, ltp: float, tag: str, broker=None) -> tuple:
        """Send an order and wait until the exchange says what happened.

        Returns (filled_qty, avg_price, message, order_id). A submitted order is
        NOT a filled order: the exchange can still reject it (margin, price
        band...), so we poll its status. Live orders are marketable limits a
        little through the LTP (rounded to the tick), so they fill at once but
        never at a freak price. Unfilled orders are cancelled after a timeout.
        """
        broker = broker or self.broker
        live = bool(getattr(broker, "supports_native_exits", False))
        if live and ltp > 0:
            tick = self.resolver.tick_size(exchange, tradingsymbol)
            raw = ltp * (1 + LIVE_LIMIT_BUFFER) if txn == "BUY" else ltp * (1 - LIVE_LIMIT_BUFFER)
            steps = (raw / tick)
            steps = int(steps) + (1 if txn == "BUY" and steps != int(steps) else 0)  # round away from fill
            price = round(max(tick, steps * tick), 4)
            res = broker.place_order(exchange=exchange, tradingsymbol=tradingsymbol,
                                     transaction_type=txn, quantity=qty, product=product,
                                     order_type="LIMIT", price=price, last_price=ltp, tag=tag)
        else:
            res = broker.place_order(exchange=exchange, tradingsymbol=tradingsymbol,
                                     transaction_type=txn, quantity=qty, product=product,
                                     order_type="MARKET", last_price=ltp, tag=tag)
        if not res.ok:
            return 0, 0.0, res.message or "order refused", ""
        end = time.time() + FILL_TIMEOUT
        status = None
        while time.time() < end:
            status = broker.order_status(res.order_id)
            if status.is_complete:
                return (status.filled_quantity or qty,
                        status.average_price or res.avg_price or ltp, "filled", res.order_id)
            if status.is_dead:
                return (status.filled_quantity, status.average_price,
                        status.message or status.status.lower(), res.order_id)
            time.sleep(0.4)
        broker.cancel_order(res.order_id)
        time.sleep(0.6)
        status = broker.order_status(res.order_id)
        return (status.filled_quantity, status.average_price,
                f"not filled within {int(FILL_TIMEOUT)} s, cancelled", res.order_id)

    def _margin_shortfall(self, orders: list) -> str:
        """Live only: '' if the account can fund these orders, else a plain
        reason. If Zerodha's margin service itself fails we don't block (the
        exchange still checks margin on every order), but we log it."""
        if not hasattr(self.broker, "basket_margin"):
            return ""                                   # paper mode: no real funds involved
        try:
            need = self.broker.basket_margin(orders)["required"]
            have = self.broker.available_margin(orders[0]["exchange"])
        except Exception as exc:  # noqa: BLE001
            self._log_event("WARN", f"Margin check unavailable ({exc}); sending orders anyway.")
            return ""
        if need > have:
            return (f"not enough margin: needs Rs.{need:,.0f}, available Rs.{have:,.0f} "
                    f"(short by Rs.{need - have:,.0f})")
        return ""

    def _exit_broker(self, obj):
        """Where to send the closing orders for a trade: to the account it was
        really opened in. A paper trade is closed on paper even if the agent is
        now live (a real order would open a NEW real position). A live trade
        can't be closed from paper mode: returns None, close it in Kite."""
        opened = getattr(obj, "opened_mode", "") or "paper"   # older records were all paper
        if opened == self.mode:
            return self.broker
        if opened == "paper":
            if self._paper_broker is None:
                from ..broker.paper_broker import PaperBroker
                self._paper_broker = PaperBroker()
            return self._paper_broker
        return None

    def _close_qty(self, *, exchange, tradingsymbol, txn, qty, product, ltp, tag, tries=2,
                   broker=None) -> tuple:
        """Fill `qty` in up to `tries` attempts (a partial fill is retried for
        the rest). Returns (filled_qty, avg_price, message, last_order_id)."""
        done, cost, msg, oid = 0, 0.0, "", ""
        for _ in range(tries):
            q, px, msg, oid = self._fill_order(exchange=exchange, tradingsymbol=tradingsymbol,
                                               txn=txn, qty=qty - done, product=product,
                                               ltp=ltp, tag=tag, broker=broker)
            if q > 0:
                cost += q * (px or ltp)
                done += q
            if done >= qty:
                break
        return done, (cost / done if done else 0.0), msg, oid

    def shutdown(self) -> None:
        """Stop this engine's threads and price feed so a fresh engine can
        replace it in the same process (used after the daily Kite login).
        State is already persisted on every change, so nothing is lost."""
        if not self.wait_idle(60):          # never abandon an order mid-flight
            log.warning("shutdown: order jobs still running after 60 s")
        self._jobs.put(None)
        with self._lock:
            self.running = False
            self._persist()
            self._persist_strategies()
        self._sampler_stop.set()
        self._recon_stop.set()
        try:
            self.ticker.stop()
        except Exception:  # noqa: BLE001
            log.exception("ticker stop failed during shutdown")

    # ------------------------------------------------------------------ #
    #  activity log
    # ------------------------------------------------------------------ #
    def _log_event(self, kind: str, msg: str, setup: Optional[Setup] = None) -> None:
        evt = {
            "ts": time.time(),
            "kind": kind,
            "msg": msg,
            "setup_id": setup.id if setup else "",
            "symbol": setup.tradingsymbol if setup else "",
        }
        self.events.insert(0, evt)
        del self.events[200:]
        log.info("[%s] %s", kind, msg)

    # ------------------------------------------------------------------ #
    #  closed-trade ledger (trade history)
    # ------------------------------------------------------------------ #
    def _entry_ts_of(self, owner_id: str) -> Optional[float]:
        for m in self._marks.get(owner_id, []):
            if m.get("kind") == "ENTRY":
                return m.get("ts")
        return None

    def _record_trade(self, rec: dict) -> None:
        """Append one completed trade to the ledger and persist it."""
        rec.setdefault("exit_time", round(time.time(), 1))
        rec["entry_time"] = self._entry_ts_of(rec.get("id", ""))
        self.trades.insert(0, rec)
        del self.trades[1000:]
        try:
            storage.save_trades(self.trades)
        except Exception:  # noqa: BLE001 - never let persistence crash a trade exit
            log.exception("could not persist trade ledger")

    def trade_history(self) -> dict:
        """The trade ledger plus summary stats, for the dashboard."""
        t = self.trades
        wins = [x for x in t if x["pnl"] > 0]
        losses = [x for x in t if x["pnl"] < 0]
        gross = round(sum(x["pnl"] for x in t), 2)
        total_charges = round(sum(x.get("charges", 0) or 0 for x in t), 2)
        return {
            "trades": t[:200],
            "stats": {
                "count": len(t),
                "wins": len(wins),
                "losses": len(losses),
                "win_rate": round(100 * len(wins) / len(t), 1) if t else 0.0,
                "gross_pnl": gross,
                "total_charges": total_charges,
                "net_pnl": round(gross - total_charges, 2),
                "best": round(max((x["pnl"] for x in t), default=0.0), 2),
                "worst": round(min((x["pnl"] for x in t), default=0.0), 2),
            },
        }

    # ------------------------------------------------------------------ #
    #  setup management
    # ------------------------------------------------------------------ #
    def _register(self, setup: Setup) -> None:
        if setup.instrument_token is None:
            setup.instrument_token = self.resolver.resolve(setup.exchange, setup.tradingsymbol)
        self._setups[setup.id] = setup
        if setup.instrument_token is not None:
            self._by_token.setdefault(setup.instrument_token, [])
            if setup.id not in self._by_token[setup.instrument_token]:
                self._by_token[setup.instrument_token].append(setup.id)
            # make sure the feed watches this token
            self.ticker.seed_price(setup.instrument_token, setup.entry_price)
            self.ticker.subscribe([setup.instrument_token])

    # ------------------------------------------------------------------ #
    #  watchlist
    # ------------------------------------------------------------------ #
    def watch_add(self, exchange: str, symbol: str) -> tuple:
        key = ((exchange or "NSE").upper(), (symbol or "").upper().strip())
        if not key[1]:
            return False, "Pick a stock to add."
        if key in self._watch:
            return False, f"{key[1]} is already in your watchlist."
        tok = self.resolver.resolve(*key)
        if tok is None:
            return False, f"Couldn't find {key[1]} on {key[0]}."
        with self._lock:
            self._watch[key] = tok
            self._watch_tokens.add(tok)
            storage.save_watchlist([{"exchange": e, "symbol": s} for e, s in self._watch])
        self.ticker.subscribe([tok])
        return True, f"Added {key[1]}."

    def watch_remove(self, exchange: str, symbol: str) -> tuple:
        key = ((exchange or "NSE").upper(), (symbol or "").upper().strip())
        with self._lock:
            tok = self._watch.pop(key, None)
            if tok is None:
                return False, "Not in your watchlist."
            self._watch_tokens.discard(tok)
            storage.save_watchlist([{"exchange": e, "symbol": s} for e, s in self._watch])
        return True, f"Removed {key[1]}."

    def watch_items(self) -> list:
        """Watchlist rows with the latest price and this stock's trades."""
        with self._lock:
            rows = []
            for (exch, sym), tok in self._watch.items():
                trades = [s for s in self._setups.values()
                          if s.exchange == exch and s.tradingsymbol == sym]
                rows.append({
                    "exchange": exch, "symbol": sym, "token": tok,
                    "ltp": self._prices.get(tok),
                    "waiting": sum(1 for t in trades if t.status == Status.PENDING.value),
                    "open": sum(1 for t in trades if t.status == Status.ENTERED.value),
                    "open_pnl": round(sum(t.pnl for t in trades if t.status == Status.ENTERED.value), 2),
                })
            return rows

    def _unknown_contract_msg(self, exchange: str, tradingsymbol: str) -> str:
        name = self.resolver.underlying_name(exchange, tradingsymbol)
        return (f"The contract size of {name} on {exchange} isn't in the agent's table yet, so its "
                f"P&L and stop levels can't be worked out correctly. Ask for {name} to be added.")

    def add_setup(self, setup: Setup) -> tuple[bool, str]:
        err = setup.validate()
        if err:
            return False, err
        token = self.resolver.resolve(setup.exchange, setup.tradingsymbol)
        if token is None:
            return False, f"Could not find {setup.exchange}:{setup.tradingsymbol}. Check the symbol."
        setup.instrument_token = token
        mult = self.resolver.multiplier(setup.exchange, setup.tradingsymbol)
        if mult is None:
            return False, self._unknown_contract_msg(setup.exchange, setup.tradingsymbol)
        setup.multiplier = mult
        lot = self.resolver.lot_size(setup.exchange, setup.tradingsymbol)
        if lot > 1 and setup.quantity % lot:
            return False, (f"Quantity must be a whole number of lots. {setup.tradingsymbol} trades "
                           f"in lots of {lot}, so use {lot}, {lot * 2}, {lot * 3}…")
        with self._lock:
            self._register(setup)
            self._persist()
        self._log_event("SETUP_ADDED", f"Added '{setup.name}' {setup.tradingsymbol}", setup)
        return True, setup.id

    def update_setup(self, setup_id: str, fields: dict) -> tuple[bool, str]:
        with self._lock:
            s = self._setups.get(setup_id)
            if not s:
                return False, "Setup not found."
            if s.status == Status.ENTERED.value:
                # Don't allow editing core params of a live/open position.
                allowed = {"enabled", "name", "trailing_sl_points", "stoploss", "target"}
                fields = {k: v for k, v in fields.items() if k in allowed}
            for k, v in fields.items():
                if hasattr(s, k):
                    setattr(s, k, v)
            s.touch()
            err = s.validate() if s.status == Status.PENDING.value else None
            if err:
                return False, err
            self._persist()
        return True, "updated"

    def remove_setup(self, setup_id: str) -> tuple[bool, str]:
        with self._lock:
            s = self._setups.get(setup_id)
            if not s:
                return False, "Setup not found."
            if s.status == Status.ENTERED.value:
                return False, "Cannot delete a setup with an open position. Close it first."
            token = s.instrument_token
            self._setups.pop(setup_id, None)
            if token in self._by_token:
                self._by_token[token] = [i for i in self._by_token[token] if i != setup_id]
            self._persist()
        self._log_event("SETUP_REMOVED", f"Removed '{s.name}'", s)
        return True, "removed"

    def _persist(self) -> None:
        storage.save_setups(list(self._setups.values()))

    # ------------------------------------------------------------------ #
    #  multi-leg strategy management
    # ------------------------------------------------------------------ #
    def _register_strategy(self, strat: Strategy) -> None:
        self._strategies[strat.id] = strat
        for idx, leg in enumerate(strat.legs):
            if leg.instrument_token is None:
                leg.instrument_token = self.resolver.resolve(leg.exchange, leg.tradingsymbol)
            if leg.instrument_token is not None:
                self._strat_by_token.setdefault(leg.instrument_token, [])
                if (strat.id, idx) not in self._strat_by_token[leg.instrument_token]:
                    self._strat_by_token[leg.instrument_token].append((strat.id, idx))
                self.ticker.seed_price(leg.instrument_token, 100.0)
                self.ticker.subscribe([leg.instrument_token])

    def _prepare_legs(self, strat: Strategy) -> str:
        """Validate a strategy and fill each leg's token, real lot size and
        contract multiplier. Returns an error message, or '' when ready."""
        err = strat.validate()
        if err:
            return err
        corrected = []
        for leg in strat.legs:
            token = self.resolver.resolve(leg.exchange, leg.tradingsymbol)
            if token is None:
                return f"Could not find {leg.exchange}:{leg.tradingsymbol}. Check the symbol."
            leg.instrument_token = token
            # Use the contract's real exchange lot size: a quantity that isn't a
            # whole number of lots is rejected by the exchange.
            real_lot = self.resolver.lot_size(leg.exchange, leg.tradingsymbol)
            if real_lot and leg.lot_size != real_lot:
                corrected.append(f"{leg.tradingsymbol} {leg.lot_size}->{real_lot}")
                leg.lot_size = real_lot
            mult = self.resolver.multiplier(leg.exchange, leg.tradingsymbol)
            if mult is None:
                return self._unknown_contract_msg(leg.exchange, leg.tradingsymbol)
            leg.multiplier = mult
        if corrected:
            self._log_event("INFO", f"'{strat.name}': lot size set from the contract list "
                                    f"({', '.join(corrected)}).")
        return ""

    def add_strategy(self, strat: Strategy) -> tuple[bool, str]:
        err = self._prepare_legs(strat)
        if err:
            return False, err
        with self._lock:
            self._register_strategy(strat)
            self._persist_strategies()
        self._log_event("STRAT_ADDED", f"Added strategy '{strat.name}' "
                                       f"({strat.kind}, {len(strat.legs)} legs)")
        return True, strat.id

    def _unregister_strategy_tokens(self, st: Strategy) -> None:
        for idx, leg in enumerate(st.legs):
            lst = self._strat_by_token.get(leg.instrument_token, [])
            self._strat_by_token[leg.instrument_token] = [p for p in lst if p != (st.id, idx)]

    def update_strategy(self, strat_id: str, body: dict) -> tuple[bool, str]:
        """Edit a strategy that hasn't traded yet (status Waiting, no order in
        flight). Stock baskets can change their stocks too; option strategies
        keep their contracts and can change size and rules."""
        from .strategies import build_stock_basket
        with self._lock:
            st = self._strategies.get(strat_id)
            if not st:
                return False, "Strategy not found."
            if st.id in self._busy or st.status != StrategyStatus.PENDING.value:
                return False, ("This strategy has already started trading, so it can't be edited. "
                               "Square it off or delete it, then add a new one.")
            snapshot = st.to_dict()

        if st.kind == "stock_basket" and "stocks" in body:
            # anything not sent keeps its current value (name, rules, product)
            merged = {k: snapshot.get(k) for k in ("name", "target_profit", "max_loss", "entry_time",
                                                    "square_off_time", "square_off_date")}
            merged["product"] = st.legs[0].product
            merged.update({k: v for k, v in body.items() if v is not None})
            cand = build_stock_basket(merged)
            if not cand.legs:
                return False, "Add at least one stock to the basket."
            if any(l.lots <= 0 for l in cand.legs):
                return False, "Every stock needs a quantity of at least 1."
        else:
            cand = Strategy.from_dict(snapshot)           # same contracts
            if "lots" in body:
                try:
                    lots = int(float(body.get("lots") or 0))
                except (TypeError, ValueError):
                    return False, "Lots must be a whole number."
                if lots <= 0:
                    return False, "Lots must be at least 1."
                for l in cand.legs:
                    l.lots = lots
        # shared rules
        if (body.get("name") or "").strip():
            cand.name = body["name"].strip()
        for k in ("target_profit", "max_loss"):
            if k in body:
                try:
                    setattr(cand, k, max(0.0, float(body.get(k) or 0)))
                except (TypeError, ValueError):
                    return False, f"{k.replace('_', ' ').capitalize()} must be an amount in rupees."
        for k in ("entry_time", "square_off_time", "square_off_date"):
            if k in body:
                setattr(cand, k, (body.get(k) or "").strip())
        if cand.kind == "stock_basket" and not (cand.target_profit or cand.max_loss
                                                 or cand.square_off_time or cand.square_off_date):
            return False, "Set at least one way to exit: a take profit, a stop loss or a square-off time."
        err = self._prepare_legs(cand)
        if err:
            return False, err

        with self._lock:
            st = self._strategies.get(strat_id)
            if not st or st.id in self._busy or st.status != StrategyStatus.PENDING.value:
                return False, "This strategy started trading while you were editing, so the changes weren't saved."
            cand.id, cand.created_at, cand.enabled = st.id, st.created_at, st.enabled
            cand.status, cand.message, cand.exit_reason = StrategyStatus.PENDING.value, "", ""
            cand.pnl, cand.entry_cost = 0.0, 0.0
            cand.touch()
            self._unregister_strategy_tokens(st)
            self._register_strategy(cand)
            self._persist_strategies()
        self._log_event("INFO", f"Edited strategy '{cand.name}' ({len(cand.legs)} legs).")
        return True, "Saved."

    def remove_strategy(self, strat_id: str) -> tuple[bool, str]:
        with self._lock:
            st = self._strategies.get(strat_id)
            if not st:
                return False, "Strategy not found."
            if st.status == StrategyStatus.ENTERED.value:
                return False, "Cannot delete a strategy with an open position. Close it first."
            if st.id in self._busy:
                return False, "Orders for this strategy are being placed right now. Try again in a moment."
            self._unregister_strategy_tokens(st)
            self._strategies.pop(strat_id, None)
            self._persist_strategies()
        self._log_event("STRAT_REMOVED", f"Removed strategy '{st.name}'")
        return True, "removed"

    def close_strategy_now(self, strat_id: str) -> tuple[bool, str]:
        with self._lock:
            st = self._strategies.get(strat_id)
            if not st:
                return False, "Strategy not found."
            if st.status != StrategyStatus.ENTERED.value:
                return False, "No open position to close."
            self._exit_strategy(st, "MANUAL")
            self._persist_strategies()
        return True, "closed"

    def _persist_strategies(self) -> None:
        storage.save_strategies(list(self._strategies.values()))

    def _enter_strategy(self, st: Strategy) -> None:
        """Queue the basket entry (runs on the order worker)."""
        if st.id in self._busy or self._entries_blocked():
            return
        st.message = PLACING_ENTRY + "…"
        st.touch()
        self._persist_strategies()
        self._submit(st.id, lambda: self._enter_strategy_job(st))

    def _enter_strategy_job(self, st: Strategy) -> None:
        """Fill every leg or none. BUY legs go first so the hedge exists before
        anything is sold: you are never short an unprotected option, and the
        exchange gives the hedged (lower) margin for the sells."""
        short = self._margin_shortfall(
            [dict(exchange=l.exchange, tradingsymbol=l.tradingsymbol, transaction_type=l.action,
                  quantity=l.quantity, product=l.product) for l in st.legs])
        if short:
            with self._lock:
                st.status = StrategyStatus.ERROR.value
                st.enabled = False
                st.message = f"Not entered: {short}. No orders were sent."
                st.touch()
                self._log_event("RISK", f"'{st.name}' not entered: {short}.")
                self._persist_strategies()
            return
        order = sorted(st.legs, key=lambda l: 0 if l.action == LegAction.BUY.value else 1)
        filled: list = []                                  # (leg, qty, avg, order_id)
        for leg in order:
            with self._lock:
                ltp = leg.last_price
            q, avg, msg, oid = self._fill_order(
                exchange=leg.exchange, tradingsymbol=leg.tradingsymbol, txn=leg.action,
                qty=leg.quantity, product=leg.product, ltp=ltp, tag=st.id)
            if q >= leg.quantity:
                filled.append((leg, q, avg, oid))
                continue
            if q > 0:
                filled.append((leg, q, avg, oid))          # partial: undo it too
            self._log_event("ERROR", f"'{st.name}': {leg.action} {leg.tradingsymbol} was not "
                                     f"filled ({msg}). Closing the legs already filled.")
            stuck = self._unwind_legs(st, filled)
            with self._lock:
                st.status = StrategyStatus.ERROR.value
                st.enabled = False
                if stuck:
                    st.message = (f"Entry stopped at {leg.tradingsymbol} ({msg}). These legs could "
                                  f"NOT be closed: {', '.join(stuck)}. Close them in Kite now.")
                    self._log_event("RISK", f"'{st.name}': open legs left after a failed entry "
                                            f"({', '.join(stuck)}). Kill switch on.")
                    self.kill_switch()
                else:
                    st.message = (f"Entry stopped at {leg.tradingsymbol} ({msg}). Every leg that "
                                  f"had filled was closed again, so nothing is open.")
                st.touch()
                self._persist_strategies()
            return

        with self._lock:
            for leg, q, avg, oid in filled:
                leg.entry_price = round(avg or leg.last_price, 4)
                leg.entry_order_id = oid
            st.status = StrategyStatus.ENTERED.value
            st.entered_on = self._ist_date()
            st.opened_mode = self.mode
            st.message = ""
            st.compute_entry_cost()
            st.recompute_pnl()
            st.touch()
            self._add_mark(st.id, "ENTRY", 0.0, "basket")
            net = "debit" if st.entry_cost >= 0 else "credit"
            self._log_event("STRAT_ENTRY", f"Entered '{st.name}' ({len(st.legs)} legs, all filled) | "
                                           f"net {net} Rs.{abs(st.entry_cost):,.2f}")
            self._persist_strategies()

    def _unwind_legs(self, st: Strategy, filled: list) -> list:
        """Reverse filled legs (newest first). Returns legs that stay open."""
        stuck = []
        for leg, q, _avg, _oid in reversed(filled):
            rev = "SELL" if leg.action == LegAction.BUY.value else "BUY"
            with self._lock:
                ltp = leg.last_price
            done, _px, msg, _ = self._close_qty(
                exchange=leg.exchange, tradingsymbol=leg.tradingsymbol, txn=rev, qty=q,
                product=leg.product, ltp=ltp, tag=st.id)
            if done < q:
                stuck.append(f"{leg.action} {q - done} {leg.tradingsymbol} ({msg})")
        return stuck

    def _exit_strategy(self, st: Strategy, reason: str) -> None:
        """Queue the basket square-off (runs on the order worker)."""
        if st.id in self._busy or st.status != StrategyStatus.ENTERED.value:
            return
        st.message = PLACING_EXIT + "…"
        st.touch()
        self._persist_strategies()
        self._submit(st.id, lambda: self._exit_strategy_job(st, reason))

    def _exit_strategy_job(self, st: Strategy, reason: str) -> None:
        """Close every leg, confirming each fill. Sold legs are bought back
        first: that removes the open-ended risk before the hedges are sold.
        The basket only counts as closed when every leg is confirmed closed."""
        broker = self._exit_broker(st)
        if broker is None:
            with self._lock:
                st.enabled = False
                st.message = ("Opened in LIVE mode, but the agent is now in paper mode, so it can't "
                              "close these real positions. Close them in Kite.")
                st.touch()
                self._log_event("RISK", f"'{st.name}': real legs still open in Zerodha; agent is in "
                                        f"paper mode. Close them in Kite.")
                self._persist_strategies()
            return
        order = sorted(st.legs, key=lambda l: 0 if l.action == LegAction.SELL.value else 1)
        stuck = []
        for leg in order:
            if leg.exit_price > 0:          # fully closed by an earlier attempt
                continue
            remaining = leg.quantity - leg.exit_filled   # resume a partial close, never repeat it
            rev = "SELL" if leg.action == LegAction.BUY.value else "BUY"
            with self._lock:
                ltp = leg.last_price
            done, avg, msg, oid = self._close_qty(
                exchange=leg.exchange, tradingsymbol=leg.tradingsymbol, txn=rev,
                qty=remaining, product=leg.product, ltp=ltp, tag=st.id, broker=broker)
            with self._lock:
                if done > 0:
                    leg.exit_filled += done
                    leg.exit_value += done * (avg or ltp)
                    leg.exit_order_id = oid
                if leg.exit_filled >= leg.quantity:
                    leg.exit_price = round(leg.exit_value / leg.exit_filled, 4)   # average of all closing fills
                else:
                    stuck.append(f"{rev} {leg.quantity - leg.exit_filled} {leg.tradingsymbol} ({msg})")
                self._persist_strategies()

        with self._lock:
            if stuck:
                st.message = (f"Square-off incomplete. Still open: {', '.join(stuck)}. Close these "
                              f"in Kite, or press Square off now to retry.")
                st.touch()
                self._persist_strategies()
                self._log_event("RISK", f"'{st.name}': square-off incomplete ({', '.join(stuck)}).")
                return
            st.message = ""
            self._finish_strategy_close(st, reason)
            self._persist_strategies()

    def _finish_strategy_close(self, st: Strategy, reason: str) -> None:
        realised = sum(leg.leg_pnl(leg.exit_price) for leg in st.legs)
        st.status = StrategyStatus.CLOSED.value
        st.exit_reason = reason
        st.pnl = round(realised, 2)
        st.touch()
        self.realised_pnl = round(self.realised_pnl + st.pnl, 2)
        self._persist_risk()
        self._add_mark(st.id, "EXIT", st.pnl, reason)
        charges = self._basket_charges(st)
        self._record_trade({
            "kind": "strategy", "id": st.id, "name": st.name,
            "symbol": f"{st.underlying} ({st.kind})", "side": "BASKET",
            "qty": sum(l.quantity for l in st.legs),
            "entry_price": st.entry_cost, "exit_price": None,
            "pnl": st.pnl, "reason": reason,
            "charges": charges["total"], "net_pnl": round(st.pnl - charges["total"], 2),
        })
        self._log_event("STRAT_EXIT", f"{reason}: closed '{st.name}' | P&L {st.pnl:+.2f} "
                                      f"| day {self.realised_pnl:+.2f}")
        if self.realised_pnl <= -abs(self.daily_max_loss):
            self._log_event("RISK", f"Daily max loss {self.daily_max_loss} hit. Kill-switch.")
            self.kill_switch()

    # ------------------------------------------------------------------ #
    #  controls
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        if self.killed:
            self._log_event("INFO", "Cannot start: kill-switch active. Reset it first.")
            return
        self.running = True
        self._log_event("START", f"Engine started in {self.mode.upper()} mode.")

    def pause(self) -> None:
        self.running = False
        self._log_event("PAUSE", "Engine paused. Open positions keep their SL/target watch.")

    def kill_switch(self) -> None:
        """Hard stop: pause acting, cancel all PENDING, and exit all OPEN positions now."""
        with self._lock:
            self.running = False
            self.killed = True
            self._persist_risk()
            for s in self._setups.values():
                if s.status == Status.PENDING.value:
                    s.status = Status.CANCELLED.value
                    s.exit_reason = "KILL"
                    s.touch()
                elif s.status == Status.ENTERED.value:
                    self._exit_position(s, s.last_price or s.avg_entry_price, "KILL")
            for st in self._strategies.values():
                if st.status == StrategyStatus.PENDING.value:
                    st.status = StrategyStatus.CANCELLED.value
                    st.exit_reason = "KILL"
                    st.touch()
                elif st.status == StrategyStatus.ENTERED.value:
                    self._exit_strategy(st, "KILL")
            self._persist()
            self._persist_strategies()
        self._log_event("KILL", "KILL-SWITCH activated: all pending cancelled, all positions closed.")

    def reset_kill(self) -> None:
        self.killed = False
        self._persist_risk()
        self._log_event("INFO", "Kill-switch reset. Engine is paused; press Start to resume.")

    def close_setup_now(self, setup_id: str) -> tuple[bool, str]:
        with self._lock:
            s = self._setups.get(setup_id)
            if not s:
                return False, "Setup not found."
            if s.status != Status.ENTERED.value:
                return False, "No open position to close."
            self._exit_position(s, s.last_price or s.avg_entry_price, "MANUAL")
            self._persist()
        return True, "closed"

    # ------------------------------------------------------------------ #
    #  the hot path: price ticks
    # ------------------------------------------------------------------ #
    @staticmethod
    def _ist_hhmm_ge(hhmm: str) -> bool:
        """True if the current IST time is at/after HH:MM."""
        if not hhmm:
            return False
        try:
            h, m = (int(x) for x in hhmm.split(":")[:2])
        except (ValueError, AttributeError):
            return False
        now = hours.now_ist()
        return (now.hour, now.minute) >= (h, m)

    def _square_off_due(self, st) -> bool:
        """True when a basket's scheduled square-off moment has arrived.

        Combines square_off_date (optional) with square_off_time (optional):
        - date set, today before it  -> not due yet (wait for the date)
        - date set, today after it    -> due (safety: never hold past the date)
        - on the date, or no date     -> due once square_off_time is reached
        - no time at all              -> not due here (date path handled in
          Strategy.should_exit)
        """
        sqd = getattr(st, "square_off_date", "") or ""
        if sqd:
            try:
                d = _dt.date.fromisoformat(sqd)
                today = hours.now_ist().date()
                if today < d:
                    return False
                if today > d:
                    return True
            except ValueError:
                pass
        elif st.square_off_time and self._carried_over(st):
            return True              # entered on an earlier day: its square-off time has passed
        return bool(st.square_off_time) and self._ist_hhmm_ge(st.square_off_time)

    def _carried_over(self, obj) -> bool:
        """True if a position was opened on an earlier IST day than today."""
        d = getattr(obj, "entered_on", "") or ""
        return bool(d) and d < self._ist_date()

    def _setup_square_off_due(self, s: Setup) -> bool:
        if not s.square_off_time:
            return False
        return self._carried_over(s) or self._ist_hhmm_ge(s.square_off_time)

    # ------------------------------------------------------------------ #
    #  time rules (1-second timer)
    # ------------------------------------------------------------------ #
    def _schedule_loop(self) -> None:
        while not self._sampler_stop.wait(1.0):
            try:
                self._apply_time_rules()
            except Exception:  # noqa: BLE001
                log.exception("time-rule check failed")

    def _market_open_for(self, exchange: str) -> bool:
        return (not self.enforce_market_hours) or hours.is_open(exchange)

    def _fresh(self, token, max_age: float = 1800.0) -> bool:
        """A price received from the feed in the last 30 minutes (never a
        price left over from yesterday)."""
        ts = self._last_tick.get(token)
        return ts is not None and time.time() - ts <= max_age

    def _apply_time_rules(self) -> None:
        """Square-offs and timed / at-market entries whose time has come,
        using the last price, even if no new tick has arrived."""
        with self._lock:
            if not self.running or self.killed:
                return
            for s in list(self._setups.values()):
                if s.id in self._busy or not s.enabled or not self._market_open_for(s.exchange):
                    continue
                if s.status == Status.ENTERED.value and self._setup_square_off_due(s):
                    self._exit_position(s, s.last_price or s.avg_entry_price, "SQUAREOFF")
                elif s.status == Status.PENDING.value:
                    if s.square_off_time and self._ist_hhmm_ge(s.square_off_time):
                        self._expire_setup(s)
                    elif (s.entry_condition == EntryCondition.ANY.value and s.last_price > 0
                          and self._fresh(s.instrument_token)):
                        self._maybe_enter(s, s.last_price)       # checks entry_time itself
            for st in list(self._strategies.values()):
                if st.id in self._busy or not st.enabled or not st.legs:
                    continue
                if not self._market_open_for(st.legs[0].exchange):
                    continue
                if st.status == StrategyStatus.ENTERED.value and self._square_off_due(st):
                    self._exit_strategy(st, "SQUAREOFF")
                elif (st.status == StrategyStatus.PENDING.value
                      and ((not st.entry_time) or self._ist_hhmm_ge(st.entry_time))
                      and all(l.last_price > 0 and self._fresh(l.instrument_token) for l in st.legs)):
                    self._enter_strategy(st)

    def _expire_setup(self, s: Setup) -> None:
        s.status = Status.CANCELLED.value
        s.exit_reason = "EXPIRED"
        s.message = f"Didn't enter before the {s.square_off_time} square-off time."
        s.touch()
        self._log_event("INFO", f"'{s.name}' expired: no entry before {s.square_off_time}.", s)
        self._persist()

    def _exchange_for_token(self, token: int, ids, strat_pairs) -> str:
        for sid in ids or []:
            s = self._setups.get(sid)
            if s is not None:
                return s.exchange
        for strat_id, leg_idx in strat_pairs or []:
            st = self._strategies.get(strat_id)
            if st is not None and leg_idx < len(st.legs):
                return st.legs[leg_idx].exchange
        return "NSE"

    def on_tick(self, token: int, ltp: float) -> None:
        self._last_tick[token] = time.time()
        if token in self._watch_tokens:
            self._prices[token] = ltp                # watchlist: always show the latest price
        ids = self._by_token.get(token)
        strat_pairs = self._strat_by_token.get(token)
        if not ids and not strat_pairs:
            return
        # Market-hours guard: outside the instrument's session, ignore the tick
        # entirely — positions are held and P&L is frozen (no entry/exit).
        if self.enforce_market_hours and not hours.is_open(
                self._exchange_for_token(token, ids, strat_pairs)):
            return
        self._prices[token] = ltp
        # record price history for charting
        hist = self._price_hist.get(token)
        if hist is None:
            hist = self._price_hist[token] = deque(maxlen=self._hist_max)
        hist.append((round(time.time(), 1), ltp))
        with self._lock:
            for sid in list(ids or []):
                s = self._setups.get(sid)
                if s is None:
                    continue
                s.last_price = ltp
                self._update_unrealised(s, ltp)
                if not self.running or self.killed or not s.enabled or s.id in self._busy:
                    continue
                if s.status == Status.PENDING.value:
                    if s.square_off_time and self._ist_hhmm_ge(s.square_off_time):
                        self._expire_setup(s)
                        continue
                    self._maybe_enter(s, ltp)
                elif s.status == Status.ENTERED.value:
                    self._manage_open(s, ltp)

            # strategies: update the matching leg(s), then manage the basket
            for strat_id, leg_idx in list(strat_pairs or []):
                st = self._strategies.get(strat_id)
                if st is None or leg_idx >= len(st.legs):
                    continue
                st.legs[leg_idx].last_price = ltp
                if self._batch_depth > 0:
                    # Mid-batch only some legs have their new price, so the
                    # basket P&L is half old, half new. Decide once the whole
                    # batch is in (see on_ticks).
                    self._dirty_strats.add(st.id)
                    continue
                self._manage_strategy(st)

    def on_ticks(self, batch) -> None:
        """A batch of (token, price) that arrived together. Every leg gets its
        new price first; strategy rules are checked once, on the complete
        picture. Checking after each leg let a calendar's offsetting legs show
        a P&L that never really existed, and fire take-profit / stop-loss on it."""
        with self._lock:
            self._batch_depth += 1
        try:
            for token, ltp in batch:
                try:
                    self.on_tick(token, ltp)
                except Exception:  # noqa: BLE001
                    log.exception("on_tick failed for %s", token)
        finally:
            with self._lock:
                self._batch_depth -= 1
                dirty, self._dirty_strats = self._dirty_strats, set()
                if self._batch_depth == 0:
                    for sid in dirty:
                        st = self._strategies.get(sid)
                        if st is not None:
                            self._manage_strategy(st)
                else:
                    self._dirty_strats |= dirty

    def _manage_strategy(self, st: Strategy) -> None:
        """Called with the lock held, after the leg prices are up to date."""
        if st.status == StrategyStatus.ENTERED.value:
            st.recompute_pnl()
        if not self.running or self.killed or not st.enabled or st.id in self._busy:
            return
        if st.status == StrategyStatus.PENDING.value:
            # scheduled entry: wait until entry_time (IST) if one is set
            ready = (not st.entry_time) or self._ist_hhmm_ge(st.entry_time)
            if ready and all(l.last_price > 0 for l in st.legs):
                self._enter_strategy(st)
        elif st.status == StrategyStatus.ENTERED.value:
            # time-based square-off (end of day) takes priority
            if self._square_off_due(st):
                self._exit_strategy(st, "SQUAREOFF")
            else:
                reason = st.should_exit()
                if reason:
                    self._exit_strategy(st, reason)

    def _update_unrealised(self, s: Setup, ltp: float) -> None:
        if s.status == Status.ENTERED.value and s.avg_entry_price > 0:
            if s.direction == Direction.LONG.value:
                s.pnl = round((ltp - s.avg_entry_price) * s.units, 2)
            else:
                s.pnl = round((s.avg_entry_price - ltp) * s.units, 2)

    def set_kite_login_expired(self, expired: bool) -> None:
        if expired and not self.kite_login_expired:
            self._log_event("WARN", "Kite login expired (Zerodha resets it every morning). "
                                    "No new trades until you log in to Kite again.")
        self.kite_login_expired = expired

    def _entries_blocked(self) -> bool:
        return self.kite_login_expired

    def _maybe_enter(self, s: Setup, ltp: float) -> None:
        if self._entries_blocked():
            return
        if s.entry_time and not self._ist_hhmm_ge(s.entry_time):
            return                                   # not time yet
        cond = s.entry_condition
        triggered = (
            cond == EntryCondition.ANY.value
            or (cond == EntryCondition.ABOVE.value and ltp >= s.entry_price)
            or (cond == EntryCondition.BELOW.value and ltp <= s.entry_price)
        )
        if not triggered:
            return

        if self._open_count() >= self.max_open_positions:
            self._log_event("RISK", f"Max open positions ({self.max_open_positions}) reached; "
                                    f"skipping entry for '{s.name}'.", s)
            return

        txn = "BUY" if s.direction == Direction.LONG.value else "SELL"
        s.message = "Placing entry order…"
        self._submit(s.id, lambda: self._enter_setup_job(s, txn, ltp))

    def _enter_setup_job(self, s: Setup, txn: str, ltp: float) -> None:
        short = self._margin_shortfall([dict(exchange=s.exchange, tradingsymbol=s.tradingsymbol,
                                             transaction_type=txn, quantity=s.quantity,
                                             product=s.product)])
        if short:
            with self._lock:
                s.status = Status.ERROR.value
                s.message = f"Entry not filled: {short}. No order was sent."
                s.touch()
                self._log_event("RISK", f"'{s.name}' not entered: {short}.", s)
                self._persist()
            return
        q, avg, msg, oid = self._fill_order(
            exchange=s.exchange, tradingsymbol=s.tradingsymbol, txn=txn, qty=s.quantity,
            product=s.product, ltp=ltp, tag=s.id)
        with self._lock:
            if q <= 0:
                s.status = Status.ERROR.value
                s.message = f"Entry not filled: {msg}"
                s.touch()
                self._log_event("ERROR", f"Entry failed for '{s.name}': {msg}", s)
                self._persist()
                return
            if q < s.quantity:   # partial fill: track exactly what we hold
                self._log_event("WARN", f"'{s.name}': only {q} of {s.quantity} filled ({msg}); "
                                        f"managing {q}.", s)
                s.quantity = q
            s.status = Status.ENTERED.value
            s.entered_on = self._ist_date()
            s.opened_mode = self.mode
            s.entry_order_id = oid
            s.avg_entry_price = round(avg or ltp, 4)
            s.message = ""
            s.touch()
            self._add_mark(s.id, "ENTRY", s.avg_entry_price, txn)
            self._log_event("ENTRY", f"{txn} {s.quantity} {s.tradingsymbol} @ {s.avg_entry_price} "
                                     f"(SL {s.stoploss} / TGT {s.target})", s)
            # Live: rest the stop-loss and target on the exchange so they survive
            # even if this app stops. If placement fails, we fall back to software.
            if self.native_exits and s.stoploss > 0 and s.target > 0:
                self._place_native_exits(s)
            self._persist()

    def _place_native_exits(self, s: Setup) -> None:
        exit_txn = "SELL" if s.direction == Direction.LONG.value else "BUY"
        sl = self.broker.place_stoploss(
            exchange=s.exchange, tradingsymbol=s.tradingsymbol, transaction_type=exit_txn,
            quantity=s.quantity, product=s.product, trigger_price=s.stoploss, tag=s.id,
        )
        tgt = self.broker.place_target(
            exchange=s.exchange, tradingsymbol=s.tradingsymbol, transaction_type=exit_txn,
            quantity=s.quantity, product=s.product, price=s.target, tag=s.id,
        )
        if sl.ok and tgt.ok:
            s.sl_order_id = sl.order_id
            s.target_order_id = tgt.order_id
            s.native_exits = True
            s.message = "SL + target resting on exchange"
            self._log_event("NATIVE", f"Exchange SL ({s.stoploss}) + target ({s.target}) "
                                      f"placed for '{s.name}'.", s)
        else:
            # Partial/failure: cancel whatever got placed, revert to software SL.
            if sl.ok:
                self.broker.cancel_order(sl.order_id)
            if tgt.ok:
                self.broker.cancel_order(tgt.order_id)
            s.native_exits = False
            s.message = f"Native exits failed ({sl.message or tgt.message}); using software SL."
            self._log_event("WARN", f"Native exits failed for '{s.name}', "
                                    f"software SL/target active instead.", s)

    def _manage_open(self, s: Setup, ltp: float) -> None:
        # Time and rupee rules apply in every mode (the exit cancels any resting
        # exchange orders first, so nothing double-fires).
        if self._setup_square_off_due(s):
            self._exit_position(s, ltp, "SQUAREOFF")
            return
        if s.target_profit > 0 and s.pnl >= s.target_profit:
            self._exit_position(s, ltp, "TARGET")
            return
        if s.max_loss > 0 and s.pnl <= -abs(s.max_loss):
            self._exit_position(s, ltp, "MAXLOSS")
            return

        # When SL/target rest on the exchange, the exchange + reconciler own the
        # price-level exits. Don't also exit in software (that would double-fire).
        if s.native_exits:
            return

        # Trailing stop-loss (optional)
        if s.trailing_sl_points > 0 and s.stoploss > 0:
            if s.direction == Direction.LONG.value:
                new_sl = round(ltp - s.trailing_sl_points, 2)
                if new_sl > s.stoploss:
                    s.stoploss = new_sl
            else:
                new_sl = round(ltp + s.trailing_sl_points, 2)
                if new_sl < s.stoploss:
                    s.stoploss = new_sl

        # price levels are optional: 0 means not set
        if s.direction == Direction.LONG.value:
            if s.stoploss > 0 and ltp <= s.stoploss:
                self._exit_position(s, ltp, "STOPLOSS")
            elif s.target > 0 and ltp >= s.target:
                self._exit_position(s, ltp, "TARGET")
        else:  # SHORT
            if s.stoploss > 0 and ltp >= s.stoploss:
                self._exit_position(s, ltp, "STOPLOSS")
            elif s.target > 0 and ltp <= s.target:
                self._exit_position(s, ltp, "TARGET")

    def _cancel_native(self, s: Setup) -> None:
        """Cancel any resting SL/target orders for this setup (best effort)."""
        for oid_attr in ("sl_order_id", "target_order_id"):
            oid = getattr(s, oid_attr, "")
            if oid:
                self.broker.cancel_order(oid)
                setattr(s, oid_attr, "")
        s.native_exits = False

    def _close_from_native(self, s: Setup, reason: str, fill_price: float, order_id: str) -> None:
        """A resting exit order filled on the exchange: record it and cancel the sibling."""
        # cancel the sibling leg so we don't flip into a reverse position
        sibling = s.target_order_id if order_id == s.sl_order_id else s.sl_order_id
        if sibling:
            self.broker.cancel_order(sibling)
        s.sl_order_id = ""
        s.target_order_id = ""
        s.native_exits = False

        if s.direction == Direction.LONG.value:
            pnl = (fill_price - s.avg_entry_price) * s.units
        else:
            pnl = (s.avg_entry_price - fill_price) * s.units
        s.status = Status.CLOSED.value
        s.exit_price = round(fill_price, 2)
        s.exit_order_id = order_id
        s.exit_reason = reason
        s.pnl = round(pnl, 2)
        s.touch()
        self.realised_pnl = round(self.realised_pnl + s.pnl, 2)
        self._persist_risk()
        self._add_mark(s.id, "EXIT", s.exit_price, reason)
        ch = self._setup_charges(s)
        self._record_trade({
            "kind": "setup", "id": s.id, "name": s.name,
            "symbol": f"{s.exchange}:{s.tradingsymbol}", "side": s.direction,
            "qty": s.quantity, "entry_price": round(s.avg_entry_price, 2),
            "exit_price": s.exit_price, "pnl": s.pnl, "reason": reason,
            "charges": ch["total"], "net_pnl": round(s.pnl - ch["total"], 2),
        })
        self._log_event("EXIT", f"{reason} (exchange): {s.tradingsymbol} @ {s.exit_price} "
                                f"| P&L {s.pnl:+.2f} | day {self.realised_pnl:+.2f}", s)
        if self.realised_pnl <= -abs(self.daily_max_loss):
            self._log_event("RISK", f"Daily max loss {self.daily_max_loss} hit. Kill-switch.")
            self.kill_switch()

    def _reconcile_loop(self) -> None:
        """Poll resting SL/target orders and apply fills. Runs in native mode only."""
        while not self._recon_stop.wait(3.0):
            # snapshot the setups to poll WITHOUT holding the lock during network calls
            with self._lock:
                pending = [(s.id, s.sl_order_id, s.target_order_id)
                           for s in self._setups.values()
                           if s.status == Status.ENTERED.value and s.native_exits]
            for sid, sl_id, tgt_id in pending:
                try:
                    sl_st = self.broker.order_status(sl_id) if sl_id else None
                    tgt_st = self.broker.order_status(tgt_id) if tgt_id else None
                except Exception:  # noqa: BLE001
                    continue
                with self._lock:
                    s = self._setups.get(sid)
                    if s is None or s.status != Status.ENTERED.value:
                        continue
                    if sl_st and sl_st.is_complete:
                        self._close_from_native(s, "STOPLOSS",
                                                 sl_st.average_price or s.stoploss, sl_id)
                        self._persist()
                    elif tgt_st and tgt_st.is_complete:
                        self._close_from_native(s, "TARGET",
                                                 tgt_st.average_price or s.target, tgt_id)
                        self._persist()

    def _exit_position(self, s: Setup, ltp: float, reason: str) -> None:
        """Queue the exit of a single trade (runs on the order worker)."""
        if s.id in self._busy or s.status != Status.ENTERED.value:
            return
        s.message = "Placing exit order…"
        self._submit(s.id, lambda: self._exit_position_job(s, ltp, reason))

    def _exit_position_job(self, s: Setup, ltp: float, reason: str) -> None:
        broker = self._exit_broker(s)
        if broker is None:
            with self._lock:
                s.enabled = False
                s.message = ("Opened in LIVE mode, but the agent is now in paper mode, so it can't "
                             "close this real position. Close it in Kite.")
                s.touch()
                self._log_event("RISK", f"'{s.name}': real position still open in Zerodha; agent is "
                                        f"in paper mode. Close it in Kite.", s)
                self._persist()
            return
        # If exits are resting on the exchange, pull them before a manual/market exit.
        if s.native_exits or s.sl_order_id or s.target_order_id:
            with self._lock:
                self._cancel_native(s)
        txn = "SELL" if s.direction == Direction.LONG.value else "BUY"
        with self._lock:
            ltp = s.last_price or ltp
        done, avg, msg, oid = self._close_qty(
            exchange=s.exchange, tradingsymbol=s.tradingsymbol, txn=txn, qty=s.quantity,
            product=s.product, ltp=ltp, tag=s.id, broker=broker)
        with self._lock:
            if done < s.quantity:
                s.quantity -= done            # what is still open, so a retry closes only that
                s.message = (f"Exit incomplete: {s.quantity} still open ({msg}). Close it in Kite "
                             f"or press Close now to retry.")
                s.touch()
                self._log_event("RISK", f"'{s.name}': exit incomplete, {s.quantity} still open ({msg}).", s)
                self._persist()
                return
            s.message = ""
            self._finish_position_close(s, avg or ltp, oid, reason, txn)
            self._persist()

    def _finish_position_close(self, s: Setup, exit_price: float, order_id: str,
                               reason: str, txn: str) -> None:
        res = OrderResult(ok=True, order_id=order_id, avg_price=exit_price)
        if s.direction == Direction.LONG.value:
            pnl = (exit_price - s.avg_entry_price) * s.units
        else:
            pnl = (s.avg_entry_price - exit_price) * s.units

        s.status = Status.CLOSED.value
        s.exit_price = round(exit_price, 2)
        s.exit_order_id = res.order_id
        s.exit_reason = reason
        s.pnl = round(pnl, 2)
        s.touch()
        self.realised_pnl = round(self.realised_pnl + s.pnl, 2)
        self._persist_risk()
        self._add_mark(s.id, "EXIT", s.exit_price, reason)
        ch = self._setup_charges(s)
        self._record_trade({
            "kind": "setup", "id": s.id, "name": s.name,
            "symbol": f"{s.exchange}:{s.tradingsymbol}", "side": s.direction,
            "qty": s.quantity, "entry_price": round(s.avg_entry_price, 2),
            "exit_price": s.exit_price, "pnl": s.pnl, "reason": reason,
            "charges": ch["total"], "net_pnl": round(s.pnl - ch["total"], 2),
        })
        self._log_event("EXIT", f"{reason}: {txn} {s.quantity} {s.tradingsymbol} @ {s.exit_price} "
                                f"| P&L {s.pnl:+.2f} | day {self.realised_pnl:+.2f}", s)

        # daily max-loss guard
        if self.realised_pnl <= -abs(self.daily_max_loss):
            self._log_event("RISK", f"Daily max loss {self.daily_max_loss} hit. Activating kill-switch.")
            self.kill_switch()

    def _open_count(self) -> int:
        # entries still being filled count too, so simultaneous triggers can't
        # push past the max-open-positions limit
        return sum(1 for s in self._setups.values()
                   if s.status == Status.ENTERED.value
                   or (s.status == Status.PENDING.value and s.id in self._busy))

    # ------------------------------------------------------------------ #
    #  state snapshot for the dashboard
    # ------------------------------------------------------------------ #
    # ------------------------------------------------------------------ #
    #  charting
    # ------------------------------------------------------------------ #
    def _add_mark(self, owner_id: str, kind: str, price: float, reason: str = "") -> None:
        self._marks.setdefault(owner_id, []).append(
            {"ts": round(time.time(), 1), "price": round(price, 2), "kind": kind, "reason": reason}
        )

    def _open_pnl_now(self) -> float:
        op = sum(s.pnl for s in self._setups.values() if s.status == Status.ENTERED.value)
        op += sum(st.pnl for st in self._strategies.values()
                  if st.status == StrategyStatus.ENTERED.value)
        return round(op, 2)

    def _equity_loop(self) -> None:
        while not self._sampler_stop.wait(2.0):
            with self._lock:
                ts = round(time.time(), 1)
                op = self._open_pnl_now()
                self._equity.append({
                    "ts": ts, "realised": self.realised_pnl,
                    "open": op, "total": round(self.realised_pnl + op, 2),
                })
                for st in self._strategies.values():
                    if st.status == StrategyStatus.ENTERED.value:
                        self._strat_pnl_hist.setdefault(
                            st.id, deque(maxlen=self._hist_max)).append((ts, st.pnl))
                        self._strat_leg_hist.setdefault(
                            st.id, deque(maxlen=self._hist_max)).append(
                                (ts, [round(l.leg_pnl(), 2) for l in st.legs]))

    def _candles(self, token: int) -> List[dict]:
        """Bucket the tick history into OHLC candles for a candlestick chart."""
        iv = self._candle_interval
        buckets: Dict[int, List[float]] = {}
        order: List[int] = []
        for ts, px in self._price_hist.get(token, []):
            b = int(ts // iv) * iv
            c = buckets.get(b)
            if c is None:
                buckets[b] = [px, px, px, px]   # open, high, low, close
                order.append(b)
            else:
                c[1] = max(c[1], px)
                c[2] = min(c[2], px)
                c[3] = px
        return [{"time": b, "open": buckets[b][0], "high": buckets[b][1],
                 "low": buckets[b][2], "close": buckets[b][3]} for b in order]

    def chart_data(self, setup_id: str) -> Optional[dict]:
        with self._lock:
            s = self._setups.get(setup_id)
            if s is None or s.instrument_token is None:
                return None
            series = list(self._price_hist.get(s.instrument_token, []))
            marks = list(self._marks.get(setup_id, []))
            return {
                "id": s.id,
                "name": s.name,
                "symbol": f"{s.exchange}:{s.tradingsymbol}",
                "direction": s.direction,
                "status": s.status,
                "entry_price": s.entry_price,
                "avg_entry_price": s.avg_entry_price,
                "stoploss": s.stoploss,
                "target": s.target,
                "series": series,
                "candles": self._candles(s.instrument_token),
                "interval": self._candle_interval,
                "marks": marks,
            }

    def equity_curve(self) -> dict:
        with self._lock:
            return {"series": list(self._equity)}

    def strategy_chart_data(self, strat_id: str) -> Optional[dict]:
        with self._lock:
            st = self._strategies.get(strat_id)
            if st is None:
                return None
            legs = [{
                "role": l.role or l.tradingsymbol,
                "symbol": f"{l.exchange}:{l.tradingsymbol}",
                "action": l.action,
                "qty": l.quantity,
                "entry_price": round(l.entry_price, 2),
                "last_price": round(l.last_price, 2),
                "exit_price": round(l.exit_price, 2),
                "product": l.product,
                "pnl": round(l.leg_pnl(), 2),
            } for l in st.legs]
            leg_hist = list(self._strat_leg_hist.get(strat_id, []))
            leg_series = []
            for i, l in enumerate(st.legs):
                pts = [[ts, vals[i]] for ts, vals in leg_hist if i < len(vals)]
                leg_series.append({
                    "role": l.role or l.tradingsymbol,
                    "symbol": f"{l.exchange}:{l.tradingsymbol}",
                    "action": l.action,
                    "points": pts,
                })
            return {
                "id": st.id,
                "name": st.name,
                "kind": st.kind,
                "underlying": st.underlying,
                "status": st.status,
                "pnl": st.pnl,
                "entry_cost": st.entry_cost,
                "exit_reason": st.exit_reason,
                "target_profit": st.target_profit,
                "max_loss": st.max_loss,
                "entry_time": st.entry_time,
                "square_off_time": st.square_off_time,
                "charges": self._basket_charges(st),
                "legs": legs,
                "leg_series": leg_series,
                "series": list(self._strat_pnl_hist.get(strat_id, [])),
                "marks": list(self._marks.get(strat_id, [])),
            }

    def market_snapshot(self) -> dict:
        """Open/closed status (IST) for the exchanges currently in use."""
        with self._lock:
            exps = {s.exchange for s in self._setups.values()}
            for st in self._strategies.values():
                exps.update(l.exchange for l in st.legs)
        if not exps:
            exps = {"NSE", "NFO", "MCX", "CDS"}
        return {e: hours.status(e) for e in sorted(exps)}

    def _basket_charges(self, st: Strategy) -> dict:
        """Round-trip charges for a strategy basket (uses exit price if closed,
        else the live/last price as the estimated exit)."""
        legs = []
        for l in st.legs:
            exit_px = l.exit_price if l.exit_price > 0 else l.last_price
            legs.append({
                "action": l.action,
                "entry_value": (l.entry_price or 0) * l.units,
                "exit_value": (exit_px or 0) * l.units,
            })
        exch = st.legs[0].exchange if st.legs else "NFO"
        seg = ""
        if exch in ("NSE", "BSE"):        # stock basket: equity rates, not option rates
            seg = "equity_delivery" if st.legs[0].product == "CNC" else "equity_intraday"
        return charges_mod.strategy_roundtrip(legs, exchange=exch, segment=seg)

    @staticmethod
    def _setup_charges(s: Setup) -> dict:
        """Round-trip charges for a single-leg setup."""
        sym = (getattr(s, "tradingsymbol", "") or "").upper()
        if s.exchange in ("CDS", "BCD"):
            seg = "currency_option" if sym.endswith(("CE", "PE")) else "currency_future"
        elif s.product == "CNC":
            seg = "equity_delivery"
        elif s.exchange in ("NFO", "BFO"):
            seg = "option"
        else:
            seg = "equity_intraday"
        entry_side = "BUY" if s.direction == Direction.LONG.value else "SELL"
        exit_side = "SELL" if entry_side == "BUY" else "BUY"
        exit_px = s.exit_price if s.exit_price > 0 else s.last_price
        fills = [
            {"side": entry_side, "value": (s.avg_entry_price or 0) * s.units},
            {"side": exit_side, "value": (exit_px or 0) * s.units},
        ]
        return charges_mod.estimate(fills, segment=seg, exchange=s.exchange)

    def strategy_leg_candles(self, strat_id: str) -> Optional[dict]:
        """Candlestick (OHLC) data for each leg of a strategy, for per-option charts."""
        with self._lock:
            st = self._strategies.get(strat_id)
            if st is None:
                return None
            legs = []
            for l in st.legs:
                tok = l.instrument_token
                legs.append({
                    "role": l.role or l.tradingsymbol,
                    "symbol": f"{l.exchange}:{l.tradingsymbol}",
                    "tradingsymbol": l.tradingsymbol,
                    "action": l.action,
                    "entry_price": round(l.entry_price, 2),
                    "last_price": round(l.last_price, 2),
                    "candles": self._candles(tok) if tok is not None else [],
                })
            return {
                "id": st.id, "name": st.name, "status": st.status,
                "interval": self._candle_interval, "legs": legs,
            }

    def snapshot(self) -> dict:
        with self._lock:
            setups = [dict(s.to_dict(), busy=s.id in self._busy) for s in self._setups.values()]
            strategies = [dict(st.to_dict(), busy=st.id in self._busy) for st in self._strategies.values()]
        open_pnl = sum(s["pnl"] for s in setups if s["status"] == Status.ENTERED.value)
        open_pnl += sum(st["pnl"] for st in strategies
                        if st["status"] == StrategyStatus.ENTERED.value)
        return {
            "mode": self.mode,
            "running": self.running,
            "killed": self.killed,
            "enforce_market_hours": self.enforce_market_hours,
            "live_instruments": self.live_instruments,
            "live_prices": self.live_prices,
            "kite_login_expired": self.kite_login_expired,
            "market": self.market_snapshot(),
            "realised_pnl": self.realised_pnl,
            "open_pnl": round(open_pnl, 2),
            "total_pnl": round(self.realised_pnl + open_pnl, 2),
            "open_positions": self._open_count(),
            "max_open_positions": self.max_open_positions,
            "daily_max_loss": self.daily_max_loss,
            "setups": setups,
            "strategies": strategies,
            "events": self.events[:60],
        }
