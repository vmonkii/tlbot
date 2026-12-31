from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Any

import requests

from bot.desk_strategies import (
    BEST_PF_MODE, DESK_STRATEGY_MODES, LEGACY_MODE_ALIASES, MODE_TIMEFRAMES, RAPID_MODES, TRADER_LEAD_MODES,
)

log = logging.getLogger("models")


ENV_TO_BASE_URL = {
    "live": "https://live.tradovateapi.com/v1",
    "demo": "https://demo.tradovateapi.com/v1",
}
SUPPORTED_BROKERS = {
    "tradovate",
    "tradelocker",
    "ninjatrader",
    "crypto_paper",
    "vest",
}
# The five Code of Honor winners from the 11,139-variant multi-timeframe research
# (research.py, data/research_results.json). The 33 old modes were removed from
# active selection because every one of them lost money after round-trip fees
# in the 2,000-50,000 trade backtest (see data/backtest_tune_*.json).
SUPPORTED_STRATEGY_MODES = {
    "ronin_fvg_reclaim",        # HTF FVG POI + LTF sweep + reclaim, EMA100 trend
    "ronin_range_choch",        # HTF range POI + LTF sweep + CHoCH, EMA50 trend
    "ronin_range_choch_fast",   # same, swing lookback 5
    "ronin_range_choch_slow",   # same, swing lookback 13
    "ronin_range_choch_tight",  # same, swing lookback 5, zero stop buffer
} | set(DESK_STRATEGY_MODES) | set(TRADER_LEAD_MODES) | set(RAPID_MODES)

# Modes that are "always in the market": they emit a direction on every bar and
# exit only through the trailing stop, which flips the position on the hit.
ALWAYS_IN_MODES = frozenset({"rapid_trend_flip"})

def _to_bool(value: Any, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "y", "on"}:
            return True
        if lowered in {"0", "false", "no", "n", "off"}:
            return False
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return default


@dataclass
class TradovateCredentials:
    name: str
    password: str
    app_id: str
    cid: str
    sec: str
    environment: str = "live"
    app_version: str = "1.0.0"
    device_id: str = ""

    @property
    def base_url(self) -> str:
        return ENV_TO_BASE_URL.get(self.environment.lower(), ENV_TO_BASE_URL["live"])

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TradovateCredentials":
        return cls(
            name=str(raw.get("name", "")),
            password=str(raw.get("password", "")),
            app_id=str(raw.get("app_id", "")),
            cid=str(raw.get("cid", "")),
            sec=str(raw.get("sec", "")),
            environment=str(raw.get("environment", "live")),
            app_version=str(raw.get("app_version", "1.0.0")),
            device_id=str(raw.get("device_id", "")),
        )


# Overhaul 2026-12-31: one-time settings migration for the active rule plan
# (best balance of growth and drawdown on the 9-rule cash portfolio).
PORTFOLIO_PLAN_VERSION = 1


