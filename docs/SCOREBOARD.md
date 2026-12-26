# Decision scoreboard

`python -m drift.manager.scoreboard` tracks whether Drift's saved investment memos (`memo.json`) and portfolio plans (`plan.json`) beat cash, equal-dollar `SPY`, and their own runner-up after fees, dividends, and illustrative taxes. It keeps system operating economics strictly separate from investment returns.

## Usage

```sh
python -m drift.manager.scoreboard \
  --artifacts .local-artifacts/debate26-v2 .local-artifacts/plan26 \
  --market market-history.json \
  --horizons 5 21 63
```

`market-history.json` supplies observed closes (`closes: {"YYYY-MM-DD": {"SYM": "price"}}`) and optional dividends paid (`dividends: {"YYYY-MM-DD": {"SYM": "dps"}}`).

## Grading rules

- **No extrapolation:** Horizons whose target session has not arrived yet report `"status": "pending"`. Missing symbols report `"missing_price"`.
- **Realistic baselines:** Memos compare the preferred one-share idea against zero-yield cash, equal-dollar `SPY` (both liquidated with matching entry/exit fees and illustrative tax drag), and the memo's `runner_up`. Portfolio plans compare the proposed portfolio (mark-to-market, net of upfront trade fees and upfront realized STCG tax) against the unchanged book, cash, and mark-to-market `SPY` so holding `SPY` yields `0.00 pp` excess.
- **Tax drag:** Positive realized gains on liquidated memo legs and the memo `SPY` baseline apply an illustrative 35% short-term rate when held under 365 calendar days and 15% long-term at 365+ days. Portfolio plans apply upfront 35% STCG tax on day-0 short-term gain sales.
- **Triggers:** Price thresholds in `existing_theses` are checked strictly against observed closes (`missing_price` if absent); narrative triggers stay labeled `"requires_fundamental_check"`.
- **Separate system economics:** Reads matching `research/plan-turn-*.json`, completion, and reply receipts to report model, duration, and Decimal subscription quota deltas (flagging resets if negative), leaving dollar cost as `"unknown_included_subscription"`.
- **No pooling and low-sample honesty:** Summary stats are grouped by `(kind, horizon)` bucket (`by_kind_and_horizon`) so overlapping horizons and methodologies are never pooled, and `low_sample_warning: true` fires whenever unique decisions are below 20.

## December 26 proof runs

- **Live December 26 artifacts (`debate26-v2` + `plan26`):** `6` of `6` future horizons (`5`, `21`, `63` sessions) stayed `"pending"` with zero extrapolation. System economics recorded separately: `2` runs, `4.0 pp` five-hour quota delta (`202s` memo, `190s` plan), `1.0 pp` weekly quota delta, `dollar_cost_usd: "unknown_included_subscription"`.
- **Observed-close historical proof (`2026-12-09` -> `2026-12-24`):** With `AMZN` preferred and `PG` runner-up over 15 calendar days (`$1`/side fee, illustrative 35% STCG), `AMZN` returned `+3.70%` (`$5.16` est. tax) versus equal-dollar `SPY` `+0.88%` (`+2.82 pp` excess), `CASH` `0.00%`, and `PG` `-1.22%` (`+4.92 pp` selection alpha), with `low_sample_warning: true`.
