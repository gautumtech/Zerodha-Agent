"""Resolve a (exchange, tradingsymbol) pair to a Kite instrument_token, and
serve an option chain (strikes + expiries) so the dashboard can offer strike
dropdowns instead of free-typed option symbols.

In live mode we download Zerodha's instrument master (once per day) and look up
the token / build the chain from the real contracts. In offline/paper mode we
assign a stable synthetic token and synthesize a plausible strike ladder so the
rest of the system behaves identically for testing.
"""
from __future__ import annotations

import datetime as _dt
import logging
import zlib
from typing import Dict, List, Optional, Tuple

from . import contracts

log = logging.getLogger("instruments")

# underlying -> (strike step, rough base strike) used only to synthesize a
# paper-mode chain. Live mode uses the real contracts and ignores this.
_SYNTH_SPEC = {
    "NIFTY": (50, 24000),
    "BANKNIFTY": (100, 51000),
    "FINNIFTY": (50, 23500),
    "MIDCPNIFTY": (25, 12000),
    "SENSEX": (100, 80000),
    "BANKEX": (100, 58000),
    "CRUDEOIL": (50, 6000),
    "GOLD": (100, 72000),
    "SILVER": (100, 90000),
}
# Paper-mode fallback lot sizes (exchange values as of Dec 2026). With a Kite
# login the real lot size of each contract comes from the instrument master.
_SYNTH_LOTS = {"NIFTY": 65, "BANKNIFTY": 30, "FINNIFTY": 60, "MIDCPNIFTY": 120,
               "SENSEX": 20, "BANKEX": 30, "CRUDEOIL": 1, "GOLD": 1, "SILVER": 1}
_MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
           "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]

# Current (2026) expiry rules, used to synthesize a realistic paper-mode chain.
# weekday: Mon=0 ... Sun=6.  weekly=True -> weekly options; else monthly only.
# Since SEBI's Nov-2024 rationalization only NIFTY (NSE) and SENSEX (BSE) have
# weeklies; everything else is monthly. Since Sep-2025: NSE expiries on Tuesday,
# BSE on Thursday. Trading holidays are NOT modelled (weekends only).
_TUE, _THU = 1, 3
_EXPIRY_RULES = {
    "NIFTY": {"weekly": True, "weekday": _TUE},      # NSE weekly, Tuesday
    "SENSEX": {"weekly": True, "weekday": _THU},     # BSE weekly, Thursday
    "BANKNIFTY": {"weekly": False, "weekday": _TUE}, # NSE monthly, last Tuesday
    "FINNIFTY": {"weekly": False, "weekday": _TUE},
    "MIDCPNIFTY": {"weekly": False, "weekday": _TUE},
    "BANKEX": {"weekly": False, "weekday": _THU},    # BSE monthly, last Thursday
    # commodities: monthly (real MCX dates vary by product; last-Tuesday is a
    # rough placeholder for paper testing only).
    "CRUDEOIL": {"weekly": False, "weekday": _TUE},
    "GOLD": {"weekly": False, "weekday": _TUE},
    "SILVER": {"weekly": False, "weekday": _TUE},
}
_DEFAULT_RULE = {"weekly": False, "weekday": _TUE}   # stocks/others: monthly

# Known index underlyings (NSE + BSE), for categorising the dropdown. Everything
# else with options is treated as a stock.
_INDEX_ORDER = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50",
                "SENSEX", "BANKEX", "SENSEX50"]
_INDEX_NAMES = set(_INDEX_ORDER) | {"NIFTYNEXT50", "BSE500", "INDIAVIX"}


_JOIN_WORDS = {"OF", "AND", "THE", "&"}


def _pretty_company(name: str) -> str:
    """'HDFC BANK' -> 'HDFC Bank', 'STATE BANK OF INDIA' -> 'State Bank of India'.
    Words with no vowels (HDFC, TCS, NTPC) are abbreviations and stay in capitals."""
    words = []
    for i, w in enumerate((name or "").split()):
        up = w.upper()
        if i and up in _JOIN_WORDS:
            words.append(w.lower())
        elif w.isalpha() and len(w) <= 5 and not any(c in "AEIOU" for c in up):
            words.append(up)
        else:
            words.append(w.capitalize())
    return " ".join(words)


