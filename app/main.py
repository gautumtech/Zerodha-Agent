"""FastAPI application: wires the engine, broker, and market feed together and
serves the web dashboard + JSON API.

Run with:   python -m app.main       (or)   uvicorn app.main:app
"""
from __future__ import annotations

import logging
import os
import threading
from urllib.parse import parse_qs, quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import auth
from .broker import kite_session
from .broker.kite_broker import KiteBroker
from .broker.paper_broker import PaperBroker
from .config import SETTINGS
from .engine.engine import TradingEngine
from .engine.models import EXCHANGES, ORDER_TYPES, PRODUCTS, Setup
from .engine.strategies import (STRATEGY_KINDS, Strategy, build_calendar_straddle,
                                build_short_straddle, build_stock_basket)
from .market.instruments import InstrumentResolver
from .market.ticker import KiteLiveTicker, SimulatedTicker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("main")

_HERE = os.path.dirname(__file__)
_STATIC_DIR = os.path.join(_HERE, "static")

app = FastAPI(title="Zerodha Trading Agent")


# --------------------------------------------------------------------------- #
#  Dashboard login (login page + signed session cookie)
# --------------------------------------------------------------------------- #
# Locally with no DASHBOARD_PASSWORD the dashboard stays open (as before).
# When hosted, a password is mandatory: without one every page is refused, so a
# public URL can never expose Start/Stop/order controls by accident.
_OPEN_PATHS = {"/healthz", "/login", "/logout"}


def _client_ip(request: Request) -> str:
    if SETTINGS.hosted:   # behind the host's proxy
        # X-Real-IP is set by the proxy. In X-Forwarded-For only the LAST hop is
        # proxy-added; earlier entries can be forged by the client.
        real = request.headers.get("x-real-ip", "").strip()
        if real:
            return real
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[-1].strip()
    return request.client.host if request.client else "?"


@app.middleware("http")
async def _require_login(request: Request, call_next):
    path = request.url.path
    if path in _OPEN_PATHS:
        return await call_next(request)
    if not auth.enabled():
        if SETTINGS.hosted:
            return HTMLResponse(
                "<h3>Dashboard locked</h3><p>Set the <code>DASHBOARD_PASSWORD</code> "
                "variable on the host, then redeploy.</p>", status_code=503)
        return await call_next(request)
    if auth.valid_session(request.cookies.get(auth.COOKIE, "")):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"ok": False, "message": "login required"}, status_code=401)
    nxt = path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"/login?next={quote(nxt)}", status_code=303)


@app.get("/healthz")
def healthz() -> JSONResponse:
    return JSONResponse({"ok": True})


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/", e: str = "") -> HTMLResponse:
    if not auth.enabled():
        return RedirectResponse("/", status_code=303)
    if auth.valid_session(request.cookies.get(auth.COOKIE, "")):
        return RedirectResponse(auth.safe_next(next), status_code=303)
    msg = {"1": "Wrong username or password.",
           "locked": "Too many wrong attempts. Try again in 10 minutes."}.get(e, "")
    return HTMLResponse(auth.login_page(msg, next), headers={"Cache-Control": "no-store"})


@app.post("/login")
async def login_submit(request: Request):
    if not auth.enabled():
        return RedirectResponse("/", status_code=303)
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    user = (form.get("username") or [""])[0].strip()
    pwd = (form.get("password") or [""])[0]
    nxt = auth.safe_next((form.get("next") or ["/"])[0])
    ip = _client_ip(request)
    if auth.locked_out(ip):
        return RedirectResponse(f"/login?e=locked&next={quote(nxt)}", status_code=303)
    if not auth.check_credentials(user, pwd):
        auth.record_failure(ip)
        log.warning("failed dashboard login from %s", ip)
        return RedirectResponse(f"/login?e=1&next={quote(nxt)}", status_code=303)
    auth.clear_failures(ip)
    # Every dashboard login continues to the Zerodha login, so the Kite session
    # is always fresh; the Kite callback then returns to the dashboard. The
    # reconnect keeps the engine running and the risk state, so this is safe
    # mid-session. A specific ?next= page is still honoured.
    if nxt == "/" and SETTINGS.api_key and SETTINGS.api_secret:
        nxt = "/kite/login"
    resp = RedirectResponse(nxt, status_code=303)
    resp.set_cookie(auth.COOKIE, auth.make_session(user), max_age=auth.SESSION_TTL,
                    httponly=True, samesite="lax", secure=SETTINGS.hosted, path="/")
    return resp


