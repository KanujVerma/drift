"""Tests for M3 self-learning attribution, governance proposals, reconcile flock, and IAU."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from drift_v2.brokers.cli import (
    DEFAULT_SLEEVE_UNIVERSES,
    cycle_file_lock,
)
from drift_v2.brokers.cli import main as cli_main
from drift_v2.brokers.ledger import VirtualSleeveLedger
from drift_v2.brokers.protocol import OrderSide, OrderSpec, OrderState, OrderType
from drift_v2.brokers.research_packet import EXTRA_RESEARCH_TICKERS
from drift_v2.learning.loop import (
    compute_counterfactual_veto_attribution,
    evaluate_governance_proposals,
    run_learning_review,
)


def _series_from_closes(start_day: int, closes: list[float]) -> list[tuple[str, float]]:
    return [(f"2026-12-{start_day + i:02d}", val) for i, val in enumerate(closes)]


def test_counterfactual_ai_veto_attribution_and_dedup() -> None:
    # 22 daily closes starting 2026-12-01 (index 0 = decision date)
    xlk_closes = [100.0, 99.0, 98.0, 97.0, 96.5, 96.0] + [95.0] * 16  # +1d=-1%, +5d=-4%, +20d=-5%
    xlv_closes = [100.0, 100.5, 101.0, 101.5, 102.0, 102.5] + [104.0] * 16  # +5d=+2.5%, +20d=+4%
    histories = {
        "XLK": _series_from_closes(1, xlk_closes),
        "XLV": _series_from_closes(1, xlv_closes),
    }
    events = [
        {
            "symbol": "XLK",
            "decision_date": "2026-12-01",
            "reason": "earnings_red_flag",
            "source": "file",
        },
        # Duplicate on same (date, symbol) should be deduplicated
        {
            "symbol": "XLK",
            "decision_date": "2026-12-01",
            "reason": "duplicate",
            "source": "llm_veto_skip",
        },
        {
            "symbol": "XLV",
            "decision_date": "2026-12-01",
            "reason": "fail_closed_unavailable",
            "source": "noop",
        },
    ]
    res = compute_counterfactual_veto_attribution(events, histories)
    assert res["total_veto_events"] == 2
    h5 = res["horizons"]["5d"]
    assert h5["evaluated_count"] == 2
    assert h5["total_avoided_loss_bps"] == 400.0
    assert h5["total_missed_gain_bps"] == 250.0
    assert h5["avg_value_add_bps"] == 75.0
    assert h5["hit_rate"] == 0.5
    h1 = res["horizons"]["1d"]
    assert h1["total_avoided_loss_bps"] == 100.0
    assert h1["total_missed_gain_bps"] == 50.0
    h20 = res["horizons"]["20d"]
    assert h20["evaluated_count"] == 2
    assert h20["avg_value_add_bps"] == 50.0


def test_live_attribution_slippage_drawdown_warnings_and_60d_graduation(
    tmp_path: Path,
) -> None:
    db = tmp_path / "sleeves.sqlite"
    t1 = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)
    with VirtualSleeveLedger(db, default_account_trading_type="limited_margin") as ledger:
        ledger.register_sleeve(
            "DET_CORE_IBIT",
            "deterministic",
            Decimal("30000"),
            session_date=date(2026, 12, 14),
            max_drawdown_pct=Decimal("0.30"),
            max_daily_loss_pct=Decimal("0.30"),
        )
        ledger.register_sleeve(
            "HYBRID_CATALYST_AI",
            "hybrid_ai_veto",
            Decimal("30000"),
            session_date=date(2026, 12, 14),
            max_drawdown_pct=Decimal("0.30"),
            max_daily_loss_pct=Decimal("0.30"),
        )
        # 2 fills across 2 trading sessions with +40 bps adverse BUY slippage (>30 bps alert!)
        for idx, (sym, ts) in enumerate((("VTI", t1), ("SCHG", t2))):
            spec = OrderSpec(
                sleeve_id="DET_CORE_IBIT",
                symbol=sym,
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                qty=Decimal("10"),
                limit_price=Decimal("100.00"),
                signal_id=f"f-{idx}",
            )
            r, _ = ledger.reserve_order(spec, Decimal("100.00"), as_of=ts)
            ledger.record_order_update(
                r.model_copy(
                    update={
                        "broker_order_id": f"b-{idx}",
                        "state": OrderState.FILLED,
                        "filled_qty": Decimal("10"),
                        "filled_avg_price": Decimal("100.40"),  # +40 bps slippage
                        "updated_at": ts,
                    }
                ),
                trade_date=ts.date(),
            )
        # Seed HYBRID position suffering >=12% drawdown vs peak_nav ($30,000)
        h_spec = OrderSpec(
            sleeve_id="HYBRID_CATALYST_AI",
            symbol="XLK",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("100"),
            limit_price=Decimal("200.00"),
            signal_id="h-seed",
        )
        rh, _ = ledger.reserve_order(h_spec, Decimal("200.00"), as_of=t1)
        ledger.record_order_update(
            rh.model_copy(
                update={
                    "broker_order_id": "bh-1",
                    "state": OrderState.FILLED,
                    "filled_qty": Decimal("100"),
                    "filled_avg_price": Decimal("200.00"),
                    "updated_at": t1,
                }
            ),
            trade_date=t1.date(),
        )
        # Log AI_DECISION_PROVENANCE veto for XLK
        ledger.append_audit(
            "AI_DECISION_PROVENANCE",
            {
                "source": "file",
                "status": "fresh",
                "veto_decisions": {
                    "XLK": {"allow": False, "confidence": 0.9, "reason": "risk_event",
                            "source": "file"}
                },
            },
            ts=t1,
        )

    research_path = tmp_path / "research_packet.json"
    research_path.write_text(
        json.dumps(
            {
                "symbols": {
                    "VTI": {"last_close": 100.40},
                    "SCHG": {"last_close": 100.40},
                    "XLK": {
                        "last_close": 160.00,  # -$4,000 -> 13.33% DD on $30k sleeve!
                        "recent_closes": [
                            {"date": "2026-12-14", "close": 200.0},
                            {"date": "2026-12-15", "close": 190.0},
                            {"date": "2026-12-16", "close": 180.0},
                            {"date": "2026-12-17", "close": 170.0},
                            {"date": "2026-12-18", "close": 165.0},
                            {"date": "2026-12-21", "close": 160.0},
                        ],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    out_json = tmp_path / "learning.json"
    out_md = tmp_path / "learning.md"
    report = run_learning_review(
        db_path=db,
        research_path=research_path,
        ledger_path=tmp_path / "missing_ledger.jsonl",
        out_json=out_json,
        out_md=out_md,
    )
    det = report["sleeves"]["DET_CORE_IBIT"]
    assert det["filled_order_count"] == 2
    assert det["trading_sessions_elapsed"] == 2
    assert det["graduation_target_days"] == 60
    assert det["graduation_progress_pct"] == 3.33
    assert det["avg_realized_slippage_bps"] == 40.0
    assert "AUTO_PAUSE_SLIPPAGE_WARNING" in det["warnings"]

    hyb = report["sleeves"]["HYBRID_CATALYST_AI"]
    assert hyb["drawdown_pct"] >= 12.0
    assert "AUTO_PAUSE_DRAWDOWN_WARNING" in hyb["warnings"]

    assert report["ai_veto_attribution"]["total_veto_events"] == 1
    assert report["ai_veto_attribution"]["horizons"]["5d"]["avg_value_add_bps"] == 2000.0
    assert report["governance"]["ledger_status"] == "absent_or_empty"
    assert out_json.exists() and out_md.exists()
    assert "AUTO_PAUSE_SLIPPAGE_WARNING" in out_md.read_text(encoding="utf-8")


def test_governance_proposals_and_absent_ledger() -> None:
    empty = evaluate_governance_proposals([], {})
    assert empty["ledger_status"] == "absent_or_empty"
    assert empty["proposals"] == []

    entries = [
        {
            "round": "M3",
            "strategy": "CAND_PASS",
            "verdict": "PROMOTE_CANDIDATE",
            "n_total": 237,
            "oos_metrics": {"cagr": 0.148, "sharpe": 0.79, "max_dd": -0.245, "gfv": 0},
        },
        {
            "round": "M2",
            "strategy": "CAND_RISKY",
            "verdict": "REJECT",
            "n_total": 229,
            "oos_metrics": {"cagr": 0.22, "sharpe": 0.85, "max_dd": -0.36, "gfv": 0},
        },
    ]
    gov = evaluate_governance_proposals(entries, {}, deployed_oos_cagr=0.1339)
    assert gov["latest_n_total"] == 237
    assert gov["champion"]["name"] == "CAND_PASS"
    assert gov["champion"]["all_gates_passed"] is True
    assert gov["proposals"][0]["action"] == "REVIEW_FOR_PAPER_PROMOTION"
    assert gov["proposals"][0]["auto_applied"] is False

    # If deployed CAGR is higher, candidate fails continuous_oos_beats_deployed
    gov_hold = evaluate_governance_proposals(entries[:1], {}, deployed_oos_cagr=0.16)
    assert gov_hold["champion"]["all_gates_passed"] is False
    assert gov_hold["proposals"][0]["action"] == "KEEP_CURRENT_DEPLOYED"
    assert gov_hold["proposals"][0]["auto_applied"] is False

    # Fail closed when deployed_oos_cagr is None (even for positive or negative CAGR)
    gov_none = evaluate_governance_proposals(entries[:1], {}, deployed_oos_cagr=None)
    assert gov_none["champion"]["gates"]["continuous_oos_beats_deployed"] is False
    assert gov_none["champion"]["all_gates_passed"] is False
    assert gov_none["proposals"][0]["action"] == "KEEP_CURRENT_DEPLOYED"

    # Non-finite prices in research_packet.json are safely ignored (never crash quantize)
    from drift_v2.learning.loop import _extract_prices_from_research

    latest, hist = _extract_prices_from_research(
        {
            "symbols": {
                "BAD": {
                    "last_close": "NaN",
                    "recent_closes": [
                        {"date": "2026-12-01", "close": "Infinity"},
                        {"date": "2026-12-02", "close": "not_a_num"},
                        {"date": "2026-12-03", "close": 100.0},
                    ],
                },
                "NEG": {"last_close": "-5.0"},
                "INF": {"last_close": "Infinity"},
            }
        }
    )
    assert latest == {}
    assert hist == {"BAD": [("2026-12-03", 100.0)]}

    # Real experiment_ledger.jsonl schema: arm_id, n_total_cumulative, window
    # continuous_oos_* must outrank higher-Sharpe in-sample common_2015 entries!
    real_schema_entries = [
        {
            "round": "M1.6",
            "arm_id": "CORE_70_IBIT_20_GLDM_10",
            "hypothesis": "10% GLDM gold ballast",
            "window": "common_2015",
            "oos_cagr": 0.1474,
            "oos_sharpe": 0.869,
            "oos_max_dd": -0.2766,
            "gfv_count": 0,
            "n_total_cumulative": 200,
            "verdict": "PROMOTE_CANDIDATE",
        },
        {
            "round": "M3",
            "arm_id": "CORE_70_IBIT_20_GLDM_10_LTCG",
            "hypothesis": "H1a continuous-lot OOS: 45/25/10/20 + LTCG cliff guard",
            "window": "continuous_oos_2018_2026",
            "oos_cagr": 0.1249,
            "oos_sharpe": 0.675,
            "oos_max_dd": -0.2750,
            "gfv_count": 0,
            "n_total_cumulative": 239,
            "verdict": "PROMOTE_CANDIDATE",
        },
    ]
    gov_real = evaluate_governance_proposals(
        real_schema_entries, {}, deployed_oos_cagr=0.1200
    )
    assert gov_real["latest_n_total"] == 239
    assert gov_real["champion"]["name"] == "CORE_70_IBIT_20_GLDM_10_LTCG"
    assert gov_real["champion"]["window"] == "continuous_oos_2018_2026"
    assert gov_real["champion"]["gates"]["n_total_logged"] is True
    assert gov_real["champion"]["all_gates_passed"] is True
    assert gov_real["proposals"][0]["auto_applied"] is False


def test_reconcile_flock_contention_and_iau_research_universe(tmp_path: Path) -> None:
    db_path = tmp_path / "sleeves.sqlite"
    lock_path = db_path.parent / ".cycle.lock"
    with cycle_file_lock(lock_path):
        code = cli_main(["reconcile", "--db", str(db_path)])
        assert code == 2

    # IAU & DBMF captured in research universe without changing active 3-sleeve allocations
    assert "IAU" in EXTRA_RESEARCH_TICKERS
    assert "DBMF" in EXTRA_RESEARCH_TICKERS
    active_tickers = {t for u in DEFAULT_SLEEVE_UNIVERSES for t in u.tickers}
    assert "IAU" not in active_tickers
    assert "DBMF" not in active_tickers
    assert "GLDM" in active_tickers
    assert "VWO" in active_tickers


def test_learning_review_cli_end_to_end(tmp_path: Path) -> None:
    ledger_path = tmp_path / "experiment_ledger.jsonl"
    ledger_path.write_text(
        json.dumps(
            {
                "round": "M3",
                "strategy": "CORE_70_IBIT_20_GLDM_10_LTCG",
                "verdict": "PROMOTE_CANDIDATE",
                "n_total": 235,
                "oos_metrics": {"cagr": 0.141, "sharpe": 0.76, "max_dd": -0.26, "gfv": 0},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    out_json = tmp_path / "lr.json"
    out_md = tmp_path / "lr.md"
    code = cli_main(
        [
            "learning-review",
            "--db",
            str(tmp_path / "missing.sqlite"),
            "--research",
            str(tmp_path / "missing_research.json"),
            "--ledger",
            str(ledger_path),
            "--out-json",
            str(out_json),
            "--out-md",
            str(out_md),
        ]
    )
    assert code == 0
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["governance"]["ledger_status"] == "loaded"
    assert data["governance"]["proposals"][0]["auto_applied"] is False
    assert out_md.exists()


def test_learning_review_counts_hold_sessions_and_resolves_deployed_arm(tmp_path: Path) -> None:
    db = tmp_path / "hold.sqlite"
    t1 = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
    with VirtualSleeveLedger(db, default_account_trading_type="limited_margin") as ledger:
        ledger.register_sleeve(
            "DET_CORE_IBIT", "deterministic", Decimal("30000"), session_date=date(2026, 12, 21)
        )
        ledger.register_sleeve(
            "HYBRID_CATALYST_AI",
            "hybrid_ai_veto",
            Decimal("30000"),
            session_date=date(2026, 12, 21),
        )
        ledger.set_sleeve_halt("HYBRID_CATALYST_AI", "test_halt", ts=t1)
        # Zero-trade SESSION_ACTIVE on day 1 & AI_DECISION_PROVENANCE on day 2
        ledger.append_audit(
            "SESSION_ACTIVE", {"session_date": "2026-12-21"}, sleeve_id="DET_CORE_IBIT", ts=t1
        )
        ledger.append_audit("AI_DECISION_PROVENANCE", {"status": "fresh"}, ts=t2)

    ledger_path = tmp_path / "ledger.jsonl"
    entries = [
        {
            "round": "M1.5",
            "arm_id": "PASSIVE_CORE_PLUS_IBIT_25",
            "window": "common_2015",
            "oos_cagr": 0.158,
            "oos_sharpe": 0.85,
            "oos_max_dd": -0.31,
            "gfv_count": 0,
            "n_total_cumulative": 190,
            "verdict": "PROMOTE_CANDIDATE",
        },
        {
            "round": "M3",
            "arm_id": "PASSIVE_CORE_PLUS_IBIT_25",
            "window": "continuous_oos_2018_2026",
            "oos_cagr": 0.1327,
            "oos_sharpe": 0.667,
            "oos_max_dd": -0.286,
            "gfv_count": 0,
            "n_total_cumulative": 239,
            "verdict": "REJECT",
        },
        {
            "round": "M3",
            "arm_id": "CAND_WINNER",
            "window": "continuous_oos_2018_2026",
            "oos_cagr": 0.145,
            "oos_sharpe": 0.72,
            "oos_max_dd": -0.24,
            "gfv_count": 0,
            "n_total_cumulative": 239,
            "verdict": "PROMOTE_CANDIDATE",
        },
    ]
    ledger_path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    rep = run_learning_review(
        db_path=db,
        research_path=tmp_path / "missing.json",
        ledger_path=ledger_path,
        out_json=tmp_path / "lr.json",
        out_md=tmp_path / "lr.md",
        deployed_arm="PASSIVE_CORE_PLUS_IBIT_25",
    )
    assert rep["sleeves"]["DET_CORE_IBIT"]["trading_sessions_elapsed"] == 2
    assert rep["sleeves"]["DET_CORE_IBIT"]["filled_order_count"] == 0
    assert rep["sleeves"]["HYBRID_CATALYST_AI"]["trading_sessions_elapsed"] == 0
    assert rep["governance"]["deployed_arm"] == "PASSIVE_CORE_PLUS_IBIT_25"
    assert rep["governance"]["deployed_oos_cagr"] == 0.1327
    assert rep["governance"]["champion"]["gates"]["continuous_oos_beats_deployed"] is True
    assert rep["governance"]["champion"]["all_gates_passed"] is True
