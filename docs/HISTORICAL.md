# Historical replay

Issue [#686](https://github.com/KanujVerma/drift/issues/686). This is a
simulation on past prices. It does not change the prospective calendar,
ledgers, or frozen v0.2 limits, and it is not evidence of an investing edge.
Models may already know the public history.

`python -m drift.historical` reuses the supervised portfolio cycle. Each
book is an isolated SQLite ledger under `.local-artifacts/historical`,
starting at $10,000 simulated cash. The universe and local limits match
[V02](V02.md): AAPL, MSFT, JNJ, SPY, a 0.25 position fraction, a $2,000
cash floor, a $1 simulation fee, and a 336-hour execution-price age. Those are
test limits, not an approved product mandate. The prospective session still
uses that age for every citation. This replay does not.

A decision is recorded at 22:00 UTC, after the New York close. The open
is 9:30 a.m. New York and the close is 4:00 p.m. New York, including
daylight time. The historical review window opens then and still closes
at 23:59 UTC. The prospective session is unchanged. The next session's
open is the fill. A companyfacts time after that day's decision waits
until the next session open. The citation age still uses the source
time, so the later ingest does not make the fact fresh. Closes mark the book. The prompt adds a research block
calculated from visible closes, including up to 63 earlier closes,
volume, volatility, drawdown, filings, and the latest revenue, diluted
EPS, and, when the periods match, margin and liabilities over assets.
A close inside 336 hours is a fresh price. An older close can be cited
as history and is not the fill. News older than 336 hours cannot be
cited. A filing stays citable until a later amendment from the same
issuer, for the same report date, replaces it. A fact is replaced only
when the concept, period, and unit match. A superseded or withdrawn row
cannot be cited.
Market context is not a citation for another symbol. Filing text is an
excerpt, untrusted, and not the whole document. The `lessons` book keeps a short
thesis and outcome for each prior decision and omits the raw decision
text. Each report row includes `price_value`: cash plus shares at that
day's close, labeled as a price return. Its benchmark change uses the
first decision day through that day. The manager report is unchanged
and can still omit a cash day's net asset value. A proposal file may
use schema version `1.0` or a string exit condition; those two fields
are rewritten before validation and the action is not. Dividends are not credited and
splits are not applied, because those corporate-action paths are still
unresolved. Portfolio results are price returns net of the simulation fee.
The benchmark prefers Yahoo `^SP500TR` and is labeled total return. A
missing index is a labeled price-only substitute.

Windows are chosen by `drift.historical.select` before any model response:
the earliest non-overlapping 12-session block for bullish, bearish, and
sideways rules. A later, larger move is not preferred. Blocks that contain
a split, or the August 2023 JNJ/Kenvue distribution, are ineligible.

Alpaca is requested first for SIP, then IEX. The book uses raw daily
bars from the first feed that returns them. Adjustment is checked on a
sample, and cash dividends are counted and not credited. No new
credential is created. If Alpaca refuses the request or misses a symbol,
prices come from Yahoo chart v8 quote opens and closes, which are not
official exchange prints. SEC submissions, companyfacts, and a short
excerpt of the primary 10-K, 10-Q, or 8-K supply filings and fundamentals.
Alpaca news is requested for each frozen window. An empty page is recorded
as a coverage gap. X is not collected.

Candidates, when a supervisor runs them, are only
`codex/gpt-6.1-terra@xhigh` and `codex/gpt-6.2-sol@xhigh`. The command
does not call a model. A memory book sees prior decisions. A lessons
book sees a short thesis and outcome for each one. A memory-disabled
book sees positions and marks, not prior decision text.

```bash
uv run python -m drift.historical prepare
uv run python -m drift.historical review --regime bullish --book memory --model terra
uv run python -m drift.historical report
uv run python -m drift.historical --state .local-artifacts/research-cases cases
```

The recorded comparison is in
[evaluation/historical-replay/results.md](../evaluation/historical-replay/results.md).
A later ten-decision check of the research block is in
[evaluation/decision-quality/results.md](../evaluation/decision-quality/results.md).

## Whole-portfolio learning

For full-book comparisons, run the offline
[whole-portfolio CLI](WHOLE_PORTFOLIO.md) with a separate book per arm.
Use this review cycle to test one lesson at a time.

1. Read sealed plans, accepted and refused decisions, fills, marks, and the
   evidence actually visible at each review. Write down one repeatable error
   or useful behavior, its source, a proposed instruction, and a case where
   the rule could be wrong. Separate validation errors from investment judgment.
2. Freeze the dates, lesson text, source eligibility, scoring and adoption
   criteria before inference. Give both arms the same dated evidence, format
   guidance, model, mandate, and accounting. Keep refusals in the assigned
   denominator. The next review inherits the allocation that actually remains.
3. Check selection, fundamental citations, catalyst mechanism, thesis
   invalidation and portfolio allocation against the retained input. Audit
   factual claims and calculations before scoring the prose. Keep dollars
   and tokens separate from the quality score.
4. Compare with cash and a predeclared SPY holding through the same books.
   For an exposure diagnostic, multiply each arm's post-fill dollar exposure
   at the open by SPY's return to the next open or final close. Sum those
   dollar returns and deduct the arm's fees. Reconcile the arm's own price
   changes and fees to its ledger NAV. This diagnostic uses contemporaneous
   filled exposure and can use fractional SPY.
5. Record retain, revise or reject with the measured result and the next
   check. Retain a review aid offline if quality improves across held-out
   windows without weaker factual accuracy or validation. Revise mixed
   effects on development examples and freeze fresh dates. Reject changes
   that reduce quality or weaken safety. Keep economic promotion separate
   until materially broader evidence supports it.

Keep the protocol, source receipts, original replies, reviews and ledger
readbacks together with the results. Reuse the CLI and study inputs for
later tests.

The December 8 matched replay generated twelve native decisions across May
2022 and July 2024. Eleven plans sealed. The lesson produced a valid cited
alternative with a whole-share size and reassessment trigger on five of six
dates, compared with zero of six for the current investor. The lesson lost
less than the current investor in both windows. Cash and a fixed partial SPY
allocation outperformed both arms. The price-only windows used reconstructed
IEX availability and cannot establish a risk-adjusted investing edge.

The offline review now states the exit-condition format enforced at staging.
Numeric exits take a positive canonical decimal string, such as `"424"` or
`"424.05"`, with no `text`. Narrative exits take text with no `threshold`.
The format change addresses two observed failures. A fresh native smoke
review with both rules explicit staged successfully. The allocation lesson
remains experimental.

The December 9 study added SEC facts and dated issuer releases to both arms,
and tested an offline lesson about opportunity selection, operating drivers,
catalysts, invalidation and allocation. All 12 responses sealed and produced
14 simulated fills. The manually scored reviews earned 30 of 30 rubric points
with the lesson and 25 of 30 without it. Catalyst explanations accounted for
four of the five additional points. Both arms used cited non-price evidence
and stated a fundamental or event-based invalidation condition on all six
reviews. The lesson used 160,498 provider-reported tokens versus 160,201.

| Held-out window | Baseline | Lesson | Cash | Fixed SPY | SPY matched to baseline | SPY matched to lesson |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| October 25-30, 2023 | -14.01 bp | +47.08 bp | 0.00 bp | -4.28 bp | -10.12 bp | +4.10 bp |
| February 1-6, 2024 | +23.01 bp | +9.35 bp | 0.00 bp | +16.32 bp | +38.69 bp | +16.70 bp |

The lesson exceeded its own exposure-matched SPY by 42.98 bp in October
and trailed it by 7.35 bp in February. Its residual versus matched SPY
improved over the baseline in both windows, while its raw return improved
in one. The lesson held less equity at every invested open and gross
trading fell from $10,375.16 to $8,198.36. These are four-session,
fee-adjusted price returns using reconstructed IEX open and close data.
Both windows center on earnings and are public historical observations.
Keep the lesson as an offline review aid. Future economic assessment needs
more varied windows and comparable cost and exposure controls.

Examples include separating Microsoft's cloud growth from the effect of the
Activision acquisition on its gaming results, and checking whether Linde's
pricing continues to offset declining volumes. [Microsoft's January 30
release](https://www.microsoft.com/en-us/investor/earnings/fy-2024-q2/press-release-webcast)
and [Linde's October 26 filing](https://www.sec.gov/Archives/edgar/data/1707925/000165495423013397/lin_ex991.htm)
provide the original disclosures.

A separate December 9 scripted rehearsal added the March 2022 oil supply shock
and March 2023 bank stress. It tested whether issuer evidence and the economic
channel changed an event-driven allocation. The first pass retained three
stale-news citation refusals. A citation-corrected diagnostic completed all ten
arms with 30 seals and six fills. In oil, the smaller research-based XOM
allocation earned $86.24 versus $180.75 for the larger catalyst-only allocation
with roughly half the starting equity exposure. Its exposure-matched SPY
control lost $48.80. In banking the research rule held cash,
versus a $63.58 loss for the catalyst-only JPM allocation and a $26.70 gain for
fixed partial SPY. These two observations support further testing of the rule
under different economic channels and risk levels. The study used no new native
model turns and left the prospective configuration fixed.

The next frozen comparison ran 12 native Sol Extra High turns across those
oil and banking dates. All 12 sealed. The dates were new to the native arms
and the scripted control results were already known to the operator. Both
arms used identical dated research and prices. The new lesson required a
grounded entry valuation or an explicit evidence gap, a feasible alternative,
and a reassessment tied to changed information.

| Window | Baseline | Lesson | Cash | Fixed partial SPY | 22-close trend | SPY matched to baseline |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Oil supply shock | +144.40 bp | 0.00 bp | 0.00 bp | -84.72 bp | -122.76 bp | -80.66 bp |
| Banking stress | +31.34 bp | 0.00 bp | 0.00 bp | +26.70 bp | 0.00 bp | +13.60 bp |

The baseline bought XOM in oil and PG during banking stress. Both positions
filled in simulation and exceeded their exposure-matched SPY controls. The
lesson stayed entirely in cash in both windows, so its matched SPY return
was also zero. It quantified the JPM earnings sensitivity and raised the XOM
entry hurdle as price rose. It also passed over the profitable positions. The
lesson used 150,918 provider-reported tokens versus 146,219 for the baseline.
These runs support targeted valuation questions as an offline diagnostic.
Reject the broad entry gate as a default policy on this evidence. Test a
narrower instruction on fresh dates with predeclared exposure bands before
changing the investor. Keep the current prospective configuration fixed.

The December 10 study tested a narrower instruction. It asked the investor
to anchor valuation to the latest supplied post-release price and state
which price would change the allocation. Both arms saw the same reconstructed
opening prices and dated research. All four native Sol Extra High plans
sealed. An independent review with arm labels withheld scored the baseline
3/4 and the instruction 4/4 in each window. Both gains came from connecting
the observed price to a business assumption. The valuation scenarios used
illustrative earnings and multiples.

| Held-out window | Baseline net P&L | Instruction net P&L | Cash | Fixed partial SPY | Baseline matched SPY | Instruction matched SPY |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| May 1–2, 2023 | -$74.42 | -$77.94 | $0.00 | -$16.86 | -$72.99 | -$35.27 |
| November 4–5, 2024 | +$62.47 | +$84.12 | $0.00 | +$17.03 | +$62.74 | +$64.88 |

May exposure dropped from 71.1% to 34.8% of starting capital. The instruction
lost more dollars despite the lower exposure, and the exposure gap exceeded
the predeclared comparability bound. November exposure was 63.4% and 65.4%.
The instruction improved the residual above its own matched SPY by $19.51
over the baseline residual. Baseline turnover was $13,450.62 across both
windows with $9 in fill fees. The instruction turned over $10,021.13 with
$6 in fees. The provider reported 57,687 and 57,443 tokens respectively.
The replay uses one next-open fill window per scenario and excludes dividends
and additional slippage.

Retain the question as an offline review aid. The mixed price results and
short windows do not support a change to the prospective investor. A future
Friday candidate needs fresh held-out dates, the same accounting and reserved
subscription capacity before inference. The closing report starts the evidence
review. It does not launch historical model turns.

### Bounded coordinator

The coordinator can consume a completed Friday repricing diagnostic and
choose two unused cases from a private pool of dated, source-checked inputs.
It selects by date, coverage and distinct event categories before inspecting
outcomes. A second hypothesis can be opened offline from a retained diagnosis
of repeated catalyst materiality failures. Case preparation uses the existing
historical prices and primary research. The preparer attests to the source
inventory and exchange-session sequence. The coordinator checks availability,
timestamps and raw IEX labels for the supplied settlement session. Bring two
eligible cases before attempting inference.

Each run freezes its trigger, case hashes, comparison instructions and
decision rules. Both arms use the same cash book, dated context, model,
costs and run of the existing whole-portfolio stage and settlement gates.
The restricted native worker gets four planning slots and one separate,
blinded grading slot. Cash, fixed partial SPY, a 22-close trend rule and
exposure-matched SPY are the controls. Retain, revise and reject refer to
offline research. A frozen hypothesis has one evaluation and zero automatic
retests. A quota deferral can resume the original protocol. Completed native
turns are recovered from their claims and receipts. An ambiguous or
unqualified turn ends the study.

The coordinator checks included ChatGPT usage before every turn. The weekly
ceiling is 88% used and the short-window ceiling is 85% used where reported,
with two percentage points of headroom below each ceiling. The account must
show zero credits and ordinary usage available. The private study directory
retains quota observations, native replies and the evaluation report.

The Friday timer runs at 5 p.m. Central after the regular close report.
It uses the existing Supervised owner conversation with a
fresh session and the same approved `scripts/drift-simulation close` command.
The separate `learning` task binding in `scheduled.json` selects the
read-only path for that timer. Set `learning_state` to the private research
directory. The regular close binding continues to run settlement and
reporting. A missing Friday mark or unresolved execution defers learning.
The owner summary gives the trigger, the tested change, paired replay results,
the research disposition, and the limits of the evidence. It reports recorded
worker turns and account-wide subscription observations when available.

### December 10 bounded experiments

The equal-dollar alternative test froze JNJ April 5–6, 2023 and CAT
October 30–31, 2024. The first baseline turn attempted a tool call. The
restricted worker blocked it and trace validation terminated the study.
The two assigned dates remain excluded. There is no investment comparison
from this hypothesis.

The catalyst materiality test used four native whole-book decisions and a
separate blind review. The instruction asked for a quantified bridge to a
comparable operating or cash-flow baseline and an observable reason to change
the allocation. The quality score rose from 1/3 to 3/3 on the XOM case and
from 2/3 to 3/3 on the PG case. All four passed the separate factual check.
The XOM analysis quantified a per-barrel cash-flow sensitivity. The PG
analysis reconciled reported and core operating income and the noncash
impairment.

| Held-out session pair | Baseline net P&L | Lesson net P&L | Cash | Partial SPY | 22-close trend | Baseline matched SPY | Lesson matched SPY |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| October 12–13, 2023 | +$11.53 | -$15.54 | $0.00 | -$15.54 | $0.00 | -$7.32 | -$15.54 |
| January 24–25, 2024 | +$19.34 | +$17.11 | $0.00 | +$1.16 | -$9.32 | +$0.01 | +$1.00 |

On the XOM window the baseline bought XOM and the lesson chose SPY.
The lesson reduced the return above matched SPY by $18.85, beyond the
frozen $10 loss threshold in the exposure-comparable window. In the PG
window, the lesson bought five PG shares and four SPY shares. Its $1,797.65 exposure increase
exceeded the $1,500 comparison bound. Turnover totaled $1,670.25 against
$4,452.31 and fees totaled $2 against $3. Reject the lesson as an allocation
instruction. Keep the reasoning observations for offline analysis, with
one next-open-to-close observation per case and no prospective adoption.
