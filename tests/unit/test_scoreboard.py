import json
from pathlib import Path
from typing import Any

from drift.manager.scoreboard import grade_decision, grade_directory


def _market() -> dict[str, Any]:
    return {
        "closes": {
            "2026-12-10": {"SPY": "100.00", "XOM": "100.00", "AMZN": "100.00"},
            "2026-12-11": {"SPY": "101.00", "XOM": "102.00", "AMZN": "100.00"},
            "2026-12-14": {"SPY": "102.00", "XOM": "104.00", "AMZN": "99.00"},
            "2026-12-15": {"SPY": "103.00", "XOM": "106.00", "AMZN": "98.00"},
            "2026-12-16": {"SPY": "104.00", "XOM": "108.00", "AMZN": "97.00"},
            "2026-12-17": {"SPY": "105.00", "XOM": "110.00", "AMZN": "96.00"},
        },
        "dividends": {"2026-12-15": {"XOM": "1.00"}},
    }


def test_grade_memo_realized_pending_and_economics(tmp_path: Path) -> None:
    run_dir = tmp_path / "memo_run"
    research = run_dir / "research"
    research.mkdir(parents=True)
    (research / "plan-turn-2026-12-10.json").write_text(
        json.dumps(
            {
                "claimed_at": "2026-12-10T15:00:00+00:00",
                "usage_before": {"used_percent": [2.0, 5.0]},
            }
        )
    )
    (research / "plan-worker-completion-2026-12-10.json").write_text(
        json.dumps({"usage_after": {"used_percent": [4.0, 6.0]}})
    )
    (research / "plan-reply-2026-12-10.json").write_text(
        json.dumps(
            {
                "started_at": "2026-12-10T15:00:00+00:00",
                "completed_at": "2026-12-10T15:02:00+00:00",
                "trace_sha256": "a" * 64,
            }
        )
    )
    memo_path = run_dir / "memo.json"
    memo_path.write_text(
        json.dumps(
            {
                "request_sha256": "b" * 64,
                "price_time": "2026-12-10T21:00:00+00:00",
                "decision": {
                    "preferred": "XOM",
                    "runner_up": "AMZN",
                    "cases": [{"symbol": "XOM", "reversal": "Check margins."}],
                },
            }
        )
    )
    (run_dir / "packet.json").write_text(
        json.dumps(
            {
                "sources": {
                    "BOOK": {
                        "fee": "1",
                        "existing_theses": {
                            "XOM": {
                                "reassess_if": [
                                    {"kind": "price_below", "threshold": "115.00"}
                                ]
                            }
                        },
                    }
                }
            }
        )
    )
    graded = grade_decision(memo_path, _market(), (5, 21))
    h5, h21 = graded["horizons"]
    assert h5["status"] == "graded"
    assert h5["holding_days"] == 7
    assert h5["preferred_return_pct"] == "5.79"
    assert h5["estimated_tax_usd"] == "3.15"
    assert h5["spy_return_pct"] == "1.93"
    assert h5["excess_vs_spy_pp"] == "3.86"
    assert h5["triggers"][0]["status"] == "triggered"
    assert h21["status"] == "pending"
    econ = graded["system_economics"]
    assert econ["duration_seconds"] == 120
    assert econ["quota_5h_delta_pp"] == "2.0"
    assert econ["quota_weekly_delta_pp"] == "1.0"


def test_grade_plan_and_directory_summary(tmp_path: Path) -> None:
    plan_dir = tmp_path / "plan_run"
    plan_dir.mkdir()
    (plan_dir / "plan.json").write_text(
        json.dumps(
            {
                "request_sha256": "c" * 64,
                "price_time": "2026-12-10T21:00:00+00:00",
                "nav_before": "1000.00",
                "cash_before": "500.00",
                "cash_after": "399.00",
                "total_estimated_stcg_tax_usd": "0.00",
                "before_after": [
                    {
                        "symbol": "XOM",
                        "current_shares": 5,
                        "target_shares": 6,
                        "exit_trigger": "Cut if cash flow drops.",
                    }
                ],
            }
        )
    )
    report = grade_directory([tmp_path], _market(), (5, 21))
    assert report["summary"]["artifacts_count"] == 1
    assert report["summary"]["graded_horizons"] == 1
    assert report["summary"]["pending_horizons"] == 1
    assert report["summary"]["low_sample_warning"] is True
    h5 = report["decisions"][0]["horizons"][0]
    assert h5["preferred_return_pct"] == "6.50"
    assert h5["unchanged_return_pct"] == "5.50"
    assert h5["excess_vs_unchanged_pp"] == "1.00"
    assert h5["spy_return_pct"] == "5.00"
    assert h5["excess_vs_spy_pp"] == "1.50"
    bucket = report["summary"]["by_kind_and_horizon"]["plan:5"]
    assert bucket["unique_decisions"] == 1
    assert bucket["low_sample_warning"] is True


