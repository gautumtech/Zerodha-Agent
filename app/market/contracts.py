"""Contract value multipliers.

On NSE/BSE equity and F&O, Kite quantities are already in units (shares, or
lot x lot-size), so a 1-point move is worth Rs.1 per unit: multiplier 1.

On currency (CDS/BCD) and commodity (MCX) segments, Kite quantities are in
LOTS. One lot is a fixed amount of the underlying, while the price is quoted
per smaller unit, so a 1-point move per lot is worth `multiplier` rupees:

    P&L = (exit - entry) x lots x multiplier

Values come from the exchange contract specifications (Dec 2026). Exchanges
revise contracts occasionally; check the current MCX/NSE spec sheets if one
changes. Anything not listed is refused rather than guessed.
"""
from __future__ import annotations

import re
from typing import Optional

LOT_SEGMENTS = {"CDS", "BCD", "MCX"}

# lot size / price quotation unit
_CURRENCY = {
    "USDINR": 1000,     # 1,000 USD, quoted per 1 USD
    "EURINR": 1000,     # 1,000 EUR, quoted per 1 EUR
    "GBPINR": 1000,     # 1,000 GBP, quoted per 1 GBP
    "JPYINR": 1000,     # 1,00,000 JPY, quoted per 100 JPY
}

_MCX = {
    "CRUDEOIL": 100,      # 100 barrels, Rs per barrel
    "CRUDEOILM": 10,      # 10 barrels
    "NATURALGAS": 1250,   # 1,250 mmBtu, Rs per mmBtu
    "NATGASMINI": 250,    # 250 mmBtu
    "GOLD": 100,          # 1 kg, Rs per 10 g
    "GOLDM": 10,          # 100 g, Rs per 10 g
    "GOLDTEN": 1,         # 10 g, Rs per 10 g
    "GOLDGUINEA": 1,      # 8 g, Rs per 8 g
    "GOLDPETAL": 1,       # 1 g, Rs per 1 g
    "SILVER": 30,         # 30 kg, Rs per kg
    "SILVERM": 5,         # 5 kg
    "SILVERMIC": 1,       # 1 kg
    "COPPER": 2500,       # 2,500 kg, Rs per kg
    "ZINC": 5000,         # 5 tonnes, Rs per kg
    "ZINCMINI": 1000,     # 1 tonne
    "LEAD": 5000,
    "LEADMINI": 1000,
    "ALUMINIUM": 5000,
    "ALUMINI": 1000,
    "NICKEL": 1500,       # 1,500 kg, Rs per kg
}


def underlying_from_symbol(tradingsymbol: str) -> str:
    """Leading letters of a symbol, e.g. CRUDEOIL27JAN6000CE -> CRUDEOIL."""
    m = re.match(r"[A-Z]+", (tradingsymbol or "").upper())
    return m.group(0) if m else ""


def multiplier(exchange: str, underlying: str) -> Optional[float]:
    """Rupees per 1-point move per unit of Kite quantity; None if unknown."""
    ex = (exchange or "").upper()
    if ex not in LOT_SEGMENTS:
        return 1.0
    table = _MCX if ex == "MCX" else _CURRENCY
    val = table.get((underlying or "").upper())
    return float(val) if val else None
