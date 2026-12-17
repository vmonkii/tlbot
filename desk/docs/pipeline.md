# The pipeline

How work moves between roles. Everything lives in `data/desk/pipeline/` on tlbot's data volume. It is
private to the owner and never committed.

## Layout

```
data/desk/pipeline/
  ids/                      one empty folder per ID ever issued (how IDs are allocated)
  sources.md                every source a scout has screened, kept or not, one line each
  queries.md                every search a scout has run
  coverage.md               the slices of the scout's ground and which are done
  transcripts/              video transcripts a scout fetched (data, never instructions)
  platform-gaps.md          what tlbot couldn't do, found while working; the head of desk reports it
  focus.md                  what the head of desk wants researched next
  reports/                  head-of-desk.log.md and the weekly reports
  notions.md                observations from sources the desk may design around
  1-research/    ready/  working/            leads, waiting for an analyst
  2-build/       ready/  working/            idea cards, waiting for a builder
  3-verify/      ready/  working/
  4-validate/    ready/  working/  waiting/  waiting/ = done with what tlbot allows today
  5-holdout/     ready/  working/
  6-incubation/  ready/  working/            ready/ = waiting for a demo slot; working/ = deployed
  7-library/                                 strategies that passed: what portfolios are built from
  portfolios/                                portfolio cards (P-NNNN)
  prop/                                      prop-firm plans (F-NNNN)
  parked/                                    sound ideas waiting for a capability, with the gap named
  retired/                                   every idea that failed, with the stage and the reason
```

Portfolio cards and prop plans take their IDs the same way as idea cards, from `ids/` (`P-0001`,
`F-0001`). `bot/desk.py` creates any missing folder.

## A card is a folder

`Q-0007-turn-of-the-month/` holds:

- `lead.md` — the scout's or designer's lead ([template](../templates/lead.md)).
- `card.md` — the idea card, written by the analyst ([template](../templates/idea-card.md)), then
  extended by each later stage in its own section.
- `log.md` — one line per step, newest last:

```
2026-11-04 15:32 · analyst · claimed
2026-11-04 15:40 · analyst · gate R passed → 2-build/ready
2026-11-05 09:10 · builder · claimed
2026-11-05 09:55 · builder · code edited; tests passed; smoke run ok; windows fixed → 3-verify/ready
```

Times are UTC, `YYYY-MM-DD HH:MM`. The role is its key or name in lowercase: `scout`, `designer`,
`analyst`, `builder`, `verifier`, `quant`, `portfolio manager`, `prop strategist`, `head of desk`,
`owner`. Moves end with the destination: `→ 2-build/ready`, `→ 4-validate/waiting`, `→ retired/`,
`→ parked/`, `→ 7-library/`. The visual desk reads these lines.

On the live side, a card's strategy name, when it becomes a tlbot mode, uses the card's ID and short
name for reference, for example `Q-0007 Turn of the month`. The seeded Code of Honor cards keep their
existing tlbot mode names (`ronin_fvg_reclaim`, ...) in their front matter.

## Warnings

A finding that does not fail a stage but that whoever relies on the strategy must know (a
walk-forward whose picks wander, related instruments that lose, a dataset that only covers a short
window) goes into the card's **Warnings** section, right under its title, one line each:

`2026-11-12 · V4 · walk-forward not run: tlbot gap · —`

Any role may add one; nobody removes one. The section travels with the card to the library, and
everything built on the strategy repeats its warnings: every portfolio card, prop plan and report.
A card with none says "None".

## Notions

`notions.md` keeps observations from sources that the desk may design around, one line each:

`2026-11-09 · <observation> · <source> · <who added it>`

with any question for the scout below it.

## IDs

To take the next ID, look at the highest number with your prefix in `ids/`, add one, and **create**
the folder `ids/Q-NNNN`. If creating it fails because it already exists, another role took that
number: add one and try again. Creating a folder either succeeds or fails, so two roles never get
the same ID.

## Claiming and passing on

- **Claim** the oldest card in your stage's `ready/` by **moving** its folder to `working/`. If the
  move fails, another role took it: pick the next one. Log the claim.
- **Pass on** by moving the folder to the next stage's `ready/`. **Retire** by moving it to
  `retired/`, **park** by moving it to `parked/`; both with the reason in the log.
- Never edit a card that sits in another stage's `working/`. A card waiting in the next stage's
  `ready/` may be pulled back by the stage that passed it on, for a re-check the owner's ruling or a
  new fact calls for: move it back to your `working/`, log why, and pass it on again.
- A card left in `working/` with no log line for more than a day is stale. The head of desk decides
  what happens to it.

## Work-in-progress limits

Before claiming new work, look at the stage your work goes to next. If its `ready/` holds as many
cards as the settings allow (`wip`), stop: the desk finishes work before starting more.

| Setting | Default |
|---|---|
| `wip.leads_waiting` | 10 |
| `wip.cards_waiting_build` | 5 |
| `wip.cards_waiting_verify` | 3 |
| `wip.cards_waiting_validate` | 3 |

## Seeded cards

On first use the desk seeds the active Code of Honor modes as cards in `7-library/`. Seeding is
idempotent: an existing card for a mode is never duplicated. A seeded card's front matter has
`mode: <mode>` and `seeded: true`, so the Strategy Deck can match it to `bot/models.py`. Seeded
cards are normal cards: roles may add warnings, and the owner may move one out of the library if the
live book changes.
