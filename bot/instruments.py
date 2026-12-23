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
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable
from zoneinfo import ZoneInfo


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
    Instrument(key="atomusdt", label="ATOM / USDT", category="crypto", default_qty=5.0,
               tick_size=0.001, tick_value=0.001, open_24_7=True,
               aliases={"default": "ATOMUSDT", "crypto_paper": "ATOMUSDT",
                        "tradelocker": "ATOMUSD", "yahoo": "ATOM-USD"}),
    Instrument(key="nearusdt", label="NEAR / USDT", category="crypto", default_qty=10.0,
               tick_size=0.001, tick_value=0.001, open_24_7=True,
               aliases={"default": "NEARUSDT", "crypto_paper": "NEARUSDT",
                        "tradelocker": "NEARUSD", "yahoo": "NEAR-USD"}),
    Instrument(key="injusdt", label="INJ / USDT", category="crypto", default_qty=1.0,
               tick_size=0.01, tick_value=0.01, open_24_7=True,
               aliases={"default": "INJUSDT", "crypto_paper": "INJUSDT",
                        "tradelocker": "INJUSD", "yahoo": "INJ-USD"}),
    Instrument(key="suiusdt", label="SUI / USDT", category="crypto", default_qty=20.0,
               tick_size=0.0001, tick_value=0.0001, open_24_7=True,
               aliases={"default": "SUIUSDT", "crypto_paper": "SUIUSDT",
                        "tradelocker": "SUIUSD", "yahoo": "SUI-USD"}),
    Instrument(key="aptusdt", label="APT / USDT", category="crypto", default_qty=2.0,
               tick_size=0.01, tick_value=0.01, open_24_7=True,
               aliases={"default": "APTUSDT", "crypto_paper": "APTUSDT",
                        "tradelocker": "APTUSD", "yahoo": "APT-USD"}),
    Instrument(key="arbusdt", label="ARB / USDT", category="crypto", default_qty=20.0,
               tick_size=0.0001, tick_value=0.0001, open_24_7=True,
               aliases={"default": "ARBUSDT", "crypto_paper": "ARBUSDT",
                        "tradelocker": "ARBUSD", "yahoo": "ARB-USD"}),
    Instrument(key="opusdt", label="OP / USDT", category="crypto", default_qty=10.0,
               tick_size=0.0001, tick_value=0.0001, open_24_7=True,
               aliases={"default": "OPUSDT", "crypto_paper": "OPUSDT",
                        "tradelocker": "OPUSD", "yahoo": "OP-USD"}),
    Instrument(key="pepeusdt", label="PEPE / USDT", category="crypto", default_qty=1000000.0,
               tick_size=0.0000001, tick_value=0.0000001, open_24_7=True,
               aliases={"default": "PEPEUSDT", "crypto_paper": "PEPEUSDT",
                        "tradelocker": "PEPEUSD", "yahoo": "PEPE-USD"}),
    Instrument(key="shibusdt", label="SHIB / USDT", category="crypto", default_qty=1000000.0,
               tick_size=0.00000001, tick_value=0.00000001, open_24_7=True,
               aliases={"default": "SHIBUSDT", "crypto_paper": "SHIBUSDT",
                        "tradelocker": "SHIBUSD", "yahoo": "SHIB-USD"}),
    Instrument(key="tonusdt", label="TON / USDT", category="crypto", default_qty=5.0,
               tick_size=0.001, tick_value=0.001, open_24_7=True,
               aliases={"default": "TONUSDT", "crypto_paper": "TONUSDT",
                        "tradelocker": "TONUSD", "yahoo": "TON-USD"}),
    Instrument(key="trxusdt", label="TRX / USDT", category="crypto", default_qty=100.0,
               tick_size=0.00001, tick_value=0.00001, open_24_7=True,
               aliases={"default": "TRXUSDT", "crypto_paper": "TRXUSDT",
                        "tradelocker": "TRXUSD", "yahoo": "TRX-USD"}),
    Instrument(key="bchusdt", label="BCH / USDT", category="crypto", default_qty=0.1,
               tick_size=0.01, tick_value=0.01, open_24_7=True,
               aliases={"default": "BCHUSDT", "crypto_paper": "BCHUSDT",
                        "tradelocker": "BCHUSD", "yahoo": "BCH-USD"}),
    Instrument(key="etcusdt", label="ETC / USDT", category="crypto", default_qty=1.0,
               tick_size=0.001, tick_value=0.001, open_24_7=True,
               aliases={"default": "ETCUSDT", "crypto_paper": "ETCUSDT",
                        "tradelocker": "ETCUSD", "yahoo": "ETC-USD"}),
    Instrument(key="filusdt", label="FIL / USDT", category="crypto", default_qty=5.0,
               tick_size=0.001, tick_value=0.001, open_24_7=True,
               aliases={"default": "FILUSDT", "crypto_paper": "FILUSDT",
                        "tradelocker": "FILUSD", "yahoo": "FIL-USD"}),
    Instrument(key="hbarusdt", label="HBAR / USDT", category="crypto", default_qty=100.0,
               tick_size=0.00001, tick_value=0.00001, open_24_7=True,
               aliases={"default": "HBARUSDT", "crypto_paper": "HBARUSDT",
                        "tradelocker": "HBARUSD", "yahoo": "HBAR-USD"}),
    Instrument(key="icpusdt", label="ICP / USDT", category="crypto", default_qty=2.0,
               tick_size=0.001, tick_value=0.001, open_24_7=True,
               aliases={"default": "ICPUSDT", "crypto_paper": "ICPUSDT",
                        "tradelocker": "ICPUSD", "yahoo": "ICP-USD"}),
    Instrument(key="uniusdt", label="UNI / USDT", category="crypto", default_qty=5.0,
               tick_size=0.001, tick_value=0.001, open_24_7=True,
               aliases={"default": "UNIUSDT", "crypto_paper": "UNIUSDT",
                        "tradelocker": "UNIUSD", "yahoo": "UNI-USD"}),
    Instrument(key="aaveusdt", label="AAVE / USDT", category="crypto", default_qty=0.5,
               tick_size=0.01, tick_value=0.01, open_24_7=True,
               aliases={"default": "AAVEUSDT", "crypto_paper": "AAVEUSDT",
                        "tradelocker": "AAVEUSD", "yahoo": "AAVE-USD"}),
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
    Instrument(key="audjpy", label="AUD / JPY", category="fx",
               default_qty=0.01, tick_size=0.001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "AUDJPY", "tradelocker": "AUDJPY",
                        "yahoo": "AUDJPY=X"}),
    Instrument(key="nzdjpy", label="NZD / JPY", category="fx",
               default_qty=0.01, tick_size=0.001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "NZDJPY", "tradelocker": "NZDJPY",
                        "yahoo": "NZDJPY=X"}),
    Instrument(key="eurchf", label="EUR / CHF", category="fx",
               default_qty=0.01, tick_size=0.00001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "EURCHF", "tradelocker": "EURCHF",
                        "yahoo": "EURCHF=X"}),
    Instrument(key="gbpchf", label="GBP / CHF", category="fx",
               default_qty=0.01, tick_size=0.00001, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "GBPCHF", "tradelocker": "GBPCHF",
                        "yahoo": "GBPCHF=X"}),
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
    Instrument(key="us2000", label="US2000 (Russell)", category="indices",
               default_qty=0.10, tick_size=0.25, tick_value=0.25,
               open_24_7=False,
               aliases={"default": "US2000", "tradelocker": "US2000",
                        "yahoo": "^RUT"}),
    Instrument(key="fra40", label="FRA40 (CAC40)", category="indices",
               default_qty=0.10, tick_size=0.5, tick_value=0.5,
               open_24_7=False,
               aliases={"default": "FRA40", "tradelocker": "FRA40",
                        "yahoo": "^FCHI"}),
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
    Instrument(key="xptusd", label="XPT/USD (Platinum)", category="metals",
               default_qty=0.01, tick_size=0.01, tick_value=0.10,
               open_24_7=False,
               aliases={"default": "XPTUSD", "tradelocker": "XPTUSD",
                        "yahoo": "PL=F"}),
    Instrument(key="copper", label="COPPER", category="metals",
               default_qty=0.10, tick_size=0.0005, tick_value=0.05,
               open_24_7=False,
               aliases={"default": "COPPER", "tradelocker": "COPPER",
                        "yahoo": "HG=F"}),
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
                        "tradelocker": "USOIL", "yahoo": "CL=F"}),
    Instrument(key="mcl", label="MCL (Micro Crude)", category="futures",
               default_qty=1.0, tick_size=0.01, tick_value=1.0,
               open_24_7=False,
               aliases={"default": "MCLM6", "tradovate": "MCLM6",
                        "tradelocker": "USOIL", "yahoo": "CL=F"}),
    Instrument(key="mym", label="MYM (Micro Dow)", category="futures",
               default_qty=1.0, tick_size=1.0, tick_value=0.50,
               open_24_7=False,
               aliases={"default": "MYMM6", "tradovate": "MYMM6",
                        "tradelocker": "US30", "yahoo": "YM=F"}),
    Instrument(key="ym", label="YM (Dow)", category="futures",
               default_qty=1.0, tick_size=1.0, tick_value=5.0,
               open_24_7=False,
               aliases={"default": "YMM6", "tradovate": "YMM6",
                        "tradelocker": "US30", "yahoo": "YM=F"}),
    Instrument(key="m2k", label="M2K (Micro Russell)", category="futures",
               default_qty=1.0, tick_size=0.1, tick_value=0.50,
               open_24_7=False,
               aliases={"default": "M2KM6", "tradovate": "M2KM6",
                        "tradelocker": "US2000", "yahoo": "RTY=F"}),
    Instrument(key="rty", label="RTY (Russell 2000)", category="futures",
               default_qty=1.0, tick_size=0.1, tick_value=5.0,
               open_24_7=False,
               aliases={"default": "RTYM6", "tradovate": "RTYM6",
                        "tradelocker": "US2000", "yahoo": "RTY=F"}),
    Instrument(key="si", label="SI (Silver)", category="futures",
               default_qty=1.0, tick_size=0.005, tick_value=25.0,
               open_24_7=False,
               aliases={"default": "SIM6", "tradovate": "SIM6",
                        "tradelocker": "XAGUSD", "yahoo": "SI=F"}),
    Instrument(key="ng", label="NG (Nat Gas)", category="futures",
               default_qty=1.0, tick_size=0.001, tick_value=10.0,
               open_24_7=False,
               aliases={"default": "NGM6", "tradovate": "NGM6",
                        "tradelocker": "NATGAS", "yahoo": "NG=F"}),
    # Micro crypto and micro FX futures: Tradovate futures equivalent of the
    # spot/CFD tickers in the default AllOut basket.
    Instrument(key="mbt", label="MBT (Micro Bitcoin)", category="futures",
               default_qty=1.0, tick_size=5.0, tick_value=0.50,
               open_24_7=False,
               aliases={"default": "MBTM6", "tradovate": "MBTM6",
                        "tradelocker": "BTCUSD", "yahoo": "BTC-USD"}),
    Instrument(key="met", label="MET (Micro Ether)", category="futures",
               default_qty=1.0, tick_size=0.5, tick_value=0.05,
               open_24_7=False,
               aliases={"default": "METM6", "tradovate": "METM6",
                        "tradelocker": "ETHUSD", "yahoo": "ETH-USD"}),
    Instrument(key="m6e", label="M6E (Micro EUR/USD)", category="futures",
               default_qty=1.0, tick_size=0.0001, tick_value=1.25,
               open_24_7=False,
               aliases={"default": "M6EM6", "tradovate": "M6EM6",
                        "tradelocker": "EURUSD", "yahoo": "EURUSD=X"}),
    Instrument(key="m6b", label="M6B (Micro GBP/USD)", category="futures",
               default_qty=1.0, tick_size=0.0001, tick_value=0.625,
               open_24_7=False,
               aliases={"default": "M6BM6", "tradovate": "M6BM6",
                        "tradelocker": "GBPUSD", "yahoo": "GBPUSD=X"}),
    Instrument(key="m6a", label="M6A (Micro AUD/USD)", category="futures",
               default_qty=1.0, tick_size=0.0001, tick_value=0.625,
               open_24_7=False,
               aliases={"default": "M6AM6", "tradovate": "M6AM6",
                        "tradelocker": "AUDUSD", "yahoo": "AUDUSD=X"}),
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
    "MYM": "US30", "YM": "US30",
    "M2K": "US2000", "RTY": "US2000",
    "SI": "XAGUSD", "SIL": "XAGUSD",
    "CL": "USOIL", "MCL": "USOIL",
    "NG": "NATGAS",
}

