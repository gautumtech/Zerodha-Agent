"""Zerodha brokerage & statutory charges estimator.

Rates are approximate and change over time — this is an ESTIMATE for planning.
Always verify against Zerodha's official charges page / contract note:
    https://zerodha.com/charges

Covered segments:
  * "option"           - equity/index options (F&O)
  * "currency_option"  - currency options (CDS / BCD), no STT
  * "currency_future"  - currency futures (CDS / BCD), no STT
  * "equity_intraday"  - equity MIS
  * "equity_delivery"  - equity CNC

A "fill" is one executed order: {"side": "BUY"|"SELL", "value": price*qty}.
For a round trip you pass both the entry fill and the exit fill.
"""
from __future__ import annotations

from typing import List

# ---- rates (fractions of turnover unless noted) -------------------------- #
_BROKERAGE_FLAT = 20.0          # F&O / intraday: flat Rs.20 per executed order
_SEBI = 0.000001                # Rs.10 per crore
_GST = 0.18                     # on (brokerage + txn + sebi)

# options
_OPT_STT_SELL = 0.001           # 0.1% on sell-side premium
_OPT_TXN_NSE = 0.0003503        # NSE option exchange txn charge (premium)
_OPT_TXN_BSE = 0.000325         # BSE (approx)
_OPT_STAMP_BUY = 0.00003        # 0.003% on buy-side premium

# currency options (CDS = NSE, BCD = BSE) — no STT on currency derivatives
_CUR_OPT_TXN_NSE = 0.000311     # 0.0311% of premium
_CUR_OPT_TXN_BSE = 0.00001      # 0.001% of premium
_CUR_IPFT_NSE = 0.00002         # NSE IPFT Rs.2 per lakh of premium
_CUR_STAMP_BUY = 0.000001       # 0.0001% buy side

# currency futures — no STT
_CUR_FUT_TXN_NSE = 0.0000035    # 0.00035%
_CUR_FUT_TXN_BSE = 0.0000045    # 0.00045%

# equity intraday
_EQI_STT_SELL = 0.00025         # 0.025% sell side
_EQI_TXN_NSE = 0.0000297        # 0.00297%
_EQI_STAMP_BUY = 0.00003        # 0.003% buy side

# equity delivery
_EQD_STT = 0.001                # 0.1% both sides
_EQD_TXN_NSE = 0.0000297
_EQD_STAMP_BUY = 0.00015        # 0.015% buy side


def _round2(x: float) -> float:
    return round(x, 2)


def estimate(fills: List[dict], segment: str = "option", exchange: str = "NFO") -> dict:
    """Return a charges breakdown for a set of executed orders (fills)."""
    seg = (segment or "option").lower()
    exch = (exchange or "").upper()
    brokerage = txn = stt = sebi = stamp = turnover = 0.0
    n = 0

    for f in fills:
        v = max(0.0, float(f.get("value", 0.0)))
        if v <= 0:
            continue
        n += 1
        turnover += v
        sell = str(f.get("side", "")).upper() == "SELL"

        if seg == "option":
            brokerage += _BROKERAGE_FLAT
            txn += (_OPT_TXN_BSE if exch in ("BFO", "BSE") else _OPT_TXN_NSE) * v
            sebi += _SEBI * v
            if sell:
                stt += _OPT_STT_SELL * v
            else:
                stamp += _OPT_STAMP_BUY * v
        elif seg == "currency_option":
            brokerage += _BROKERAGE_FLAT
            if exch in ("BCD", "BSE"):
                txn += _CUR_OPT_TXN_BSE * v
            else:
                txn += (_CUR_OPT_TXN_NSE + _CUR_IPFT_NSE) * v
            sebi += _SEBI * v
            if not sell:
                stamp += _CUR_STAMP_BUY * v
        elif seg == "currency_future":
            brokerage += min(_BROKERAGE_FLAT, 0.0003 * v)   # 0.03% or Rs.20
            txn += (_CUR_FUT_TXN_BSE if exch in ("BCD", "BSE") else _CUR_FUT_TXN_NSE) * v
            sebi += _SEBI * v
            if not sell:
                stamp += _CUR_STAMP_BUY * v
        elif seg == "equity_intraday":
            brokerage += min(_BROKERAGE_FLAT, 0.0003 * v)   # 0.03% or Rs.20
            txn += _EQI_TXN_NSE * v
            sebi += _SEBI * v
            if sell:
                stt += _EQI_STT_SELL * v
            else:
                stamp += _EQI_STAMP_BUY * v
        else:  # equity_delivery
            brokerage += 0.0                                # free on Zerodha
            txn += _EQD_TXN_NSE * v
            sebi += _SEBI * v
            stt += _EQD_STT * v                             # both sides
            if not sell:
                stamp += _EQD_STAMP_BUY * v

    gst = _GST * (brokerage + txn + sebi)
    total = brokerage + txn + stt + sebi + stamp + gst
    return {
        "segment": seg,
        "orders": n,
        "turnover": _round2(turnover),
        "brokerage": _round2(brokerage),
        "stt": _round2(stt),
        "exchange_txn": _round2(txn),
        "sebi": _round2(sebi),
        "stamp_duty": _round2(stamp),
        "gst": _round2(gst),
        "total": _round2(total),
    }


def strategy_roundtrip(legs: List[dict], exchange: str = "NFO", segment: str = "") -> dict:
    """Charges for a whole basket round trip.

    legs: [{"action": "BUY"|"SELL", "entry_value": px*qty, "exit_value": px*qty}]
    Entry fills use the leg's action; exit fills use the REVERSE action.
    """
    fills: List[dict] = []
    for l in legs:
        act = str(l.get("action", "BUY")).upper()
        rev = "SELL" if act == "BUY" else "BUY"
        if l.get("entry_value"):
            fills.append({"side": act, "value": l["entry_value"]})
        if l.get("exit_value"):
            fills.append({"side": rev, "value": l["exit_value"]})
    seg = segment or ("currency_option" if (exchange or "").upper() in ("CDS", "BCD") else "option")
    return estimate(fills, segment=seg, exchange=exchange)
