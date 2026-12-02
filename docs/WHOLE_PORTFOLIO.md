# Supervised whole-portfolio simulation v1

Run this path with `python -m drift.prospective --state <separate-directory> whole`.
It opens one local SQLite book with $10,000 of simulated cash. Its files and
mandate are separate from the [v0.6 pilot](V02.md). The 13-symbol prospective
trade universe, the 25% cost-basis position limit, the $1 fee per fill and
whole-share sizing apply. Simulated cash may reach zero after fees. Borrowing,
short sales and leverage are outside the mandate. A market move can take a
marked position above the cost-basis limit without triggering a sale.

## Run a local scenario

Use a new directory outside the checkout and a supplied `ResearchPacket`. The
packet declares the scenario calendar and the 13 trade instruments. Its
opening evidence and baseline levels must have been available by the first
session open. Use the existing `CENT_BASIS_ALLOCATION` packet limitation to
select cent-rounded partial-sale basis. See
[test_prospective_whole.py](../tests/unit/test_prospective_whole.py) for a complete
synthetic packet, plan and sequence of ingest batches.

```sh
uv run --locked python -m drift.prospective --state "$drift_state" whole open "$packet"
uv run --locked python -m drift.prospective --state "$drift_state" whole context --now "$review_time"
uv run --locked python -m drift.prospective --state "$drift_state" whole stage "$plan" --now "$review_time"
uv run --locked python -m drift.prospective --state "$drift_state" whole inspect-stage
uv run --locked python -m drift.prospective --state "$drift_state" whole review-stage "$stage_hash" --actor "$operator" --decision approve --rationale "$judgment" --now "$approval_time"
uv run --locked python -m drift.prospective --state "$drift_state" whole resume-stage "$stage_hash" --now "$seal_time"
uv run --locked python -m drift.prospective --state "$drift_state" whole ingest "$batch"
uv run --locked python -m drift.prospective --state "$drift_state" whole settle --now "$settlement_time"
uv run --locked python -m drift.prospective --state "$drift_state" whole mark --now "$mark_time"
uv run --locked python -m drift.prospective --state "$drift_state" whole status --now "$mark_time"
```

The scenario clock defaults to UTC wall time. Explicit `--now` is for local
scenarios. Submit each `IngestBatch` in availability order. Each batch uses one
availability timestamp and only forward-moving inputs enter the ledger.
Marking requires an eligible close for every holding in the same declared
session.

One context contains cash, holdings, the mandate, retained outcomes and
evidence, and the JSON schema for a single plan. Copy its receipt hash,
per-symbol proposal IDs, cutoff and model label. Supply one action per holding.
A buy on an existing holding increases it. A sell can reduce or fully close a
holding. A hold keeps the quantity. An empty list means an all-cash hold. Each
leg carries a thesis, horizon and explicit reassessment conditions. For this
version, evidence citations must be visible in that receipt and concern the
leg's symbol. A local supervisor judges the exact staged plan and records a
rationale for the whole plan and its citations.

The receipt, exact staged proposal, approval, submission intent, recorded
decisions and final seal are linked in the ledger. The final seal authorizes
fills only if every decision was accepted. Any rejection invalidates the
whole submission. After an interruption, resume with the same stage hash
within the receipt's session. Use `whole abort-stage --reason ...` to close an
unsealed plan that cannot resume.

## Settlement and performance

- Both the observation and availability times for each trade must be strictly
  after the plan seal. A trade observation must fall inside a declared session.
  Use an eligible print per leg. Settle observed trades in timestamp order,
  with sells before buys at a tie and the symbol as a stable tie-break. A late
  print that precedes the last processed print in that order is ineligible.
- Each fill checks the actual cash, holdings and cost basis left by the
  preceding fills. A risk refusal at the first eligible price closes the leg.
  A later sale can fund a later buy, and cannot fund an earlier buy. A leg
  with missing input stays pending through the next declared session close
  and expires at that cutoff or the first settlement after it. A new review
  waits for the prior plan's legs to settle or expire.
- Reports keep fees, cash, exposure, valuation and retained outcomes. They
  compare from the $10,000 opening to the reporting session. The preferred
  series is supplied S&P 500 total return with a level available at opening
  and a later level received during the reporting session. A complete
  price-only series can substitute with an explicit label. If neither has
  both endpoints, the comparison is unavailable. The comparator uses supplied
  receipt times, and the simulated holdings do not receive dividends or cash
  interest.

## Before prospective operation

This local path validates content, times and approvals within the book. The
named model and actor are caller assertions. A trusted collector still needs
to supply exchange hours, regular-session prints, corrections,
corporate-action coverage, and benchmark provenance before an operational
run. Bring up that adapter with one isolated book and a supervised run.
The smallest model integration is to give an authorized native Sol Extra High
session the frozen `whole context` output and its schema, then stage the
returned JSON and retain the runtime and tool evidence alongside the receipt.
The v0.6 direct Responses path currently sends an empty tool list. This
candidate adds no provider requests, external writes, funding, or scheduling.
