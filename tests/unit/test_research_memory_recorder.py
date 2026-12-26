"""Unit tests for ResearchMemoryRecorder and M0 ledger persistence (M6-2)."""

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from scorecard_test_support import (
    make_run_identity_v2,
    make_sample_metrics,
)

from drift.domain.predictions import PredictionTargetType
from drift.domain.research_memory import (
    HYPOTHESIS_STATE_EVENT_TYPE,
    POSTMORTEM_EVENT_TYPE,
    TRIAL_EVENT_TYPE,
    FailureCategory,
    HypothesisStatus,
    TrialOutcome,
    build_failure_postmortem,
    build_hypothesis_lifecycle,
    build_research_trial_record,
)
from drift.domain.scorecards import (
    CalibrationSummaryV1,
    InformationCoefficientSummaryV1,
    MultipleTestingSummaryV1,
    build_model_scorecard,
    build_prediction_scorecard,
)
from drift.errors import DuplicateEventError
from drift.ledger.sqlite import SQLiteLedger
from drift.memory.recorder import (
    HYPOTHESIS_ENTITY_TYPE,
    POSTMORTEM_ENTITY_TYPE,
    TRIAL_ENTITY_TYPE,
    ResearchMemoryRecorder,
)
from drift.scorecards.performance import generate_strategy_scorecard

TIMESTAMP = datetime(2026, 1, 15, 21, 0, 0, tzinfo=UTC)
HYPOTHESIS_ID_1 = UUID("018f3a5b-6c7d-7890-8123-456789abcd01")
EXPERIMENT_ID_1 = UUID("018f3a5b-6c7d-7890-8123-456789abcd02")
RUN_ID_1 = UUID("018f3a5b-6c7d-7890-8123-456789abcd03")
TRIAL_ID_1 = UUID("018f3a5b-6c7d-7890-8123-456789abcd04")
POSTMORTEM_ID_1 = UUID("018f3a5b-6c7d-7890-8123-456789abcd05")


def test_record_trial_seals_audit_event(tmp_path: Path) -> None:
    ledger = SQLiteLedger(tmp_path / "research_memory.sqlite3")
    recorder = ResearchMemoryRecorder(ledger)

    trial = build_research_trial_record(
        trial_id=TRIAL_ID_1,
        hypothesis_id=HYPOTHESIS_ID_1,
        experiment_id=EXPERIMENT_ID_1,
        run_id=RUN_ID_1,
        strategy_type="b4_momentum",
        parameters={"lookback_sessions": 252},
        headline_metrics={"sharpe_ratio": "1.45"},
        trial_outcome=TrialOutcome.SUPERIOR,
        created_at=TIMESTAMP,
    )

    event = recorder.record_trial(trial)
    assert event.event_type == TRIAL_EVENT_TYPE
    assert event.entity_type == TRIAL_ENTITY_TYPE
    assert event.entity_id == TRIAL_ID_1
    assert isinstance(event.payload, Mapping)
    trial_payload = event.payload["trial"]
    assert isinstance(trial_payload, Mapping)
    assert trial_payload["trial_id"] == str(TRIAL_ID_1)

    # Verify cryptographic chain integrity
    ledger.verify_chain()


def test_record_postmortem_seals_audit_event(tmp_path: Path) -> None:
    ledger = SQLiteLedger(tmp_path / "research_memory.sqlite3")
    recorder = ResearchMemoryRecorder(ledger)

    postmortem = build_failure_postmortem(
        postmortem_id=POSTMORTEM_ID_1,
        experiment_id=EXPERIMENT_ID_1,
        run_id=RUN_ID_1,
        failure_category=FailureCategory.DRAWDOWN_BREACH,
        root_cause_summary="Drawdown exceeded 20%",
        lessons_learned="Stop loss required",
        created_at=TIMESTAMP,
    )

    event = recorder.record_postmortem(postmortem)
    assert event.event_type == POSTMORTEM_EVENT_TYPE
    assert event.entity_type == POSTMORTEM_ENTITY_TYPE
    assert event.entity_id == POSTMORTEM_ID_1
    assert isinstance(event.payload, Mapping)
    postmortem_payload = event.payload["postmortem"]
    assert isinstance(postmortem_payload, Mapping)
    assert postmortem_payload["postmortem_id"] == str(POSTMORTEM_ID_1)

    ledger.verify_chain()


