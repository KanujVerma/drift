from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from drift.domain.economic_common import ActionKind
from drift.domain.evaluator_bundles import (
    EvaluationRunIdentityV2,
    evaluation_run_identity_v2_hash,
)
from drift.domain.evaluator_results import (
    EvaluationSummaryMetricsV1,
    ExcludedDisposalV1,
    RealizedPnLCompletenessV1,
    SessionEquityPointV1,
)
from drift.domain.sessions import SessionKeyV1

SESSION_KEY_1 = SessionKeyV1(
    mic="XNYS", session_scope="regular", local_date=date(2026, 1, 5)
)
SESSION_KEY_2 = SessionKeyV1(
    mic="XNYS", session_scope="regular", local_date=date(2026, 1, 6)
)


def make_run_identity_v2(**overrides: Any) -> EvaluationRunIdentityV2:
    fields: dict[str, Any] = {
        "strategy_hash": "a" * 64,
        "strategy_parameters_hash": "b" * 64,
        "protocol_hash": "c" * 64,
        "cost_model_hash": "d" * 64,
        "admission_hash": "e" * 64,
        "bundle_hash": "f" * 64,
        "evaluator_evidence_hash": "1" * 64,
        "code_version_hash": "2" * 64,
        "environment_closure_hash": "3" * 64,
        "run_identity_hash": "0" * 64,
        **overrides,
    }
    draft = EvaluationRunIdentityV2.model_construct(schema_version="2", **fields)
    expected = evaluation_run_identity_v2_hash(draft)
    return EvaluationRunIdentityV2.model_validate(
        {**fields, "run_identity_hash": expected}
    )


def make_sample_metrics(
    *,
    is_complete: bool = True,
    drawdown_nav: Decimal = Decimal("105000.00"),
    traded_notional: Decimal = Decimal("10000.00"),
) -> EvaluationSummaryMetricsV1:
    points = (
        SessionEquityPointV1(
            session_index=0,
            session_key=SESSION_KEY_1,
            cash_balance=Decimal("100000.00"),
            holdings_market_value=Decimal("0.00"),
            pending_claims_value=Decimal("0.00"),
            net_asset_value=Decimal("100000.00"),
        ),
        SessionEquityPointV1(
            session_index=1,
            session_key=SESSION_KEY_2,
            cash_balance=drawdown_nav,
            holdings_market_value=Decimal("0.00"),
            pending_claims_value=Decimal("0.00"),
            net_asset_value=drawdown_nav,
        ),
    )
    exclusions: tuple[ExcludedDisposalV1, ...] = ()
    if not is_complete:
        exclusions = (
            ExcludedDisposalV1(
                security_id=UUID("00000000-0000-7000-8000-000000000001"),
                source_id="src-1",
                action_kind=ActionKind.SPINOFF,
                occurrence_id="occ-1",
                component_id="comp-1",
                session_key=SESSION_KEY_1,
                cash_proceeds=Decimal("150.00"),
                reason="unallocated basis",
                applied_effect_id="e" * 64,
            ),
        )
    return EvaluationSummaryMetricsV1(
        evaluated_session_count=2,
        initial_cash=Decimal("100000.00"),
        initial_net_asset_value=Decimal("100000.00"),
        ending_cash=drawdown_nav,
        ending_net_asset_value=drawdown_nav,
        net_profit_and_loss=drawdown_nav - Decimal("100000.00"),
        realized_gross_pnl=drawdown_nav - Decimal("10000.00"),
        realized_net_pnl=drawdown_nav - Decimal("100000.00"),
        cumulative_transaction_costs=Decimal("0.00"),
        gross_traded_notional=traded_notional,
        committed_fill_count=1,
        equity_series=points,
        realized_pnl_completeness=RealizedPnLCompletenessV1(
            is_complete=is_complete,
            excluded_disposals=exclusions,
        ),
    )