@dataclass
class StrategySettings:
    symbol: str = "MESM6"
    quantity: float = 1.0
    strategy_mode: str = BEST_PF_MODE
    ema_fast_period: int = 5
    ema_slow_period: int = 10
    sma_period: int = 100
    supertrend_atr_period: int = 10
    supertrend_multiplier: float = 1.5
    supertrend_use_wilder: bool = True
    timeframe_seconds: int = MODE_TIMEFRAMES.get(BEST_PF_MODE, 300)  # tested best-PF bar size
    min_risk_percent: float = 0.25
    max_risk_percent: float = 1.5
    max_position_size_multiplier: float = 5.0
    account_balance_refresh_seconds: float = 15.0
    cooldown_seconds: int = 1
    max_trades_per_session: int = 120
    max_trades_per_day: int = 0                # 0 = no daily cap (Code of Honor presets use 2)
    loss_streak_pause: int = 0                 # consecutive losses that pause new entries (0 = off)
    loss_streak_pause_minutes: int = 0         # pause length in minutes (0 = rest of the trading day, 15:00 MST)
    max_daily_loss: float = 0.0
    # Default exits: the setup's own structural stop, no fixed target, and a
    # trailing stop 0.8R behind price once the trade is +1R. /settargets and
    # /settrailing still override each leg for a user who wants something else.
    stop_loss_points: float = 0.0
    take_profit_points: float = 0.0
    trailing_stop_points: float = 0.0
    trailing_activation_points: float = 0.0
    trailing_lock_in_points: float = 0.0
    # Trailing units: points (legacy, asset-class scaled), percent, atr, r.
    # Each leg is resolved on its own; when mode is points and value <= 0 the
    # legacy *_points fields above are used.
    trailing_mode: str = "r"
    trailing_value: float = 0.8
    trailing_activation_mode: str = "r"
    trailing_activation_value: float = 1.0
    trailing_lock_mode: str = "points"
    trailing_lock_value: float = 0.0
    poll_interval_seconds: float = 0.2
    # New: asset class hint (crypto/fx/indices/metals/energy/futures).
    asset_class: str = "futures"
    # New: advanced-setup tuning knobs (sweep, bollinger, macd, donchian).
    swing_lookback: int = 20
    bollinger_period: int = 20
    bollinger_std: float = 2.0
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    donchian_period: int = 20
    vwap_period: int = 30
    # Key levels supplied by the user (0 = unset). GEX / IV levels come from
    # an options-data tool (SpotGamma, Barchart, TradingView, Deribit, ...).
    gex_call_wall: float = 0.0
    gex_put_wall: float = 0.0
    gex_flip: float = 0.0
    htf_zone: float = 0.0
    iv_upper: float = 0.0
    iv_lower: float = 0.0
    level_tolerance_pct: float = 0.05
    profile_lookback: int = 300
    delta_lookback: int = 20
    # Rapid-fire / session strategy knobs.
    rapid_bars: int = 4              # micro-range length (bars) for rapid_fire_sar
    orb_start_utc_min: int = -1      # session open in UTC minutes (-1 = auto by asset class)
    orb_range_min: int = 15          # opening-range length in minutes
    vwap_dev_sigma: float = 2.5      # deviation (sigma) that arms vwap_gamma_fade
    # Always-in stop-and-reverse (rapid_trend_flip): the stop sits behind the
    # best price at this distance and every hit flips the position.
    flip_trail_atr: float = 1.0      # trailing distance in ATRs
    flip_min_trail_ticks: float = 6.0    # never tighter than this many ticks
    flip_max_trail_ticks: float = 40.0   # never wider than this many ticks
    flip_fixed_qty: float = 0.0       # >0 = fixed size every flip (0 = risk %)
    flip_use_trend_filter: bool = False  # True = trade only when EMA and Supertrend agree
    # Margin-aware sizing: risk is taken off AVAILABLE margin and qty is capped to fit it.
    margin_per_contract_override: float = 0.0   # 0 = broker value, else built-in table
    margin_buffer: float = 0.95                 # use at most this share of free margin
    risk_mode: str = "pct"                      # /risk: auto | usd | pct (per trade)
    risk_value: float = 0.5
    daily_loss_mode: str = "off"                # /risk daily: auto | usd | pct | legacy | off
    daily_loss_value: float = 0.0
    daily_target_mode: str = "off"              # /risk target: off | usd | pct
    daily_target_value: float = 0.0
    portfolio_version: int = PORTFOLIO_PLAN_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "StrategySettings":
        raw_strategy_mode = str(raw.get("strategy_mode", BEST_PF_MODE)).lower()
        raw_strategy_mode = LEGACY_MODE_ALIASES.get(raw_strategy_mode, raw_strategy_mode)
        strategy_mode = (
            raw_strategy_mode
            if raw_strategy_mode in SUPPORTED_STRATEGY_MODES
            else BEST_PF_MODE
        )
        # One-time upgrade of the old generic defaults (stop 10 / target 20 pts,
        # trailing off with lock-in 1, 3-second bars). Keep every custom value.
        raw_stop = float(raw.get("stop_loss_points", raw.get("stop_loss_percent", 0.0)) or 0.0)
        raw_tp = float(raw.get("take_profit_points", raw.get("take_profit_percent", 0.0)) or 0.0)
        raw_trail_mode = str(raw.get("trailing_mode", "points") or "points").lower()
        raw_trail_val = float(raw.get("trailing_value", 0.0) or 0.0)
        old_defaults = (
            raw_stop == 10.0 and raw_tp == 20.0
            and raw_trail_mode == "points" and raw_trail_val <= 0
            and float(raw.get("trailing_stop_points", 0.0) or 0.0) <= 0
            and float(raw.get("trailing_lock_in_points", 0.0) or 0.0) == 1.0
        )
        if old_defaults:
            raw = dict(raw)
            raw.update({
                "stop_loss_points": 0.0, "take_profit_points": 0.0,
                "trailing_stop_points": 0.0, "trailing_activation_points": 0.0,
                "trailing_lock_in_points": 0.0,
                "trailing_mode": "r", "trailing_value": 0.8,
                "trailing_activation_mode": "r", "trailing_activation_value": 1.0,
                "trailing_lock_mode": "points", "trailing_lock_value": 0.0,
            })
            if int(raw.get("timeframe_seconds", 3) or 3) in (2, 3, 5):
                raw["timeframe_seconds"] = 300
        # Overhaul 2026-12-31: settings chosen for the best equity curve of the
        # nine active rules: 0.5% risk per trade, no daily loss cap, no daily
        # profit lock and no trades-per-day cap. Applied once to old configs.
        if int(raw.get("portfolio_version", 0) or 0) < PORTFOLIO_PLAN_VERSION:
            if not isinstance(raw, dict):
                raw = {}
            raw = dict(raw)
            raw.update({
                "risk_mode": "pct", "risk_value": 0.5,
                "min_risk_percent": 0.25, "max_risk_percent": 1.5,
                "daily_loss_mode": "off", "daily_loss_value": 0.0, "max_daily_loss": 0.0,
                "daily_target_mode": "off", "daily_target_value": 0.0,
                "max_trades_per_day": 0, "loss_streak_pause": 0,
            })
        return cls(
            symbol=str(raw.get("symbol", "MESM6")),
            quantity=float(raw.get("quantity", 1.0)),
            strategy_mode=strategy_mode,
            ema_fast_period=int(raw.get("ema_fast_period", 5)),
            ema_slow_period=int(raw.get("ema_slow_period", 10)),
            sma_period=int(raw.get("sma_period", 100)),
            supertrend_atr_period=int(raw.get("supertrend_atr_period", 10)),
            supertrend_multiplier=float(raw.get("supertrend_multiplier", 1.5)),
            supertrend_use_wilder=_to_bool(
                raw.get("supertrend_use_wilder", True),
                default=True,
            ),
            timeframe_seconds=int(raw.get("timeframe_seconds", MODE_TIMEFRAMES.get(BEST_PF_MODE, 300))),
            min_risk_percent=float(raw.get("min_risk_percent", 0.25)),
            max_risk_percent=float(raw.get("max_risk_percent", 1.5)),
            max_position_size_multiplier=float(
                raw.get("max_position_size_multiplier", 5.0)
            ),
            account_balance_refresh_seconds=float(
                raw.get("account_balance_refresh_seconds", 15.0)
            ),
            cooldown_seconds=int(raw.get("cooldown_seconds", 1)),
            max_trades_per_session=int(raw.get("max_trades_per_session", 120)),
            max_trades_per_day=int(raw.get("max_trades_per_day", 0)),
            loss_streak_pause=int(raw.get("loss_streak_pause", 0)),
            loss_streak_pause_minutes=int(raw.get("loss_streak_pause_minutes", 0)),
            max_daily_loss=float(raw.get("max_daily_loss", 0.0)),
            stop_loss_points=float(raw.get("stop_loss_points", raw.get("stop_loss_percent", 0.0))),
            take_profit_points=float(raw.get("take_profit_points", raw.get("take_profit_percent", 0.0))),
            trailing_stop_points=float(raw.get("trailing_stop_points", raw.get("trailing_stop_percent", 0.0))),
            trailing_activation_points=float(raw.get("trailing_activation_points", raw.get("trailing_activation_percent", 0.0))),
            trailing_lock_in_points=float(raw.get("trailing_lock_in_points", raw.get("trailing_lock_in_percent", 0.0))),
            trailing_mode=str(raw.get("trailing_mode", "r")).lower() or "r",
            trailing_value=float(raw.get("trailing_value", 0.8)),
            trailing_activation_mode=str(raw.get("trailing_activation_mode", "r")).lower() or "r",
            trailing_activation_value=float(raw.get("trailing_activation_value", 1.0)),
            trailing_lock_mode=str(raw.get("trailing_lock_mode", "points")).lower() or "points",
            trailing_lock_value=float(raw.get("trailing_lock_value", 0.0)),
            poll_interval_seconds=float(raw.get("poll_interval_seconds", 0.2)),
            asset_class=str(raw.get("asset_class", "futures")).lower() or "futures",
            swing_lookback=int(raw.get("swing_lookback", 20)),
            bollinger_period=int(raw.get("bollinger_period", 20)),
            bollinger_std=float(raw.get("bollinger_std", 2.0)),
            macd_fast=int(raw.get("macd_fast", 12)),
            macd_slow=int(raw.get("macd_slow", 26)),
            macd_signal=int(raw.get("macd_signal", 9)),
            donchian_period=int(raw.get("donchian_period", 20)),
            vwap_period=int(raw.get("vwap_period", 30)),
            gex_call_wall=float(raw.get("gex_call_wall", 0.0)),
            gex_put_wall=float(raw.get("gex_put_wall", 0.0)),
            gex_flip=float(raw.get("gex_flip", 0.0)),
            htf_zone=float(raw.get("htf_zone", 0.0)),
            iv_upper=float(raw.get("iv_upper", 0.0)),
            iv_lower=float(raw.get("iv_lower", 0.0)),
            level_tolerance_pct=float(raw.get("level_tolerance_pct", 0.05)),
            profile_lookback=int(raw.get("profile_lookback", 300)),
            delta_lookback=int(raw.get("delta_lookback", 20)),
            rapid_bars=int(raw.get("rapid_bars", 4)),
            orb_start_utc_min=int(raw.get("orb_start_utc_min", -1)),
            orb_range_min=int(raw.get("orb_range_min", 15)),
            vwap_dev_sigma=float(raw.get("vwap_dev_sigma", 2.5)),
            flip_trail_atr=float(raw.get("flip_trail_atr", 1.0)),
            flip_min_trail_ticks=float(raw.get("flip_min_trail_ticks", 6.0)),
            flip_max_trail_ticks=float(raw.get("flip_max_trail_ticks", 40.0)),
            flip_fixed_qty=float(raw.get("flip_fixed_qty", 0.0)),
            flip_use_trend_filter=_to_bool(raw.get("flip_use_trend_filter", False), default=False),
            margin_per_contract_override=float(raw.get("margin_per_contract_override", 0.0)),
            margin_buffer=float(raw.get("margin_buffer", 0.95)),
            risk_mode=str(raw.get("risk_mode", "pct")),
            risk_value=float(raw.get("risk_value", 0.5)),
            daily_loss_mode=str(raw.get("daily_loss_mode", "off")),
            daily_loss_value=float(raw.get("daily_loss_value", 0.0)),
            daily_target_mode=str(raw.get("daily_target_mode", "off")),
            daily_target_value=float(raw.get("daily_target_value", 0.0)),
            portfolio_version=PORTFOLIO_PLAN_VERSION,
        )