@app.get("/logout")
def logout() -> RedirectResponse:
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp

# --------------------------------------------------------------------------- #
#  Bootstrap: choose broker + feed based on mode and available credentials
# --------------------------------------------------------------------------- #
ENGINE: TradingEngine
KITE_DATA = None   # authed KiteConnect, set only when live quotes are permitted
KITE_AUTH = None   # authed KiteConnect whenever the login token is valid (profile/funds)


def _bootstrap() -> TradingEngine:
    global KITE_DATA, KITE_AUTH
    kite = None
    use_live_data = False          # real quotes / tick stream (needs data subscription)
    use_live_instruments = False   # real contract master (strikes/expiries/tokens)

    if SETTINGS.has_credentials:
        try:
            kite = kite_session.authed_kite(SETTINGS.api_key, SETTINGS.access_token)
            kite.profile()  # validate the token (login/session access)
            # The instrument master (contracts, strikes, expiries) is available with
            # just a valid login — no data subscription needed. Probe it separately
            # from live quotes so we can use REAL contracts even when prices are not
            # permitted.
            try:
                kite.instruments("NFO")
                use_live_instruments = True
                log.info("Real instrument master available (contracts/strikes/expiries).")
            except Exception as inst_exc:  # noqa: BLE001
                log.warning("Instrument master not available (%s); using synthetic contracts.", inst_exc)
            # Live quotes / streaming need the paid data subscription. Probe it so we
            # fail fast to simulated prices instead of looping on a 403 websocket.
            try:
                kite.ltp(["NSE:INFY"])
                use_live_data = True
                log.info("Market data permitted; using LIVE prices.")
            except Exception as data_exc:  # noqa: BLE001
                log.warning(
                    "Market data not permitted (%s) — likely no Kite Connect data "
                    "subscription. Using SIMULATED prices on real contracts.", data_exc)
        except Exception as exc:  # noqa: BLE001
            log.warning("Kite credentials present but invalid (%s). Falling back to simulated data.", exc)
            kite = None
            use_live_instruments = False

    # Broker selection: only send REAL orders when explicitly in live mode AND
    # authed AND market data is available (no data => orders would fire blind).
    if SETTINGS.is_live and kite is not None and use_live_data:
        broker = KiteBroker(kite, max_order_value=SETTINGS.max_order_value)
        log.warning("LIVE TRADING MODE: real orders will be placed! "
                    "Per-order value cap: Rs.%s", SETTINGS.max_order_value or "disabled")
    else:
        broker = PaperBroker()
        if SETTINGS.is_live:
            log.warning("TRADING_MODE=live but credentials/data unavailable -> staying on PAPER broker.")

    # Resolver uses the REAL contract master whenever it's available (even if only
    # prices are simulated), so strikes/expiries/symbols are accurate.
    resolver = InstrumentResolver(kite=kite if use_live_instruments else None)

    engine_holder = {}

    def on_tick(token: int, ltp: float) -> None:
        eng = engine_holder.get("engine")
        if eng is not None:
            eng.on_tick(token, ltp)

    def on_batch(batch: list) -> None:
        eng = engine_holder.get("engine")
        if eng is not None:
            eng.on_ticks(batch)

    if use_live_data:
        ticker = KiteLiveTicker(SETTINGS.api_key, SETTINGS.access_token, on_tick)
    else:
        ticker = SimulatedTicker(on_tick, interval=1.0)
        log.info("Using SimulatedTicker (offline random-walk prices).")
    ticker.on_batch = on_batch           # whole batches: basket rules see every leg's new price

    engine = TradingEngine(
        broker=broker,
        resolver=resolver,
        ticker=ticker,
        daily_max_loss=SETTINGS.daily_max_loss,
        max_open_positions=SETTINGS.max_open_positions,
        mode="live" if isinstance(broker, KiteBroker) else "paper",
    )
    engine.live_instruments = use_live_instruments
    engine.live_prices = use_live_data
    KITE_DATA = kite if use_live_data else None
    KITE_AUTH = kite
    _ACCOUNT_CACHE["ts"] = 0          # new session: don't serve stale account data
    engine_holder["engine"] = engine
    ticker.start()
    return engine


