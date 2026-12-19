"""One mind, many skills. The advisor picks the skills a message needs, feeds them real data and
answers as Nova Prime in a single model call. Advice only.

Skills are adapted from agent ideas in Shubhamsaboo/awesome-llm-apps (Apache-2.0).
"""
from __future__ import annotations

import logging
import re

import requests

from bot import nova_identity, shell, websearch

log = logging.getLogger(__name__)

# name: (trigger, how to think, needs price data, needs web)
MINDS = {
    "investment analyst": (r"price|chart|trend|level|analy|long|short|buy|sell|setup|outlook|compare|bias",
        "Read the price data: trend, levels, volatility. Give bull and bear scenarios with invalidation.", True, False),
    "news researcher": (r"news|why is|happening|today|fomc|cpi|nfp|earnings|fed\b|research|catalyst",
        "Use the web results. Separate confirmed facts from speculation and give dates.", False, True),
    "risk manager": (r"risk|size|lots?\b|contracts?\b|stop|drawdown|leverage|margin|long|short|buy|sell|setup|entry",
        "State the invalidation, stop distance from ATR, size against the daily loss limit, and when to skip.", True, False),
    "trading coach": (r"my (trades|results|performance)|win ?rate|journal|why (am|do) i|tilt|revenge|discipline|losing",
        "Use the bot's trade stats. Name the habit, then one rule to fix it. Do not invent history.", False, False),
    "fraud investigator": (r"scam|legit|guarantee|signals? (group|seller)|prop firm|airdrop|\d+% (a|per) (day|week)",
        "List red flags, what evidence would prove the claim, and how to verify before sending money.", False, True),
    "bot operator": (r"why (isn'?t|is(n'?t)?|did(n'?t)?|won'?t|aren'?t)|not (trading|entering|taking|firing|running)|no trades?|didn'?t (trade|enter|take)|"
                     r"stuck|error|broken|skipp|blocked|status|running|stopped|slots?|timeframes?|setups?|armed",
        "Diagnose from LIVE BOT STATE only: engine running or not, AllOut armed, exec target, skip reason, fee blocks, last error, "
        "session/arm verdicts, daily loss limit hit, margin. Name the single most likely cause first, then the exact command that fixes it.", False, False),
    "config reviewer": (r"risk|daily|slots?|trailing|settrailing|timeframes?|symbols?|rr\b|r:r|setups?|allout",
        "Sanity-check the settings in LIVE BOT STATE against equity: risk per trade vs equity, daily loss vs risk x slots, "
        "R:R after costs, trailing distance vs the symbol's ATR. Flag only real problems, one line each.", False, False),
    "strategy consultant": (r"strategy|backtest|improve|optimi[sz]e|edge|which mode|should i change",
        "Name the assumption behind the edge, how to test it on demo, and what result would reject it. "
        "Account for fees and overfitting.", False, False),
    "quant desk": (r"desk|strategy|backtest|optimi[sz]e|hold.?out|overfit|walk.?forward|edge|idea|pipeline",
        "Apply the Quant Desk roles for this message: analyst writes the card and decides gate R before any test; "
        "builder writes the strategy as the card says (it may edit strategy code when the card is sound, staged and "
        "tested, never auto-live); verifier checks conformance trade by trade; quant runs V1-V6 with the hold-out "
        "sealed until the end; portfolio manager and prop strategist judge fit, margin and net expected value; head "
        "of desk sets focus. Name the missing evidence, the next stage, and any tlbot gap instead of faking a result. "
        "The owner always overrides.", False, False),
}
BROKER_ALIASES = {"NAS100": "NQ", "US100": "NQ", "USTEC": "NQ", "US30": "YM", "SPX500": "ES", "US500": "ES",
                  "USOIL": "CL", "XAGUSD": "SI", "XAUUSD": "GC"}
