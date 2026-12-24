# Monday Launch Guide — Drift v2 Alpaca Paper 3-Way Harness

## Pre-Flight Check

- Confirm `/Users/krishverma/drift-v2/.env` exists with `0600` permissions (never print or commit it).
- Verify all checks pass locally:
  ```bash
  cd /Users/krishverma/drift-v2
  uv run pytest -v
  uv run ruff check src tests
  uv run mypy src
  ```

## Active T3 Code Schedules (LIVE)

Do **not** install `launchd` jobs while these 4 T3 Code schedules are active:

| Schedule | Time | Purpose |
|---|---|---|
| Morning Cycle (Mon–Fri) | `06:35` PT (`09:35` ET) | Collect research, reconcile, execute 3-way paper cycle, update scoreboard |
| Close Cycle (Mon–Fri) | `12:50` PT (`15:50` ET) | Pre-close reconcile, execute delta/stop checks, update scoreboard |
| Dec 24 Early Close | `2026-12-24T17:50:00Z` (`12:50` ET) | Early-close session cycle (13:00 ET NYSE close handled via `exchange_calendars`) |
| Weekly Attribution (Fri) | `14:00` PT (`17:00` ET) | Reconcile, scoreboard snapshot, weekly 3-paradigm attribution review |

## Manual Run Commands

Dry-run (safe anytime, 0 orders sent):
```bash
cd /Users/krishverma/drift-v2 && ./scripts/run_paper_cycle.sh --dry-run
```

Live **paper-only** execution inside the dynamic XNYS RTH window (`open + 5m` to `close - 2m`):
```bash
cd /Users/krishverma/drift-v2 && ./scripts/run_paper_cycle.sh --execute
```

Hard safety rails:
- Non-blocking `fcntl.flock` on `paper_state/.cycle.lock` prevents overlapping runs (exit code `2`).
- `assert_alpaca_paper_url` refuses any host other than `https://paper-api.alpaca.markets`.
- `--execute` skips cleanly outside `[open+5m, close-2m]` and blocks missing/non-RTH/`>50 bps` quotes.
- `HYBRID_CATALYST_AI` fails closed on missing/stale/errored AI veto for new entries; stops/exits (`is_exit_or_stop=True`, e.g. `3x ATR(14)` trailing stops) **never** call any AI provider.
- `reconcile` credits `DIV`/`SPLIT` idempotently via `events_seen` and latches `GLOBAL_HALT` after 2 consecutive `>$1.00` equity or position mismatches.

## Supplying & Validating AI Decisions (`$0`, `<= 18h` UTC TTL)

Write `/Users/krishverma/drift-v2/paper_state/ai_decisions.json` with a **mandatory UTC `generated_at`**:
```json
{
  "generated_at": "2026-12-21T14:15:00Z",
  "vetoes": {
    "XLK": {"allow": true, "confidence": 0.85, "reason": "No catalyst red flags"}
  },
  "plans": {
    "PURE_AI_PM": {
      "target_weights": {"IWM": 0.20, "EFA": 0.20, "VWO": 0.10, "SHY": 0.45},
      "rationale": "Selective global diversification"
    }
  }
}
```

Validate schema, `<=18h` freshness, disjoint ticker membership (`HYBRID_CATALYST_AI`: `XLK, XLE, XLF, XLV, XLI, XLC`; `PURE_AI_PM`: `IWM, EFA, VWO, GLDM, SHY`, total weight `<=1.0`) before running. `PURE_AI_PM` supports either `target_weights` (preferred) or all-`buy` `orders`, both converted into whole-share deltas against held positions (`bid` for sells, `ask` for buys; empty `orders: []` holds safely without liquidating):
```bash
cd /Users/krishverma/drift-v2 && uv run python -m drift_v2.brokers.cli validate-ai-decisions --file paper_state/ai_decisions.json
```
Pass a custom path with `uv run python -m drift_v2.brokers.cli paper-cycle --execute --decisions-file /path/to/ai_decisions.json`. Provenance (`generated_at`, `source`, veto decisions, plan rationale) is recorded in `audit_log` (`AI_DECISION_PROVENANCE`). Stale (`>18h`), missing, or invalid files fail closed automatically.

## Optional Standalone macOS `launchd` Generator

`scripts/install_launchd.sh` generates deterministic plist files under `paper_state/launchd/` without loading them. Only pass `--apply` if you explicitly disable the T3 schedules first:
```bash
cd /Users/krishverma/drift-v2 && ./scripts/install_launchd.sh
```

## Outputs & Inspection

- Research packet (includes `SPY` and `IAU` for future disjoint ballast evaluation; active sleeves unchanged): `/Users/krishverma/drift-v2/paper_state/research_packet.json`
- SQLite WAL ledger: `/Users/krishverma/drift-v2/paper_state/sleeves.sqlite`
- Process lock file (shared by `paper-cycle` and `reconcile`, exit `2` on overlap): `/Users/krishverma/drift-v2/paper_state/.cycle.lock`
- Dry-run report: `/Users/krishverma/drift-v2/reports/paper_cycle_dryrun.json`
- 3-way scoreboard: `/Users/krishverma/drift-v2/reports/paper_scoreboard.json`
- Learning review (read-only on broker/ledger, `auto_applied: false`):
  ```bash
  cd /Users/krishverma/drift-v2 && uv run python -m drift_v2.brokers.cli learning-review
  ```
  Writes `/Users/krishverma/drift-v2/paper_state/learning_report.json` and `/Users/krishverma/drift-v2/reports/learning_state.md` (live 60-day attribution, counterfactual `+1d/+5d/+20d` AI veto value-add, slippage/drawdown auto-pause warnings, and gated proposals from `reports/experiment_ledger.jsonl`).