def _kite_login_ok():
    """True if the saved Kite login works, False if Zerodha rejects it,
    None if unknown (no keys, or a network hiccup)."""
    if not (SETTINGS.api_key and SETTINGS.api_secret):
        return None
    if KITE_AUTH is None:
        return False
    try:
        KITE_AUTH.profile()
        return True
    except Exception as exc:  # noqa: BLE001
        from kiteconnect.exceptions import TokenException
        return False if isinstance(exc, TokenException) else None


def _login_watch_loop() -> None:
    """Zerodha cancels every login at ~06:00 IST, but an already-open price
    stream can keep running, so the page looks live while orders, margins and
    quotes fail. Check the login every minute and tell the engine."""
    import time as _time
    while True:
        try:
            ok = _kite_login_ok()
            if ok is not None and ENGINE is not None:
                ENGINE.set_kite_login_expired(not ok)
        except Exception:  # noqa: BLE001
            log.exception("Kite login check failed")
        _time.sleep(60)


@app.on_event("startup")
def _startup() -> None:
    global ENGINE
    ENGINE = _bootstrap()
    threading.Thread(target=_login_watch_loop, daemon=True, name="kite-login-watch").start()


_RELOAD_LOCK = threading.Lock()


def _reconnect_with_token(token: str) -> tuple:
    """Swap in a fresh engine that uses a new daily Kite token, without
    restarting the process (a self-exit was reported as a crash by the host
    and not always restarted). Setups, strategies and trades are persisted,
    so the new engine reloads them; it starts paused like after a restart."""
    global ENGINE
    with _RELOAD_LOCK:
        SETTINGS.access_token = token
        old = ENGINE
        was_running = old.running
        try:
            old.shutdown()
        except Exception:  # noqa: BLE001
            log.exception("old engine shutdown failed; continuing")
        try:
            ENGINE = _bootstrap()
            ENGINE.adopt_runtime_state(old, was_running)
        except Exception as exc:  # noqa: BLE001
            log.exception("re-bootstrap with new token failed")
            ENGINE = old           # keep serving with the previous engine
            return False, str(exc)
        detail = (f"{'real' if ENGINE.live_instruments else 'simulated'} contracts, "
                  f"{'LIVE' if ENGINE.live_prices else 'simulated'} prices")
        log.info("Reconnected with new Kite token: %s", detail)
        return True, detail


# --------------------------------------------------------------------------- #
#  Dashboard page
# --------------------------------------------------------------------------- #
@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    with open(os.path.join(_STATIC_DIR, "index.html"), "r", encoding="utf-8") as fh:
        html = fh.read()
    # Cache-bust: stamp each asset URL with its file mtime so the browser
    # fetches a fresh copy whenever the file changes (no more Ctrl+F5).
    for asset in ("style.css", "app.js"):
        try:
            v = int(os.path.getmtime(os.path.join(_STATIC_DIR, asset)))
        except OSError:
            v = 0
        html = html.replace(f'"/static/{asset}"', f'"/static/{asset}?v={v}"')
    if auth.enabled():
        user = SETTINGS.dashboard_user.replace("<", "&lt;").replace(">", "&gt;")
        html = html.replace(
            "<!--LOGOUT-->",
            f'<div class="side-user"><span class="who">Signed in as <b>{user}</b></span>'
            f'<a class="logout" href="/logout">Log out</a></div>')
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")


