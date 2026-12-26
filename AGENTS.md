# Drift

- Run [`./scripts/verify`](scripts/verify) for the offline CLI proof. Run
  `./scripts/verify --full` for the complete local CI gate.
- Use [GitHub issues](https://github.com/KanujVerma/drift/issues) to coordinate
  substantive changes.
- Read [product direction](docs/PRODUCT.md), [architecture](docs/ARCHITECTURE.md),
  and [roadmap](docs/ROADMAP.md) for decisions about scope, trust and authority.
  Use the [README](README.md) to find the relevant CLI and operating guide.

## Scheduled simulation

Use the [Radar operations guide](docs/DRIFT_RADAR.md) for delivery and incident checks.

| Rule | Enforcement |
| --- | --- |
| Require the native operation result and the session's portfolio evidence before calling a run successful. | [Outcome tests](tests/unit/test_drift_radar.py) and [collector](scripts/drift_health.py) |
| Reproduce old requests exactly. Reject changed instructions, tool actions and conflicting runtime settings. | [Worker trace tests](tests/unit/test_prospective_unattended.py) and [worker](src/drift/prospective/native_worker.py) |
| Keep the Radar credential out of the planner and send only bounded status fields. | [Service isolation](ops/azure/drift-radar.service) and [delivery tests](tests/unit/test_drift_radar.py) |
