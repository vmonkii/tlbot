"""
Master instrument catalog for the bot.

Covers:
  - Major Crypto (24/7, priced via Binance public REST)
  - Major FX pairs
  - Major Indices (CFD)
  - Major Metals
  - Major Energy
  - Major CME Futures (ES, NQ, GC, CL, etc.)

Each instrument carries:
  - key:        unique identifier used in callback_data
  - label:      human-friendly name shown on Telegram buttons
  - category:   one of crypto / fx / indices / metals / energy / futures
  - default_qty:reasonable starting quantity
  - tick_size:  price increment used for P/L math
  - tick_value: $ value per tick (per 1 unit) for the paper engine
  - open_24_7:  True for crypto, False for traditional markets
  - aliases:    per-broker symbol mapping (tradovate, tradelocker, ninjatrader,
                crypto_paper, yahoo)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable


@dataclass(frozen=True)
class Instrument:
    key: str
    label: str
    category: str          # crypto | fx | indices | metals | energy | futures
    default_qty: float
    tick_size: float
    tick_value: float
    open_24_7: bool
    aliases: dict[str, str] = field(default_factory=dict)

    @property
    def default_symbol(self) -> str:
        # canonical key used by the bot UI / database
        return self.aliases.get("default", self.key.upper())


# ---------------------------------------------------------------- CRYPTO ---

CRYPTO_INSTRUMENTS: list[Instrument] = [
    Instrument(
        key="btcusdt", label="₿ BTC / USDT",
        category="crypto", default_qty=0.001,
        tick_size=0.5, tick_value=0.5, open_24_7=True,
        aliases={"default": "BTCUSDT", "crypto_paper": "BTCUSDT",
                 "tradelocker": "BTCUSD", "yahoo": "BTC-USD"},
    ),
    Instrument(
        key="ethusdt", label="Ξ ETH / USDT",
        category="crypto", default_qty=0.01,
        tick_size=0.1, tick_value=0.1, open_24_7=True,
        aliases={"default": "ETHUSDT", "crypto_paper": "ETHUSDT",
                 "tradelocker": "ETHUSD", "yahoo": "ETH-USD"},
    ),
    Instrument(
        key="solusdt", label="◎ SOL / USDT",
        category="crypto", default_qty=0.1,
        tick_size=0.01, tick_value=0.01, open_24_7=True,
        aliases={"default": "SOLUSDT", "crypto_paper": "SOLUSDT",
                 "tradelocker": "SOLUSD", "yahoo": "SOL-USD"},
    ),
    Instrument(
        key="bnbusdt", label="BNB / USDT",
        category="crypto", default_qty=0.05,
        tick_size=0.01, tick_value=0.01, open_24_7=True,
        aliases={"default": "BNBUSDT", "crypto_paper": "BNBUSDT",
                 "tradelocker": "BNBUSD", "yahoo": "BNB-USD"},
    ),
    Instrument(
        key="xrpusdt", label="XRP / USDT",
        category="crypto", default_qty=10.0,
        tick_size=0.0001, tick_value=0.0001, open_24_7=True,
        aliases={"default": "XRPUSDT", "crypto_paper": "XRPUSDT",
                 "tradelocker": "XRPUSD", "yahoo": "XRP-USD"},
    ),
    Instrument(
        key="dogeusdt", label="Ð DOGE / USDT",
        category="crypto", default_qty=50.0,
        tick_size=0.00001, tick_value=0.00001, open_24_7=True,
        aliases={"default": "DOGEUSDT", "crypto_paper": "DOGEUSDT",
                 "tradelocker": "DOGEUSD", "yahoo": "DOGE-USD"},
    ),
    Instrument(
        key="adausdt", label="ADA / USDT",
        category="crypto", default_qty=20.0,
        tick_size=0.0001, tick_value=0.0001, open_24_7=True,
        aliases={"default": "ADAUSDT", "crypto_paper": "ADAUSDT",
                 "tradelocker": "ADAUSD", "yahoo": "ADA-USD"},
    ),
    Instrument(
        key="avaxusdt", label="AVAX / USDT",
        category="crypto", default_qty=0.5,
        tick_size=0.01, tick_value=0.01, open_24_7=True,
        aliases={"default": "AVAXUSDT", "crypto_paper": "AVAXUSDT",
                 "tradelocker": "AVAXUSD", "yahoo": "AVAX-USD"},
    ),
    Instrument(
        key="linkusdt", label="LINK / USDT",
        category="crypto", default_qty=1.0,
        tick_size=0.001, tick_value=0.001, open_24_7=True,
        aliases={"default": "LINKUSDT", "crypto_paper": "LINKUSDT",
                 "tradelocker": "LINKUSD", "yahoo": "LINK-USD"},
    ),
    Instrument(
        key="ltcusdt", label="LTC / USDT",
        category="crypto", default_qty=0.1,
        tick_size=0.01, tick_value=0.01, open_24_7=True,
        aliases={"default": "LTCUSDT", "crypto_paper": "LTCUSDT",
                 "tradelocker": "LTCUSD", "yahoo": "LTC-USD"},
    ),
    Instrument(
        key="maticusdt", label="MATIC / USDT",
        category="crypto", default_qty=20.0,
        tick_size=0.0001, tick_value=0.0001, open_24_7=True,
        aliases={"default": "MATICUSDT", "crypto_paper": "MATICUSDT",
                 "tradelocker": "MATICUSD", "yahoo": "MATIC-USD"},
    ),
    Instrument(
        key="dotusdt", label="DOT / USDT",
        category="crypto", default_qty=1.0,
        tick_size=0.01, tick_value=0.01, open_24_7=True,
        aliases={"default": "DOTUSDT", "crypto_paper": "DOTUSDT",
                 "tradelocker": "DOTUSD", "yahoo": "DOT-USD"},
    ),
]

# ---------------------------------------------------------------- FX -------

FX_INSTRUMENTS: list[Instrument] = [
    Instrument(key="eurusd", label="EUR / USD", category="fx",
               default_qty=0.01, tick_size=0.00001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "EURUSD", "tradelocker": "EURUSD",
                        "yahoo": "EURUSD=X"}),
    Instrument(key="gbpusd", label="GBP / USD", category="fx",
               default_qty=0.01, tick_size=0.00001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "GBPUSD", "tradelocker": "GBPUSD",
                        "yahoo": "GBPUSD=X"}),
    Instrument(key="usdjpy", label="USD / JPY", category="fx",
               default_qty=0.01, tick_size=0.001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "USDJPY", "tradelocker": "USDJPY",
                        "yahoo": "USDJPY=X"}),
    Instrument(key="usdchf", label="USD / CHF", category="fx",
               default_qty=0.01, tick_size=0.00001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "USDCHF", "tradelocker": "USDCHF",
                        "yahoo": "USDCHF=X"}),
    Instrument(key="audusd", label="AUD / USD", category="fx",
               default_qty=0.01, tick_size=0.00001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "AUDUSD", "tradelocker": "AUDUSD",
                        "yahoo": "AUDUSD=X"}),
    Instrument(key="usdcad", label="USD / CAD", category="fx",
               default_qty=0.01, tick_size=0.00001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "USDCAD", "tradelocker": "USDCAD",
                        "yahoo": "USDCAD=X"}),
    Instrument(key="nzdusd", label="NZD / USD", category="fx",
               default_qty=0.01, tick_size=0.00001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "NZDUSD", "tradelocker": "NZDUSD",
                        "yahoo": "NZDUSD=X"}),
    Instrument(key="eurjpy", label="EUR / JPY", category="fx",
               default_qty=0.01, tick_size=0.001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "EURJPY", "tradelocker": "EURJPY",
                        "yahoo": "EURJPY=X"}),
    Instrument(key="gbpjpy", label="GBP / JPY", category="fx",
               default_qty=0.01, tick_size=0.001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "GBPJPY", "tradelocker": "GBPJPY",
                        "yahoo": "GBPJPY=X"}),
    Instrument(key="eurgbp", label="EUR / GBP", category="fx",
               default_qty=0.01, tick_size=0.00001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "EURGBP", "tradelocker": "EURGBP",
                        "yahoo": "EURGBP=X"}),
]

# ---------------------------------------------------------------- INDICES --

INDICES_INSTRUMENTS: list[Instrument] = [
    Instrument(key="nas100", label="NAS100 (US100)", category="indices",
               default_qty=0.10, tick_size=0.25, tick_value=0.25,
               open_24_7=False,
               aliases={"default": "NAS100", "tradelocker": "NAS100",
                        "yahoo": "^NDX"}),
    Instrument(key="us30", label="US30 (Dow)", category="indices",
               default_qty=0.10, tick_size=1.0, tick_value=1.0,
               open_24_7=False,
               aliases={"default": "US30", "tradelocker": "US30",
                        "yahoo": "^DJI"}),
    Instrument(key="spx500", label="SPX500 (US500)", category="indices",
               default_qty=0.10, tick_size=0.25, tick_value=0.25,
               open_24_7=False,
               aliases={"default": "SPX500", "tradelocker": "SPX500",
                        "yahoo": "^GSPC"}),
    Instrument(key="ger40", label="GER40 (DAX)", category="indices",
               default_qty=0.10, tick_size=0.5, tick_value=0.5,
               open_24_7=False,
               aliases={"default": "GER40", "tradelocker": "GER40",
                        "yahoo": "^GDAXI"}),
    Instrument(key="uk100", label="UK100 (FTSE)", category="indices",
               default_qty=0.10, tick_size=0.5, tick_value=0.5,
               open_24_7=False,
               aliases={"default": "UK100", "tradelocker": "UK100",
                        "yahoo": "^FTSE"}),
    Instrument(key="jp225", label="JP225 (Nikkei)", category="indices",
               default_qty=0.10, tick_size=5.0, tick_value=0.5,
               open_24_7=False,
               aliases={"default": "JP225", "tradelocker": "JP225",
                        "yahoo": "^N225"}),
]

# ---------------------------------------------------------------- METALS ---

METALS_INSTRUMENTS: list[Instrument] = [
    Instrument(key="xauusd", label="XAU/USD (Gold)", category="metals",
               default_qty=0.01, tick_size=0.01, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "XAUUSD", "tradelocker": "XAUUSD",
                        "yahoo": "GC=F"}),
    Instrument(key="xagusd", label="XAG/USD (Silver)", category="metals",
               default_qty=0.10, tick_size=0.001, tick_value=0.05,
               open_24_7=False,
               aliases={"default": "XAGUSD", "tradelocker": "XAGUSD",
                        "yahoo": "SI=F"}),
]

# ---------------------------------------------------------------- ENERGY ---

ENERGY_INSTRUMENTS: list[Instrument] = [
    Instrument(key="wti", label="WTI Crude Oil", category="energy",
               default_qty=0.10, tick_size=0.01, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "USOIL", "tradelocker": "USOIL",
                        "yahoo": "CL=F"}),
    Instrument(key="brent", label="Brent Oil", category="energy",
               default_qty=0.10, tick_size=0.01, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "UKOIL", "tradelocker": "UKOIL",
                        "yahoo": "BZ=F"}),
    Instrument(key="natgas", label="Nat Gas", category="energy",
               default_qty=0.10, tick_size=0.001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "NATGAS", "tradelocker": "NATGAS",
                        "yahoo": "NG=F"}),
]

# ---------------------------------------------------------------- FUTURES --

FUTURES_INSTRUMENTS: list[Instrument] = [
    Instrument(key="mes", label="MES (Micro S&P)", category="futures",
               default_qty=1.0, tick_size=0.25, tick_value=1.25,
               open_24_7=False,
               aliases={"default": "MESM6", "tradovate": "MESM6",
                        "tradelocker": "SPX500",
                        "yahoo": "ES=F"}),
    Instrument(key="es", label="ES (S&P 500)", category="futures",
               default_qty=1.0, tick_size=0.25, tick_value=12.50,
               open_24_7=False,
               aliases={"default": "ESM6", "tradovate": "ESM6",
                        "tradelocker": "SPX500",
                        "yahoo": "ES=F"}),
    Instrument(key="mnq", label="MNQ (Micro Nasdaq)", category="futures",
               default_qty=1.0, tick_size=0.25, tick_value=0.50,
               open_24_7=False,
               aliases={"default": "MNQM6", "tradovate": "MNQM6",
                        "tradelocker": "NAS100",
                        "yahoo": "NQ=F"}),
    Instrument(key="nq", label="NQ (Nasdaq)", category="futures",
               default_qty=1.0, tick_size=0.25, tick_value=5.0,
               open_24_7=False,
               aliases={"default": "NQM6", "tradovate": "NQM6",
                        "tradelocker": "NAS100",
                        "yahoo": "NQ=F"}),
    Instrument(key="mgc", label="MGC (Micro Gold)", category="futures",
               default_qty=1.0, tick_size=0.1, tick_value=1.0,
               open_24_7=False,
               aliases={"default": "MGCM6", "tradovate": "MGCM6",
                        "tradelocker": "XAUUSD",
                        "yahoo": "GC=F"}),
    Instrument(key="gc", label="GC (Gold)", category="futures",
               default_qty=1.0, tick_size=0.1, tick_value=10.0,
               open_24_7=False,
               aliases={"default": "GCM6", "tradovate": "GCM6",
                        "tradelocker": "XAUUSD",
                        "yahoo": "GC=F"}),
    Instrument(key="cl", label="CL (Crude Oil)", category="futures",
               default_qty=1.0, tick_size=0.01, tick_value=10.0,
               open_24_7=False,
               aliases={"default": "CLM6", "tradovate": "CLM6",
                        "yahoo": "CL=F"}),
    Instrument(key="mcl", label="MCL (Micro Crude)", category="futures",
               default_qty=1.0, tick_size=0.01, tick_value=1.0,
               open_24_7=False,
               aliases={"default": "MCLM6", "tradovate": "MCLM6",
                        "yahoo": "CL=F"}),
]

# ---------------------------------------------------------------- INDEX ---

ALL_INSTRUMENTS: list[Instrument] = (
    CRYPTO_INSTRUMENTS
    + FX_INSTRUMENTS
    + INDICES_INSTRUMENTS
    + METALS_INSTRUMENTS
    + ENERGY_INSTRUMENTS
    + FUTURES_INSTRUMENTS
)

INSTRUMENTS_BY_KEY: dict[str, Instrument] = {i.key: i for i in ALL_INSTRUMENTS}

CATEGORIES: list[str] = ["crypto", "fx", "indices", "metals", "energy", "futures"]

CATEGORY_LABEL: dict[str, str] = {
    "crypto":  "₿ Crypto (24/7)",
    "fx":      "💱 Forex (Major)",
    "indices": "📈 Indices",
    "metals":  "🥇 Metals",
    "energy":  "🛢 Energy",
    "futures": "📊 CME Futures",
}


def instruments_by_category(category: str) -> list[Instrument]:
    return [i for i in ALL_INSTRUMENTS if i.category == category]


# ---------------------------------------------------- TRADELOCKER ALIASES --
# TradeLocker servers list CFDs, not CME contracts. This maps each futures
# root to the CFD that tracks the same market. It maps the SYMBOL only:
# one futures contract is NOT the same size as one CFD lot.
TRADELOCKER_FUTURES_MAP: dict[str, str] = {
    "MGC": "XAUUSD", "GC": "XAUUSD",
    "MES": "SPX500", "ES": "SPX500",
    "MNQ": "NAS100", "NQ": "NAS100",
}

# Names different brokers use for the same CFD, in preference order.
TRADELOCKER_CFD_NAMES: dict[str, tuple[str, ...]] = {
    "XAUUSD": ("XAUUSD", "GOLD"),
    "SPX500": ("SPX500", "US500"),
    "NAS100": ("NAS100", "US100", "USTEC"),
}

# Root, optionally followed by: MESZ6 / MESZ26, MES1!, ES=F, MES 12-26.
_FUTURES_SYMBOL_RE = re.compile(
    r"^(MGC|GC|MES|ES|MNQ|NQ)(?:[FGHJKMNQUVXZ]\d{1,2}|\d!|=F| \d{2}-\d{2})?$"
)


def futures_root(symbol: str) -> str | None:
    """Return MGC/GC/MES/ES/MNQ/NQ for any spelling of those contracts."""
    text = (symbol or "").strip().upper().split(":")[-1]  # drop "CME_MINI:"
    match = _FUTURES_SYMBOL_RE.match(text)
    return match.group(1) if match else None


def tradelocker_names(symbol: str) -> tuple[str, ...]:
    """CFD names to try on TradeLocker, or () if the symbol has no mapping."""
    text = (symbol or "").strip().upper()
    root = futures_root(text)
    if root:
        return TRADELOCKER_CFD_NAMES[TRADELOCKER_FUTURES_MAP[root]]
    for names in TRADELOCKER_CFD_NAMES.values():
        if text in names:
            # Keep the caller's spelling first.
            return (text, *(n for n in names if n != text))
    return ()


def find_instrument(symbol: str) -> Instrument | None:
    """Lookup an instrument by symbol, key, or any per-broker alias.

    Examples that all resolve to the BTC instrument:
        BTCUSDT (Binance/default)
        BTCUSD  (TradeLocker)
        BTC-USD (Yahoo)
        BTC     (bare coin)
        btcusdt (key)
    """
    if not symbol:
        return None
    upper = symbol.upper()
    lower = symbol.lower()
    if lower in INSTRUMENTS_BY_KEY:
        return INSTRUMENTS_BY_KEY[lower]
    for inst in ALL_INSTRUMENTS:
        if inst.default_symbol.upper() == upper:
            return inst
        for v in inst.aliases.values():
            if v.upper() == upper:
                return inst
    # Bare-coin shortcut: BTC -> btcusdt, ETH -> ethusdt, etc.
    for inst in CRYPTO_INSTRUMENTS:
        coin = inst.key.replace("usdt", "").upper()
        if upper == coin:
            return inst
    # XXX_USD pattern fallback (TradeLocker style)
    if upper.endswith("USD") and not upper.endswith("USDT"):
        coin = upper[:-3]
        for inst in CRYPTO_INSTRUMENTS:
            if inst.key.replace("usdt", "").upper() == coin:
                return inst
    # Other contract months / chart spellings: MESZ6, MNQ1!, CME:GC1!
    root = futures_root(symbol)
    if root:
        return INSTRUMENTS_BY_KEY[root.lower()]
    # Alternate CFD names: US500, US100, USTEC, GOLD
    for canonical, names in TRADELOCKER_CFD_NAMES.items():
        if upper in names:
            return INSTRUMENTS_BY_KEY[canonical.lower()]
    return None


def symbol_for_broker(inst: Instrument, broker: str) -> str:
    """Translate the canonical symbol to the broker-specific symbol."""
    return inst.aliases.get(broker, inst.default_symbol)


def binance_symbol_for(symbol: str) -> str | None:
    """Map any crypto symbol to a Binance ticker (e.g. BTC -> BTCUSDT)."""
    if not symbol:
        return None
    upper = symbol.upper()
    inst = find_instrument(symbol)
    if inst is not None and inst.category == "crypto":
        return inst.aliases.get("crypto_paper", inst.default_symbol)
    if upper.endswith("USDT"):
        return upper
    if upper.endswith("USD"):
        return upper.replace("USD", "USDT")
    return None


__all__: Iterable[str] = (
    "Instrument",
    "ALL_INSTRUMENTS",
    "INSTRUMENTS_BY_KEY",
    "CATEGORIES",
    "CATEGORY_LABEL",
    "CRYPTO_INSTRUMENTS",
    "FX_INSTRUMENTS",
    "INDICES_INSTRUMENTS",
    "METALS_INSTRUMENTS",
    "ENERGY_INSTRUMENTS",
    "FUTURES_INSTRUMENTS",
    "instruments_by_category",
    "find_instrument",
    "symbol_for_broker",
    "binance_symbol_for",
    "TRADELOCKER_FUTURES_MAP",
    "futures_root",
    "tradelocker_names",
)
