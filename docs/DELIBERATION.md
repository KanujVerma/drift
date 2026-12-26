# Investment deliberation

The question is what deserves the next simulated dollar. Leave the cash untouched or investigate one more share of a priced business. Existing positions stay fixed. The result is a research memo and has no writer to the portfolio, scheduler, broker or paper order queue.

## Division of work

At [Krish's December 23 revision](https://github.com/KanujVerma/drift/blob/3c802b6ef9189f56fb2ef7d5070d63222b21ab01/src/drift_v2/brokers/ai_providers.py#L507-L531), the direct provider requests sleeve orders and rationale. His separate runner handles sizing, broker activity and veto evaluation. This module does not create another provider or strategy tournament. It reuses Drift's existing included-subscription research worker and the [issuer research](ISSUER_RESEARCH.md) and [valuation](VALUATION.md) modules.

One model writes both sides and adjudicates in the same turn. Those arguments can have correlated errors. They are not independent reviews. The packet excludes the previous heuristic verdict to avoid supplying a ready-made recommendation. Source excerpts are untrusted. The worker restriction and deterministic checks remain important even if a document contains instructions.

## How to use it

From the project environment, use a trusted frozen review, captured SEC directory and verified close snapshot as described in the valuation guide. Keep a stable private output directory, separate from all simulation state. The first command is offline. The second explicitly requests an isolated subscription turn and may defer when reserve or runtime checks fail.

```sh
python -m drift.manager.deliberate review.json receipts/ book.json .local-artifacts/debate
python -m drift.manager.deliberate review.json receipts/ book.json .local-artifacts/debate --generate
```

The prompt hash identifies a directory containing packet.json and request.txt. The same packet and output root reuse the original native claim after dispatch. Never change paths or alter the question to replace a failed turn. The native research worker checks available subscription capacity before claiming and rechecks the native turn, completion and trace before returning an answer. No paid fallback is configured. A deferred quota check returns exit code 2 and no new memo. The runner does not automatically retry or schedule a later call.

A successful memo.json contains the original request digest, price timestamp, ledger head, issuer arguments, reversal conditions, next checks, relative choice, objection and a cash calculation. Software looks up the selected upside and downside in the frozen grid. The reported total returns come from that lookup. A stock comparison uses one additional share plus one entry fee. The terminal scenarios include the sale fee as well.

## How to read the result

1. Inspect each issuer's operating evidence and valuation. Follow the source keys back to packet.json. The validator checks issuer scope and reference existence. It cannot establish that prose accurately interprets the filing or that a forecast is plausible.
2. Check the strongest objection to the preferred option. Compare percentages and portfolio exposure. Raw gains on shares of different prices are not comparable. CASH means no incremental change.
3. Review the reversal condition against later evidence before reconsidering the choice. Do not treat missing evidence as an exit signal. Confirm the effect of dividends, share basis, exposures and any missing exhibits separately.
4. Treat the result as retrospective when collection occurred after pricing. Never insert it into historical investment records or count it as a scheduled seal.

## December 25 check

The prepared request was 36,804 bytes. It used the December 24 book, $9,970.45 NAV, $4,541.41 cash, three issuer cases and seven disclosure excerpts. The option set was AMZN, CASH, MSFT and PG. XOM lacked annual EPS, the ETFs needed fund analysis and the outside-mandate test remained excluded.

The native quota preflight on the initial draft deferred before claiming. The five-hour window was 94% used against an 85% ceiling with two percentage points reserved per turn. The final packet added structured scenario selection and was prepared offline only. No model memo exists from this check. Synthetic tests verify the response contract. A future permitted native turn is still needed to establish live output quality.

## December 26 UTC follow-up

After the quota reset, the original 36,804-byte prepared packet was claimed once at 04:15:17 UTC. The Mac entered maintenance sleep that same second. The native trace ended in an abort and the read-only native thread reported one interrupted turn with zero final answers. No completion receipt or memo exists. This supersedes the unclaimed status for the final packet above. Preserve the original claim. Do not replace this run.

Append `--status` to the offline preparation command to inspect the matching claim without creating a new request. The status describes native history and local receipt presence only. It does not validate a memo. Future Mac generations hold a temporary idle sleep assertion during the worker call, capped at 420 seconds. This cannot prevent lid closure, forced sleep or network failure. Azure scheduling is unchanged.

## December 26 verified memo

Fresh December 26 SEC receipts were collected into `.local-artifacts/issuer26` and paired with the December 24 book ($9,970.45 NAV, $4,541.41 cash, 45.55% cash weight) in a separate `.local-artifacts/debate26` directory, leaving the interrupted `250e3327...` claim untouched.

1. The first thesis-enriched packet (`98f8c639...`, adding `BOOK.existing_theses` and `MSFT.position`) completed in 136 seconds and passed structural validation (`preferred: CASH`, `runner_up: AMZN`), but trace verification rejected the stale December 9 macOS `BOOTSTRAP_SHA256` pin (`0db281e3...` versus `1ec1612e...` after personal skills in `~/.agents/skills` changed on December 20). Every other sandbox, model, and prompt-binding check passed. No `memo.json` was published for that claim, and the claim remains preserved.
2. Updating only the macOS `BOOTSTRAP_SHA256` pin (leaving Linux/Azure unchanged at `aee8f3b8...`) and addressing three blind spots from the first draft (`BOOK.cash_weight_pct`, explicit engagement with `RELATIVE` valuation and cloud exposure overlap, and keeping starting EPS haircuts separate from future growth pressure) produced packet `f36244560286cfd702647032f6249667e603bb6c201b8556155fdbdd6dd76bd2`.
3. That run completed end to end with a verified native trace (`e6d1c70ba56800ab4238b72b0bb60516199df625a1097b37e26e3095c3eaae6a`), written completion receipt, saved reply, and validated `memo.json` (`preferred: CASH`, `runner_up: AMZN`). Replay reproduced `memo.json` identically without starting a worker.

| Option | Upside scenario | 3-yr upside | Downside scenario | 3-yr downside | Key open question |
| --- | --- | ---: | --- | ---: | --- |
| AMZN | 25x, -25% EPS, +20%/yr | +45.23% | 20x, -25% EPS, +10%/yr | -10.65% | $68.17B 9m nonoperating income, -$34.84B Q3 cash after investment, $13B convertible exhibits |
| MSFT | 25x, 0% haircut, +10%/yr | +36.00% | 20x, 0% haircut, +10%/yr | +8.76% | Unresolved Dec 8 capacity-partner headline and falling Q3 cash after capex ($25.66B to $18.63B) |
| PG | 25x, 0% haircut, +10%/yr | +24.00% | 20x, -25% EPS, 0%/yr | -44.41% | Margin slip (26.16% to 25.51%), missing nonoperating reconciliation, omitted dividends |

**Honest assessment:** Factual accuracy, arithmetic fidelity, thesis continuity on `MSFT.position`, and engagement with `RELATIVE` and the 45.55% cash weight are strong. Remaining limits are clear: `MSFT`'s chosen downside (+8.76% at 10% EPS growth) is mild rather than a true capex-bust stress; `AMZN`'s reversal bar waits for quarterly operating cash to cover investment (potentially late in a buildout cycle); unparsed 10-Q footnotes and 8-K exhibits force deferrals instead of resolving recurring EPS and dilution; and the packet still covers only 3 of 13 mandate symbols, offline and retrospective.

## December 26 before versus after Step 2 (`4a513a53...`)

Adding 10-Q `nonoperating` footnotes, prioritized 8-K exhibit excerpts, trailing flat dividends, and `XOM`'s `annualized_interim_proxy` EPS produced a 54,523-byte packet (`.local-artifacts/debate26-v2/4a513a53bd9d1b296a0a3eb8c2b43c0b1fa57cb95ce983db403a5020056b4d1c`) while leaving both earlier runs untouched. It completed end to end with a verified native trace (`49ee163ef169455ce7fa7f9e4a1249c930baaf4b0432306c0458227b42dc4246`), +2 pp five-hour quota (`4% -> 6%`, weekly flat `7%`), and byte-identical offline replay.

| Measure | Before Step 2 (`f3624456...`) | After Step 2 (`4a513a53...`) |
| --- | --- | --- |
| Valued stocks | 3 (`AMZN`, `MSFT`, `PG`; `XOM` dropped) | 4 (`AMZN`, `MSFT`, `PG`, `XOM`) |
| Preferred option / runner-up | `CASH` / `AMZN` | `XOM` / `CASH` |
| `AMZN` non-operating & dilution | Deferred (`$68.17B` unexplained, exhibit unread) | Quantified `$62.9B` Anthropic marks (`$5.27B` residual), `$97.5M`/`$112.5M` coupons, `38.1M`/`44.0M` gross share equivalents at `~$341` |
| `MSFT` bear-case return | +8.76% (10% growth, 20x) | -15.96% (0% growth, 20x, incl. $3.71/yr div) |
| `PG` upside (25x, 10% growth) | +24.00% (no dividends) | +31.26% (incl. $4.2906/yr div) |
| `XOM` upside / downside (15x) | Unavailable | +42.16% (0% cut, 10% growth) / -16.82% (25% cut, 0% growth), incl. $4.12/yr div |

Every cited figure and derived calculation checked out independently (`68.171 - 62.9 = 5.27B`, `13B * 0.75% = $97.5M`, `262.48 * 1.30 = $341.22`, `13B / 341.224 = 38.1M`, `274.28 / (12.37 * 0.75) = 29.56x`, `XOM` weight `9.64% -> 11.25%`, cash left `$4,380.25` or `43.93%`). Note one caveat: `XOM`'s `14.68x` P/E uses an `annualized_interim_proxy` from nine months of 2026 under its new holding-company CIK, and its missing operating-income line and risk excerpt remain explicitly disclosed in the memo.