@dataclass
class UserConfig:
    broker: str = "tradovate"
    credentials: dict[str, Any] | None = None
    account_id: str | None = None
    account_spec: str | None = None
    strategy: StrategySettings = field(default_factory=StrategySettings)
    enabled: bool = False
    # Copy trading: extra broker logins and the accounts that mirror real orders.
    copy_logins: list[dict[str, Any]] = field(default_factory=list)
    copy_accounts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "broker": self.broker,
            "credentials": self.credentials,
            "account_id": self.account_id,
            "account_spec": self.account_spec,
            "strategy": self.strategy.to_dict(),
            "enabled": self.enabled,
            "copy_logins": self.copy_logins,
            "copy_accounts": self.copy_accounts,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "UserConfig":
        raw_broker = str(raw.get("broker", "tradovate")).lower()
        if raw_broker in {"mt5", "metatrader", "metatrader5", "herofx", "hankotrade", "hankox"}:
            broker = "tradelocker"
        elif raw_broker in {"crypto", "paper", "binance", "binance_paper"}:
            broker = "crypto_paper"
        else:
            broker = raw_broker if raw_broker in SUPPORTED_BROKERS else "tradovate"
        raw_credentials = raw.get("credentials")
        credentials: dict[str, Any] | None = None
        if isinstance(raw_credentials, dict):
            credentials = raw_credentials

        account_id: str | None = None
        if raw.get("account_id") is not None:
            account_id = str(raw.get("account_id"))
        copy_logins = [dict(x) for x in (raw.get("copy_logins") or []) if isinstance(x, dict)] \
            if isinstance(raw.get("copy_logins"), list) else []
        copy_accounts = [dict(x) for x in (raw.get("copy_accounts") or []) if isinstance(x, dict)] \
            if isinstance(raw.get("copy_accounts"), list) else []
        return cls(
            broker=broker,
            credentials=credentials,
            account_id=account_id,
            account_spec=str(raw["account_spec"]) if raw.get("account_spec") is not None else None,
            strategy=StrategySettings.from_dict(raw.get("strategy", {})),
            enabled=bool(raw.get("enabled", False)),
            copy_logins=copy_logins,
            copy_accounts=copy_accounts,
        )


