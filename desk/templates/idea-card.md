---
id: Q-0000
title: <short name>
source: <authors, title, year> — <link>
published: YYYY-MM-DD
instrument: <tlbot symbol; for a basket, "basket" and the symbols in Rules>
related_instruments: [<symbols the same idea should also work on>]
timeframe: <execution event, e.g. on close(H1)>
expected_trades_per_year: <number>
mode: <tlbot mode from bot/models.py if one exists, else empty>
seeded: false
---

# Q-0000 <Short name>

## Warnings

None. <!-- Every stage adds its warnings here, one line each: date · stage · what, with its figures · source.
     Nobody removes one; they travel with the strategy into every portfolio, prop plan and report. -->

## Hypothesis

<One sentence: what happens in the market, and how the strategy profits from it.>

## Why it should work

- **Who is on the other side:** <who pays, and why they keep paying>
- **Why it should persist:** <risk premium, behaviour, structure, flows…>
- **What would kill it:** <the change in the market that would end the edge>

## Evidence in the source

<Markets, period, frequency, reported results, whether costs were included. Recorded, never targeted.
For a seeded tlbot research card, quote data/research_results.json: trades, win rate, expectancy,
profit factor, total R, max drawdown, positive datasets, timeframe and the train/test split.>

## Rules

- **Evaluated:** <execution event, e.g. on the close of a 15m bar>
- **Entry:** <exact conditions>
- **Exit:** <exact conditions>
- **Stop loss / take profit:** <…>
- **Sizing:** <the source's, or the desk default from the settings>
- **Filters, sessions, time zone:** <… tlbot's live killzone is 06:00–09:00 MST, 13:00–16:00 UTC>

## Parameters

| Parameter | Default (from the source) | Plausible range | Block |
|---|---|---|---|
| | | | — / 1 / 2 … |

## Optimization plan

The blocks the quant tunes at V2, once each, in this order. One or two related parameters per block
(`optimization.max_parameters_per_block`); each grid within `optimization.max_runs_per_sweep` runs.
Parameters in no block stay at their defaults. "None" when nothing is tuned.

| Block | Parameters | Range and step | Why together, and why at this point in the order |
|---|---|---|---|
| 1 | | | |

## Related instruments

| Symbol | Session times and time zone | Price distances | Anything else tied to the instrument |
|---|---|---|---|
| | | | |

Every parameter not in this table keeps the main instrument's value.

## Departures from the source

<Every place the rules differ from the source, or interpret something the source leaves open, with the
reason — decided without looking at any results.>

## Expected frequency

<Trades per year and how the estimate was made; compared with pass_bar.min_trades_per_8_years.>

## Costs

<The average move the strategy captures per trade against the round trip tlbot charges in research.py
(COST_PCT / FUTURES_COST_ABS) and financing for overnight holds.>

## On tlbot

<Each rule mapped to what tlbot has: the close-only engine in bot/strategy.py (COH_MODE_PARAMS or an
indicator), the research.py simulator and its cached datasets, or a named gap. The builder may edit
strategy code (bot/strategy.py, bot/models.py, mode presets) when the card is sound and the
implementation is clear; the edit compiles, passes existing tests and is staged for the owner's Push.
Never assume a construct exists.>

## Gate R

- [ ] A rationale exists, with someone on the other side
- [ ] Every rule can be written in tlbot's engine or research harness (or the gap is named and the card
      is parked)
- [ ] Not a duplicate of a card in any stage, `parked/` or `retired/`
- [ ] Expected trades meet the settings' minimum
- [ ] The edge per trade clears the costs (or `research.min_edge_to_cost` is 0: costs recorded, judged
      by V1 and V3)
- [ ] The optimization plan: blocks of related parameters (at most two each), ordered by the mechanism,
      each grid within the run limit

<!-- Later stages add their own sections below, in this order: Windows and Build (builder), Verify
     (verifier), Validation and Hold-out (quant), Incubation (portfolio manager and verifier). -->

## Windows

- Development: YYYY-MM-DD → YYYY-MM-DD
- Hold-out:    YYYY-MM-DD → YYYY-MM-DD   (sealed: not read before V6)

## Build

- tlbot mapping: <mode / variant name, file and function>
- Code changes: <files changed and what changed, or none>
- Tests: <command and result, or not needed>
- Built as the card says, except: <nothing / each difference and why>
- Smoke check: <dataset(s), trades, run/command>

## Verify

- Pass 1: <conforms / defects, with the rule and the sample checked>
- Pass 2: <conforms / defects / not due yet>
- Verdict: <conforms → 4-validate/ready | defects → 2-build/ready | question → 1-research/ready>

## Validation

### V1. Baseline
- Plan written first: <variant, datasets, window, costs, pass bar>
- Result: <figures and source file>
- Verdict: <pass / fail / waiting: gap>

### V2. Optimization
- Plan written first: <blocks, ranges, steps, keep rule>
- Result: <figures and source>
- Verdict: <pass / kept defaults / fail / skipped / waiting: gap>

### V3. Robustness
- Costs: <stressed result>
- Trade order (Monte Carlo): <result or WAITING: gap>
- Through time: <blocks and result>
- Related instruments: <result or warning>
- Verdict: <pass / fail / waiting: gap>

### V4. Walk-forward
- <result or warning "not walked forward: tlbot gap">

### V5. Selection bias
- <result or WAITING: gap>

### V6. Hold-out
- Plan written first: <final variant, sealed window, costs, pass bar>
- Result: <figures and source>
- Verdict: <pass / fail / waiting: gap>

## Incubation

- <deployment, live trades and match, or WAITING: tlbot desk cannot deploy; owner's engine only>

## Log format

The runtime writes `log.md` next to this card, newest last, UTC, one step per line:

```
2026-12-17 14:05 · analyst · claimed
2026-12-17 14:20 · analyst · gate R passed → 2-build/ready
2026-12-17 15:10 · builder · claimed
2026-12-17 15:40 · builder · rules mapped; code edited; tests passed; windows fixed → 3-verify/ready
```

Moving lines end with `→ <stage>/ready` (or `→ <stage>/waiting`, `→ retired/`, `→ parked/`,
`→ 7-library/`). Never edit another role's lines.
