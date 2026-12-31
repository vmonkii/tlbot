"""Plain-language story for every trade.

Each entry stores why the trade exists: the setup name, the trigger from the
strategy note, the market state, the learned edge or its absence, the risk and
exit plan, and (when several setups fired on one market) why this one won the
rank. The same short "why" is shown on the trade photo and kept with the trade
record after it closes.
"""
from __future__ import annotations

import math
from typing import Any


def _clean(value: Any, limit: int = 300) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit].strip()


def _num(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def _tf_text(tf: Any) -> str:
    try:
        from bot.setup_cards import tf_text
        return tf_text(tf)
    except Exception:  # noqa: BLE001
        try:
            t = int(tf or 0)
        except (TypeError, ValueError):
            return "n/a"
        if t <= 0:
            return "n/a"
        if t % 3600 == 0:
            return f"{t // 3600}h"
        if t % 60 == 0:
            return f"{t // 60}m"
        return f"{t}s"


def setup_title(mode: Any, label: Any = "") -> str:
    """Friendly setup name without changing the stored mode/label."""
    raw = _clean(mode, 60)
    lab = _clean(label, 40)
    name = raw.replace("_", " ").title() if raw else "Setup"
    try:
        from bot.setup_cards import setup_short
        short = setup_short(raw)
        if short:
            name = short
    except Exception:  # noqa: BLE001
        pass
    if lab and lab.lower() not in name.lower() and lab.lower() != raw.lower():
        name = f"{name} ({lab})"
    return name


def _sentence(text: str) -> str:
    text = _clean(text)
    if not text:
        return ""
    return text if text.endswith((".", "!", "?")) else text + "."


def _trigger(ctx: dict[str, Any], setup: str, source: str, note: str = "") -> str:
    strat = ctx.get("strategy") if isinstance(ctx.get("strategy"), dict) else {}
    market = ctx.get("market") if isinstance(ctx.get("market"), dict) else {}
    raw = _clean(note or strat.get("note") or "", 220)
    label = _clean(strat.get("setup_label") or "", 40)
    if raw:
        low = raw.lower()
        if low.startswith("reverse of"):
            return "Stop-and-reverse after the prior trade hit its stop"
        if low.startswith("chart setup"):
            tail = raw.split("|", 1)[1].strip() if "|" in raw else ""
            return tail or "Chart setup alert"
        if low.startswith("adopted"):
            return "Position already open on the account"
        return raw
    src = str(source or "").lower()
    if src == "adopted":
        return "Adopted open position already on the account"
    if src.startswith("chart"):
        return f"Chart setup alert on {_tf_text(strat.get('tf'))}"
    trend = str(market.get("trend") or "").lower()
    vol = str(market.get("volatility") or "").lower()
    bits = [f"{setup} signal"]
    if trend in ("up", "down", "flat"):
        bits.append(f"in a {trend} trend")
    if vol in ("low", "normal", "high"):
        bits.append(f"with {vol} volatility")
    return " ".join(bits)


def _market_text(market: dict[str, Any]) -> str:
    parts: list[str] = []
    ac = _clean(market.get("asset_class") or "", 30)
    if ac and ac.lower() != "unknown":
        parts.append(ac)
    trend = str(market.get("trend") or "").lower()
    if trend in ("up", "down", "flat"):
        parts.append(f"{trend} trend")
    vol = str(market.get("volatility") or "").lower()
    if vol in ("low", "normal", "high"):
        parts.append(f"{vol} volatility")
    atr_pct = _num(market.get("atr_pct"), 0.0)
    if atr_pct > 0:
        parts.append(f"{atr_pct:.2f}% ATR")
    spread_pct = _num(market.get("spread_pct"), 0.0)
    if spread_pct > 0:
        parts.append(f"spread {spread_pct:.3f}%")
    session = _clean(market.get("session") or "", 30)
    if session:
        parts.append(session)
    return " · ".join(parts)


def _edge_text(edge: dict[str, Any]) -> str:
    n = int(_num(edge.get("n"), 0))
    if n > 0:
        exp_r = _num(edge.get("exp_r"), 0.0)
        wr = _num(edge.get("win_rate"), 0.0)
        text = f"learned edge from {n} trades: {exp_r:+.2f}R avg, {wr * 100:.0f}% win"
    else:
        text = "no closed-trade edge yet for this setup, ranked on quality and risk rules"
    neural = edge.get("neural") if isinstance(edge.get("neural"), dict) else {}
    if neural.get("active"):
        text += f"; neural leans {_num(neural.get('p'), 0.5) * 100:.0f}% win"
    return text


def _risk_text(ctx: dict[str, Any], risk_pct: Any = None) -> str:
    edge = ctx.get("edge") if isinstance(ctx.get("edge"), dict) else {}
    parts: list[str] = []
    pct = _num(risk_pct, 0.0)
    if pct > 0:
        parts.append(f"risk {pct:.2f}% of equity")
    mult = _num(edge.get("risk_mult"), 1.0)
    if abs(mult - 1.0) > 0.005:
        parts.append(f"size {mult:.2f}x")
    reason = _clean(edge.get("reason") or "", 180)
    if reason:
        parts.append(reason)
    market = ctx.get("market") if isinstance(ctx.get("market"), dict) else {}
    tp_reason = _clean(market.get("tp_reason") or "", 140)
    if tp_reason and abs(_num(market.get("tp_mult"), 1.0) - 1.0) > 0.005:
        parts.append(f"take profit: {tp_reason}")
    plan = ctx.get("plan") if isinstance(ctx.get("plan"), dict) else {}
    plan_reason = _clean(plan.get("reason") or "", 200)
    if plan_reason and int(_num(plan.get("n"), 0)) >= 8:
        parts.append(f"exit plan: {plan_reason}")
    return "; ".join(parts)


def _rank_text(symbol: str, rank: Any, total: Any, score: Any,
               alternatives: Any = None) -> tuple[str, str]:
    """Return (short rank phrase, full rank sentence)."""
    try:
        r = int(rank)
        n = int(total)
    except (TypeError, ValueError):
        r, n = 0, 0
    if r <= 0 or n <= 0:
        return "", ""
    short = f"ranked #{r} of {n} setups" if n > 1 else "best qualifying setup"
    full = short.capitalize()
    if score not in (None, ""):
        full += f" (score {_num(score):+.2f})"
    alt_bits: list[str] = []
    for alt in (alternatives or [])[:3]:
        if isinstance(alt, dict):
            name = setup_title(alt.get("mode"), alt.get("setup_label"))
            if alt.get("score") not in (None, ""):
                name += f" {_num(alt.get('score')):+.2f}"
            alt_bits.append(name)
        elif alt:
            alt_bits.append(_clean(alt, 60))
    if alt_bits and n > 1:
        full += "; picked over " + ", ".join(alt_bits)
    return short, full


def build_trade_narrative(ctx: dict[str, Any] | None, *, symbol: str = "", side: int = 0,
                          entry: Any = None, stop: Any = None, target: Any = None,
                          qty: Any = None, account: str = "", risk_pct: Any = None,
                          rank: Any = None, total: Any = None, score: Any = None,
                          alternatives: Any = None, source: str = "",
                          note: str = "") -> dict[str, Any]:
    """Build the narrative dict stored in context['narrative']."""
    ctx = ctx if isinstance(ctx, dict) else {}
    strat = ctx.get("strategy") if isinstance(ctx.get("strategy"), dict) else {}
    market = ctx.get("market") if isinstance(ctx.get("market"), dict) else {}
    edge = ctx.get("edge") if isinstance(ctx.get("edge"), dict) else {}
    src = str(source or ctx.get("source") or "entry")
    mode = str(strat.get("mode") or "")
    label = str(strat.get("setup_label") or "")
    setup = setup_title(mode, label)
    trigger = _trigger(ctx, setup, src, note=note or str(strat.get("note") or ""))
    market_txt = _market_text(market)
    edge_txt = _edge_text(edge)
    risk_txt = _risk_text(ctx, risk_pct)
    rank_short, rank_full = _rank_text(str(symbol or "").upper(), rank, total, score, alternatives)
    why_bits = [f"{setup}: {_sentence(trigger)}"]
    if rank_full:
        why_bits.append(_sentence(rank_full))
    why = _clean(" ".join(why_bits), 320)
    sides = {1: "LONG", -1: "SHORT"}
    trade_bits: list[str] = []
    if symbol:
        trade_bits.append(str(symbol).upper())
    if int(side or 0) in sides:
        trade_bits.append(sides[int(side)])
    if _num(entry, 0.0) > 0:
        trade_bits.append(f"entry {_num(entry):.6g}")
    if _num(stop, 0.0) > 0:
        trade_bits.append(f"stop {_num(stop):.6g}")
    if _num(target, 0.0) > 0:
        trade_bits.append(f"target {_num(target):.6g}")
    if _num(qty, 0.0) > 0:
        trade_bits.append(f"qty {_num(qty):g}")
    full_bits = [why]
    if market_txt:
        full_bits.append(f"Market: {_sentence(market_txt)}")
    full_bits.append(f"Edge: {_sentence(edge_txt)}")
    if risk_txt:
        full_bits.append(f"Risk: {_sentence(risk_txt)}")
    if trade_bits:
        full_bits.append("Trade: " + " · ".join(trade_bits) + ".")
    text = _clean(" ".join(full_bits), 800)
    return {
        "version": 1,
        "setup": setup,
        "trigger": trigger,
        "market": market_txt,
        "edge": edge_txt,
        "risk": risk_txt,
        "rank": rank_short,
        "why": why,
        "text": text,
        "source": src,
        "symbol": str(symbol or "").upper(),
        "side": int(side or 0),
    }


def attach(ctx: dict[str, Any] | None, **kwargs: Any) -> dict[str, Any]:
    """Build and store the narrative in the context dict."""
    target = ctx if isinstance(ctx, dict) else {}
    story = build_trade_narrative(target, **kwargs)
    target["narrative"] = story
    return story


def ensure(ctx: dict[str, Any] | None, **kwargs: Any) -> dict[str, Any]:
    """Keep an existing narrative; build one only when it is missing."""
    target = ctx if isinstance(ctx, dict) else {}
    cur = target.get("narrative")
    if isinstance(cur, dict) and _clean(cur.get("why") or ""):
        return cur
    return attach(target, **kwargs)


def why_of(ctx: dict[str, Any] | None, fallback: str = "") -> str:
    cur = (ctx or {}).get("narrative") if isinstance(ctx, dict) else {}
    if isinstance(cur, dict) and _clean(cur.get("why") or ""):
        return _clean(cur.get("why"), 320)
    return _clean(fallback, 320)
