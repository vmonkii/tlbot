# ATH Quant Desk for tlbot

The Quant Desk is tlbot's research and validation layer. Nine AI roles move trading ideas through one
shared pipeline: from a source or an idea, to an idea card, to a strategy, to a strategy that has passed
the checks tlbot can run. It does not trade by itself. It directs tlbot's own engine, research harness
and data.

This is an adapted copy of [ATH Quant Desk](https://github.com/GiacomoGhi/ath-quant-desk) by
Giacomo Ghinelli (MIT, see [LICENSE](LICENSE)). The roles, the 10 rules, the card protocol and the
stage names come from that project. The platform-specific parts are rewritten for tlbot.

## Adapted for tlbot

- **The platform is tlbot.** Backtests come from `research.py` and `data/research_results.json`.
  Signal logic comes from `bot/strategy.py`. Market data and charts come from TradingView. Live
  execution belongs to the normal tlbot engine and the selected broker.
- **The AI is Musashi.** `bot/desk.py` loads a role playbook and gives it to tlbot's own AI stack
  (`bot/llm.py`). Each role answers with a verdict and a log line. The desk writes the card and moves
  it only on a clear verdict.
- **The pipeline is private and persistent.** It lives at `data/desk/pipeline` on the data volume.
  It is created at runtime and is ignored by git.
- **The book is seeded.** The five active Code of Honor modes in `bot/models.py`
  (`SUPPORTED_STRATEGY_MODES`) start as library cards. The desk begins with tlbot's real strategies,
  not with an empty board.
- **The visual desk is inside Mainframe.** Open `/mf/desk` in Mainframe for the board, seats,
  activity and card reader. The look follows Mainframe.
- **Gaps are recorded, not hidden.** When tlbot cannot run a stage (for example Monte Carlo,
  walk-forward, a deflated Sharpe report, prop simulation or demo incubation), the role writes the
  gap in `platform-gaps.md` and the card waits or parks. No role invents a result.

## The desk

| Team | Role | Key | Does |
|---|---|---|---|
| Research | Scout | `scout` | Finds sources worth reading and writes leads. |
| Research | Designer | `designer` | Designs leads from a stated mechanism. |
| Research | Analyst | `analyst` | Turns a lead into an idea card and decides gate R. |
| Development | Builder | `builder` | Writes the card in tlbot's strategy code (when sound and clear), maps the rules and fixes the data windows. |
| Development | Verifier | `verifier` | Checks that the rules do what the card says, trade by trade. |
| Validation | Quant | `quant` | Runs the validation stages V1 to V6 that tlbot can run. |
| Portfolio | Portfolio manager | `portfolio-manager` | Demo incubation and portfolios of strategies that fit together. |
| Prop firms | Prop strategist | `prop-strategist` | Prop-firm plans with the best expected value net of fees. |
| Desk | Head of desk | `head-of-desk` | Focus, stale cards, gaps and the weekly report. |

The rules are in [docs/charter.md](docs/charter.md). The stages and checks are in
[docs/design.md](docs/design.md). The folder protocol is in [docs/pipeline.md](docs/pipeline.md).

## How a strategy moves

| Stage | Who | What happens |
|---|---|---|
| R. Idea | analyst | The card: hypothesis, rationale, rules, parameters, costs and frequency. Gate R decides. |
| B. Build | builder | The rules written in tlbot's engine (`bot/strategy.py`, `bot/models.py`) or mapped to the research harness; data windows fixed; code compiled, tested and staged for the owner's Push. |
| C. Verify | verifier | Every rule checked against the implementation and, where available, the trades. |
| V1. Baseline | quant | Default parameters on the development window, net of fees. |
| V2. Optimization | quant | Related parameters tuned in blocks, only where the harness supports a sweep. |
| V3. Robustness | quant | Stressed costs, time blocks, related instruments; Monte Carlo where available. |
| V4. Walk-forward | quant | Rolling re-optimization; a warning, never a fail. |
| V5. Selection bias | quant | Judges the result against every try. |
| V6. Hold-out | quant | One run on the sealed last 20%. Fail = retired, never retuned. |
| P. Incubation | portfolio manager, verifier | Demo trading matched against the backtest of the same days. |

A card that needs a stage tlbot cannot run waits in `4-validate/waiting/` with the gap named.
A card that fails a stage goes to `retired/` with the reason. A card that passes goes to
`6-incubation/ready/` or, when incubation cannot run, stays there with the gap named.

## Use it

### Telegram

| Command | What it does |
|---|---|
| `/desk` | Show the board: cards per stage, library strategies, open work and how to run a role. |
| `/desk run <role\|all> [topic]` | Run one role or a full desk pass with the AI agents. |
| `/desk card <id>` | Show one card: stage, warnings, latest log lines and a short excerpt. |
| `/desk idea <title> \| <thesis>` | Put a new idea on the board as a lead for the analyst. |
| `/desk doc <role\|charter\|design\|pipeline>` | Read a playbook or desk document. |

Role keys are the ones in the table above. `/desk run all` runs the desk roles as a swarm, each on
the work in its own stage.

### Mainframe

Open `/mf/desk` (same login as Mainframe).

- **Pipeline board:** one column per stage; a card moves right as its log says so.
- **Seats:** each role with its current card and last activity.
- **Activity:** recent log lines from every card, newest first.
- **Side panel:** click a card for `lead.md`, `card.md` and `log.md`; click a role for its playbook;
  open the desk documents and the library.
- **Run controls:** run a role or the whole desk from the view.

The main Mainframe page also shows the Quant Desk in the Strategy Deck. A strategy in `7-library/`
appears next to the research winners, in the same card style and with the same fields. That is how
a good desk strategy joins the rest of tlbot's book.

### Files

```
desk/README.md              this page
desk/AGENTS.md              what every role reads first
desk/docs/charter.md        the 10 rules
desk/docs/design.md         teams, stages, checks, limits
desk/docs/pipeline.md       the folder protocol: ids, claiming, logs, warnings
desk/roles/                 one playbook per role
desk/templates/             lead and idea-card templates
desk/settings.example.yaml  every threshold, with its default
desk/LICENSE                upstream MIT licence
```

Runtime data (never committed):

```
data/desk/pipeline/
  ids/  sources.md  queries.md  coverage.md  notions.md  focus.md  platform-gaps.md  reports/
  1-research/    ready/  working/
  2-build/       ready/  working/
  3-verify/      ready/  working/
  4-validate/    ready/  working/  waiting/
  5-holdout/     ready/  working/
  6-incubation/  ready/  working/
  7-library/     portfolios/  prop/  parked/  retired/
```

## Limits today

The desk is honest about what tlbot can and cannot do:

- tlbot has no external strategy platform or MCP tool set. The desk works on tlbot's own research
  harness and engine.
- `research.py` tests variants on cached datasets with real round-trip fees, next-bar-open entries
  and a 70/30 train/test split. It does not run a sealed hold-out, Monte Carlo, walk-forward or a
  deflated Sharpe report. Those stages wait or are recorded as gaps.
- Incubation needs a demo deployment and a trade-by-trade drift check. tlbot's brain records trades
  from normal engine runs, but the desk does not deploy strategies or move real money.
- Real money, purchases and plan changes are always the owner's call. Roles work on demo and
  research only.
- A new live strategy mode needs support in `bot/strategy.py`, `bot/models.py` and the normal risk
  rails. The builder may edit that strategy code when the card is sound and the implementation is
  clear. The change must compile, pass the existing tests and be staged for the owner's Push; it
  never goes live automatically. All other roles align with the builder's decision and judge it in
  their own stage; the owner can always override anything specific they want.

## Credit

Original project: **ATH Quant Desk** — <https://github.com/GiacomoGhi/ath-quant-desk> — MIT,
Copyright (c) 2026 Giacomo Ghinelli. Adapted for tlbot. See [LICENSE](LICENSE).