# --------------------------------------------------------------------------- #
#  JSON API
# --------------------------------------------------------------------------- #
@app.get("/api/state")
def api_state() -> JSONResponse:
    return JSONResponse(ENGINE.snapshot())


@app.get("/api/meta")
def api_meta() -> JSONResponse:
    return JSONResponse({
        "exchanges": EXCHANGES,
        "products": PRODUCTS,
        "order_types": ORDER_TYPES,
        "mode": ENGINE.mode,
    })


@app.get("/api/underlyings")
def api_underlyings(request: Request) -> JSONResponse:
    exch = request.query_params.get("exchange", "NFO")
    return JSONResponse({
        "exchange": exch,
        "underlyings": ENGINE.resolver.underlyings(exch),       # flat (back-compat)
        "groups": ENGINE.resolver.underlyings_grouped(exch),    # categorised
    })


@app.get("/api/option_chain")
def api_option_chain(request: Request) -> JSONResponse:
    underlying = request.query_params.get("underlying", "")
    exch = request.query_params.get("exchange", "NFO")
    if not underlying:
        return JSONResponse({"ok": False, "message": "underlying is required"}, status_code=400)
    return JSONResponse(ENGINE.resolver.option_chain(underlying, exch))


_ACCOUNT_CACHE: dict = {"ts": 0.0, "data": None}


def _mask_email(email: str) -> str:
    if not email or "@" not in email:
        return email or ""
    name, domain = email.split("@", 1)
    return (name[:2] + "•" * max(1, len(name) - 2)) + "@" + domain


def _num(v) -> float:
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _segment_funds(seg: dict) -> dict:
    """Pick the funds figures a trader actually reads from a Kite margins segment."""
    av, ut = seg.get("available") or {}, seg.get("utilised") or {}
    return {
        "enabled": bool(seg.get("enabled", True)),
        "net": _num(seg.get("net")),                       # what you can use now
        "cash": _num(av.get("cash")),
        "opening_balance": _num(av.get("opening_balance")),
        "live_balance": _num(av.get("live_balance")),
        "collateral": _num(av.get("collateral")),
        "payin": _num(av.get("intraday_payin")),
        "used": _num(ut.get("debits")),                     # total margin in use
        "span": _num(ut.get("span")),
        "exposure": _num(ut.get("exposure")),
        "option_premium": _num(ut.get("option_premium")),
        "m2m_realised": _num(ut.get("m2m_realised")),
        "m2m_unrealised": _num(ut.get("m2m_unrealised")),
    }


@app.get("/api/account")
def api_account(request: Request) -> JSONResponse:
    """Kite profile + funds, plus the agent's own settings, for the Account page."""
    import json as _json
    import time as _time
    from .config import token_file
    force = request.query_params.get("refresh") == "1"
    now = _time.time()
    if not force and _ACCOUNT_CACHE["data"] and now - _ACCOUNT_CACHE["ts"] < 20:
        return JSONResponse(_ACCOUNT_CACHE["data"])

    saved_at = None
    try:
        with open(token_file(SETTINGS), "r", encoding="utf-8") as fh:
            saved_at = _json.load(fh).get("saved_at")
    except (OSError, ValueError):
        pass
    data: dict = {
        "fetched_at": now,
        "kite": {"keys_set": bool(SETTINGS.api_key and SETTINGS.api_secret),
                 "connected": False, "token_saved_at": saved_at, "error": ""},
        "agent": {"mode": ENGINE.mode, "daily_max_loss": ENGINE.daily_max_loss,
                  "max_open_positions": ENGINE.max_open_positions,
                  "max_order_value": SETTINGS.max_order_value,
                  "live_instruments": ENGINE.live_instruments, "live_prices": ENGINE.live_prices},
        "profile": None, "funds": None,
    }
    if KITE_AUTH is None:
        data["kite"]["error"] = ("Kite keys are not set." if not data["kite"]["keys_set"]
                                 else "Not logged in to Kite today.")
    else:
        try:
            p = KITE_AUTH.profile()
            data["profile"] = {
                "name": p.get("user_name") or p.get("user_shortname") or "",
                "user_id": p.get("user_id", ""),
                "broker": p.get("broker", ""),
                "email": _mask_email(p.get("email", "")),
                "user_type": p.get("user_type", ""),
                "exchanges": p.get("exchanges") or [],
                "products": p.get("products") or [],
                "order_types": p.get("order_types") or [],
            }
            data["kite"]["connected"] = True
        except Exception as exc:  # noqa: BLE001
            data["kite"]["error"] = ("Your Kite session has expired. Log in to Kite again."
                                     if "token" in str(exc).lower() else str(exc))
        if data["kite"]["connected"]:
            try:
                m = KITE_AUTH.margins()
                data["funds"] = {seg: _segment_funds(m.get(seg) or {})
                                 for seg in ("equity", "commodity") if m.get(seg) is not None}
            except Exception as exc:  # noqa: BLE001
                data["funds_error"] = str(exc)
    _ACCOUNT_CACHE.update(ts=now, data=data)
    return JSONResponse(data)


