# Zerodha Trading Agent

A configurable, price-level trading agent for Zerodha with a web dashboard.
You define **setups** (instrument, entry condition, buy/sell, stop-loss, target),
and the agent watches live prices and manages entries and exits automatically.

> ⚠️ **This can lose real money.** It defaults to **paper trading** (simulated,
> no API key needed). Switch to live only after you've tested thoroughly and you
> understand the risks and the rules below. You are responsible for every order.

---

## What it does

- **Price-level setups**: entry price + condition (rise-to / fall-to), quantity,
  stop-loss, target, optional trailing stop-loss.
- **All Zerodha segments**: Equity (NSE/BSE), Equity F&O (NFO), Commodities (MCX),
  Currency derivatives (CDS). Just use the correct `tradingsymbol`.
- **Automatic management**: enters when your condition is met, then exits on
  stop-loss or target. Supports LONG and SHORT.
- **Risk controls**: global **kill-switch**, **daily max-loss** auto-stop, a
  **max open positions** cap, and a per-trade **order-value cap** (fat-finger guard).
- **Native exchange exits (live)**: on entry the agent rests a real **SL-M stop**
  and a **target limit** order on the exchange, so your stop is protected even if
  the app crashes. A reconciler cancels the leftover leg when either fills (OCO).
- **Web dashboard**: add/edit/delete setups, live P&L, start/pause/kill, activity log.
- **Paper mode**: fully works offline with a simulated price feed so you can test
  the whole flow before paying for the API.

## Install

Requires Python 3.10+.

```bash
cd Zerodha-Agent
python -m venv .venv
.venv\Scripts\activate        # Windows (PowerShell: .venv\Scripts\Activate.ps1)
pip install -r requirements.txt
copy .env.example .env         # then edit .env  (Linux/mac: cp)
```

## Run (paper mode — start here)

Leave `TRADING_MODE=paper` in `.env` (the default). No API key needed.

```bash
python -m app.main
```

Open http://127.0.0.1:8000 . Add a setup, press **Start**, and watch the
simulated price move it through entry → stop-loss/target. Nothing hits a real
exchange in this mode.

## Deploying on Railway

The agent is a long-running process (price feed, scheduled entry/square-off,
stop-loss checks), so it needs an always-on host. Serverless hosts such as
Vercel won't work. `railway.json` and `railpack.json` configure Railway.

1. Create a service from this repo. Pushes to `main` deploy automatically.
2. Attach a **volume** mounted at `/data`, so setups, strategies, trades and
   the daily Kite token survive restarts and redeploys.
3. Set the variables:

   | Variable | Value |
   |---|---|
   | `DATA_DIR` | `/data` |
   | `DASHBOARD_USER` / `DASHBOARD_PASSWORD` | the dashboard login (required; without a password every page is locked) |
   | `KITE_API_KEY` / `KITE_API_SECRET` | from developers.kite.trade |
   | `TRADING_MODE` | `paper` (keep it until you have tested thoroughly) |

4. Generate a domain and set your Kite app's **Redirect URL** to
   `https://<your-domain>/kite/callback`.
5. Each morning, log in to the dashboard. If today's Kite token is missing it
   sends you to the Zerodha login, then back. Press **Start**. The engine is
   paused after every restart or reconnect.

Real-time prices need the Kite Connect **Connect** plan (₹500/month). On the
free Personal plan the agent runs on real contracts with simulated prices.
Placing real orders through the API also requires a static IP registered with
Zerodha.

## Going live (real orders, real money)

1. **Get Kite Connect** at <https://developers.kite.trade> — it costs **₹500/month**.
   Create an app; note the **API key** and **API secret**.
2. Set the app's **Redirect URL** to: `http://127.0.0.1:8000/kite/callback`
3. Put `KITE_API_KEY` and `KITE_API_SECRET` in `.env`.
4. Start the agent, then visit <http://127.0.0.1:8000/kite/login> and log in to
   Zerodha. You'll be redirected back and the daily **access token** is saved to
   `.env` automatically. (Tokens expire daily — repeat this each morning.)
5. (Optional) set `MAX_ORDER_VALUE` in `.env` — any live order worth more than
   this (price × qty) is rejected. Great for your first live days; start small.
6. Set `TRADING_MODE=live` in `.env` and restart.

The dashboard header turns **red ("LIVE — REAL MONEY")** when real orders are armed.
If credentials are missing or invalid, it safely stays on the paper broker even
if `TRADING_MODE=live`.

### How live exits work (native orders)

In live mode, the moment an entry fills the agent places **two resting orders on
the exchange**: an **SL-M** stop at your stop-loss and a **LIMIT** at your target.
A 🛡 appears next to the setup's status to show both are live on the exchange.

- If either one executes, the reconciler marks the trade closed and **cancels the
  other** (one-cancels-other).
- Because the stop lives on Zerodha's servers, it still protects you if this app
  disconnects or your PC shuts down.
- **Trailing stop-loss is disabled when native exits are on** (the stop is fixed
  on the exchange). Use trailing in paper mode, or we can add live SL-modify later.
- If placing the native orders fails, the agent logs a warning and falls back to
  watching the stop/target in software for that trade.

## Trading symbols (examples)

| Segment   | Exchange | Example `tradingsymbol`        |
|-----------|----------|--------------------------------|
| Stock     | NSE      | `INFY`, `RELIANCE`             |
| Index fut | NFO      | `NIFTY24DECFUT`                |
| Option    | NFO      | `NIFTY2412523000CE`           |
| Commodity | MCX      | `CRUDEOIL24DECFUT`, `GOLDM...` |
| Currency  | CDS      | `USDINR24DECFUT`              |

Exact symbols change by expiry; in live mode the agent looks them up in Zerodha's
instrument master. If a symbol isn't found, it tells you.

## Important design notes & limits

- **Stop-loss handling.** Live mode uses **native exchange SL + target orders**
  (see above) so your stop survives a crash. **Paper mode** uses a software stop
  (the engine watches price and exits) — fine for testing, but note the native
  path only engages with a real Kite connection, so it can't be exercised offline.
- **Fills are optimistic** in paper mode (filled at the tick price). Real fills
  have slippage, partial fills, and rejections.
- **SL-M / order types** must be enabled for your segment; some segments restrict
  SL-M — if a native order is rejected, the agent falls back to software and logs it.
- **Regulatory**: automated order placement on retail accounts is subject to
  SEBI / exchange algo-trading rules. Use this responsibly and within your
  broker's and the regulator's terms.
- **Daily login**: Kite access tokens expire every day; re-run the login flow.
- **One process**: run a single instance; multiple instances would duplicate orders.

## Project layout

```
app/
  config.py            # .env settings
  main.py              # FastAPI app, routes, bootstrap, Kite login flow
  broker/              # paper + live (Kite) order execution
  market/              # price feed (simulated + Kite websocket) + symbol lookup
  engine/              # setup model + the trading engine (lifecycle, risk, P&L)
  store/               # JSON persistence of setups
  static/              # dashboard (HTML/CSS/JS)
data/                  # saved setups (gitignored)
```

## Roadmap ideas

- Live trailing stop-loss (modify the resting SL order as price moves).
- Indicator-based strategies (MA crossover, RSI, breakout) as plug-in modules.
- Reconcile positions/fills from the Kite order book.
- Backtesting on historical data.
- Telegram/email alerts on entry/exit.