# Names different brokers use for the same CFD, in preference order.
TRADELOCKER_CFD_NAMES: dict[str, tuple[str, ...]] = {
    "XAUUSD": ("XAUUSD", "GOLD"),
    "XAGUSD": ("XAGUSD", "SILVER"),
    "SPX500": ("SPX500", "US500"),
    "NAS100": ("NAS100", "US100", "USTEC"),
    "US30": ("US30", "DJ30", "DOW"),
    "US2000": ("US2000", "RUT", "RUSSELL2000"),
    "NATGAS": ("NATGAS", "NGAS", "NATURALGAS"),
    "USOIL": ("USOIL", "WTI", "CRUDE"),
}

# Root, optionally followed by: MESZ6 / MESZ26, MES1!, ES=F, MES 12-26.
_FUTURES_SYMBOL_RE = re.compile(
    r"^(MGC|GC|MES|ES|MNQ|NQ|MYM|YM|M2K|RTY|SIL|SI|MCL|CL|NG|MBT|MET|M6E|M6B|M6A|M6J)(?:[FGHJKMNQUVXZ]\d{1,2}|\d!?|=F| \d{2}-\d{2})?$"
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
            return INSTRUMENTS_BY_KEY.get(canonical.lower())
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


# Universal TradeLocker symbol map: every spelling the bot may hold (futures
# contract code, internal key, default symbol, broker alias) -> the CFD symbol
# TradeLocker lists for that market.
TRADELOCKER_SYMBOL_ALIASES: dict[str, str] = {
    "MES": "SPX500",
    "ES": "SPX500",
    "MNQ": "NAS100",
    "NQ": "NAS100",
    "MGC": "XAUUSD",
    "GC": "XAUUSD",
    "CL": "USOIL",
    "MCL": "USOIL",
    "SI": "XAGUSD",
    "SIL": "XAGUSD",
    "MYM": "US30",
    "YM": "US30",
    "M2K": "US2000",
    "RTY": "US2000",
    "NG": "NATGAS",
    **{i.key.upper(): i.aliases.get("tradelocker", i.default_symbol) for i in ALL_INSTRUMENTS},
    **{i.default_symbol.upper(): i.aliases.get("tradelocker", i.default_symbol) for i in ALL_INSTRUMENTS},
    **{alias.upper(): i.aliases.get("tradelocker", i.default_symbol)
       for i in ALL_INSTRUMENTS for alias in i.aliases.values()},
    # TradeLocker's own list uses US100 for the Nasdaq CFD.
    "NAS100": "US100",
}


# Canonical AllOut symbols -> futures instrument key on futures-only brokers
# (Tradovate, NinjaTrader). Micro contracts come first so one tick stays small.
FUTURES_EQUIVALENTS: dict[str, str] = {
    "SPX500": "mes", "US500": "mes", "SP500": "mes", "ES": "mes", "MES": "mes",
    "NAS100": "mnq", "US100": "mnq", "USTEC": "mnq", "NDX100": "mnq", "NQ": "mnq", "MNQ": "mnq",
    "US30": "mym", "DJ30": "mym", "WS30": "mym", "DOW30": "mym", "YM": "mym", "MYM": "mym",
    "US2000": "m2k", "RTY": "m2k", "M2K": "m2k",
    "XAUUSD": "mgc", "GOLD": "mgc", "GC": "mgc", "MGC": "mgc",
    "XAGUSD": "si", "SILVER": "si", "SI": "si",
    "USOIL": "mcl", "WTI": "mcl", "CRUDOIL": "mcl", "CL": "mcl", "MCL": "mcl",
    "NATGAS": "ng", "NG": "ng",
    "BTCUSD": "mbt", "BTCUSDT": "mbt", "BTC": "mbt", "XBTUSD": "mbt",
    "ETHUSD": "met", "ETHUSDT": "met", "ETH": "met",
    "EURUSD": "m6e", "GBPUSD": "m6b", "AUDUSD": "m6a",
}
FUTURES_ONLY_BROKERS = {"tradovate", "ninjatrader"}


def route_symbol_for_broker(symbol: str, broker: str) -> tuple[str | None, str | None]:
    """Map a requested symbol onto the active broker's own ticker.

    Returns (broker_symbol, category). None means this broker has no equivalent
    market for that symbol. Canonical CFD names route to futures contracts on
    Tradovate/NinjaTrader (SPX500 -> MESM6, NAS100 -> MNQM6, XAUUSD -> MGCM6),
    and futures names route to CFDs on TradeLocker (MES -> SPX500).
    """
    raw = str(symbol or "").strip().upper()
    if not raw:
        return None, None
    br = str(broker or "").strip().lower()
    br = {"crypto": "crypto_paper", "paper": "crypto_paper", "tl": "tradelocker",
          "tv": "tradovate"}.get(br, br)
    inst = find_instrument(raw)
    if br in FUTURES_ONLY_BROKERS:
        fut = inst if (inst is not None and inst.category == "futures") else None
        if fut is None:
            key = FUTURES_EQUIVALENTS.get(raw)
            if key is None:
                root = futures_root(raw)
                key = FUTURES_EQUIVALENTS.get(root)
                fut = fut or (INSTRUMENTS_BY_KEY.get(root.lower()) if root else None)
            if key:
                fut = INSTRUMENTS_BY_KEY.get(key)
        if fut is not None and fut.category == "futures":
            return str(symbol_for_broker(fut, br)).upper(), "futures"
        return None, None
    if inst is None:
        return raw, None
    mapped = str(symbol_for_broker(inst, br) or inst.default_symbol).upper()
    if br == "tradelocker":
        mapped = str(TRADELOCKER_SYMBOL_ALIASES.get(mapped, mapped)).upper()
    # A futures contract mapped to a CFD broker gets the CFD's category, so
    # MESM6 -> SPX500 is an index (not a futures symbol the CFD broker blocks).
    mapped_inst = find_instrument(mapped)
    category = mapped_inst.category if mapped_inst is not None else inst.category
    return mapped, category


BROKER_DEFAULT_SYMBOLS: dict[str, str] = {
    "tradovate": "MESM6", "ninjatrader": "MESM6",
    "tradelocker": "SPX500",
    "crypto_paper": "BTCUSDT", "vest": "BTCUSDT",
}


def default_symbol_for_broker(broker: str) -> str:
    """Best first symbol for a fresh config or when a symbol has no route."""
    br = str(broker or "").strip().lower()
    br = {"tv": "tradovate", "tl": "tradelocker", "crypto": "crypto_paper",
          "paper": "crypto_paper", "ninja": "ninjatrader", "nt8": "ninjatrader"}.get(br, br)
    return BROKER_DEFAULT_SYMBOLS.get(br, "SPX500")


def route_config_symbol(config: Any, broker: str) -> bool:
    """Make config.strategy.symbol match the broker the same way AllOut does.

    GOLD -> XAUUSD on TradeLocker, MESM6 -> SPX500 on TradeLocker, NAS100 ->
    US100, SPX500 -> MESM6 on Tradovate, futures -> BTCUSDT on crypto_paper.
    Keeps a custom broker-specific ticker when the broker has no route for it.
    Returns True when the symbol changed.
    """
    st = getattr(config, "strategy", None)
    if st is None:
        return False
    br = str(broker or "").strip().lower()
    br = {"crypto": "crypto_paper", "paper": "crypto_paper", "tl": "tradelocker",
          "tv": "tradovate"}.get(br, br)
    allowed = {"crypto_paper": {"crypto"}, "vest": {"crypto"},
               "tradovate": {"futures"}, "ninjatrader": {"futures"}}.get(
                   br, {"crypto", "fx", "indices", "metals", "energy"})
    cur = str(getattr(st, "symbol", "") or "").strip().upper()
    mapped, category = route_symbol_for_broker(cur, br) if cur else (None, None)
    new = cur
    if mapped and (category is None or category in allowed):
        new = mapped
    elif not cur or category not in allowed:
        new = default_symbol_for_broker(br)
    changed = new != cur
    if changed:
        st.symbol = new
    inst = find_instrument(new) or find_instrument(cur)
    if inst is not None:
        st.asset_class = inst.category
    return changed


_ET = ZoneInfo("America/New_York")
_CRYPTO_COINS: set[str] = {i.key[:-4].upper() for i in CRYPTO_INSTRUMENTS}


def _lookup_instrument_any(symbol: str) -> Instrument | None:
    """Find the instrument for any spelling, including .PRO/.T suffixes and EUR/USD."""
    raw = str(symbol or "").strip().upper()
    if ":" in raw:
        raw = raw.rsplit(":", 1)[-1]
    variants = [raw]
    if "." in raw:
        variants.append(raw.split(".", 1)[0])
    for v in list(variants):
        if "/" in v:
            variants.append(v.replace("/", ""))
    for v in variants:
        inst = find_instrument(v)
        if inst is not None:
            return inst
    return None


def _is_crypto_symbol(symbol: str) -> bool:
    inst = _lookup_instrument_any(symbol)
    if inst is not None:
        return inst.category == "crypto"
    raw = str(symbol or "").strip().upper()
    if ":" in raw:
        raw = raw.rsplit(":", 1)[-1]
    flat = re.sub(r"[^A-Z0-9]", "", raw.split(".", 1)[0])
    return any(flat in (coin + "USD", coin + "USDT", coin + "USDC") for coin in _CRYPTO_COINS)


def is_crypto_market(symbol: str) -> bool:
    """True for crypto markets (they trade 24/7)."""
    return _is_crypto_symbol(symbol)


def market_open_now(symbol: str, now: float | None = None) -> bool:
    """True when the symbol's market is open at `now` (epoch seconds).

    Crypto trades 24/7. FX opens Sunday 17:00 ET and closes Friday 17:00 ET.
    Futures, indices, metals and energy follow CME hours: Sunday 18:00 ET to
    Friday 17:00 ET, with the daily 17:00-18:00 ET maintenance break.
    Unknown symbols use the CME-style hours so closed markets stay quiet.
    """
    inst = _lookup_instrument_any(symbol)
    if _is_crypto_symbol(symbol):
        return True
    # Spot precious metals traded on FX brokers (XAUUSD, XAGUSD, XPTUSD, XPDUSD)
    # follow FX hours (24/5), not the CME daily break.
    _FX_METALS = {"xauusd", "xagusd", "xptusd", "xpdusd"}
    is_fx = (inst is not None and inst.category == "fx") or \
            (inst is not None and inst.category == "metals" and inst.key in _FX_METALS)
    ts = time.time() if now is None else float(now)
    et = datetime.fromtimestamp(ts, tz=_ET)
    weekday, minute = et.weekday(), et.hour * 60 + et.minute   # Mon=0 ... Sun=6
    if is_fx:
        if weekday == 5:
            return False
        if weekday == 6:
            return minute >= 17 * 60
        if weekday == 4:
            return minute < 17 * 60
        return True
    if weekday == 5:
        return False
    if weekday == 6:
        return minute >= 18 * 60
    if minute < 17 * 60:
        return True
    if weekday == 4:
        return False
    return minute >= 18 * 60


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
    "TRADELOCKER_SYMBOL_ALIASES",
    "futures_root",
    "tradelocker_names",
    "FUTURES_EQUIVALENTS",
    "route_symbol_for_broker",
    "BROKER_DEFAULT_SYMBOLS",
    "default_symbol_for_broker",
    "route_config_symbol",
    "is_crypto_market",
    "market_open_now",
)
