# Experimental official-source workflow

This manual, isolated cache is a research prototype. It never starts the pilot,
updates a portfolio, calls a model, schedules collection, or submits orders. It
is not a substitute for the current pilot's daily review. The caller must provide
a new state directory outside the source tree and all prospective state.

```sh
uv run python -m drift.information --state /path/to/new-research-state collect fed
uv run python -m drift.information --state /path/to/new-research-state collect bls
uv run python -m drift.information --state /path/to/new-research-state collect sec --symbol AAPL
uv run python -m drift.information --state /path/to/new-research-state collect-filing --event-id sec:AAPL:ACCESSION
uv run python -m drift.information --state /path/to/new-research-state collect-exhibit --event-id sec:AAPL:ACCESSION
uv run python -m drift.information --state /path/to/new-research-state changes --since 2026-11-29T10:00:00+00:00
uv run python -m drift.information --state /path/to/new-research-state review --mode daily --context /path/to/synthetic-context.json
uv run python -m drift.information --state /path/to/new-research-state review --mode reassessment --event-id sec:AAPL:ACCESSION --context /path/to/synthetic-context.json
```

Replace `ACCESSION` with an actual event ID from `changes` or `review` and use
separate, deliberately synthetic context data while testing. No default state is
provided. The cache refuses an existing SQLite database without its own
application marker, a source-tree path, or a known prospective-state path.
Copies of the government responses and their hashes remain in that state. A
receipt-key hash is SHA-256 over the source label, a zero byte, and response
bytes; `body_sha256` hashes only the response bytes. These hashes detect
changes in retained bytes; they do not authenticate their provider.

The SEC collector reads current submissions for one configured company and
detects 8-K Item 2.02 metadata. It does not fetch older SEC submission pages.
The separate filing and exhibit commands require an already received event and
an unambiguous Exhibit 99.1 press-release link in the primary filing. They
record separate receipts and use bounded excerpts, which may omit important
context. They do not claim that SEC acceptance is publication or establish
prior byte availability. The BLS CPI and Fed monetary RSS/Atom feeds contain a
bounded set of current entries, not complete archives. BLS feed timestamps are
not verified release times. Revisions to BLS data require retained vintage
records; downloaded current bytes cannot authenticate prior vintages. Duplicate
content is retained once; changed normalized event content gets a new version.
Changes can also reflect parser changes, not solely provider revisions. `changes`
reports versions whose availability is in `(since, as_of]`; it does not create
or schedule a reassessment. The context path is an explicit demonstration
adapter, not integration into the pilot decision or evidence ledger. It keeps at
most three recent items per source and symbol and reports the omitted count.

Only SEC, Fed and BLS sources are implemented here. Alpaca News rights for
retention and hosted-model use are not established; no news is stored by this
prototype. Pagination and incremental overlap for news, historical SEC pages,
full macro release context, automatic orchestration, hardened recovery and a
complete source-to-actual-decision integration remain open. Output content is
untrusted, has not been independently reviewed, and must not be treated as a
recommendation or proof of investment value.