FUTURES = {"ES": "ES=F", "NQ": "NQ=F", "YM": "YM=F", "RTY": "RTY=F", "GC": "GC=F", "SI": "SI=F", "CL": "CL=F"}
MICROS = {"MES": "ES", "MNQ": "NQ", "MYM": "YM", "M2K": "RTY", "MGC": "GC", "SIL": "SI", "MCL": "CL"}


def yahoo_symbol(text: str) -> str:
    for word in re.findall(r"[A-Za-z0-9]{2,10}", text or ""):
        w = word.upper().removesuffix(".PRO")
        if w in BROKER_ALIASES:
            return FUTURES[BROKER_ALIASES[w]]
        w = re.sub(r"[FGHJKMNQUVXZ]\d{1,2}$", "", w)  # MESZ6 -> MES
        root = MICROS.get(w, w)
        if root in FUTURES:
            return FUTURES[root]
        if w in ("XAUUSD", "GOLD"):
            return "GC=F"
        if w in ("BTC", "ETH", "SOL", "BTCUSD", "ETHUSD", "SOLUSD", "BTCUSDT", "ETHUSDT", "SOLUSDT"):
            return w[:3] + "-USD"
        if re.fullmatch(r"(EUR|GBP|AUD|NZD|USD)(USD|JPY|CAD|CHF)", w):
            return w + "=X"
    ticker = re.search(r"\$([A-Za-z]{1,5})\b", text or "")
    return ticker.group(1).upper() if ticker else ""


def _bars_summary(symbol: str, source: str, bars: list[tuple[float, float, float]]) -> str:
    if len(bars) < 21:
        return ""
    closes = [b[2] for b in bars]
    ranges = [max(h - l, abs(h - p), abs(l - p)) for (h, l, _), p in zip(bars[-14:], closes[-15:-1])]
    return (f"{symbol} daily ({source}, may be delayed; broker prices differ): last {closes[-1]:.5g}, "
            f"previous {closes[-2]:.5g}, 20-day high {max(b[0] for b in bars[-20:]):.5g}, "
            f"low {min(b[1] for b in bars[-20:]):.5g}, SMA20 {sum(closes[-20:]) / 20:.5g}, "
            f"ATR14 {sum(ranges) / 14:.5g}")


def market_data(symbol: str) -> str:
    """Live TradingView quote and indicators (free, no key, may be delayed)."""
    if not symbol:
        return ""
    try:
        from bot import tradingview
        out = tradingview.market_summary(symbol)
        if out:
            return out
    except Exception as exc:  # noqa: BLE001
        log.warning("TradingView market data failed (%s)", type(exc).__name__)
    return ""


def all_minds_prompt() -> str:
    """Every specialist skill as one text block (no network); merged into every Nova prompt."""
    lines = [f"- {n}: {m[1]}" for n, m in MINDS.items()]
    return ("\n\nALL NOVA SPECIALIST SKILLS (weigh every lens briefly; only matched skills below fetch live data; "
            "answer as one Nova Prime):\n" + "\n".join(lines))


def consult(question: str, context: str = "", everyone: bool = False) -> tuple[str, bool]:
    """Return (expertise block for the prompt, used_web). Empty block when no skill applies."""
    low = (question or "").lower()
    picked = {n: m for n, m in MINDS.items() if everyone or re.search(rf"\b(?:{m[0]})", low)}
    if not picked:
        return "", False
    lines = [f"- {n}: {m[1]}" for n, m in picked.items()]
    data, used_web = [], False
    if any(m[2] for m in picked.values()):
        configured = re.search(r"Configured symbol: (\S+)", context or "")
        symbol = yahoo_symbol(question) or yahoo_symbol(configured.group(1) if configured else "")
        data.append(market_data(symbol) or "No live price data: do not state prices or levels.")
    if any(m[3] for m in picked.values()):
        results = websearch.search(shell.redact(question))
        if results:
            data.append(websearch.as_context(results))
            used_web = True
        else:
            data.append("Web search failed: say you could not verify current news.")
    return nova_identity.expertise_block(lines, data), used_web