# --------------------------------------------------------------------------- #
#  Watchlist
# --------------------------------------------------------------------------- #
_OHLC_CACHE: dict = {"ts": 0.0, "keys": (), "data": {}}


def _watch_quotes(keys: list) -> dict:
    """Previous close (and last price) for watchlist stocks, cached 2 minutes.
    Needs live market data; returns {} without it."""
    import time as _time
    if KITE_DATA is None or not keys:
        return {}
    now = _time.time()
    if _OHLC_CACHE["keys"] == tuple(keys) and now - _OHLC_CACHE["ts"] < 120:
        return _OHLC_CACHE["data"]
    try:
        data = KITE_DATA.ohlc(keys)
    except Exception:  # noqa: BLE001
        return _OHLC_CACHE["data"]
    _OHLC_CACHE.update(ts=now, keys=tuple(keys), data=data)
    return data


@app.get("/api/stocks/search")
def api_stock_search(request: Request) -> JSONResponse:
    q = request.query_params.get("q", "")
    exch = request.query_params.get("exchange", "NSE")
    if ENGINE.resolver.kite is None:
        return JSONResponse({"results": [], "message": "Log in to Kite to search Zerodha's stock list."})
    return JSONResponse({"results": ENGINE.resolver.search_stocks(q, exch)})


@app.get("/api/instruments/search")
def api_instrument_search(request: Request) -> JSONResponse:
    """Trading-symbol search for any exchange (shares, futures, options)."""
    q = request.query_params.get("q", "")
    exch = request.query_params.get("exchange", "NSE")
    if ENGINE.resolver.kite is None:
        return JSONResponse({"results": [], "message": "Log in to Kite to search Zerodha's contracts."})
    return JSONResponse({"results": ENGINE.resolver.search_instruments(q, exch)})


@app.get("/api/watchlist")
def api_watchlist() -> JSONResponse:
    rows = ENGINE.watch_items()
    quotes = _watch_quotes([f"{r['exchange']}:{r['symbol']}" for r in rows])
    for r in rows:
        q = quotes.get(f"{r['exchange']}:{r['symbol']}") or {}
        close = float((q.get("ohlc") or {}).get("close") or 0) or None
        if r["ltp"] is None and q.get("last_price"):
            r["ltp"] = float(q["last_price"])
        r["prev_close"] = close
        r["change"] = round(r["ltp"] - close, 2) if (close and r["ltp"]) else None
        r["change_pct"] = round((r["ltp"] - close) / close * 100, 2) if (close and r["ltp"]) else None
        r["name"] = ENGINE.resolver.company_name(r["exchange"], r["symbol"])
    return JSONResponse({"items": rows, "live": ENGINE.live_prices})


