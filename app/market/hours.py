"""Indian exchange trading hours (IST), used to gate the engine so it only acts
during real market sessions.

Times are computed in IST (UTC+5:30) regardless of the server's own timezone.
Session windows (normal sessions; pre-open and special sessions are not modelled):
  * Equity & equity derivatives  (NSE, BSE, NFO, BFO) : 09:15 - 15:30
  * Currency derivatives          (CDS, BCD)           : 09:00 - 17:00
  * Commodities                   (MCX)                : 09:00 - 23:30

NOTE: trading holidays are NOT modelled here — only weekends and daily windows.
On an exchange holiday the guard will still think the market is open. For paper
testing that is acceptable; wire in a holiday calendar for production use.
"""
from __future__ import annotations

import datetime as _dt

IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))

# exchange -> (open_minute, close_minute) from midnight IST
_SEGMENTS = {
    "NSE": (9 * 60 + 15, 15 * 60 + 30),
    "BSE": (9 * 60 + 15, 15 * 60 + 30),
    "NFO": (9 * 60 + 15, 15 * 60 + 30),
    "BFO": (9 * 60 + 15, 15 * 60 + 30),
    "CDS": (9 * 60, 17 * 60),
    "BCD": (9 * 60, 17 * 60),
    "MCX": (9 * 60, 23 * 60 + 30),
}
_DEFAULT = (9 * 60 + 15, 15 * 60 + 30)


def now_ist() -> _dt.datetime:
    return _dt.datetime.now(IST)


def _window(exchange: str) -> tuple[int, int]:
    return _SEGMENTS.get((exchange or "").upper(), _DEFAULT)


def _hhmm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def is_open(exchange: str, now: _dt.datetime | None = None) -> bool:
    now = now or now_ist()
    if now.weekday() >= 5:        # Sat/Sun
        return False
    o, c = _window(exchange)
    m = now.hour * 60 + now.minute
    return o <= m < c


def status(exchange: str, now: _dt.datetime | None = None) -> dict:
    now = now or now_ist()
    o, c = _window(exchange)
    weekend = now.weekday() >= 5
    opened = is_open(exchange, now)
    return {
        "exchange": (exchange or "").upper(),
        "open": opened,
        "weekend": weekend,
        "hours": f"{_hhmm(o)}-{_hhmm(c)} IST",
        "opens_at": _hhmm(o),
        "now_ist": now.strftime("%a %H:%M"),
    }
