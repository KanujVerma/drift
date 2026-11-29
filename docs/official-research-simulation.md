# Isolated official-research reviews

This experimental Python interface adds Fed monetary-policy feed entries, BLS CPI
feed entries, and SEC 8-K item 2.02 metadata to a local simulated decision. It
does not alter the prospective pilot, create a schedule, place orders, supply
market prices, or establish an investing edge. The SEC metadata is not the
underlying earnings release. Sources and summaries are untrusted; a hash preserves
what was received but does not authenticate its origin or prove when it was
historically available.

Use two separately created `PortfolioManager` ledgers with the same price-only
packet and simulation mandate, outside the source and pilot directories. The
mandate must use `post_decision_execution`. Call `capture` in
`drift.research.official` for `fed`, `bls`, and optionally `sec` with a configured
symbol and real identifying contact. The SEC limits automated access and requires
an identifying user agent; do not use this interface for bulk retrieval. Record
source failures as gaps rather than filling them with assumed information.
`Receipt.events()` parses the captured bytes; `changed_events` identifies new or
changed event versions. Repeated unchanged receipts are not new events.

For each book, call `prepare_review` with the same cutoff. The control arm takes
no receipts; the research arm takes the captured receipts. Pass an `event_id` to
review one event instead of the daily selection. Each review retains its source
receipts and exact model-visible context in that book's ledger. It is available no
earlier than the later of publication or update and observed receipt. The
research field is background context, not a citable company-specific observation.
Momentum calculations use the existing screen and are not citations.

`live_review` uses the existing verified subscription adapter and records the
attempt, completion and simulation decision. The decision is timestamped at
response completion; a later observation is required for an eligible fill. A
failed request is recorded without a decision; a recorded completion can be
finished with `recover_completion` without making a second model request.
Submitting fabricated local data or an untrusted clock is not evidence of real
source availability, market execution, or a valid prospective study. Define a
matched study protocol and obtain eligible market and execution data separately
before drawing performance conclusions.
