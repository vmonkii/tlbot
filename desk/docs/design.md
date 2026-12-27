# Desk design

How the desk is organised: the teams, how ideas flow, the checks from idea to validated strategy, and
what tlbot can run today. The rules behind it are in [charter.md](charter.md). Every threshold lives
in the desk settings ([settings.example.yaml](../settings.example.yaml); live defaults in
`bot/desk.py`).

## 1. The teams

Each team is one AI role with its own playbook in [`../roles/`](../roles/). A role never grades its
own work: whoever builds a strategy does not verify it, and whoever optimizes it does not judge it.

| Team | Role | Takes | Produces |
|---|---|---|---|
| Research | [**Scout**](../roles/scout.md) | — | Leads: sources worth reading. |
| Research | [**Designer**](../roles/designer.md) | Notions, gaps, retired lessons | A lead for an idea the desk designed from a stated mechanism. |
| Research | [**Analyst**](../roles/analyst.md) | A lead | An **idea card**: hypothesis, rationale, rules, parameters, costs, frequency. |
| Development | [**Builder**](../roles/builder.md) | An idea card | The rules written in tlbot's strategy code when the card is sound and the code is clear (or mapped in the card), with the data windows fixed and tests recorded. |
| Development | [**Verifier**](../roles/verifier.md) | A built card; an incubating strategy | Proof that the trades follow the card, trade by trade where trades exist. |
| Validation | [**Quant**](../roles/quant.md) | A verified card | The validation stages up to the hold-out. |
| Portfolio | [**Portfolio manager**](../roles/portfolio-manager.md) | Validated strategies | Incubation and portfolios of strategies that fit one account. |
| Prop firms | [**Prop strategist**](../roles/prop-strategist.md) | Library strategies | Prop-firm plans with the best expected value net of fees. |
| Desk | [**Head of desk**](../roles/head-of-desk.md) | The whole pipeline | Focus, stale cards, gaps and the weekly report. |

Ideas come from three places and every one goes through the same stages: published sources (the
scout), tlbot's own research winners and retired cards (the scout and analyst), and the desk's own
designs (the designer).

## 2. The pipeline

Ideas flow through `data/desk/pipeline/` as **cards**. Each role pulls work from its own stage's
`ready/` folder, moves it to `working/` and passes it on. The full protocol is in
[pipeline.md](pipeline.md).

```
data/desk/pipeline/
  ids/                      one folder per ID ever issued
  sources.md                every source screened, kept or not
  queries.md                every scout search run
  coverage.md               the scout's slices and which are done
  notions.md                observations worth designing around
  focus.md                  what the head of desk wants researched next
  platform-gaps.md          what tlbot could not do; the ideas it holds back
  reports/                  head-of-desk.log.md and weekly reports
  1-research/    ready/  working/
  2-build/       ready/  working/
  3-verify/      ready/  working/
  4-validate/    ready/  working/  waiting/
  5-holdout/     ready/  working/
  6-incubation/  ready/  working/
  7-library/                strategies that passed
  portfolios/               portfolio cards P-NNNN
  prop/                     prop-firm plans F-NNNN
  parked/                   sound ideas waiting for a missing capability
  retired/                  every idea that failed, with stage and reason
```

- **A card is a folder**, `Q-0001-short-name/`, with `lead.md`, `card.md` and `log.md`.
- **Warnings travel with the strategy.** What does not fail a stage but matters goes in the card's
  **Warnings** section, right under its title. Every later stage, portfolio, prop plan and report
  repeats it. Nobody removes a warning.
- **Nothing is deleted.** Retired ideas stay counted.
- **The five Code of Honor modes are seeded.** On first use the desk creates one library card for
  each mode in `bot/models.py` (`ronin_fvg_reclaim`, `ronin_range_choch`, `ronin_range_choch_fast`,
  `ronin_range_choch_slow`, `ronin_range_choch_tight`). Its evidence comes from
  `data/research_results.json`: trades, win rate, expectancy, profit factor, positive datasets, and
  the parameters from `bot/strategy.py`. The cards say plainly that this evidence is from the
  research harness's 70/30 split, not from a new desk run.

## 3. Data windows

- For a new card the builder writes the window into the card before any run: up to the most recent
  ten years of common history, split **first 80% development** and **last 20% hold-out**, whole days,
  UTC. With less history, the same split applies to what exists.
- Before V6, no role reads, runs or reasons about the hold-out.
- tlbot's cached datasets may not reach ten years and `research.py` uses a 70/30 split. The builder
  writes the real dates the data supports. The quant treats V6 as a gap when the hold-out has
  already been read by an earlier research run.

## 4. From idea to validated strategy

Each stage's criteria are written into the card **before** its runs start. A verdict is never
re-decided after seeing the result.