@dataclass
class RuntimeState:
    utc_day: str = ""      # trading-day key; rolls at 15:00 MST (22:00 UTC)
    position_side: int = 0
    position_qty: float = 0.0
    entry_price: float = 0.0
    entry_timestamp: float = 0.0
    trade_count: int = 0
    daily_realized_pnl: float = 0.0
    last_entry_timestamp: float = 0.0
    high_water_price: float = 0.0
    low_water_price: float = 0.0
    trailing_stop_price: float = 0.0
    # Last stop-loss price we successfully pushed to the broker
    # (server-side). Used by the engine to ratchet updates only when
    # the trail actually improves — prevents modify-position spam and
    # accidental "stop backwards" firings.
    broker_stop_price: float = 0.0
    broker_stop_last_push_ts: float = 0.0
    last_exit_reason: str = ""
    last_error: str = ""
    # Estimated commissions + spread/slippage charged today (account currency).
    daily_fees: float = 0.0
    fee_blocked: int = 0


@dataclass
class ModelEndpoint:
    provider: str
    model_name: str
    base_url: str
    api_key_env: str = ""
    format_type: str = "openai"
    cooldown_until: float = 0.0
    failures: int = 0
    successes: int = 0

    def get_api_key(self) -> str:
        if not self.api_key_env:
            return ""
        return __import__("os").getenv(self.api_key_env, "").strip()


