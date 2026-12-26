# Portfolio plan CLI (simulation only)

`python -m drift.manager.portfolio_plan` upgrades Drift's one-share research memo into a concrete, evidence-bound before/after portfolio plan (`buy`, `add`, `hold`, `trim`, `sell`) with deterministic share sizing, cash reserve checks, and a short-term capital-gains guard. It remains strictly separate from any broker, scheduler, or live ledger.

## One-command usage

```sh
python -m drift.manager.portfolio_plan \
  --review review.json \
  --book book.json \
  --receipts .local-artifacts/receipts-01 \
  --output .local-artifacts/plan-01 \
  --top-candidates 3 \
  --suggest NVDA \
  --refresh \
  --generate
```

- Passing an out-of-mandate ticker like `--suggest NVDA` emits an escalation gap without researching outside the mandate.

- `--refresh` auto-collects SEC receipts if `--receipts` does not exist yet or is empty.
- Omit `--generate` to prepare `packet.json` and `request.txt` offline without invoking a model.
- Pass `--status` to inspect an existing claim without starting a new turn.

## Guardrails enforced in code

1. **Position coverage:** Every held symbol in `book.json` must receive an explicit action. Only held symbols and researched single stocks may appear in `actions`.
2. **Concentration and cash reserve:** Single stocks cap at `25.00%`, ETFs at `40.00%`, and invested target weights at `100.00% - min_cash_pct` (default `min_cash_pct = 10.00%`).
3. **Deterministic share math:** `hold` keeps `current_shares` directly (within `0.50 pp` of current weight); `sell` targets `0.00%` and `0` shares; `buy`/`add`/`trim` round target notional to integer shares using `ROUND_HALF_EVEN` and verify direction strictly. If buys exceed cash after fees or breach `min_cash_pct`, buys clamp down iteratively (recorded as `clamped: true`).
4. **Short-term tax-churn guard:** Holdings held under 365 days with an unrealized gain require a non-empty `tax_justification` before any `trim` or `sell`, alongside the illustrative 35% short-term capital-gains tax estimate.
5. **Artifacts:** Each run writes both `plan.json` (structured, trace-verified, scenario-bound) and `plan.md` (plain-English before/after table, fee and STCG estimate, objections, and exit triggers).

## December 26 verified live run (`ac154483...`)

Running the one-command CLI against the December 24 book (`$9,970.45` NAV, `$4,541.41` cash) and December 26 SEC receipts (`.local-artifacts/issuer26-v2`) produced a 57,697-byte packet and validated on the first pass (trace `7b4972cae16d8fe4432d000ae7aba7e9fce889f261b2c707d99ef7e5ce804f32`, 190 seconds, +2 pp five-hour quota, +1 pp weekly quota, byte-identical offline replay).

| Symbol | Action | Shares | Weight (before -> target -> actual) | Trade $ | Est. STCG tax | Tax term |
| --- | --- | --- | --- | ---: | ---: | --- |
| MDY | hold | 2 -> 2 | 13.18% -> 13.18% -> 13.18% | $0.00 | $0.00 | short_term |
| MSFT | hold | 2 -> 2 | 9.36% -> 9.36% -> 9.36% | $0.00 | $0.00 | short_term |
| SPY | hold | 3 -> 3 | 22.27% -> 22.27% -> 22.27% | $0.00 | $0.00 | short_term |
| XOM | add | 6 -> 8 | 9.64% -> 12.90% -> 12.85% | $320.32 | $0.00 | short_term |

Cash moved from `$4,541.41` to `$4,220.09` (`42.33%` after `$1.00` fee), zero short-term capital gains tax was triggered, and all derived figures reconciled independently (including the cited `8.39%` three-year return on `XOM` at 15x, -25% EPS haircut, and 10% growth).