@app.post("/api/watchlist")
async def api_watch_add(request: Request) -> JSONResponse:
    body = await request.json()
    ok, msg = ENGINE.watch_add(body.get("exchange", "NSE"), body.get("symbol", ""))
    _OHLC_CACHE["ts"] = 0
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


@app.delete("/api/watchlist/{exchange}/{symbol}")
def api_watch_remove(exchange: str, symbol: str) -> JSONResponse:
    ok, msg = ENGINE.watch_remove(exchange, symbol)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


@app.get("/api/instrument")
def api_instrument(request: Request) -> JSONResponse:
    """Lot size and tick size of one contract, for the New trade form."""
    exch = (request.query_params.get("exchange") or "NSE").upper()
    sym = (request.query_params.get("symbol") or "").upper().strip()
    if not sym:
        return JSONResponse({"ok": False})
    found = ENGINE.resolver.kite is not None and ENGINE.resolver.resolve(exch, sym) is not None
    return JSONResponse({"ok": found, "lot_size": ENGINE.resolver.lot_size(exch, sym) if found else 0,
                         "tick_size": ENGINE.resolver.tick_size(exch, sym)})


@app.post("/api/margin")
async def api_margin(request: Request) -> JSONResponse:
    """Capital a trade needs vs. funds available (read-only; places nothing).

    Body: {exchange, product, legs: [{symbol, action, qty}]}.
    """
    from .broker.kite_broker import available_for, margin_for
    body = await request.json()
    exch = (body.get("exchange") or "NFO").upper()
    product = body.get("product") or "NRML"
    legs = [l for l in (body.get("legs") or []) if l.get("symbol") and int(l.get("qty") or 0) > 0]
    if not legs:
        return JSONResponse({"ok": False, "message": "Pick the contracts first."})
    if KITE_AUTH is None:
        return JSONResponse({"ok": False, "message": "Log in to Kite to see the margin needed."})
    orders = [dict(exchange=str(l.get("exchange") or exch).upper(), tradingsymbol=str(l["symbol"]).upper(),
                   transaction_type="BUY" if str(l.get("action")).upper() == "BUY" else "SELL",
                   quantity=int(l["qty"]), product=product) for l in legs]
    try:
        m = margin_for(KITE_AUTH, orders)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if "token" in msg.lower():
            msg = "Your Kite session has expired. Log in to Kite again to see the margin."
        return JSONResponse({"ok": False, "message": msg})
    try:
        avail = available_for(KITE_AUTH, exch)
    except Exception:  # noqa: BLE001
        avail = None
    short = round(max(0.0, m["required"] - avail), 2) if avail is not None else None
    # Full value of a stock trade, so a small intraday margin (Zerodha gives
    # leverage on MIS) isn't mistaken for the price of the shares.
    trade_value = None
    if KITE_DATA is not None and all(o["exchange"] in ("NSE", "BSE") for o in orders):
        try:
            keys = [f'{o["exchange"]}:{o["tradingsymbol"]}' for o in orders]
            q = KITE_DATA.ltp(keys)
            trade_value = round(sum(o["quantity"] * float(q[k]["last_price"])
                                    for o, k in zip(orders, keys)), 2)
        except Exception:  # noqa: BLE001
            trade_value = None
    return JSONResponse({"ok": True, **m, "available": avail, "shortfall": short,
                         "trade_value": trade_value, "product": product})


# Index option underlyings -> their cash-index quote symbol on Kite.
_INDEX_SPOT = {
    "NIFTY": "NSE:NIFTY 50",
    "BANKNIFTY": "NSE:NIFTY BANK",
    "FINNIFTY": "NSE:NIFTY FIN SERVICE",
    "MIDCPNIFTY": "NSE:NIFTY MID SELECT",
    "NIFTYNXT50": "NSE:NIFTY NEXT 50",
    "SENSEX": "BSE:SENSEX",
    "BANKEX": "BSE:BANKEX",
    "SENSEX50": "BSE:SENSEX50",
}


