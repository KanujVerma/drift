"""Forward grading scoreboard for deliberate memos and portfolio plans."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

Row = dict[str, Any]
D = Decimal
STCG_RATE = D("0.35")
LTCG_RATE = D("0.15")
DEFAULT_HORIZONS = (5, 21, 63)


def _pct(value: Decimal) -> str:
    return str(value.quantize(D(".01")))


def _dividends_between(
    dividends: dict[str, dict[str, str]],
    symbol: str,
    entry_date: str,
    exit_date: str,
) -> D:
    total = D(0)
    for day, row in dividends.items():
        if entry_date < day <= exit_date and symbol in row:
            total += D(str(row[symbol]))
    return total


def _after_tax(cost: D, gross_exit: D, holding_days: int) -> tuple[D, D]:
    gain = gross_exit - cost
    if gain <= 0:
        return gross_exit, D("0.00")
    rate = STCG_RATE if holding_days < 365 else LTCG_RATE
    tax = (gain * rate).quantize(D(".01"))
    return gross_exit - tax, tax


def _system_economics(run_dir: Path, entry_date: str) -> Row:
    research = run_dir / "research"
    if not research.is_dir():
        return {"status": "unavailable", "dollar_cost_usd": "unknown"}
    turn_path = research / f"plan-turn-{entry_date}.json"
    if not turn_path.is_file():
        turns = sorted(research.glob("plan-turn-*.json"))
        if len(turns) != 1:
            return {"status": "unavailable", "dollar_cost_usd": "unknown"}
        turn_path = turns[0]
    suffix = turn_path.stem.removeprefix("plan-turn-")
    comp_path = research / f"plan-worker-completion-{suffix}.json"
    reply_path = research / f"plan-reply-{suffix}.json"

    claim = json.loads(turn_path.read_text())
    session_id = claim.get("session_id")
    before = (claim.get("usage_before") or {}).get("used_percent") or []
    out: Row = {
        "status": "recorded",
        "session_date": suffix,
        "claimed_at": claim.get("claimed_at"),
        "dollar_cost_usd": "unknown_included_subscription",
    }
    if claim.get("worker"):
        out["model"] = "gpt-6.2-sol"
        out["effort"] = "xhigh"
    if comp_path.is_file():
        comp = json.loads(comp_path.read_text())
        if session_id is None or comp.get("session_id") == session_id:
            after = (comp.get("usage_after") or {}).get("used_percent") or []
            if len(before) >= 1 and len(after) >= 1:
                delta_5h = D(str(after[0])) - D(str(before[0]))
                out["quota_5h_delta_pp"] = str(delta_5h)
                if delta_5h < 0:
                    out["quota_reset_detected"] = True
            if len(before) >= 2 and len(after) >= 2:
                delta_wk = D(str(after[1])) - D(str(before[1]))
                out["quota_weekly_delta_pp"] = str(delta_wk)
                if delta_wk < 0:
                    out["quota_reset_detected"] = True
    if reply_path.is_file():
        rep = json.loads(reply_path.read_text())
        rep_session = rep.get("session_id") or (rep.get("claim") or {}).get(
            "session_id"
        )
        if session_id is None or rep_session == session_id:
            out["trace_sha256"] = rep.get("trace_sha256")
            if rep.get("started_at") and rep.get("completed_at"):
                start = datetime.fromisoformat(rep["started_at"])
                end = datetime.fromisoformat(rep["completed_at"])
                out["duration_seconds"] = int((end - start).total_seconds())
    return out


def _target_date(
    closes: dict[str, dict[str, str]],
    entry_date: str,
    horizon: int,
) -> tuple[str | None, int | None]:
    if horizon < 1:
        raise ValueError("Horizon must be a positive integer")
    after = sorted(day for day in closes if day > entry_date)
    if len(after) < horizon:
        return None, None
    target = after[horizon - 1]
    days = (date.fromisoformat(target) - date.fromisoformat(entry_date)).days
    return target, days


def _single_leg_return(
    symbol: str,
    entry_date: str,
    target_date: str,
    holding_days: int,
    closes: dict[str, dict[str, str]],
    dividends: dict[str, dict[str, str]],
    fee: D,
    *,
    matched_notional: D | None = None,
) -> tuple[D, D]:
    if symbol == "CASH":
        return D("0.00"), D("0.00")
    entry_px = D(str(closes[entry_date][symbol]))
    exit_px = D(str(closes[target_date][symbol]))
    div = _dividends_between(dividends, symbol, entry_date, target_date)
    if matched_notional is not None:
        shares = matched_notional / entry_px
        cost = matched_notional + fee
        gross_exit = shares * (exit_px + div) - fee
    else:
        cost = entry_px + fee
        gross_exit = exit_px + div - fee
    after_tax_exit, tax = _after_tax(cost, gross_exit, holding_days)
    return ((after_tax_exit / cost - 1) * 100).quantize(D(".01")), tax


def _trigger_checks(
    packet: Row | None,
    triggers: list[tuple[str, str]],
    window_closes: list[tuple[str, dict[str, str]]],
) -> list[Row]:
    checks: list[Row] = []
    theses = ((packet or {}).get("sources") or {}).get("BOOK", {}).get(
        "existing_theses"
    ) or {}
    ordered_closes = sorted(window_closes, key=lambda pair: pair[0])
    target_closes = ordered_closes[-1][1] if ordered_closes else {}
    for sym, info in sorted(theses.items()):
        for cond in info.get("reassess_if") or []:
            kind = cond.get("kind", "narrative")
            status_label = "requires_fundamental_check"
            first_triggered_date: str | None = None
            triggered_price: str | None = None
            if kind in {"price_below", "price_above"}:
                thr = D(str(cond["threshold"]))
                for day, day_closes in ordered_closes:
                    if sym not in day_closes:
                        continue
                    px = D(str(day_closes[sym]))
                    if (px < thr) if kind == "price_below" else (px > thr):
                        status_label = "triggered"
                        first_triggered_date = day
                        triggered_price = str(px)
                        break
                else:
                    status_label = (
                        "not_triggered" if sym in target_closes else "missing_price"
                    )
            entry: Row = {
                "symbol": sym,
                "kind": kind,
                "status": status_label,
                "text": cond.get("text") or f"{kind} {cond.get('threshold')}",
            }
            if first_triggered_date is not None and triggered_price is not None:
                entry["first_triggered_date"] = first_triggered_date
                entry["triggered_price"] = triggered_price
            checks.append(entry)
    for sym, text in triggers:
        checks.append(
            {
                "symbol": sym,
                "kind": "narrative",
                "status": "requires_fundamental_check",
                "text": text,
            }
        )
    return checks


def grade_decision(
    artifact_path: Path,
    market: Row,
    horizons: tuple[int, ...] = DEFAULT_HORIZONS,
) -> Row:
    data = json.loads(artifact_path.read_text())
    run_dir = artifact_path.parent
    packet_path = run_dir / "packet.json"
    packet = json.loads(packet_path.read_text()) if packet_path.is_file() else None
    closes: dict[str, dict[str, str]] = market["closes"]
    dividends: dict[str, dict[str, str]] = market.get("dividends") or {}
    entry_date = (
        datetime.fromisoformat(data["price_time"]).astimezone(UTC).date().isoformat()
    )
    kind = "plan" if "before_after" in data else "memo"
    fee = D(str(((packet or {}).get("sources") or {}).get("BOOK", {}).get("fee", "1")))
    results: list[Row] = []
    for horizon in horizons:
        target, holding_days = _target_date(closes, entry_date, horizon)
        if target is None or holding_days is None:
            results.append(
                {
                    "horizon_sessions": horizon,
                    "status": "pending",
                    "entry_date": entry_date,
                }
            )
            continue
        if (
            entry_date not in closes
            or "SPY" not in closes[entry_date]
            or "SPY" not in closes[target]
        ):
            results.append(
                {
                    "horizon_sessions": horizon,
                    "status": "missing_price",
                    "entry_date": entry_date,
                    "target_date": target,
                }
            )
            continue

        window_closes = [
            (d, closes[d]) for d in sorted(closes) if entry_date < d <= target
        ]
        if kind == "memo":
            preferred = data["decision"]["preferred"]
            runner_up = data["decision"]["runner_up"]
            needed = {s for s in (preferred, runner_up) if s != "CASH"}
            if any(
                s not in closes[entry_date] or s not in closes[target] for s in needed
            ):
                results.append(
                    {
                        "horizon_sessions": horizon,
                        "status": "missing_price",
                        "entry_date": entry_date,
                        "target_date": target,
                    }
                )
                continue
            ref_sym = preferred if preferred != "CASH" else runner_up
            ref_notional = (
                D(str(closes[entry_date][ref_sym])) if ref_sym != "CASH" else None
            )
            pref_ret, pref_tax = _single_leg_return(
                preferred, entry_date, target, holding_days, closes, dividends, fee
            )
            run_ret, _ = _single_leg_return(
                runner_up, entry_date, target, holding_days, closes, dividends, fee
            )
            spy_ret, _ = _single_leg_return(
                "SPY",
                entry_date,
                target,
                holding_days,
                closes,
                dividends,
                fee,
                matched_notional=ref_notional,
            )
            triggers = [(c["symbol"], c["reversal"]) for c in data["decision"]["cases"]]
            results.append(
                {
                    "horizon_sessions": horizon,
                    "status": "graded",
                    "entry_date": entry_date,
                    "target_date": target,
                    "holding_days": holding_days,
                    "preferred": preferred,
                    "runner_up": runner_up,
                    "preferred_return_pct": _pct(pref_ret),
                    "cash_return_pct": "0.00",
                    "excess_vs_cash_pp": _pct(pref_ret),
                    "spy_return_pct": _pct(spy_ret),
                    "excess_vs_spy_pp": _pct(pref_ret - spy_ret),
                    "runner_up_return_pct": _pct(run_ret),
                    "selection_alpha_pp": _pct(pref_ret - run_ret),
                    "estimated_tax_usd": str(pref_tax),
                    "triggers": _trigger_checks(packet, triggers, window_closes),
                }
            )
        else:
            rows = data["before_after"]
            symbols_needed = {r["symbol"] for r in rows}
            if any(
                s not in closes[entry_date] or s not in closes[target]
                for s in symbols_needed
            ):
                results.append(
                    {
                        "horizon_sessions": horizon,
                        "status": "missing_price",
                        "entry_date": entry_date,
                        "target_date": target,
                    }
                )
                continue
            nav_before = D(str(data["nav_before"]))
            cash_before = D(str(data["cash_before"]))
            cash_after = D(str(data["cash_after"]))
            stcg_tax = D(str(data["total_estimated_stcg_tax_usd"]))
            prop_val = cash_after - stcg_tax
            unch_val = cash_before
            for r in rows:
                sym = r["symbol"]
                px_exit = D(str(closes[target][sym]))
                div = _dividends_between(dividends, sym, entry_date, target)
                prop_val += D(int(r["target_shares"])) * (px_exit + div)
                unch_val += D(int(r["current_shares"])) * (px_exit + div)
            prop_ret = ((prop_val / nav_before - 1) * 100).quantize(D(".01"))
            unch_ret = ((unch_val / nav_before - 1) * 100).quantize(D(".01"))
            spy_entry = D(str(closes[entry_date]["SPY"]))
            spy_exit = D(str(closes[target]["SPY"]))
            spy_div = _dividends_between(dividends, "SPY", entry_date, target)
            spy_val = (nav_before / spy_entry) * (spy_exit + spy_div)
            spy_ret = ((spy_val / nav_before - 1) * 100).quantize(D(".01"))
            triggers = [(r["symbol"], r["exit_trigger"]) for r in rows]
            results.append(
                {
                    "horizon_sessions": horizon,
                    "status": "graded",
                    "basis": "mark_to_market_net_of_upfront_fees_and_stcg",
                    "entry_date": entry_date,
                    "target_date": target,
                    "holding_days": holding_days,
                    "preferred_return_pct": _pct(prop_ret),
                    "unchanged_return_pct": _pct(unch_ret),
                    "excess_vs_unchanged_pp": _pct(prop_ret - unch_ret),
                    "cash_return_pct": "0.00",
                    "excess_vs_cash_pp": _pct(prop_ret),
                    "spy_return_pct": _pct(spy_ret),
                    "excess_vs_spy_pp": _pct(prop_ret - spy_ret),
                    "estimated_tax_usd": str(stcg_tax),
                    "triggers": _trigger_checks(packet, triggers, window_closes),
                }
            )

    return {
        "artifact": str(artifact_path),
        "kind": kind,
        "request_sha256": data["request_sha256"],
        "price_time": data["price_time"],
        "horizons": results,
        "system_economics": _system_economics(run_dir, entry_date),
    }


def _collect_artifacts(paths: list[Path]) -> list[Path]:
    found: list[Path] = []
    for path in paths:
        if path.is_file():
            found.append(path.resolve())
        elif path.is_dir():
            found.extend(p.resolve() for p in sorted(path.rglob("memo.json")))
            found.extend(p.resolve() for p in sorted(path.rglob("plan.json")))
    return sorted(dict.fromkeys(found))


def _bucket_summary(rows: list[Row], unique_artifacts: int) -> Row:
    runner_rows = [h for h in rows if "selection_alpha_pp" in h]
    win_cash = str(
        (
            D(sum(1 for h in rows if D(h["excess_vs_cash_pp"]) > 0))
            * 100
            / D(len(rows))
        ).quantize(D(".01"))
    )
    win_spy = str(
        (
            D(sum(1 for h in rows if D(h["excess_vs_spy_pp"]) > 0)) * 100 / D(len(rows))
        ).quantize(D(".01"))
    )
    win_runner = (
        str(
            (
                D(sum(1 for h in runner_rows if D(h["selection_alpha_pp"]) > 0))
                * 100
                / D(len(runner_rows))
            ).quantize(D(".01"))
        )
        if runner_rows
        else None
    )
    avg_excess_spy = str(
        (sum((D(h["excess_vs_spy_pp"]) for h in rows), D(0)) / D(len(rows))).quantize(
            D(".01")
        )
    )
    total_tax = sum((D(h["estimated_tax_usd"]) for h in rows), D("0.00"))
    return {
        "unique_decisions": unique_artifacts,
        "graded_count": len(rows),
        "win_rate_vs_cash_pct": win_cash,
        "win_rate_vs_spy_pct": win_spy,
        "win_rate_vs_runner_up_pct": win_runner,
        "avg_excess_vs_spy_pp": avg_excess_spy,
        "total_estimated_tax_usd": str(total_tax.quantize(D(".01"))),
        "low_sample_warning": unique_artifacts < 20,
    }


def grade_directory(
    paths: list[Path],
    market: Row,
    horizons: tuple[int, ...] = DEFAULT_HORIZONS,
) -> Row:
    unique_horizons = tuple(dict.fromkeys(horizons))
    artifacts = _collect_artifacts(paths)
    items = [grade_decision(path, market, unique_horizons) for path in artifacts]
    grouped: dict[str, list[tuple[str, Row]]] = {}
    pending = 0
    missing = 0
    graded_total = 0
    for item in items:
        for h in item["horizons"]:
            if h["status"] == "graded":
                graded_total += 1
                key = f"{item['kind']}:{h['horizon_sessions']}"
                grouped.setdefault(key, []).append((item["request_sha256"], h))
            elif h["status"] == "pending":
                pending += 1
            elif h["status"] == "missing_price":
                missing += 1

    by_bucket = {
        key: _bucket_summary(
            [row for _, row in entries],
            len({sha for sha, _ in entries}),
        )
        for key, entries in sorted(grouped.items())
    }
    econ = [
        item["system_economics"]
        for item in items
        if item["system_economics"]["status"] == "recorded"
    ]
    total_5h = sum(
        (D(str(e["quota_5h_delta_pp"])) for e in econ if "quota_5h_delta_pp" in e),
        D("0"),
    )
    total_wk = sum(
        (
            D(str(e["quota_weekly_delta_pp"]))
            for e in econ
            if "quota_weekly_delta_pp" in e
        ),
        D("0"),
    )
    low_sample = (
        any(b["low_sample_warning"] for b in by_bucket.values())
        if by_bucket
        else len(items) < 20
    )
    return {
        "summary": {
            "artifacts_count": len(items),
            "graded_horizons": graded_total,
            "pending_horizons": pending,
            "missing_price_horizons": missing,
            "by_kind_and_horizon": by_bucket,
            "low_sample_warning": low_sample,
            "note": (
                "Metrics are grouped by artifact kind and horizon so overlapping "
                "horizons and methodologies are never pooled. Sample size under "
                "20 unique decisions cannot prove an edge."
                if low_sample
                else "Metrics are grouped by artifact kind and horizon."
            ),
        },
        "system_economics_summary": {
            "recorded_runs": len(econ),
            "total_quota_5h_delta_pp": str(total_5h),
            "total_quota_weekly_delta_pp": str(total_wk),
            "quota_reset_detected": any(e.get("quota_reset_detected") for e in econ),
            "dollar_cost_usd": "unknown_included_subscription",
        },
        "decisions": items,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", type=Path, nargs="+", required=True)
    parser.add_argument("--market", type=Path, required=True)
    parser.add_argument(
        "--horizons", type=int, nargs="+", default=list(DEFAULT_HORIZONS)
    )
    args = parser.parse_args()
    report = grade_directory(
        args.artifacts,
        json.loads(args.market.read_text()),
        tuple(args.horizons),
    )
    print(json.dumps(report, indent=2))
