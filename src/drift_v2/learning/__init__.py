"""Offline/live self-learning attribution and anti-overfitting governance loop."""

from drift_v2.learning.loop import (
    AUTO_PAUSE_DRAWDOWN_PCT,
    AUTO_PAUSE_SLIPPAGE_BPS,
    DEFAULT_EXPERIMENT_LEDGER,
    DEFAULT_LEARNING_JSON,
    DEFAULT_LEARNING_MD,
    GRADUATION_TRADING_DAYS,
    compute_counterfactual_veto_attribution,
    evaluate_governance_proposals,
    render_learning_markdown,
    run_learning_review,
)

__all__ = [
    "AUTO_PAUSE_DRAWDOWN_PCT",
    "AUTO_PAUSE_SLIPPAGE_BPS",
    "DEFAULT_EXPERIMENT_LEDGER",
    "DEFAULT_LEARNING_JSON",
    "DEFAULT_LEARNING_MD",
    "GRADUATION_TRADING_DAYS",
    "compute_counterfactual_veto_attribution",
    "evaluate_governance_proposals",
    "render_learning_markdown",
    "run_learning_review",
]
