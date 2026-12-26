# Which decision deserves a second look?

This is a read-only research exercise on the existing simulation. It has no broker path. The owner’s mandate and scheduled decision prompt are unchanged.

## December 24 worked example

The morning packet covered six closes through December 23. AMZN led the unheld names at +9.22%, versus +5.51% for SPY. Held MSFT gained +9.12%. A tenth of a percentage point separates the two tech names. Buying AMZN because it won this screen would be a weak argument for taking on more overlapping cloud exposure. The newest headline quoted a valuation opinion. Ask for comparable cash generation after capital expenditure, evidence on cloud margins, and a reason to prefer AMZN over simply retaining MSFT and cash. A one-share scenario would leave $4,267.26 of $4,541.41 after the simulated fee.

MDY gained 2.68% but trailed SPY by 2.83 percentage points. The last thesis called for reassessment if ISM services new orders fell below 50 or comparable mid-cap borrowing spreads widened materially. The selected headline discussed long-run ETF returns. It answered neither question. A one-share sale halves the holding. Treat the thesis check as unresolved. Neither relative weakness nor missing evidence establishes that an exit condition fired.

**Research conclusion.** Obtain the issuer and macro evidence before proposing either change. Retain cash as an explicit comparator. This retrospective assessment did not create a December 24 decision.

## How the screen did

The December 25 read-only Azure replay verified 116 events. Among 12 frozen reviews, two lacked sufficient lookback, ten yielded a research priority and four had subsequent reviews with all required prices. The test buys one hypothetical share at the decision-day close and marks it five subsequent exchange sessions later. The comparison invests the same principal in fractional SPY. Both invested paths pay one entry fee. Cash earns zero.

| Review | Candidate | Last close | Versus cash | Versus SPY |
| --- | --- | --- | ---: | ---: |
| Dec 10 | PG | Dec 17 | -$2.80 | -$5.65 |
| Dec 14 | AMZN | Dec 21 | +$15.18 | +$3.78 |
| Dec 15 | AMZN | Dec 22 | +$20.88 | +$7.27 |
| Dec 16 | PG | Dec 23 | +$1.42 | -$7.10 |

These are overlapping retrospective comparisons of a price screen. They do not measure AI skill. The repeated AMZN windows largely capture the same move. Do not total them as independent profits. No exit costs, dividend credits, split adjustment or actual execution. Exclude corporate-action windows before relying on results. A later frozen morning packet is required, so a closing mark by itself does not count.

## Division of work with Krish

Reviewed the [December 23 backup](https://github.com/KanujVerma/drift/tree/3c802b6ef9189f56fb2ef7d5070d63222b21ab01) from source only. Git showed no common ancestor with main. The launch guide describes timers, but Git cannot establish actual fills, results or current machine state.

**Case for adopting v2.** It already connects research packets, target weights, bid and ask sizing, a paper runner, three virtual portfolios, reconciliation, a scoreboard and veto attribution. It also has walk-forward and strategy tournament tools. Rebuilding those in this branch would waste effort. If the immediate objective were comparing three end-to-end ETF strategies in a paper account, v2 would be the natural starting point.

**Case against replacing the current book.** The [three allocations](https://github.com/KanujVerma/drift/blob/3c802b6ef9189f56fb2ef7d5070d63222b21ab01/src/drift_v2/brokers/cli.py#L117-L152) each start at $30,000 and deliberately use disjoint symbols. That helps separate positions in one account. The rules portfolio gets VTI, SCHG, IBIT and SGOV. The hybrid gets sectors and BIL. The AI portfolio gets IWM, EFA, VWO, GLDM and SHY. A strong small-cap or gold market can change the winner regardless of decision quality. Keep those results as strategy comparisons. To isolate AI value, replay each approach with the same eligible assets, observations, sizing rules, costs and dates outside the broker.

**Questions to settle before sharing results**

- The [file provider](https://github.com/KanujVerma/drift/blob/3c802b6ef9189f56fb2ef7d5070d63222b21ab01/src/drift_v2/brokers/ai_providers.py#L377-L402) checks freshness and sleeve data. The reader does not match the plan to the exact packet passed to it. Bind each answer to its input and cutoff so an earlier file cannot silently represent a newer review.
- The [veto measurement](https://github.com/KanujVerma/drift/blob/3c802b6ef9189f56fb2ef7d5070d63222b21ab01/src/drift_v2/learning/loop.py#L102-L156) starts on the first available date at or after the decision. A missing bar can move the starting point. Keep missing outcomes visible and disclose the actual entry date.
- [Attribution](https://github.com/KanujVerma/drift/blob/3c802b6ef9189f56fb2ef7d5070d63222b21ab01/src/drift_v2/learning/loop.py#L545-L554) uses average cost when a price is missing. Mark those results incomplete before using NAV or drawdown to judge a strategy.

**Proposed split.** Krish keeps execution, tournaments, market indicators and veto evaluation. This branch owns the chain from evidence to a holding thesis, a challenge, an alternative and a later verdict. Share read-only records with the decision time, universe, packet identifier, thesis, action, rejected alternative, evidence IDs, costs, actual observation dates and missing-data flags. Keep account writers separate. Confirm account isolation before any connected integration. No coordination message has been sent.

## Local use

Run `python -m drift.manager.brief` in the project environment with a trusted whole-review JSON object on stdin. Optional `suggestions` is a list of symbols. Names outside the mandate receive an escalation label. To score, include a later context under `later` and the archived calendar under `calendar` with integer `years` and ISO date lists `holidays` and `early_closes`. The command expects already verified inputs and does not certify their provenance. It compares recent retained closes and surfaces one recent item per evidence kind. Missing history, narrative triggers and absent fundamentals require follow-up. The brief is separate from the scheduled investor.
