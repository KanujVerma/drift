# Product direction

Drift's intended product is an autonomous, self-improving AI portfolio manager,
not a quantitative research platform. Research, simulation and safety are
means to that end, not proof that the product already works or has an edge.
This page records the owner-approved direction in [#672](https://github.com/KanujVerma/drift/issues/672).
See [architecture](ARCHITECTURE.md) for current capabilities and boundaries and
[roadmap](ROADMAP.md) for outcomes and sequencing.

## Approved direction

- Invest actively over days to months, with adaptive risk inside a balanced
  mandate. Discover opportunities independently and consider user suggestions.
- Combine fundamental, quantitative and thesis-driven analysis. Primary inputs
  are market data, filings, earnings, news, X and official announcements; Reddit
  is secondary. Source availability and rights are not implied by this list.
- Use daily research and closing reconciliation. Add event-driven reviews
  when a material development requires a faster response. Use Friday closing
  evidence to identify hypotheses for isolated historical replay. Adopt changes
  to the investor only after separate validation. Reviews do not grant trade
  authority.
- Operate with bounded autonomy. Escalate opportunities outside the mandate to
  the user with evidence and reasoning rather than expanding authority.
- Aim for risk-adjusted outperformance of the S&P 500. This is a target, not a
  demonstrated investment edge or a guarantee. Report investment performance
  and system economics separately, including relevant costs and uncertainty.
- Start with conversation; add a dashboard only if justified. Prefer free
  resources and allocate research resources adaptively within authorized limits.
- Robinhood is the only intended broker. Paper validation comes before a future,
  separately authorized $100 pilot. Neither intention permits a broker
  connection, an order or use of capital today. The supervised Alpaca paper
  validation uses a separate paper account and exact supervised approvals.
  A standing paper mandate and autonomous dispatch are separate owner decisions.
- Prospective simulation uses GPT-6.2 Sol Extra High with one $10,000 simulated
  portfolio. Standing authorization covers routine operations within the
  existing mandate and included subscription usage. The
  [unattended operating boundary](WHOLE_PORTFOLIO.md#t3-code-operation-and-calendar-continuation)
  governs scheduled decision and settlement.
  Continuous Terra/Sol comparisons are deferred.

## Not yet approved

Numerical risk, exposure, position, drawdown, turnover and other thresholds remain
unset for the product mandate; example or test values are not approval. Source
providers, data rights, model budgets, operational access and spending require
appropriate decisions. Paper-connected operation and real-money trading require
separate explicit authorization, evidence and safeguards. The $100 figure is
future pilot intent, not an account funding or trading grant.

The legacy D04 and D10 decisions remain in Git history and record historical
reasoning about specific studies. Their weekly routine portfolio-review cadence
and ETF-first framing are not binding product roadmap:
the direction above is daily research with event-driven reviews, without an
ETF-first requirement. This does not invalidate historical experiments or remove
applicable technical, evidence, replay and safety constraints.
