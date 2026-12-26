"""Deterministic hard risk gatekeeper engine (M13-3).

Enforces non-negotiable position limits, gross exposure caps, drawdown stops,
persistent kill switches, and order rate throttles prior to order submission.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from uuid import UUID

from drift.domain.evaluator_portfolio import (
    PortfolioStateV2,
    canonical_money,
    decimal_context,
)
from drift.domain.execution import OrderIntentV1, OrderSide
from drift.domain.risk import (
    RiskPolicyV1,
    RiskVerdictStatus,
    RiskVerdictV1,
    build_risk_verdict,
)
from drift.domain.sessions import SessionKeyV1
from drift.domain.shadow_broker import SimulatedOrderV1
from drift.errors import DriftError
from drift.risk.journal import PersistentRiskJournal

BPS_DENOMINATOR = Decimal("10000")

__all__ = [
    "CachedRiskApprovalBlockedError",
    "HardRiskGatekeeper",
]


class CachedRiskApprovalBlockedError(DriftError):
    """An active emergency stop prevents reuse of a historical risk approval."""


def _exceeds_basis_point_cap(notional: Decimal, nav: Decimal, cap: int) -> bool:
    """Compare represented money exactly without truncating a ratio to bps."""
    with decimal_context(), localcontext() as comparison:
        # Canonical money has at most 34 significant digits. Each integer
        # factor (10000 or a validated 0..10000 cap) has at most five digits.
        # Guard digits preserve both products; no new monetary value is stored.
        comparison.prec += 5
        return notional * BPS_DENOMINATOR > nav * Decimal(cap)


class HardRiskGatekeeper:
    """Deterministic pre-execution risk gatekeeper engine."""

    def __init__(
        self,
        *,
        policy: RiskPolicyV1,
        journal: PersistentRiskJournal,
        initial_nav: Decimal | None = None,
    ) -> None:
        self._policy = policy
        self._journal = journal
        self._peak_nav = initial_nav if initial_nav is not None else Decimal("0")
        self._session_start_nav = initial_nav
        self._current_session_key: SessionKeyV1 | None = None
        self._order_timestamps: list[datetime] = []

    @property
    def policy(self) -> RiskPolicyV1:
        """Active hard risk policy."""
        return self._policy

    @property
    def journal(self) -> PersistentRiskJournal:
        """Persistent SQLite risk journal and latching kill switch."""
        return self._journal

    def evaluate_order(
        self,
        order: SimulatedOrderV1 | OrderIntentV1,
        *,
        portfolio_state: PortfolioStateV2 | None = None,
        current_price: Decimal | None = None,
        evaluation_time: datetime | None = None,
    ) -> RiskVerdictV1:
        """Evaluate order against non-negotiable hard risk limits.

        Accepts either SimulatedOrderV1 or OrderIntentV1.
        Returns RiskVerdictV1 and logs verdict into PersistentRiskJournal.
        Raises CachedRiskApprovalBlockedError if an active kill switch blocks
        reuse of an already journaled approval; the historical verdict is kept.
        """
        order_id: UUID = (
            order.order_id if isinstance(order, SimulatedOrderV1) else order.intent_id
        )
        side: str = (
            order.side.value if isinstance(order.side, OrderSide) else order.side
        )
        if evaluation_time is None:
            evaluation_time = getattr(order, "created_at", None) or datetime.now(UTC)

        existing_verdict = self._journal.get_verdict_for_order(order_id)
        if existing_verdict is not None:
            if (
                existing_verdict.status == RiskVerdictStatus.ALLOWED
                and self._journal.is_kill_switch_tripped()
            ):
                raise CachedRiskApprovalBlockedError(
                    "cached risk approval is blocked by the active kill switch"
                )
            return existing_verdict

        # 1. Persistent Kill Switch Latch Check
        if self._journal.is_kill_switch_tripped():
            return self._record_verdict(
                order_id=order_id,
                status=RiskVerdictStatus.KILL_SWITCH_ACTIVE,
                reason="emergency_kill_switch_is_active: trading halted",
                evaluated_at=evaluation_time,
            )

        # 2. Fail-Closed Price Validation
        if (
            current_price is None
            or not current_price.is_finite()
            or current_price <= Decimal("0")
        ):
            return self._record_verdict(
                order_id=order_id,
                status=RiskVerdictStatus.REJECTED,
                reason="indeterminate_market_price: fail closed on invalid price",
                evaluated_at=evaluation_time,
            )

        # 3. Order Rate Limiter (Sliding 60-Second Window)
        cutoff = evaluation_time - timedelta(seconds=60)
        self._order_timestamps = [t for t in self._order_timestamps if t > cutoff]
        if len(self._order_timestamps) >= self._policy.max_orders_per_minute:
            return self._record_verdict(
                order_id=order_id,
                status=RiskVerdictStatus.REJECTED,
                reason=(
                    f"order_rate_limit_exceeded: maximum "
                    f"{self._policy.max_orders_per_minute} orders per minute"
                ),
                evaluated_at=evaluation_time,
            )

        # 4. NAV & Drawdown Circuit Breakers (evaluated if portfolio_state is provided)
        if portfolio_state is not None:
            nav = portfolio_state.net_asset_value
            if nav <= Decimal("0"):
                self._journal.trip_kill_switch(
                    reason="portfolio_insolvency: NAV is non-positive",
                    tripped_at=evaluation_time,
                )
                return self._record_verdict(
                    order_id=order_id,
                    status=RiskVerdictStatus.KILL_SWITCH_ACTIVE,
                    reason="portfolio_insolvency: NAV is non-positive",
                    evaluated_at=evaluation_time,
                )

            with decimal_context():
                if self._session_start_nav is None:
                    self._session_start_nav = nav
                if nav > self._peak_nav:
                    self._peak_nav = nav

                if self._current_session_key is None:
                    self._current_session_key = portfolio_state.session_key
                elif self._current_session_key != portfolio_state.session_key:
                    self._session_start_nav = nav
                    self._current_session_key = portfolio_state.session_key

                for kind, peak_nav, limit_bps in (
                    (
                        "session",
                        self._session_start_nav,
                        self._policy.max_session_drawdown_basis_points,
                    ),
                    (
                        "trailing",
                        self._peak_nav,
                        self._policy.max_trailing_drawdown_basis_points,
                    ),
                ):
                    if nav < peak_nav:
                        dd_bps = int(((peak_nav - nav) / peak_nav) * BPS_DENOMINATOR)
                        if dd_bps >= limit_bps:
                            self._journal.trip_kill_switch(
                                reason=(
                                    f"{kind}_drawdown_breached: {dd_bps} bps >= "
                                    f"limit {limit_bps} bps"
                                ),
                                tripped_at=evaluation_time,
                            )
                            return self._record_verdict(
                                order_id=order_id,
                                status=RiskVerdictStatus.KILL_SWITCH_ACTIVE,
                                reason=(
                                    f"{kind}_drawdown_breached: kill switch tripped"
                                ),
                                evaluated_at=evaluation_time,
                            )

        # 5. Order Size Limits
        if order.quantity > self._policy.max_order_quantity:
            return self._record_verdict(
                order_id=order_id,
                status=RiskVerdictStatus.REJECTED,
                reason=(
                    f"max_order_quantity_exceeded: requested {order.quantity} "
                    f"> limit {self._policy.max_order_quantity}"
                ),
                evaluated_at=evaluation_time,
            )

        with decimal_context():
            order_notional = canonical_money(Decimal(order.quantity) * current_price)
        if order_notional > self._policy.max_order_notional:
            return self._record_verdict(
                order_id=order_id,
                status=RiskVerdictStatus.REJECTED,
                reason=(
                    f"max_order_notional_exceeded: order notional {order_notional} "
                    f"> limit {self._policy.max_order_notional}"
                ),
                evaluated_at=evaluation_time,
            )

        # 6. Position Concentration and Gross Exposure (for BUY orders)
        if side == "buy" and portfolio_state is not None:
            nav = portfolio_state.net_asset_value
            current_held = 0
            for h in portfolio_state.holdings:
                if h.security_id == order.security_id:
                    current_held = h.quantity
                    break

            with decimal_context():
                proj_qty = current_held + order.quantity
                proj_pos_notional = canonical_money(Decimal(proj_qty) * current_price)
                if proj_pos_notional > self._policy.max_position_notional:
                    return self._record_verdict(
                        order_id=order_id,
                        status=RiskVerdictStatus.REJECTED,
                        reason=(
                            f"max_position_notional_exceeded: {proj_pos_notional} "
                            f"> limit {self._policy.max_position_notional}"
                        ),
                        evaluated_at=evaluation_time,
                    )

                limit_w = self._policy.max_position_weight_basis_points
                if _exceeds_basis_point_cap(proj_pos_notional, nav, limit_w):
                    return self._record_verdict(
                        order_id=order_id,
                        status=RiskVerdictStatus.REJECTED,
                        reason=(
                            "max_position_weight_exceeded: position notional "
                            f"{proj_pos_notional} exceeds {limit_w} bps of NAV {nav}"
                        ),
                        evaluated_at=evaluation_time,
                    )

                proj_gross = portfolio_state.holdings_market_value + order_notional
                limit_g = self._policy.max_gross_exposure_basis_points
                if _exceeds_basis_point_cap(proj_gross, nav, limit_g):
                    return self._record_verdict(
                        order_id=order_id,
                        status=RiskVerdictStatus.REJECTED,
                        reason=(
                            "max_gross_exposure_exceeded: gross notional "
                            f"{proj_gross} exceeds {limit_g} bps of NAV {nav}"
                        ),
                        evaluated_at=evaluation_time,
                    )

        # 7. Allowed
        self._order_timestamps.append(evaluation_time)
        return self._record_verdict(
            order_id=order_id,
            status=RiskVerdictStatus.ALLOWED,
            reason=None,
            evaluated_at=evaluation_time,
        )

    def evaluate_intent(
        self,
        intent: OrderIntentV1,
        *,
        portfolio_state: PortfolioStateV2 | None = None,
        current_price: Decimal | None = None,
        evaluation_time: datetime | None = None,
    ) -> RiskVerdictV1:
        """Evaluate OrderIntentV1 against non-negotiable hard risk limits."""
        return self.evaluate_order(
            intent,
            portfolio_state=portfolio_state,
            current_price=current_price,
            evaluation_time=evaluation_time,
        )

    def _record_verdict(
        self,
        *,
        order_id: UUID,
        status: RiskVerdictStatus,
        reason: str | None,
        evaluated_at: datetime,
    ) -> RiskVerdictV1:
        verdict = build_risk_verdict(
            order_id=order_id,
            status=status,
            reason=reason,
            evaluated_at=evaluated_at,
        )
        self._journal.record_verdict(verdict)
        return verdict