DEFAULT_FREE_ENDPOINTS = [
    ModelEndpoint(
        provider="huggingface",
        model_name="meta-llama/Meta-Llama-3-8B-Instruct",
        base_url="https://api-inference.huggingface.co/models/meta-llama/Meta-Llama-3-8B-Instruct",
        api_key_env="HUGGINGFACE_API_KEY",
        format_type="huggingface",
    ),
    ModelEndpoint(
        provider="huggingface",
        model_name="mistralai/Mistral-7B-Instruct-v0.3",
        base_url="https://api-inference.huggingface.co/models/mistralai/Mistral-7B-Instruct-v0.3",
        api_key_env="HUGGINGFACE_API_KEY",
        format_type="huggingface",
    ),
    ModelEndpoint(
        provider="huggingface",
        model_name="Qwen/Qwen2.5-72B-Instruct",
        base_url="https://api-inference.huggingface.co/models/Qwen/Qwen2.5-72B-Instruct",
        api_key_env="HUGGINGFACE_API_KEY",
        format_type="huggingface",
    ),
    ModelEndpoint(
        provider="openrouter_free",
        model_name="meta-llama/llama-3-8b-instruct:free",
        base_url="https://openrouter.ai/api/v1/chat/completions",
        api_key_env="OPENROUTER_API_KEY",
        format_type="openai",
    ),
    ModelEndpoint(
        provider="groq_free",
        model_name="llama3-8b-8192",
        base_url="https://api.groq.com/openai/v1/chat/completions",
        api_key_env="GROQ_API_KEY",
        format_type="openai",
    ),
    ModelEndpoint(
        provider="ollama_local",
        model_name="llama3",
        base_url="http://localhost:11434/v1/chat/completions",
        api_key_env="",
        format_type="openai",
    ),
]