def test_holding_spy_gives_zero_excess_and_rejects_bad_horizon(tmp_path: Path) -> None:
    import pytest

    from drift.manager.scoreboard import _target_date

    plan_dir = tmp_path / "spy_hold"
    plan_dir.mkdir()
    (plan_dir / "plan.json").write_text(
        json.dumps(
            {
                "request_sha256": "d" * 64,
                "price_time": "2026-12-10T21:00:00+00:00",
                "nav_before": "1000.00",
                "cash_before": "0.00",
                "cash_after": "0.00",
                "total_estimated_stcg_tax_usd": "0.00",
                "before_after": [
                    {
                        "symbol": "SPY",
                        "current_shares": 10,
                        "target_shares": 10,
                        "exit_trigger": "None.",
                    }
                ],
            }
        )
    )
    h5 = grade_decision(plan_dir / "plan.json", _market(), (5,))["horizons"][0]
    assert h5["preferred_return_pct"] == "5.00"
    assert h5["spy_return_pct"] == "5.00"
    assert h5["excess_vs_spy_pp"] == "0.00"
    with pytest.raises(ValueError, match="positive integer"):
        _target_date(_market()["closes"], "2026-12-10", 0)


def test_intra_horizon_price_trigger_records_first_breach(tmp_path: Path) -> None:
    run_dir = tmp_path / "breach_run"
    run_dir.mkdir()
    (run_dir / "memo.json").write_text(
        json.dumps(
            {
                "request_sha256": "e" * 64,
                "price_time": "2026-12-10T21:00:00+00:00",
                "decision": {
                    "preferred": "XOM",
                    "runner_up": "AMZN",
                    "cases": [{"symbol": "XOM", "reversal": "Check margins."}],
                },
            }
        )
    )
    (run_dir / "packet.json").write_text(
        json.dumps(
            {
                "sources": {
                    "BOOK": {
                        "fee": "1",
                        "existing_theses": {
                            "XOM": {
                                "reassess_if": [
                                    {"kind": "price_below", "threshold": "95.00"}
                                ]
                            }
                        },
                    }
                }
            }
        )
    )
    market = {
        "closes": {
            "2026-12-10": {"SPY": "100.00", "XOM": "100.00", "AMZN": "100.00"},
            "2026-12-11": {"SPY": "100.00", "XOM": "98.00", "AMZN": "100.00"},
            "2026-12-14": {"SPY": "100.00", "XOM": "93.00", "AMZN": "100.00"},
            "2026-12-15": {"SPY": "100.00", "XOM": "92.00", "AMZN": "100.00"},
            "2026-12-16": {"SPY": "100.00", "XOM": "101.00", "AMZN": "100.00"},
            "2026-12-17": {"SPY": "100.00", "XOM": "105.00", "AMZN": "100.00"},
        },
        "dividends": {},
    }
    h5 = grade_decision(run_dir / "memo.json", market, (5,))["horizons"][0]
    trigger = h5["triggers"][0]
    assert trigger["status"] == "triggered"
    assert trigger["first_triggered_date"] == "2026-12-14"
    assert trigger["triggered_price"] == "93.00"


def test_trigger_checks_sorts_unsorted_window_closes() -> None:
    from drift.manager.scoreboard import _trigger_checks

    packet = {
        "sources": {
            "BOOK": {
                "existing_theses": {
                    "XOM": {
                        "reassess_if": [{"kind": "price_above", "threshold": "105.00"}]
                    }
                }
            }
        }
    }
    unsorted = [
        ("2026-12-15", {"XOM": "108.00"}),
        ("2026-12-11", {"XOM": "104.00"}),
        ("2026-12-14", {"XOM": "106.00"}),
    ]
    checks = _trigger_checks(packet, [], unsorted)
    assert checks[0]["status"] == "triggered"
    assert checks[0]["first_triggered_date"] == "2026-12-14"
    assert checks[0]["triggered_price"] == "106.00"
