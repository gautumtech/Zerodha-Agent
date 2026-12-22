"""Price feeds.

Two implementations with the same shape:

* SimulatedTicker - a random-walk price generator. Needs no API key, runs
  offline, and lets you fully exercise the engine + dashboard in paper mode.
* KiteLiveTicker  - wraps kiteconnect.KiteTicker (websocket) for real ticks.

Both call `on_tick(instrument_token, last_price)` from a background thread.
Instrument tokens are integers; in simulated mode we assign synthetic tokens.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Callable, Dict, Iterable

log = logging.getLogger("ticker")

TickCallback = Callable[[int, float], None]


class SimulatedTicker:
    """Generates plausible random-walk prices for subscribed tokens."""

    def __init__(self, on_tick: TickCallback, interval: float = 1.0):
        self.on_tick = on_tick
        self.interval = interval
        self._prices: Dict[int, float] = {}
        self._running = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def seed_price(self, token: int, price: float) -> None:
        """Give a token a sensible starting price (e.g. the setup's entry price)."""
        with self._lock:
            if token not in self._prices and price > 0:
                self._prices[token] = float(price)

    def subscribe(self, tokens: Iterable[int]) -> None:
        with self._lock:
            for t in tokens:
                self._prices.setdefault(int(t), 100.0)

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        log.info("SimulatedTicker started")

    def stop(self) -> None:
        self._running = False

    def _run(self) -> None:
        while self._running:
            with self._lock:
                items = list(self._prices.items())
            for token, price in items:
                # random walk: +/- up to 0.4% per tick
                drift = price * random.uniform(-0.004, 0.004)
                new_price = round(max(0.05, price + drift), 2)
                with self._lock:
                    self._prices[token] = new_price
                try:
                    self.on_tick(token, new_price)
                except Exception:  # noqa: BLE001
                    log.exception("on_tick handler raised")
            time.sleep(self.interval)


class KiteLiveTicker:
    """Thin wrapper over kiteconnect.KiteTicker (real market data)."""

    def __init__(self, api_key: str, access_token: str, on_tick: TickCallback):
        from kiteconnect import KiteTicker  # imported lazily

        self.on_tick = on_tick
        self._tokens: set[int] = set()
        self._kws = KiteTicker(api_key, access_token)
        self._kws.on_ticks = self._on_ticks
        self._kws.on_connect = self._on_connect
        self._kws.on_close = lambda ws, code, reason: log.warning(
            "ticker closed code=%s reason=%s", code, reason
        )

    def seed_price(self, token: int, price: float) -> None:  # parity with sim
        pass

    def subscribe(self, tokens: Iterable[int]) -> None:
        self._tokens.update(int(t) for t in tokens)
        if self._kws.is_connected():
            toks = list(self._tokens)

            def _do() -> None:
                self._kws.subscribe(toks)
                self._kws.set_mode(self._kws.MODE_LTP, toks)

            # called from web-request threads; Twisted needs its own thread
            from twisted.internet import reactor
            reactor.callFromThread(_do)

    @staticmethod
    def _reactor_running() -> bool:
        from twisted.internet import reactor
        return bool(reactor.running)

    def start(self) -> None:
        # threaded=True runs the websocket in its own thread (non-blocking).
        # The Twisted reactor cannot be restarted, but kiteconnect reuses it if
        # it is already running (e.g. after a same-process reconnect with a new
        # daily token). Twisted is not thread-safe, so in that case the connect
        # call must be scheduled onto the reactor thread.
        if self._reactor_running():
            from twisted.internet import reactor
            reactor.callFromThread(self._kws.connect, threaded=True)
        else:
            self._kws.connect(threaded=True)
        log.info("KiteLiveTicker connecting...")

    def stop(self) -> None:
        """Close this websocket but leave the reactor running for reuse."""
        try:
            if self._reactor_running():
                from twisted.internet import reactor
                reactor.callFromThread(self._kws.close)
            else:
                self._kws.close()
        except Exception:  # noqa: BLE001
            pass

    def _on_connect(self, ws, response) -> None:
        toks = list(self._tokens)
        if toks:
            ws.subscribe(toks)
            ws.set_mode(ws.MODE_LTP, toks)
        log.info("KiteLiveTicker connected, subscribed to %d tokens", len(toks))

    def _on_ticks(self, ws, ticks) -> None:
        for tick in ticks:
            token = tick.get("instrument_token")
            ltp = tick.get("last_price")
            if token is not None and ltp is not None:
                try:
                    self.on_tick(int(token), float(ltp))
                except Exception:  # noqa: BLE001
                    log.exception("on_tick handler raised")