class ModelFallbackRotator:
    def __init__(self, endpoints: list[ModelEndpoint] | None = None) -> None:
        self.endpoints = endpoints if endpoints is not None else list(DEFAULT_FREE_ENDPOINTS)

    def query(self, prompt: str, system_prompt: str = "", temperature: float = 0.7, max_tokens: int = 1024) -> tuple[str, str, str]:
        now = time.time()
        sorted_endpoints = sorted(
            self.endpoints,
            key=lambda e: (e.cooldown_until > now, e.failures - e.successes)
        )

        last_error = ""
        for ep in sorted_endpoints:
            if ep.cooldown_until > now:
                continue
            try:
                text = self._call_endpoint(ep, prompt, system_prompt, temperature, max_tokens)
                if text:
                    ep.successes += 1
                    ep.cooldown_until = 0.0
                    return text, ep.provider, ep.model_name
            except Exception as e:
                err_str = str(e)
                last_error = err_str
                ep.failures += 1
                if "429" in err_str or "rate limit" in err_str.lower() or "503" in err_str or "502" in err_str:
                    ep.cooldown_until = time.time() + 60.0
                log.warning(f"Model endpoint {ep.provider}/{ep.model_name} failed: {e}. Rotating...")
                continue

        if self.endpoints:
            ep = self.endpoints[0]
            try:
                ep.cooldown_until = 0.0
                text = self._call_endpoint(ep, prompt, system_prompt, temperature, max_tokens)
                if text:
                    return text, ep.provider, ep.model_name
            except Exception as e:
                last_error = str(e)

        raise RuntimeError(f"All free model fallback providers failed. Last error: {last_error}")

    def _call_endpoint(self, ep: ModelEndpoint, prompt: str, system_prompt: str, temperature: float, max_tokens: int) -> str:
        api_key = ep.get_api_key()
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        if ep.format_type == "huggingface":
            combined = f"System: {system_prompt}\nUser: {prompt}\nAssistant:" if system_prompt else prompt
            payload = {
                "inputs": combined,
                "parameters": {"temperature": temperature, "max_new_tokens": max_tokens, "return_full_text": False}
            }
            resp = requests.post(ep.base_url, json=payload, headers=headers, timeout=25)
            if resp.status_code == 429:
                raise RuntimeError(f"Rate limit 429 from Hugging Face: {resp.text}")
            if resp.status_code != 200:
                raise RuntimeError(f"Hugging Face HTTP {resp.status_code}: {resp.text}")
            data = resp.json()
            if isinstance(data, list) and len(data) > 0 and "generated_text" in data[0]:
                return str(data[0]["generated_text"]).strip()
            if isinstance(data, dict) and "generated_text" in data:
                return str(data["generated_text"]).strip()
            return str(data)

        elif ep.format_type == "openai":
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})
            payload = {
                "model": ep.model_name,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            resp = requests.post(ep.base_url, json=payload, headers=headers, timeout=25)
            if resp.status_code == 429:
                raise RuntimeError(f"Rate limit 429 from {ep.provider}: {resp.text}")
            if resp.status_code != 200:
                raise RuntimeError(f"{ep.provider} HTTP {resp.status_code}: {resp.text}")
            data = resp.json()
            choices = data.get("choices", [])
            if choices and "message" in choices[0]:
                return str(choices[0]["message"].get("content", "")).strip()
            return str(data)

        raise ValueError(f"Unknown format type: {ep.format_type}")