def test_record_hypothesis_state_seals_audit_event(tmp_path: Path) -> None:
    ledger = SQLiteLedger(tmp_path / "research_memory.sqlite3")
    recorder = ResearchMemoryRecorder(ledger)

    lifecycle = build_hypothesis_lifecycle(
        hypothesis_id=HYPOTHESIS_ID_1,
        status=HypothesisStatus.PROPOSED,
        updated_at=TIMESTAMP,
        notes="Newly formulated hypothesis",
    )

    event = recorder.record_hypothesis_state(lifecycle)
    assert event.event_type == HYPOTHESIS_STATE_EVENT_TYPE
    assert event.entity_type == HYPOTHESIS_ENTITY_TYPE
    assert event.entity_id == HYPOTHESIS_ID_1
    assert isinstance(event.payload, Mapping)
    lifecycle_payload = event.payload["lifecycle"]
    assert isinstance(lifecycle_payload, Mapping)
    assert lifecycle_payload["status"] == "proposed"

    ledger.verify_chain()


def test_duplicate_trial_rejected_by_deduplication_key(tmp_path: Path) -> None:
    ledger = SQLiteLedger(tmp_path / "research_memory.sqlite3")
    recorder = ResearchMemoryRecorder(ledger)

    trial = build_research_trial_record(
        trial_id=TRIAL_ID_1,
        hypothesis_id=HYPOTHESIS_ID_1,
        experiment_id=EXPERIMENT_ID_1,
        run_id=RUN_ID_1,
        strategy_type="b4_momentum",
        parameters={"lookback_sessions": 252},
        headline_metrics={"sharpe_ratio": "1.45"},
        trial_outcome=TrialOutcome.SUPERIOR,
        created_at=TIMESTAMP,
    )

    recorder.record_trial(trial)
    with pytest.raises(DuplicateEventError):
        recorder.record_trial(trial)


@pytest.mark.parametrize(
    ("metrics_kwargs", "summary", "lessons", "expected_category"),
    [
        (
            {"is_complete": False},
            "Realized PnL incompleteness detected",
            "Fix cost basis allocation before evaluation",
            FailureCategory.DATA_DEFECT,
        ),
        (
            {"drawdown_nav": Decimal("75000.00")},
            "Maximum drawdown exceeded 20% limit",
            "Implement tighter stop loss rules",
            FailureCategory.DRAWDOWN_BREACH,
        ),
        (
            {"traded_notional": Decimal("2000000.00")},
            "Excessive turnover drag",
            "Reduce rebalancing frequency",
            FailureCategory.TURNOVER_DRAG,
        ),
    ],
)
def test_detect_failure_category(
    tmp_path: Path,
    metrics_kwargs: dict[str, Any],
    summary: str,
    lessons: str,
    expected_category: FailureCategory,
) -> None:
    ledger = SQLiteLedger(tmp_path / "research_memory.sqlite3")
    recorder = ResearchMemoryRecorder(ledger)
    identity = make_run_identity_v2()
    scorecard = generate_strategy_scorecard(
        result=make_sample_metrics(**metrics_kwargs),
        run_identity=identity,
        lane="exploratory",
        as_of_time=TIMESTAMP,
    )
    postmortem, event = recorder.create_and_record_failure_postmortem(
        postmortem_id=POSTMORTEM_ID_1,
        experiment_id=EXPERIMENT_ID_1,
        run_id=RUN_ID_1,
        scorecard=scorecard,
        root_cause_summary=summary,
        lessons_learned=lessons,
        created_at=TIMESTAMP,
    )
    assert postmortem.failure_category == expected_category
    assert event.event_type == POSTMORTEM_EVENT_TYPE
    ledger.verify_chain()