@app.get("/api/spot")
def api_spot(request: Request) -> JSONResponse:
    """Current price of an option underlying, used to pick the ATM strike.

    Index -> cash index quote; stock -> NSE/BSE cash quote; currency and
    commodity -> nearest-expiry future. Needs live quotes (Kite Connect data
    subscription); otherwise returns price=None so the UI asks the user.
    """
    und = (request.query_params.get("underlying") or "").upper()
    exch = (request.query_params.get("exchange") or "NFO").upper()
    if not und:
        return JSONResponse({"price": None, "reason": "underlying is required"}, status_code=400)
    if und in _INDEX_SPOT:
        sym = _INDEX_SPOT[und]
    elif exch in ("CDS", "BCD", "MCX"):
        fut = ENGINE.resolver.nearest_future(und, exch)
        sym = f"{exch}:{fut}" if fut else None
    else:
        sym = f"{'BSE' if exch == 'BFO' else 'NSE'}:{und}"
    if KITE_DATA is None or not sym:
        return JSONResponse({"price": None, "symbol": sym,
                             "reason": "live quotes not available (no Kite data subscription)"})
    try:
        q = KITE_DATA.ltp([sym])
        price = float(q[sym]["last_price"])
        return JSONResponse({"price": price, "symbol": sym, "source": "live"})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"price": None, "symbol": sym, "reason": str(exc)})


@app.post("/api/setups")
async def api_add_setup(request: Request) -> JSONResponse:
    body = await request.json()
    # forms may send numbers as text; empty means "off"
    for k in ("entry_price", "stoploss", "target", "trailing_sl_points", "target_profit", "max_loss"):
        try:
            body[k] = float(body.get(k) or 0)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "message": f"{k.replace('_', ' ')} must be a number."}, status_code=400)
    try:
        body["quantity"] = int(float(body.get("quantity") or 0))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "message": "Quantity must be a whole number."}, status_code=400)
    for k in ("entry_time", "square_off_time"):
        body[k] = (body.get(k) or "").strip()
    setup = Setup.from_dict(body)
    ok, msg = ENGINE.add_setup(setup)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


@app.put("/api/setups/{setup_id}")
async def api_update_setup(setup_id: str, request: Request) -> JSONResponse:
    body = await request.json()
    ok, msg = ENGINE.update_setup(setup_id, body)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


@app.delete("/api/setups/{setup_id}")
def api_delete_setup(setup_id: str) -> JSONResponse:
    ok, msg = ENGINE.remove_setup(setup_id)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


@app.post("/api/setups/{setup_id}/close")
def api_close_setup(setup_id: str) -> JSONResponse:
    ok, msg = ENGINE.close_setup_now(setup_id)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


@app.get("/api/chart/{setup_id}")
def api_chart(setup_id: str) -> JSONResponse:
    data = ENGINE.chart_data(setup_id)
    if data is None:
        return JSONResponse({"ok": False, "message": "not found"}, status_code=404)
    return JSONResponse(data)


@app.get("/api/equity")
def api_equity() -> JSONResponse:
    return JSONResponse(ENGINE.equity_curve())


@app.get("/api/trades")
def api_trades() -> JSONResponse:
    return JSONResponse(ENGINE.trade_history())


@app.get("/api/strategy_candles/{strat_id}")
def api_strategy_candles(strat_id: str) -> JSONResponse:
    data = ENGINE.strategy_leg_candles(strat_id)
    if data is None:
        return JSONResponse({"ok": False, "message": "not found"}, status_code=404)
    return JSONResponse(data)


@app.get("/api/strategy_chart/{strat_id}")
def api_strategy_chart(strat_id: str) -> JSONResponse:
    data = ENGINE.strategy_chart_data(strat_id)
    if data is None:
        return JSONResponse({"ok": False, "message": "not found"}, status_code=404)
    return JSONResponse(data)


