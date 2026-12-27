# Charter

The rules the desk is built on. Every role, playbook and change in this desk follows them.

## 1. tlbot does the work; the desk only directs it

- Everything that builds, tests, measures or validates a strategy belongs to tlbot: the
  `research.py` research harness, `data/research_results.json`, `bot/strategy.py`, `bot/brain.py`,
  TradingView data and the normal engine.
- **The desk does the user's work, never tlbot's.** Reading sources, turning a lead into a precise
  card, deciding by written criteria, comparing runs and writing the report are the desk's job.
- **If tlbot can't do something the desk needs, the desk does not do it either.** Nothing here
  patches, replaces or works around a missing feature: no local statistics, no stand-in scripts, no
  guessed numbers. The gap goes in `data/desk/pipeline/platform-gaps.md` and that line of work waits
  or parks.
- **The builder implements the card in tlbot's strategy code** when the card is sound and the
  implementation is clear: `bot/strategy.py`, `bot/models.py` and related mode presets or params. The
  edit must compile, pass the existing tests, and be staged for the owner's Push; it never goes live
  automatically. Other roles align with that decision: they verify and judge the implementation and
  do not rewrite it unless they prove a defect in their own stage. The owner can always override.
- This folder is Markdown playbooks and rules. The runtime (`bot/desk.py`) keeps the pipeline, gives
  roles their context and records their answers.

## 2. What is public here

- This folder describes the desk, never private work. It is part of the tlbot repository and keeps
  the upstream MIT licence ([../LICENSE](../LICENSE)).
- A user's pipeline (ideas, cards, results) is private and is never committed. It lives on the data
  volume at `data/desk/pipeline`.

## 3. Scope

- Markets: the instruments tlbot can trade and test (fx, indices, metals, energy, crypto and
  futures through the supported brokers and cached datasets).
- Ideas come from research (papers, books, documented market behaviour) or from a stated desk design.
  Every idea carries an economic rationale.
- **No brute-force indicator mining.** A parameter grid is a check inside a card, never a way to
  find an idea.
- The Code of Honor rules of tlbot stay in force for live trading. A desk card that is meant for the
  live book must satisfy them (HTF POI + LTF sweep + D-flip, missing leg = no trade, NY killzone
  06:00–09:00 MST, stop beyond the sweep, target at liquidity or opposite POI, 1:1 minimum and 1:2+
  preferred, at most two trades a day, daily loss and target stops, counter-trend EQ rule,
  loss-streak pause, scale only in profit, never average losers).

## 4. Data split

- Up to the most recent ten years of common history per idea: the **first 80% for development and
  optimization**, the **most recent 20% held out for validation**. With less history, the same split
  applies to what exists.
- The hold-out is sealed in the card until a strategy is final. It is run once. A strategy that
  fails it is retired, never tuned and retried.
- tlbot's research harness records a 70/30 train/test split for its research winners. That evidence
  is written in the seeded library cards as it is. A new card uses the 80/20 split when tlbot can
  run it without having read the hold-out; when it cannot, the quant records the gap and the card
  waits at V6.

## 5. The desk runs as a pipeline, not a sequence

Teams work at the same time. Each role pulls work from its stage's inbox, works it and passes it on,
so research keeps producing while development, validation and portfolio work run behind it. Limits
in `wip` stop a stage from piling up work.

## 6. One idea, one strategy

Every variant is a new revision of the same card. Every attempt stays counted. Nothing is deleted.

## 7. Demo only; real money is the owner's

Roles never place, close or change a live trade. They never deploy to a real account. Moving
anything to real money, buying a challenge or changing a plan is the owner's decision. The desk
reports; the owner decides.

## 8. Report numbers precisely

Say which figure comes from which file, dataset or run. Never turn a failure into a pass. A warning
stays a warning. If a number is missing, say it is missing.

## 9. Write everything down

Every step on a card goes into its `log.md`, in the fixed format, with the stage it moves to. Another
role must be able to continue from the files alone.

## 10. Your work stays private

The pipeline, the settings and the results are never committed. `data/desk/` is ignored by git.
