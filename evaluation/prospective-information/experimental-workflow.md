# Experimental official-source workflow

This manual, isolated workflow can attach official research to a scripted
simulated portfolio decision. It does not start the pilot, call a model, schedule
collection, or submit broker orders. It is not a substitute for the current
pilot's daily review. The caller must provide a new state directory and separate
simulation book outside the source tree and all prospective state.

```sh
uv run python -m drift.information --state /path/to/new-research-state collect fed
uv run python -m drift.information --state /path/to/new-research-state collect bls
uv run python -m drift.information --state /path/to/new-research-state collect sec --symbol AAPL
uv run python -m drift.information --state /path/to/new-research-state collect-sec-history --symbol AAPL --max-pages 5
uv run python -m drift.information --state /path/to/new-research-state collect-filing --event-id sec:AAPL:ACCESSION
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
changes in retained bytes; they do not authenticate their provider. Normalized
events are re-derived from retained response bytes before recording and review;
SEC filing and exhibit excerpts must also reproduce their linked parent chain.
Older cache records without the needed parent linkage fail closed. Keep them as
historical evidence and re-collect into a separate cache rather than inventing
a past receipt or rewriting the original record.
Caches created before observation history was made complete also fail closed:
their omitted repeated observations cannot be reconstructed safely.

The SEC collector reads current submissions for one configured company and
detects 8-K Item 2.02 metadata. The separate history command pins a received
submissions manifest and resumes its bounded older-page list after failures.
Its `complete` flag applies only to that manifest's pages; `--restart` may
capture a new manifest only after the previous one completes. Each page keeps
its own receipt. The manifest's CIK and any stated ticker must match the
configured issuer; archive pages are linked to that manifest and expected page
name. Archive page bodies may not independently identify the issuer, and hashes
are not provider authentication. The SEC user agent requires a real operational
contact before unattended requests.
The filing command requires an already received event and records a receipt.
Its bounded excerpt may omit important context. Exhibit collection is disabled
until the rights to retain and use issuer-supplied content are established.
The low-level store is not a general rights-enforcement boundary: establish
rights for each source and permitted use before collecting or retaining bytes.
The workflow does not claim that SEC acceptance is publication or establish
prior byte availability. The BLS CPI and Fed monetary RSS/Atom feeds contain a
bounded set of current entries, not complete archives. BLS feed timestamps are
not verified release times. Revisions to BLS data require retained vintage
records; downloaded current bytes cannot authenticate prior vintages. Duplicate
content is retained once; changed normalized event content gets a new version.
Distinct receipt observations are retained, including repeats and returns to an
earlier normalized revision; identical receipt records are deduplicated.
Conflicting revisions with identical receipt times fail
closed rather than assuming their order. `changes` reports effective visible
transitions, which can reflect parser changes as well as provider revisions. `changes`
reports versions whose availability is in `(since, as_of]`; it does not create
or schedule a reassessment. The context adapter keeps at most three recent
items per source and symbol and reports the omitted count.

For a deliberately synthetic book, `prepare-decision --book BOOK --proposal-id
UUID --as-of TIME --mode daily --symbol SYMBOL` records the exact untrusted
research context in the simulation ledger and ingests its receipt-bound evidence.
Use `--mode reassessment --event-id EVENT` for one available event. A matching
`submit-decision --book BOOK --proposal PROPOSAL.json` accepts only a scripted,
simulated proposal tied to the unchanged review head. It does not run a model,
authenticate a model response, or prove that an external decision-maker read
the exported context. The proposal must name the symbol selected in the review.
The gate applies to this bridge, not to direct calls to the portfolio manager.
Both commands still require the top-level `--state`.

Only SEC, Fed and BLS sources are accepted in this cache. Alpaca News rights for
retention and hosted-model use are not established; the cache rejects it. News
pagination and revision recovery, complete macro release and vintage coverage,
automatic orchestration, model-authenticated decisions, matched controls and
prospective measurement remain open. Output content is untrusted, has not been
independently reviewed, and is not proof of investment value.

For SEC collection, supply the owner's monitored contact address via the
`DRIFT_SEC_CONTACT` environment variable. SEC requests fail before network use
when it is absent, malformed, or a common example-domain placeholder. The check
validates format only; it cannot establish that the address is monitored. The
contact is sent in the SEC User-Agent and is not stored in the research cache.
Fed/BLS collection does not require this setting.

`drift.information.study_costs.quote_study_fill` can quote the proposed $1 plus
0, 10, or 25 basis-point scenarios against an isolated book's settled cash and
cost-basis-denominator limits. It returns the inspected book head but does not
bind its price to a source or cutoff, execute a fill, record a ledger event, or
establish that arms are matched. The production simulation manager still uses
its fixed `fill_fee`; this quote is not yet the study's execution accounting.
`quote_recorded_trade` can instead quote a pending, recorded simulated decision
against a later trade observation in the next declared session, checking its
symbol, availability and evidence hash. It remains non-executing and does not
prove provider origin, a retained source receipt, executable liquidity, the
earliest trade, corporate-action coverage, pending-order interactions or matched
study readiness. The risk quote uses the book at the supplied cutoff, including
any intervening fills; it is not a reconstruction of the book at the trade's
observation time.

An isolated simulation mandate may explicitly acknowledge
`isolated information study; 22:00 UTC post-close review` and require deferred
execution. It can then record a pending scripted decision at exactly 22:00 UTC
after a declared session and before a later declared session, without extending
the session itself. Pilot-marked mandates, pilot-shaped state, source-tree state
and immediate fills are refused. Study-marked books refuse intraday decisions
and more than one distinct decision at a cutoff; this is not a model-request
budget. `execute_pending` for this study marker fails
closed because the 10-bp execution accounting is not yet implemented. The
post-close context can report valuation unavailable rather than carrying a close
forward, and the study-wide call cap, matched arms and Sol authorization are not
implemented. This opt-in is not study readiness or permission to start a run.