def test_detect_failure_negative_alpha_and_calibration(tmp_path: Path) -> None:
    ledger = SQLiteLedger(tmp_path / "research_memory.sqlite3")
    recorder = ResearchMemoryRecorder(ledger)
    identity = make_run_identity_v2()

    # Strategy scorecard
    metrics = make_sample_metrics()
    strat_scorecard = generate_strategy_scorecard(
        result=metrics,
        run_identity=identity,
        lane="exploratory",
        as_of_time=TIMESTAMP,
    )

    # Prediction scorecard with negative IC
    pred_scorecard = build_prediction_scorecard(
        scorecard_id=UUID("018f3a5b-6c7d-7890-8123-456789abcd99"),
        run_identity=identity,
        lane="exploratory",
        prediction_target=PredictionTargetType.DIRECTIONAL_RETURN,
        ic_summary=InformationCoefficientSummaryV1(
            evaluated_sessions=10,
            mean_spearman_ic=Decimal("-0.05"),
            std_spearman_ic=Decimal("0.10"),
            information_ratio_ic=Decimal("-0.50"),
            t_statistic_ic=Decimal("-1.58"),
            positive_ic_ratio=Decimal("0.40"),
            mean_pearson_ic=Decimal("-0.04"),
        ),
        calibration_summary=CalibrationSummaryV1(
            brier_score=Decimal("0.30"),
            expected_calibration_error=Decimal("0.10"),
        ),
        total_predictions=10,
        resolved_predictions=10,
        indeterminate_predictions=0,
        delisted_predictions=0,
        created_at=TIMESTAMP,
    )

    model_scorecard = build_model_scorecard(
        scorecard_id=UUID("018f3a5b-6c7d-7890-8123-456789abcde0"),
        run_identity=identity,
        lane="exploratory",
        created_at=TIMESTAMP,
        prediction_scorecard=pred_scorecard,
        strategy_scorecard=strat_scorecard,
    )

    postmortem, _ = recorder.create_and_record_failure_postmortem(
        postmortem_id=POSTMORTEM_ID_1,
        experiment_id=EXPERIMENT_ID_1,
        run_id=RUN_ID_1,
        scorecard=model_scorecard,
        root_cause_summary="Information coefficient is negative",
        lessons_learned="Invert signal logic or re-estimate features",
        created_at=TIMESTAMP,
    )
    assert postmortem.failure_category == FailureCategory.NEGATIVE_ALPHA

    # Test overfitting rejection via multiple testing
    mt_summary = MultipleTestingSummaryV1(
        trial_count=100,
        sharpe_trial_variance=Decimal("0.50"),
        expected_max_null_sharpe=Decimal("2.10"),
        deflated_sharpe_ratio=Decimal("0.60"),
        is_dsr_significant_at_95=False,
        bonferroni_adjusted_p_value=Decimal("0.80"),
        holm_adjusted_p_value=Decimal("0.75"),
        benjamini_hochberg_fdr_q=Decimal("0.70"),
    )
    overfit_model_scorecard = build_model_scorecard(
        scorecard_id=UUID("018f3a5b-6c7d-7890-8123-456789abcde1"),
        run_identity=identity,
        lane="exploratory",
        created_at=TIMESTAMP,
        strategy_scorecard=strat_scorecard,
        multiple_testing=mt_summary,
    )

    pm2, _ = recorder.create_and_record_failure_postmortem(
        postmortem_id=UUID("018f3a5b-6c7d-7890-8123-456789abcd06"),
        experiment_id=EXPERIMENT_ID_1,
        run_id=RUN_ID_1,
        scorecard=overfit_model_scorecard,
        root_cause_summary="DSR fell below 95% threshold",
        lessons_learned="Penalize hypothesis trial count",
        created_at=TIMESTAMP,
    )
    assert pm2.failure_category == FailureCategory.OVERFITTING_REJECTION
