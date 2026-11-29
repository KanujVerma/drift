"""Read-only, provisional comparison of caller-supplied study price inputs.

This does not create model contexts or authenticate sources, clocks, rights,
coverage, corporate actions, or study arms. It performs no network requests.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from drift.information.decision import _book
from drift.information.study_execution import _cost_profile
from drift.manager.book import identity_hash, packet_through, replay
from drift.manager.models import (
    CENT_BASIS_ALLOCATION,
    INFORMATION_POST_CLOSE,
    ResearchPacket,
)
from drift.manager.service import _require_study_isolation, _study_review_session

_QUALITY_SOURCES = frozenset({"alpaca-trade-invalidation", "alpaca-corporate-action"})
_LIMITATIONS = [
    "Caller-supplied source origin and availability times are unauthenticated.",
    "Price coverage, corporate-action completeness and execution are unverified.",
    "Arm isolation, model provenance, shared budget and outcomes are not established.",
    "Heads are rechecked, but the two ledgers are not read atomically.",
]


def _inputs(
    packet: ResearchPacket, cutoff: datetime
) -> tuple[list[str], list[str], list[str]]:
    visible = [
        item
        for item in packet.evidence
        if item.observed_at <= cutoff and item.available_at <= cutoff
    ]
    prices = sorted(
        identity_hash(item) for item in visible if item.kind == "observation"
    )
    notices = sorted(
        identity_hash(item) for item in visible if item.source_label in _QUALITY_SOURCES
    )
    benchmarks = sorted(
        identity_hash(item) for item in packet.benchmark if item.available_at <= cutoff
    )
    return prices, notices, benchmarks


def compare_price_inputs(
    left: Path, right: Path, cutoff: datetime
) -> dict[str, object]:
    """Compare visible local inputs in two isolated books without changing either.

    Equality is provisional content consistency, not proof of a fair comparison.
    """
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("timezone-aware study cutoff required")
    cutoff = cutoff.astimezone(UTC)
    if left.samefile(right):
        raise ValueError("distinct study ledger files required")

    snapshots = []
    for path in (left, right):
        ledger, _ = _book(path)
        events = ledger.verified_events()
        packet, mandate, _, _, _, _ = replay(events)
        _require_study_isolation(mandate, ledger.path)
        if INFORMATION_POST_CLOSE not in mandate.acknowledgements:
            raise ValueError("isolated study mandate required")
        if _study_review_session(packet, mandate, cutoff, ledger.path) is None:
            raise ValueError("declared study cutoff required")
        profile = _cost_profile(events, packet, mandate, ledger.path)
        if events[1].timestamp > cutoff:
            raise ValueError("cost configuration must be visible by cutoff")
        visible_packet = packet_through(events, until=cutoff)
        snapshots.append(
            (ledger, events[-1].event_hash, visible_packet, mandate, profile)
        )

    _, left_head, a, left_mandate, left_profile = snapshots[0]
    _, right_head, b, right_mandate, right_profile = snapshots[1]
    prices_a, notices_a, benchmarks_a = _inputs(a, cutoff)
    prices_b, notices_b, benchmarks_b = _inputs(b, cutoff)
    differences = []
    if identity_hash(left_mandate) != identity_hash(right_mandate):
        differences.append("mandates differ")
    if (a.instruments, a.sessions, a.portfolio_context, a.settlement_only_dates) != (
        b.instruments,
        b.sessions,
        b.portfolio_context,
        b.settlement_only_dates,
    ):
        differences.append("opening terms or calendar differ")
    if (CENT_BASIS_ALLOCATION in a.limitations) != (
        CENT_BASIS_ALLOCATION in b.limitations
    ):
        differences.append("partial-sale accounting rules differ")
    if left_profile != right_profile:
        differences.append("cost scenarios or feeds differ")
    if prices_a != prices_b:
        differences.append("visible price inputs differ")
    if notices_a != notices_b:
        differences.append("visible quality notices differ")
    if benchmarks_a != benchmarks_b:
        differences.append("visible benchmark inputs differ")
    for ledger, head, _, _, _ in snapshots:
        if ledger.verified_events()[-1].event_hash != head:
            raise ValueError("study ledger changed during comparison")
    status = "mismatch" if differences else "matched_provisional"
    if not differences and not prices_a:
        status = "incomplete"
        differences.append("no visible price observations")
    return {
        "status": status,
        "matched": status == "matched_provisional",
        "cutoff": cutoff.isoformat(),
        "heads": [left_head, right_head],
        "price_count": len(prices_a),
        "quality_notice_count": len(notices_a),
        "benchmark_count": len(benchmarks_a),
        "reasons": differences,
        "limitations": list(_LIMITATIONS),
    }