| Stage | Who | What happens | Pass | Today in tlbot |
|---|---|---|---|---|
| **R. Idea** | analyst | Card written: hypothesis, rationale, rules, parameters, costs, frequency | Gate R in the card | Runs. |
| **B. Build** | builder | Rules written in tlbot's engine (`bot/strategy.py`, `bot/models.py`) or mapped to `research.py`; windows fixed; smoke run and tests recorded | Rules exist in tlbot and trade | Runs. The builder may edit strategy code when the card is sound and the implementation is clear; the edit compiles, passes existing tests and is staged for the owner's Push, never live automatically. |
| **C. Verify** | verifier | Rules checked against the code and the trades; two passes | Every rule fires as written | Runs for card-to-code checks; trade-by-trade checks where tlbot has trade records. |
| **V1. Baseline** | quant | Defaults on the development window, net of fees | `pass_bar` | Runs only when the card's variant exists in the research harness and the data is in `data/research_cache`. |
| **V2. Optimization** | quant | Related parameters tuned in blocks, once through, then a cliff check | Each confirmation passes; cliff check stays profitable | Runs only where `research.py` supports the sweep; else waits with a gap. |
| **V3. Robustness** | quant | Stressed costs, time blocks, related instruments, Monte Carlo | `robustness` | Stressed costs and time blocks only if the harness can run them; Monte Carlo is a gap. |
| **V4. Walk-forward** | quant | Rolling re-optimization | Never fails; sets warnings | Gap. Card waits or records the warning as "not run: gap". |
| **V5. Selection bias** | quant | Result judged against every try | `validation` | Gap; no deflated Sharpe report. Card waits. |
| **V6. Hold-out** | quant | One run on the sealed window, final variant only | `pass_bar` | Runs only with an unseen hold-out window; else waits. Fail = retired. |
| **P. Incubation** | portfolio manager deploys, verifier judges | Demo trades matched to the backtest of the same days | `incubation` | Gap. The desk never deploys. Cards stay in `6-incubation/ready/` with the gap named. |

A card that needs a stage tlbot cannot run goes to `4-validate/waiting/` (or stays in its stage with
the wait written in the card) and the gap is added to `platform-gaps.md`. When the gap closes, the
head of desk resumes the card from that stage. Nothing on the desk stands in for a missing stage
(charter §1).

### 4a. What the pass bar means

- V1 and V6: profit factor at least `pass_bar.min_profit_factor` and at least
  `pass_bar.min_trades_per_8_years` trades, scaled to the window length. A hedge card uses
  `pass_bar.hedge_min_profit_factor`.
- V3: stressed costs at or above the stressed bar, at least `robustness.min_profitable_blocks` of
  `robustness.blocks` time blocks with profit factor above 1, and (where a Monte Carlo tool exists)
  the ruin share and worst-5% drawdown inside their limits. A Monte Carlo that tlbot cannot run is a
  gap; the card waits for it, it is not silently passed.
- V4 never fails a card. The warning goes in the card.
- V5: deflated Sharpe below `validation.deflated_sharpe_fail` fails; below the warn line is a
  warning. Without that report, V5 waits.
- V2 keep rule: keep a pick only when recovery factor rises by at least
  `optimization.min_improvement` **and** net profit falls by at most
  `optimization.max_profit_giveback`. Otherwise the current values stay.

## 5. Portfolios and prop firms

- **Portfolio manager:** builds portfolios from `7-library/` and judges them on correlation,
  drawdown overlap, combined margin and fit to one account. tlbot has no portfolio analyser or demo
  deployment tool for the desk, so the role writes the advisory portfolio card in `portfolios/`, names
  the checks it could not run in `platform-gaps.md`, and never deploys. Real money is the owner's.
- **Prop strategist:** studies prop-firm rule sets and builds plans judged by expected value net of
  fees, not by pass rate alone. tlbot has no prop simulation or compliance tool for the desk, so the
  role writes the plan skeleton with the gaps named. It never buys a challenge.

## 6. What stays with the owner

- **Demo and research are the desk's line.** In tlbot today the desk does not deploy or pause
  anything; it only writes cards, reports and recommendations.
- **Real money is the owner's.** No role moves anything to a real account.
- **Spending.** Plan changes, purchases and prop challenges are the owner's.
- **Deleting** any strategy, card or record, and **unsealing** a hold-out, are the owner's.
- **Focus and priority.** The head of desk sets focus inside these rules; the owner can overrule it.
- **Builder code vs owner's override.** The builder may edit strategy code when the card is sound and
  the implementation is clear. The change is compiled, tested and staged for the owner's Push; it
  never goes live automatically. All other roles align with the builder's decision and judge it in
  their own stage. The owner can always override anything specific they want.

## 7. Running the desk

- Each role is an AI prompt from `roles/`. Telegram `/desk run <role|all>` or the Mainframe Quant
  Desk view runs a role or the whole desk for one pass. The runtime records each answer in the card's
  `log.md` and moves work only on a clear verdict.
- **One role, one stage.** A role works its own inbox first. `/desk run all` runs the roles as a
  swarm so receipts keep moving while validation runs behind.
- **Bring-up:** start with one role (analyst or quant) until the cards read well, then run all.
- The head of desk writes the weekly report in `reports/YYYY-Www.md`.

## 8. Platform gaps

When a role needs something tlbot cannot do, it writes one line in `data/desk/pipeline/platform-gaps.md`:

`2026-12-17 · Q-0006 · walk-forward: research.py has no rolling re-optimization runner`

and stops that card at the stage. The head of desk counts how many cards each gap holds back and
puts the list in the weekly report. Nothing is worked around (charter §1).

Known gaps at the start of the integration:

- Monte Carlo of the backtest's trade order.
- Walk-forward re-optimization on rolling stretches.
- Selection-bias report (deflated Sharpe against every try).
- A sealed hold-out that no earlier run has read.
- Prop-firm simulation and trade-rule compliance.
- Demo deployment and trade-by-trade incubation drift for the desk.
- Portfolio correlation / combined-margin analysis on tlbot data.