@app.post("/api/strategies")
async def api_add_strategy(request: Request) -> JSONResponse:
    body = await request.json()
    kind = (body.get("kind") or "calendar_straddle").lower()
    if kind == "calendar_straddle":
        strat = build_calendar_straddle(body)
    elif kind == "short_straddle":
        strat = build_short_straddle(body)
    elif kind == "stock_basket":
        strat = build_stock_basket(body)
        if not strat.legs:
            return JSONResponse({"ok": False, "message": "Add at least one stock to the basket."}, status_code=400)
        if any(l.lots <= 0 for l in strat.legs):
            return JSONResponse({"ok": False, "message": "Every stock needs a quantity of at least 1."}, status_code=400)
        if not (strat.target_profit or strat.max_loss or strat.square_off_time or strat.square_off_date):
            return JSONResponse({"ok": False, "message": "Set at least one way to exit: a take profit, "
                                 "a stop loss or a square-off time."}, status_code=400)
    else:
        strat = Strategy.from_dict(body)
    ok, msg = ENGINE.add_strategy(strat)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


@app.put("/api/strategies/{strat_id}")
async def api_update_strategy(strat_id: str, request: Request) -> JSONResponse:
    """Edit a strategy that hasn't traded yet."""
    body = await request.json()
    ok, msg = ENGINE.update_strategy(strat_id, body)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


@app.delete("/api/strategies/{strat_id}")
def api_delete_strategy(strat_id: str) -> JSONResponse:
    ok, msg = ENGINE.remove_strategy(strat_id)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


@app.post("/api/strategies/{strat_id}/close")
def api_close_strategy(strat_id: str) -> JSONResponse:
    ok, msg = ENGINE.close_strategy_now(strat_id)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


@app.post("/api/control/{action}")
def api_control(action: str) -> JSONResponse:
    action = action.lower()
    if action == "start":
        ENGINE.start()
    elif action == "pause":
        ENGINE.pause()
    elif action == "kill":
        ENGINE.kill_switch()
    elif action == "reset-kill":
        ENGINE.reset_kill()
    else:
        return JSONResponse({"ok": False, "message": "unknown action"}, status_code=400)
    return JSONResponse({"ok": True, "message": action})


# --------------------------------------------------------------------------- #
#  Kite login flow (live mode only)
# --------------------------------------------------------------------------- #
@app.get("/kite/login")
def kite_login() -> RedirectResponse:
    if not SETTINGS.api_key:
        return JSONResponse({"ok": False, "message": "KITE_API_KEY is not set"}, status_code=400)
    return RedirectResponse(kite_session.login_url(SETTINGS.api_key))


@app.get("/kite/callback")
def kite_callback(request_token: str = "", status: str = "") -> HTMLResponse:
    """Zerodha redirects here after login. Set this URL as your app's redirect URL."""
    if not request_token:
        return HTMLResponse("<h3>Login failed: no request_token.</h3>", status_code=400)
    try:
        token = kite_session.exchange_token(SETTINGS.api_key, SETTINGS.api_secret, request_token)
        kite_session.save_access_token(token)
        ok, detail = _reconnect_with_token(token)
        status = ("Connected with today's token: " + detail) if ok else (
            "Token saved, but reconnecting failed (" + detail + "). Restart the agent.")
        engine_note = ("The engine <b>kept running</b>." if ENGINE.running else
                       "The engine is <b>paused</b>: press <b>Start</b> on the dashboard when ready.")
        return HTMLResponse(
            "<h3>Login successful. Access token saved.</h3>"
            f"<p>{status}</p>"
            f"<p>{engine_note}</p>"
            '<p><a href="/">Back to dashboard</a></p>'
            '<script>setTimeout(()=>location.href="/",4000)</script>'
        )
    except Exception as exc:  # noqa: BLE001
        return HTMLResponse(f"<h3>Token exchange failed:</h3><pre>{exc}</pre>", status_code=400)


# --------------------------------------------------------------------------- #
#  Entry point
# --------------------------------------------------------------------------- #
def run() -> None:
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host=SETTINGS.dashboard_host,
        port=SETTINGS.dashboard_port,
        reload=False,
    )


if __name__ == "__main__":
    run()
