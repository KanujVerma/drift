# Architecture

This is the high-level system and trust boundary for the product in
[PRODUCT.md](PRODUCT.md). The [roadmap](ROADMAP.md) describes intended next
outcomes. Code and tests establish the behavior of a particular revision; a
component's existence is not proof of an integrated product, qualified evidence,
operational safety or permission to trade.

## Intended flow and authority

Source observations and user suggestions feed opportunity discovery, research,
theses and portfolio proposals. Retain provenance and observation/availability
times, distinguish source corrections and missing data, and use only information
available at each decision time. Evaluate proposals and their outcomes against
appropriate baselines and realistic costs; learn from validated outcomes rather
than treating a backtest or a model assertion as truth. Conversational reports
explain evidence, uncertainty, risk, performance and costs.

The user sets the mandate and authorizes material changes, access and spending.
Standing authorization covers routine operation of the existing prospective
simulation after the [activation checks](WHOLE_PORTFOLIO.md#t3-code-operation-and-calendar-continuation).
Deterministic risk and execution checks enforce its limits at decision and fill
time. The agent escalates out-of-mandate actions and changes to authorization.
For connected execution, enforce risk at every dispatch path, reconcile uncertain
submissions, cancellations, fills and account state, and preserve a usable stop
mechanism.
A pause alone does not prove pending orders were cancelled or holdings liquidated.

Treat source documents, news, social posts and model outputs as untrusted data,
not instructions or authority. A matching hash establishes consistency, not
source origin or truth. Retain evidence only under appropriate rights; respect
point-in-time availability and keep private data and credentials protected.

Use a single authoritative portfolio accounting path for cash, positions, fills,
corporate actions and investment returns; do not create a competing ledger.
Trading costs belong in portfolio results. Measure research, inference, data and
compute costs separately as system economics, disclose unknown costs rather than
assuming zero, and avoid double counting. Investment performance and system
economics are related but distinct measures.

## Existing building blocks and concrete limits

- The retained offline building blocks include proposal validation
  ([`validator.py`](../src/drift/agent/validator.py)), explicit evidence records
  ([`evidence.py`](../src/drift/domain/evidence.py)), an append-only audit ledger
  ([`sqlite.py`](../src/drift/ledger/sqlite.py)), canonical serialization,
  the portfolio accounting kernel ([`portfolio.py`](../src/drift/evaluator/portfolio.py)),
  and risk evaluation and journaling. Supporting domain, market and scorecard
  modules remain where imported by these components or their tests. Proposal
  validator thresholds are historical research criteria, not an approved risk
  mandate; acceptance is not investment or promotion authorization. Evidence
  records and hashes do not authenticate source claims.
- An offline supervised cycle ([`manager`](../src/drift/manager/__main__.py))
  accepts timestamped local inputs and a structured buy, sell, or hold
  proposal, checks it against the current book and an explicit simulation-only
  mandate, and applies eligible fills through the portfolio accounting kernel.
  [V02](V02.md) describes the prospective single-Sol workflow.
  [Whole-portfolio simulation](WHOLE_PORTFOLIO.md) uses a separate book.
  [HISTORICAL](HISTORICAL.md) replays opens and closes in isolated state.
  [RESEARCH](RESEARCH.md) uses its own screen, book and decision prompt.
  Research membership grants no trading authority.
  The cycle does
  not call M1d
  observation validation ([#135](https://github.com/KanujVerma/drift/issues/135)),
  realized-session stamp binding
  ([#151](https://github.com/KanujVerma/drift/issues/151)), the retired router
  ([#674](https://github.com/KanujVerma/drift/issues/674)), broker
  reconciliation ([#411](https://github.com/KanujVerma/drift/issues/411)), or
  promotion qualification
  ([#360](https://github.com/KanujVerma/drift/issues/360)). Those remain
  unresolved for any path that would depend on them. A passing simulation is
  not an investing edge or a broker connection.
- The [Alpaca paper boundary](PAPER.md) starts from the reconciled trial. It
  consumes sealed simulated decisions under separate, exact supervised approvals
  and a bounded sleeve. It journals attempts before the paper broker request and
  replays account activity into the existing accounting kernel. Cash, positions,
  open orders and unresolved outcomes gate further submissions.
- The legacy evaluator engine, broader broker adapters, router, live dispatch,
  shadow, canary, promotion and study runtimes are retired. A broader connected
  implementation needs
  universal intent- and state-bound risk enforcement, durable account-wide
  unknown-outcome reconciliation, and a usable stop mechanism. The retained risk
  gatekeeper alone is not sufficient dispatch authority: for example, it can
  evaluate without a portfolio and can reuse cached verdicts.
- Source qualification is not established by synthetic or exploratory output.
  A fresh evaluation against accepted promotion-qualified data is required.
  [#360](https://github.com/KanujVerma/drift/issues/360) tracks unresolved
  promotion-evidence and completeness concerns; verdict labels or
  caller-supplied hashes alone do not resolve them.
- The active suite retains semantic-closure tests, their original byte-pin
  inventories and supporting replay-baseline records. The full historical replay
  code, tests and fixtures remain in Git history; replay requires the original
  revision, environment and inputs and is not demonstrated by this reset.
- The standalone `tools/stage1-statistics` worker and its separate lock remain
  solely to preserve that pin; it is not part of the product package or retained
  validation. Its retirement or reuse needs a separate decision.

Known open work includes promotion prerequisites ([#115](https://github.com/KanujVerma/drift/issues/115)),
unknown execution outcomes ([#411](https://github.com/KanujVerma/drift/issues/411)),
Decimal-context-dependent selection ([#469](https://github.com/KanujVerma/drift/issues/469)),
corporate-action coverage ([#648](https://github.com/KanujVerma/drift/issues/648)),
and cash-yield accounting decisions ([#653](https://github.com/KanujVerma/drift/issues/653)).
These are not resolved by documenting them; consult the issues for their current state.

The numerical risk mandate, source rights and availability, operational controls,
model budgets, and exact qualification criteria remain unresolved where not
explicitly approved. Do not invent defaults. Broker-connected paper, live orders,
provider access and paid services are separate permissions, not consequences of
code, tests or this document.