class InstrumentResolver:
    def __init__(self, kite=None):
        self.kite = kite
        self._cache: Dict[Tuple[str, str], int] = {}
        self._ticks: Dict[Tuple[str, str], float] = {}   # (exch, symbol) -> tick size
        self._lots: Dict[Tuple[str, str], int] = {}      # (exch, symbol) -> lot size
        self._names: Dict[Tuple[str, str], str] = {}     # (exch, symbol) -> underlying name
        self._equities: List[Tuple[str, str, str]] = []  # (exch, symbol, company) for stock search
        # every derivative contract, for the trading-symbol search:
        # exch -> [(symbol, name, type, expiry_iso, strike, lot)]
        self._contracts: Dict[str, List[tuple]] = {}
        # option records for building a chain: exch -> list of dicts
        self._options: Dict[str, List[dict]] = {}
        # futures for "spot" lookup on currency/commodity: exch -> name -> [(expiry, symbol)]
        self._futures: Dict[str, Dict[str, List[Tuple[str, str]]]] = {}
        self._loaded = False

    def _load_live(self) -> None:
        if self._loaded or self.kite is None:
            return
        try:
            for exch in ("NSE", "BSE", "NFO", "MCX", "CDS", "BFO", "BCD"):
                try:
                    for inst in self.kite.instruments(exch):
                        key = (exch, inst["tradingsymbol"].upper())
                        self._cache[key] = int(inst["instrument_token"])
                        if inst.get("name"):
                            self._names[key] = str(inst["name"]).upper()
                        if (exch in ("NSE", "BSE") and (inst.get("instrument_type") or "").upper() == "EQ"
                                and inst.get("segment") in ("NSE", "BSE")):
                            self._equities.append((exch, key[1], str(inst.get("name") or "")))
                        itype_s = (inst.get("instrument_type") or "").upper()
                        if exch in ("NFO", "BFO", "MCX", "CDS", "BCD") and itype_s in ("FUT", "CE", "PE"):
                            ex = inst.get("expiry")
                            self._contracts.setdefault(exch, []).append((
                                key[1], str(inst.get("name") or "").upper(), itype_s,
                                ex.isoformat() if hasattr(ex, "isoformat") else str(ex or ""),
                                float(inst.get("strike") or 0), int(inst.get("lot_size") or 0)))
                        try:
                            lot = int(inst.get("lot_size") or 0)
                            if lot > 0:
                                self._lots[key] = lot
                        except (TypeError, ValueError):
                            pass
                        try:
                            ts = float(inst.get("tick_size") or 0)
                            if ts > 0:
                                self._ticks[key] = ts
                        except (TypeError, ValueError):
                            pass
                        itype = (inst.get("instrument_type") or "").upper()
                        if itype == "FUT":
                            fexp = inst.get("expiry")
                            self._futures.setdefault(exch, {}).setdefault(
                                (inst.get("name") or "").upper(), []).append((
                                    fexp.isoformat() if hasattr(fexp, "isoformat") else str(fexp or ""),
                                    inst["tradingsymbol"].upper()))
                        if itype in ("CE", "PE"):
                            exp = inst.get("expiry")
                            self._options.setdefault(exch, []).append({
                                "name": (inst.get("name") or "").upper(),
                                "strike": float(inst.get("strike") or 0),
                                "type": itype,
                                "expiry": exp.isoformat() if hasattr(exp, "isoformat") else str(exp or ""),
                                "tradingsymbol": inst["tradingsymbol"].upper(),
                                "lot": int(inst.get("lot_size") or 0),
                            })
                except Exception:  # noqa: BLE001
                    log.warning("could not load instruments for %s", exch)
            self._loaded = True
            log.info("Loaded %d live instruments", len(self._cache))
        except Exception:  # noqa: BLE001
            log.exception("instrument master load failed")

    @staticmethod
    def _synthetic_token(exchange: str, tradingsymbol: str) -> int:
        # Deterministic pseudo-token so paper setups keep the same token
        # across restarts. Kept well above real token ranges to avoid clashes.
        raw = f"{exchange}:{tradingsymbol}".upper().encode()
        return 900_000_000 + (zlib.crc32(raw) % 90_000_000)

    def search_stocks(self, query: str, exchange: str = "NSE", limit: int = 12) -> List[dict]:
        """Listed shares matching a query: symbol prefix first, then company name."""
        q = (query or "").strip().upper()
        if not q or self.kite is None:
            return []
        self._load_live()
        exch = (exchange or "NSE").upper()
        pool = [e for e in self._equities if e[0] == exch]
        starts = [e for e in pool if e[1].startswith(q)]
        named = [e for e in pool if not e[1].startswith(q) and q in e[2].upper()]
        starts.sort(key=lambda e: (len(e[1]), e[1]))
        out = (starts + sorted(named, key=lambda e: e[1]))[:limit]
        return [{"exchange": e[0], "symbol": e[1], "name": _pretty_company(e[2])} for e in out]

    def search_instruments(self, query: str, exchange: str = "NSE", limit: int = 15) -> List[dict]:
        """Search any exchange by words, e.g. 'nifty 25700 ce' or 'crudeoil jan fut'.

        Shares (NSE/BSE) match symbol or company. Contracts (NFO/BFO/MCX/CDS)
        match every word against symbol, underlying, CE/PE/FUT, strike and
        expiry month; expired contracts are left out, nearest expiry first.
        """
        exch = (exchange or "NSE").upper()
        if exch in ("NSE", "BSE"):
            return [dict(r, label=r["name"], kind="Share", lot=1) for r in self.search_stocks(query, exch, limit)]
        words = [w for w in (query or "").upper().replace(",", " ").split() if w]
        if not words or self.kite is None:
            return []
        self._load_live()
        today = self._today_iso(exch)
        months = {m: i + 1 for i, m in enumerate(_MONTHS)}
        hits = []
        for sym, name, itype, exp, strike, lot in self._contracts.get(exch, []):
            if exp and exp[:10] < today:
                continue
            mon = _MONTHS[int(exp[5:7]) - 1] if len(exp) >= 7 else ""
            strike_s = (str(int(strike)) if strike == int(strike) else str(strike)) if strike else ""
            hay = f"{sym} {name} {itype} {mon} {strike_s}"
            if all((w in hay) or (w in months and w == mon) for w in words):
                # exact underlying name first (GOLD before GOLDPETAL), then prefix, then the rest
                rank = 0 if name == words[0] else (1 if name.startswith(words[0]) or sym.startswith(words[0]) else 2)
                hits.append((rank, exp, itype != "FUT", strike, sym, name, itype, lot))
        hits.sort()
        out = []
        for _, exp, _, strike, sym, name, itype, lot in hits[:limit]:
            when = ""
            if len(exp) >= 10:
                when = f"{int(exp[8:10])} {_MONTHS[int(exp[5:7]) - 1].title()} {exp[:4]}"
            parts = [name, when]
            if itype in ("CE", "PE"):
                parts.append(f"{strike:,.4f}".rstrip("0").rstrip(".") + f" {itype}")
            else:
                parts.append("future")
            out.append({"exchange": exch, "symbol": sym, "label": " ".join(p for p in parts if p),
                        "kind": {"CE": "Call option", "PE": "Put option"}.get(itype, "Future"), "lot": lot})
        return out

    def company_name(self, exchange: str, tradingsymbol: str) -> str:
        if self.kite is None:
            return ""
        self._load_live()
        return _pretty_company(self._names.get((exchange.upper(), tradingsymbol.upper()), ""))

    def underlying_name(self, exchange: str, tradingsymbol: str) -> str:
        if self.kite is not None:
            self._load_live()
            name = self._names.get((exchange.upper(), tradingsymbol.upper()))
            if name:
                return name
        return contracts.underlying_from_symbol(tradingsymbol)

    def multiplier(self, exchange: str, tradingsymbol: str):
        """Rupees per 1-point move per unit of order quantity (None = unknown)."""
        return contracts.multiplier(exchange, self.underlying_name(exchange, tradingsymbol))

    def lot_size(self, exchange: str, tradingsymbol: str) -> int:
        """Exchange lot size of a contract (0 if unknown, e.g. cash equity)."""
        if self.kite is None:
            return 0
        self._load_live()
        return int(self._lots.get((exchange.upper(), tradingsymbol.upper()), 0))

    def tick_size(self, exchange: str, tradingsymbol: str) -> float:
        """Minimum price step for a contract (orders off the tick are rejected)."""
        exchange, tradingsymbol = exchange.upper(), tradingsymbol.upper()
        if self.kite is not None:
            self._load_live()
            ts = self._ticks.get((exchange, tradingsymbol))
            if ts:
                return ts
        return 0.0025 if exchange in ("CDS", "BCD") else 0.05

    def resolve(self, exchange: str, tradingsymbol: str) -> Optional[int]:
        exchange = exchange.upper()
        tradingsymbol = tradingsymbol.upper()
        if self.kite is not None:
            self._load_live()
            token = self._cache.get((exchange, tradingsymbol))
            if token is not None:
                return token
            log.warning("symbol %s:%s not found in live master", exchange, tradingsymbol)
            return None
        # offline / paper
        return self._synthetic_token(exchange, tradingsymbol)

    # ------------------------------------------------------------------ #
    #  option chain (for strike / expiry dropdowns)
    # ------------------------------------------------------------------ #
    def nearest_future(self, name: str, exchange: str) -> Optional[str]:
        """Tradingsymbol of the nearest not-yet-expired future for a name."""
        if self.kite is None:
            return None
        self._load_live()
        today = self._today_iso(exchange)
        rows = [r for r in self._futures.get(exchange.upper(), {}).get(name.upper(), [])
                if r[0][:10] >= today]
        return min(rows)[1] if rows else None

    # Expiry-day trading ends earlier than "midnight": after this IST time a
    # contract expiring today is dead and should not be offered.
    _EXPIRY_CUTOFF = {"CDS": (12, 30), "BCD": (12, 30), "MCX": (23, 30)}
    _DEFAULT_CUTOFF = (15, 30)          # NFO / BFO / equity

    @classmethod
    def _today_iso(cls, exchange: str = "") -> str:
        """Earliest expiry (ISO date) still tradable on this exchange right now."""
        import datetime as _d
        from . import hours
        now = hours.now_ist()
        h, m = cls._EXPIRY_CUTOFF.get(exchange.upper(), cls._DEFAULT_CUTOFF)
        day = now.date()
        if (now.hour, now.minute) >= (h, m):
            day = day + _d.timedelta(days=1)
        return day.isoformat()

    def underlyings(self, exchange: str = "NFO") -> List[str]:
        """Names that have live (not yet expired) option contracts here."""
        if self.kite is not None:
            self._load_live()
            today = self._today_iso(exchange)
            names = {o["name"] for o in self._options.get(exchange.upper(), [])
                     if o["name"] and (o["expiry"] or "")[:10] >= today}
            return sorted(names)
        return sorted(_SYNTH_SPEC.keys())

    def underlyings_grouped(self, exchange: str = "NFO") -> List[dict]:
        """Underlyings split into categories for a grouped dropdown.

        Index options are listed first (major indices in a sensible order), then
        stock options A-Z. Commodity/currency exchanges get a single group.
        """
        exch = (exchange or "").upper()
        names = self.underlyings(exch)
        if exch in ("MCX",):
            return [{"label": "Commodities", "items": names}]
        if exch in ("CDS", "BCD"):
            # Only real currency pairs (6-letter codes like USDINR). The same
            # segment also lists interest-rate contracts (e.g. 633GS2035 govt
            # bonds), which are not currencies, so they are left out.
            pairs = [n for n in names if len(n) == 6 and n.isalpha()]
            pairs.sort(key=lambda n: (n != "USDINR", n))   # most-traded first
            return [{"label": "Currency pairs", "items": pairs}]
        # equity-derivative exchanges: split index vs stock
        idx = [n for n in names if n in _INDEX_NAMES]
        idx.sort(key=lambda n: (_INDEX_ORDER.index(n) if n in _INDEX_ORDER else 99, n))
        stocks = [n for n in names if n not in _INDEX_NAMES]
        groups: List[dict] = []
        if idx:
            groups.append({"label": "Index options", "items": idx})
        if stocks:
            groups.append({"label": "Stock options", "items": stocks})
        return groups or [{"label": "Underlyings", "items": names}]

    def option_chain(self, underlying: str, exchange: str = "NFO") -> dict:
        """Return {expiries, chain: {expiry: [{strike, ce, pe}]}, synthetic}.

        Live: built from the real contracts. Paper: synthesized ladder.
        """
        underlying = (underlying or "").upper().strip()
        exchange = exchange.upper()
        if self.kite is not None:
            return self._live_chain(underlying, exchange)
        return self._synth_chain(underlying, exchange)

    def _live_chain(self, underlying: str, exchange: str) -> dict:
        self._load_live()
        rows = [o for o in self._options.get(exchange, []) if o["name"] == underlying]
        by_exp: Dict[str, Dict[float, dict]] = {}
        lots_by_exp: Dict[str, int] = {}          # lot size can differ between expiries
        for o in rows:
            slot = by_exp.setdefault(o["expiry"], {}).setdefault(
                o["strike"], {"strike": o["strike"], "ce": "", "pe": ""})
            slot["ce" if o["type"] == "CE" else "pe"] = o["tradingsymbol"]
            if o.get("lot"):
                lots_by_exp[o["expiry"]] = o["lot"]
        # Drop contracts that have already expired — some exchange dumps
        # (notably BSE currency) still carry long-dead expiries.
        today = self._today_iso(exchange)
        expiries = sorted(e for e in by_exp if e and e[:10] >= today)
        chain = {e: [by_exp[e][s] for s in sorted(by_exp[e])] for e in expiries}
        return {"underlying": underlying, "exchange": exchange,
                "expiries": expiries, "chain": chain, "synthetic": False,
                "lots": {e: lots_by_exp.get(e, 0) for e in expiries}}

    def _synth_chain(self, underlying: str, exchange: str) -> dict:
        step, base = _SYNTH_SPEC.get(underlying, (50, 20000))
        # round base to the step grid, then ladder ±20 strikes around it
        atm = round(base / step) * step
        strikes = [atm + (i - 20) * step for i in range(41)]
        expiries = self._synth_expiries(underlying)
        chain: Dict[str, List[dict]] = {}
        for exp in expiries:
            code = self._exp_code(exp)
            chain[exp] = [{
                "strike": k,
                "ce": f"{underlying}{code}{int(k)}CE",
                "pe": f"{underlying}{code}{int(k)}PE",
            } for k in strikes]
        lot = _SYNTH_LOTS.get(underlying, 1)
        return {"underlying": underlying, "exchange": exchange,
                "expiries": expiries, "chain": chain, "synthetic": True,
                "lots": {e: lot for e in expiries}}

    @staticmethod
    def _last_weekday_of_month(year: int, month: int, weekday: int) -> _dt.date:
        nxt = _dt.date(year + 1, 1, 1) if month == 12 else _dt.date(year, month + 1, 1)
        last = nxt - _dt.timedelta(days=1)
        return last - _dt.timedelta(days=(last.weekday() - weekday) % 7)

    @classmethod
    def _synth_expiries(cls, underlying: str) -> List[str]:
        """Upcoming expiries per the current rules for this underlying.

        Weekly underlyings (NIFTY, SENSEX) -> next 6 weekly dates on their
        weekday (which naturally include the monthly = last one of each month).
        Monthly-only underlyings -> last <weekday> of this and the next 5 months.
        """
        rule = _EXPIRY_RULES.get((underlying or "").upper(), _DEFAULT_RULE)
        wd = rule["weekday"]
        today = _dt.date.today()
        out: List[_dt.date] = []
        if rule["weekly"]:
            ahead = (wd - today.weekday()) % 7
            first = today + _dt.timedelta(days=ahead)
            out = [first + _dt.timedelta(weeks=w) for w in range(6)]
        else:
            y, m = today.year, today.month
            while len(out) < 6:
                d = cls._last_weekday_of_month(y, m, wd)
                if d >= today:
                    out.append(d)
                m, y = (1, y + 1) if m == 12 else (m + 1, y)
        return [d.isoformat() for d in out]

    @staticmethod
    def _exp_code(iso: str) -> str:
        try:
            d = _dt.date.fromisoformat(iso)
            return f"{d.day:02d}{_MONTHS[d.month - 1]}{d.year % 100:02d}"
        except ValueError:
            return "EXP"
