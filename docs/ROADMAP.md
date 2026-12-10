# Roadmap

This is an outcome-oriented direction, not a schedule or a grant to run the
system. [PRODUCT.md](PRODUCT.md) records product decisions;
[ARCHITECTURE.md](ARCHITECTURE.md) distinguishes existing components from the
intended system and its limits. GitHub issues and pull requests carry current
work and evidence rather than a duplicated status board.

## Priorities

1. **Make offline evidence and safety trustworthy.** Reuse retained accounting,
   provenance and risk components; address relevant known defects
   before relying on them. Preserve point-in-time inputs, replay, retained source
   evidence, accurate money and cost accounting, and protections against
   untrusted content. Resolve universal risk enforcement, ambiguous execution
   outcomes and reconciliation before connected operation. Do not promote
   exploratory results by relabeling them.
2. **Build a useful portfolio-manager workflow.** Under separately scoped work,
   connect user suggestions and independent discovery to grounded research,
   thesis and portfolio proposals, daily research, lightweight continuous
   monitoring and event-driven reviews. Learn from measured outcomes inside the
   approved mandate; escalate out-of-scope ideas. Start with conversation and
  add a dashboard only if evidence justifies it. Reuse existing paths without
  creating a competing account ledger. A first offline conversational cycle
  is `python -m drift.manager`. The prospective daily entry is
  `python -m drift.prospective`. Both are simulation-only and do not complete
  connected paper validation.
3. **Establish credible investment and economic evidence.** Compare
   risk-adjusted results with the S&P 500 and report investment returns separately
   from the costs of operating the system. Use appropriate out-of-sample and
   prospective evidence, disclose data and cost gaps, and do not claim a proven
   edge from simulation alone. Source rights and any promotion-grade evidence
   remain subject to their applicable qualification requirements.
4. **Use one prospective model.** The simulation uses GPT-6.2
   Sol Extra High; continuous Terra/Sol comparisons are deferred. Preserve prior
   results, report usefulness and costs without assuming an edge, and verify
   operational identity and spending boundaries before launch.

## Parallel work

The 20-session study in [#693](https://github.com/KanujVerma/drift/issues/693)
measures prospective operation. The other work proceeds while those sessions
accumulate. Keep the book, decision model, mandate and opening benchmark
fixed. Keep study changes in isolated runs with separate evidence.

| Work | Next evidence |
| --- | --- |
| Prospective simulation | The existing T3 tasks are enabled. Verify the first unattended market decision, exact worker recovery, deterministic checks, simulated settlement and owner-visible close under the [operating gate](WHOLE_PORTFOLIO.md#t3-code-operation-and-calendar-continuation). Reconcile the original settlement tail before extending the same book. |
| Whole-portfolio historical backtesting | Keep the scripted and native replays. Compare with cash, fixed SPY, exposure-matched SPY and relevant quantitative controls. Record the limits of reconstructed availability and bar-open fills. |
| Learning and improvement | The historical coordinator froze two bounded studies. The allocation study terminated at trace validation. The catalyst materiality study improved reasoning in both cases and failed the economic criterion. Bring fresh evidence and cases for the next distinct hypothesis. See the [learning results](HISTORICAL.md#december-10-bounded-experiments). |
| Supervised Alpaca paper | The sleeve reconciles. Qualify the [standing buy gates](PAPER.md#live-qualification-and-activation) on the next justified, exactly approved sleeve buy with a terminal fill and full reconciliation. Obtain explicit owner activation for the 30-day mandate. |
| Research and opportunity discovery | Keep screening and thesis review grounded in dated primary evidence. Add an event-driven check when a documented event outruns the morning and closing routines. |
| Repository and documentation | Keep the existing CLI and ledger as the operating path. Maintain the [whole-portfolio guide](WHOLE_PORTFOLIO.md) and record study evidence in its own run artifacts. |

## Operational phases are separate decisions

- **Offline development and simulation:** Use authorized local and synthetic
  evidence with its limitations. Offline results are not connected paper
  evidence, live readiness or permission to use a provider.
- **Paper validation:** Verify explicitly approved orders through the broker
  lifecycle under the separate paper-only boundary. Reconcile the full account
  after restart and verify partial fills, rejections and cancellations.
- **$100 pilot:** Future intent only, after paper validation and a separate
  explicit real-money authorization. The figure is not permission to fund an
  account, connect, place orders or spend money.
- **Unattended simulation:** The standing authorization applies to the existing
  mandate and included usage. Verify the first regular-market cycle on the live
  simulation book. Standing paper authority is a separate decision after
  supervised qualification.

The exact risk thresholds, provider rights and budgets remain unset where not
approved. The old D04 and D10 weekly-review cadence and ETF-first experimental
framing, preserved in Git history, are historical, not a
binding product roadmap. Preserve applicable technical safeguards and the
history of prior work rather than treating it as invalid.
