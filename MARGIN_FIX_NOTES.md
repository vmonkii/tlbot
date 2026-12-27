# Margin & Bracket Fixes — what changed

This patch fixes the "trades larger than the margin size" rejections on
TradeLocker (HeroFX / Hankox / FundedNext / Funder / etc.) and makes
SL/TP attach as a **native broker bracket** so trades open and close
exactly as configured for the chosen timeframe.

## TL;DR

* No more *insufficient-margin* / *order rejected* loops.
* `qty` is now sized off the **broker's reported margin per lot**
  (e.g. SPX500.pro $73 / 0.01 lot) when the spec exposes it. When it
  doesn't, the leverage-formula fallback now uses a much safer 60%
  buffer + a 50%-of-free-margin single-trade ceiling.
* SL & TP are now **sent with the order** (`stop_loss_type="absolute"`,
  `take_profit_type="absolute"`) so the venue enforces them, exactly
  like clicking the BUY button with SL/TP filled in the panel.
* SL/TP distance now **scales with the configured timeframe** —
  1s scalp → tight bracket, 5m / 15m setup → wider bracket.
* SL is forced to be at least 5 ticks (or 0.05% of price) away from
  entry so it can't get spread-clipped on the open.

## Detailed changes

### `bot/brokers.py` — TradeLockerBrokerClient

1.  **Symbol-spec resolution is now variant-aware.** When the user picks
    `SPX500` the broker might actually expose it as `SPX500.pro`,
    `US500`, `US500.pro`, `SPX500.x`, etc. `_resolve_symbol_spec` now
    probes every variant produced by `_symbol_variants` *and* falls
    back to per-instrument `get_instrument_details` so we always get
    the right `contractSize` / `marginRate` / `minQty` / `qtyStep` /
    `tickSize`.
2.  **Margin per unit now prefers the broker's exact number.**
    Resolution order is:
      1. `marginPerLot` / `initialMargin` / `requiredMargin` →
         **dollars per 1 lot exactly as the broker quotes it**
         (this is the SPX500.pro = $73 case).
      2. `marginRate` (percent or fraction).
      3. Leverage formula fallback.
3.  **Safety buffer tightened from 80% → 60%**, plus a hard
    `_SINGLE_TRADE_MARGIN_CEILING = 0.50` so one ticket can never
    consume more than half of free margin even when risk % says
    otherwise.
4.  **`_normalize_qty` is now float-dust safe.** Rounds DOWN to step,
    with `+1e-9` so `floor(0.3 / 0.01)` is 30 and not 29 due to
    `0.3 = 0.29999…`. Final precision-snap removes trailing dust.
5.  **`place_market_order` accepts** `stop_loss_price` and
    `take_profit_price`, snaps them to the broker's tick size with the
    new `_normalize_price`, sanity-checks they're on the correct side
    of the entry, and forwards them to `create_order(stop_loss=…,
    stop_loss_type="absolute", take_profit=…, take_profit_type=
    "absolute")`. If the venue rejects the native bracket, the order
    is retried *without* SL/TP — the engine's own SL/TP polling then
    handles exits as before.
6.  **Below-min-lot bump.** If the requested qty is below the broker's
    `minQty` and margin permits the minimum, we bump up to min lot
    instead of refusing — fixes the "0.005 → 0" edge case.

### `bot/engine.py`

1.  **`_clamp_quantity` no longer silently bumps 0 → 0.01.** When
    `quantity_for_risk` legitimately returns 0 (insufficient margin),
    that 0 propagates to the order layer, which refuses to submit and
    sets a clean `last_error` for `/status`. No more loops trying to
    submit a doomed 0.01-lot order over and over.
2.  **`_compute_entry_bracket` (new).** Computes SL & TP prices at
    entry time, scaled by the configured `timeframe_seconds`:
      * 3 s baseline = 1.0× the configured stop_loss_points
      * 1 s → 0.6×, 15 s → 1.4×, 60 s → 2.0×, 300 s → 3.0×, 900 s → 4.0×
      * logarithmic scaler bounded `[0.6, 4.0]`
    Then:
      * widens SL toward the strategy's structural stop (capped at 3×)
      * forces a minimum distance of 5 ticks or 0.05% of price
      * applies a 2:1 reward:risk default when TP was left at 0
3.  **`_call_place_market_order` (new adapter).** Forwards SL/TP only
    to clients that accept them; falls back to the legacy signature
    via `TypeError` so custom external clients still work.
4.  **Auto-shrink on margin error.** If the broker still rejects for
    insufficient margin (e.g. spread blew through the 60% buffer at
    the instant of execution), the engine halves the qty and retries
    up to 4 times instead of giving up.

## What the user sees

* `/status` shows the live SL / TP prices that match what's attached
  to the actual ticket on the TradeLocker side.
* `last_error` now contains a precise reason when a trade is skipped:
  > Skipping entry on SPX500: free margin insufficient for the
  > minimum lot. Lower risk %, pick a smaller-margin symbol, or top
  > up the account.
* Quantity in the broker UI = quantity the bot intended. No more
  oversized orders, no rejections.

## Files touched

* `bot/brokers.py`
* `bot/engine.py`
* `tests/test_margin_and_bracket.py` (new — 9 tests, all green)

All 16 tests pass (`pytest tests/ -x`).
