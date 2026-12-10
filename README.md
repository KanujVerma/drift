# Drift

Drift's goal is an autonomous, self-improving AI portfolio manager that makes
evidence-based investment decisions within a balanced, user-authorized mandate.
It combines fundamental, quantitative, and thesis-driven research, with
conversational interaction and bounded autonomy. Research and evaluation support
that product; they are not the product's final purpose.

**Current boundary:** This repository contains offline research proposal
validation, evidence, portfolio accounting, risk building blocks, and a
simulation-only supervised portfolio cycle (`python -m drift.manager`).
`python -m drift.prospective` runs the
[whole-portfolio simulation](docs/WHOLE_PORTFOLIO.md) and the
[v0.6 pilot](docs/V02.md). The current whole-portfolio schedule is supervised
pending production acceptance of the restricted T3 command and standalone worker.
`python -m drift.historical` replays the same cycle on past prices without
writing those books. See
[docs/HISTORICAL.md](docs/HISTORICAL.md). The separate
[supervised paper trial](docs/PAPER.md) prepares and reconciles one explicitly
approved Alpaca paper order. The December 9 trial filled and reconciled.
The same guide covers the supervised portfolio rehearsal and GET-only
account reconciliation.
Real-money operation requires separate authorization and controls.

## Find the right context

- [Product](docs/PRODUCT.md): approved direction and boundaries.
- [Architecture](docs/ARCHITECTURE.md): system shape, current capabilities,
  safety boundaries, and unresolved limitations.
- [Roadmap](docs/ROADMAP.md): next outcomes and validation stages.
- [Agent instructions](AGENTS.md): how contributors and agents work in this repo.

GitHub issues and pull requests track work and known gaps. Retired research,
tests, fixtures and technical documents remain in Git history.

## Development

Install [uv](https://docs.astral.sh/uv/) and run `./scripts/verify` from
the checkout. It uses the pinned interpreter and lockfile and writes JSON
proof for offline CLI journeys. The [feature map](.verification/feature-map.json)
lists the commands and expected outcomes. Use simple argument values, UTC
timestamps, and paths relative to the fixture workspace. Compound values
that encode multiple fields are unsupported. If the checkout
lacks `origin/main`, pass `--base <trusted-local-commit>`. Install Node.js
and npm for JavaScript or TypeScript changes and for the full gate,
`./scripts/verify --full`.

Archived replay baselines require their original revision, environment and inputs.
