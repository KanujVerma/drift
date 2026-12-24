"""Live paper attribution, counterfactual AI veto tracking, and anti-overfitting governance."""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

DEFAULT_PAPER_DB = Path("/Users/krishverma/drift-v2/paper_state/sleeves.sqlite")
DEFAULT_RESEARCH_PACKET = Path("/Users/krishverma/drift-v2/paper_state/research_packet.json")
DEFAULT_EXPERIMENT_LEDGER = Path("/Users/krishverma/drift-v2/reports/experiment_ledger.jsonl")
DEFAULT_LEARNING_JSON = Path("/Users/krishverma/drift-v2/paper_state/learning_report.json")
DEFAULT_LEARNING_MD = Path("/Users/krishverma/drift-v2/reports/learning_state.md")

GRADUATION_TRADING_DAYS = 60
AUTO_PAUSE_DRAWDOWN_PCT = 12.0
AUTO_PAUSE_SLIPPAGE_BPS = 30.0
_ET_TZ = ZoneInfo("America/New_York")
_HORIZONS: tuple[int, ...] = (1, 5, 20)


def _safe_float(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(value, 4)


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_experiment_ledger(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


def _extract_prices_from_research(
    packet: dict[str, Any],
) -> tuple[dict[str, Decimal], dict[str, list[tuple[str, float]]]]:
    latest: dict[str, Decimal] = {}
    histories: dict[str, list[tuple[str, float]]] = {}
    symbols = packet.get("symbols")
    if not isinstance(symbols, dict):
        return latest, histories
    for sym, info in symbols.items():
        if not isinstance(info, dict):
            continue
        s = str(sym).upper()
        last_close = info.get("last_close")
        if last_close is not None:
            try:
                dec_val = Decimal(str(last_close))
                if dec_val.is_finite() and dec_val > 0:
                    latest[s] = dec_val
            except (InvalidOperation, ValueError, TypeError):
                pass
        recent = info.get("recent_closes")
        if isinstance(recent, list):
            parsed: list[tuple[str, float]] = []
            for item in recent:
                if (
                    isinstance(item, dict)
                    and isinstance(item.get("date"), str)
                    and item.get("close") is not None
                ):
                    try:
                        c_val = float(item["close"])
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(c_val) and c_val > 0.0:
                        parsed.append((item["date"], c_val))
            if parsed:
                parsed.sort(key=lambda pair: pair[0])
                histories[s] = parsed
    return latest, histories


def _forward_return_bps(
    history: list[tuple[str, float]], decision_date: str, horizon: int
) -> float | None:
    if not history:
        return None
    idx0: int | None = None
    for idx, (dt_s, _) in enumerate(history):
        if dt_s >= decision_date:
            idx0 = idx
            break
    if idx0 is None:
        return None
    idx_h = idx0 + horizon
    if idx_h >= len(history):
        return None
    p0 = history[idx0][1]
    ph = history[idx_h][1]
    if p0 <= 0.0:
        return None
    return ((ph / p0) - 1.0) * 10000.0


def compute_counterfactual_veto_attribution(
    veto_events: list[dict[str, Any]],
    price_histories: Mapping[str, list[tuple[str, float]]],
    *,
    horizons: tuple[int, ...] = _HORIZONS,
) -> dict[str, Any]:
    """Compute forward +1d/+5d/+20d counterfactual value-add of AI vetoes.

    For a vetoed BUY entry:
      value_add_bps = -forward_return_bps
    Positive value_add means the veto avoided a loss; negative means it missed a gain.
    """
    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    for ev in veto_events:
        sym = str(ev.get("symbol", "")).upper()
        dt_s = str(ev.get("decision_date", ""))
        if not sym or not dt_s:
            continue
        deduped.setdefault((dt_s, sym), {**ev, "symbol": sym, "decision_date": dt_s})

    evaluated: list[dict[str, Any]] = []
    by_horizon: dict[str, list[float]] = {f"{h}d": [] for h in horizons}
    for (_, _), ev in sorted(deduped.items()):
        sym = ev["symbol"]
        hist = price_histories.get(sym, [])
        row: dict[str, Any] = {
            "symbol": sym,
            "decision_date": ev["decision_date"],
            "reason": ev.get("reason", ""),
            "source": ev.get("source", ""),
        }
        for h in horizons:
            fwd = _forward_return_bps(hist, ev["decision_date"], h)
            val_add = None if fwd is None else -fwd
            row[f"fwd_{h}d_bps"] = _safe_float(fwd)
            row[f"value_add_{h}d_bps"] = _safe_float(val_add)
            if val_add is not None and math.isfinite(val_add):
                by_horizon[f"{h}d"].append(val_add)
        evaluated.append(row)

    summary: dict[str, Any] = {}
    for h in horizons:
        key = f"{h}d"
        vals = by_horizon[key]
        if not vals:
            summary[key] = {
                "evaluated_count": 0,
                "avg_value_add_bps": None,
                "total_avoided_loss_bps": 0.0,
                "total_missed_gain_bps": 0.0,
                "hit_rate": None,
            }
            continue
        avoided = sum(v for v in vals if v > 0.0)
        missed = sum(-v for v in vals if v < 0.0)
        hits = sum(1 for v in vals if v > 0.0)
        summary[key] = {
            "evaluated_count": len(vals),
            "avg_value_add_bps": round(sum(vals) / len(vals), 2),
            "total_avoided_loss_bps": round(avoided, 2),
            "total_missed_gain_bps": round(missed, 2),
            "hit_rate": round(hits / len(vals), 4),
        }

    return {
        "total_veto_events": len(evaluated),
        "horizons": summary,
        "events": evaluated,
    }


def _parse_et_date(ts_raw: str) -> str:
    try:
        dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        dt_aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt
        return dt_aware.astimezone(_ET_TZ).date().isoformat()
    except ValueError:
        return ts_raw[:10]


def _extract_veto_events_from_audit(audit_rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for row in audit_rows:
        kind = str(row["kind"])
        sleeve_id = str(row["sleeve_id"] or "")
        decision_date = _parse_et_date(str(row["ts"]))
        try:
            payload = json.loads(str(row["payload_json"]))
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue

        if kind == "AI_DECISION_PROVENANCE":
            vmap = payload.get("veto_decisions")
            if isinstance(vmap, dict):
                for sym, dec in vmap.items():
                    if isinstance(dec, dict) and dec.get("allow") is False:
                        events.append(
                            {
                                "symbol": str(sym).upper(),
                                "decision_date": decision_date,
                                "reason": str(dec.get("reason", "")),
                                "source": str(dec.get("source", payload.get("source", ""))),
                            }
                        )
        elif kind in ("LLM_VETO_SKIP", "LLM_VETO_FAIL_CLOSED") and (
            not sleeve_id or sleeve_id == "HYBRID_CATALYST_AI"
        ):
            sym = payload.get("symbol")
            if sym:
                events.append(
                    {
                        "symbol": str(sym).upper(),
                        "decision_date": decision_date,
                        "reason": str(payload.get("error", kind.lower())),
                        "source": kind.lower(),
                    }
                )
    return events


def _read_decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    if value is None or value == "":
        return default
    return Decimal(str(value))


def _num_from_dict(d: dict[str, Any], *keys: str) -> float | None:
    for k in keys:
        if k in d and d[k] is not None:
            try:
                val = float(d[k])
                if math.isfinite(val):
                    return val
            except (TypeError, ValueError):
                continue
    return None


def _resolve_deployed_oos_cagr(
    ledger_entries: list[dict[str, Any]],
    deployed_arm: str,
) -> float | None:
    continuous_matches: list[float] = []
    fallback_matches: list[float] = []
    for entry in ledger_entries:
        name = str(
            entry.get("arm_id")
            or entry.get("strategy")
            or entry.get("arm")
            or entry.get("hypothesis")
            or entry.get("id")
            or ""
        )
        if name != deployed_arm:
            continue
        raw_metrics = entry.get("oos_metrics")
        metrics: dict[str, Any] = raw_metrics if isinstance(raw_metrics, dict) else entry
        cagr = _num_from_dict(metrics, "cagr", "after_tax_cagr", "oos_cagr")
        if cagr is None:
            continue
        window = str(entry.get("window", ""))
        if window.startswith("continuous_oos"):
            continuous_matches.append(cagr)
        else:
            fallback_matches.append(cagr)
    if continuous_matches:
        return continuous_matches[-1]
    if fallback_matches:
        return fallback_matches[-1]
    return None


def evaluate_governance_proposals(
    ledger_entries: list[dict[str, Any]],
    sleeve_attribution: dict[str, dict[str, Any]],
    *,
    deployed_oos_cagr: float | None = None,
    deployed_arm: str | None = None,
) -> dict[str, Any]:
    """Evaluate offline experiment ledger against anti-overfitting gates (never auto-applies)."""
    if not ledger_entries:
        return {
            "ledger_status": "absent_or_empty",
            "entries_count": 0,
            "latest_n_total": None,
            "deployed_arm": deployed_arm,
            "deployed_oos_cagr": deployed_oos_cagr,
            "champion": None,
            "proposals": [],
            "live_pause_warnings": _collect_pause_warnings(sleeve_attribution),
        }

    eff_deployed_cagr = deployed_oos_cagr
    if eff_deployed_cagr is None and deployed_arm is not None:
        eff_deployed_cagr = _resolve_deployed_oos_cagr(ledger_entries, deployed_arm)

    latest_n_total: int | None = None
    candidates: list[dict[str, Any]] = []
    for entry in ledger_entries:
        n_val = (
            entry.get("n_total_cumulative")
            or entry.get("n_total")
            or entry.get("N_total")
            or entry.get("n_cum")
        )
        if n_val is not None:
            try:
                n_int = int(n_val)
                latest_n_total = n_int if latest_n_total is None else max(latest_n_total, n_int)
            except (TypeError, ValueError):
                pass
        raw_metrics = entry.get("oos_metrics")
        metrics: dict[str, Any] = raw_metrics if isinstance(raw_metrics, dict) else entry
        cagr = _num_from_dict(metrics, "cagr", "after_tax_cagr", "oos_cagr")
        max_dd = _num_from_dict(metrics, "max_dd", "max_drawdown", "oos_max_dd")
        sharpe = _num_from_dict(metrics, "sharpe", "after_tax_sharpe", "oos_sharpe")
        gfv = _num_from_dict(metrics, "gfv", "gfv_count")
        verdict = str(entry.get("verdict", ""))
        window = str(entry.get("window", ""))
        if verdict == "PROMOTE_CANDIDATE" or (cagr is not None and sharpe is not None):
            candidates.append(
                {
                    "entry": entry,
                    "window": window,
                    "cagr": cagr,
                    "max_dd": max_dd,
                    "sharpe": sharpe,
                    "gfv": int(gfv) if gfv is not None else None,
                    "n_total": int(n_val) if n_val is not None else None,
                    "verdict": verdict,
                }
            )

    proposals: list[dict[str, Any]] = []
    champion: dict[str, Any] | None = None
    if candidates:
        candidates.sort(
            key=lambda c: (
                1 if c["window"].startswith("continuous_oos") else 0,
                1 if c["verdict"] == "PROMOTE_CANDIDATE" else 0,
                c["sharpe"] if c["sharpe"] is not None else -99.0,
                c["cagr"] if c["cagr"] is not None else -99.0,
            ),
            reverse=True,
        )
        best = candidates[0]
        raw = best["entry"]
        dd_abs = abs(best["max_dd"]) if best["max_dd"] is not None else None
        if dd_abs is not None and dd_abs > 1.0:
            dd_abs = dd_abs / 100.0
        beats_deployed = (
            best["cagr"] is not None
            and eff_deployed_cagr is not None
            and best["cagr"] > eff_deployed_cagr
        )
        max_dd_ok = dd_abs is not None and dd_abs <= 0.30
        gfv_ok = best["gfv"] == 0 if best["gfv"] is not None else False
        n_logged_ok = (best["n_total"] or latest_n_total or 0) > 0
        gates = {
            "continuous_oos_beats_deployed": beats_deployed,
            "max_dd_le_30pct": max_dd_ok,
            "gfv_zero": gfv_ok,
            "n_total_logged": n_logged_ok,
        }
        all_passed = all(gates.values())
        name = str(
            raw.get("arm_id")
            or raw.get("strategy")
            or raw.get("arm")
            or raw.get("hypothesis")
            or raw.get("id")
            or "unknown"
        )
        champion = {
            "name": name,
            "round": raw.get("round"),
            "window": raw.get("window"),
            "verdict": best["verdict"],
            "oos_cagr": best["cagr"],
            "oos_sharpe": best["sharpe"],
            "oos_max_dd": best["max_dd"],
            "gfv": best["gfv"],
            "n_total": best["n_total"] or latest_n_total,
            "gates": gates,
            "all_gates_passed": all_passed,
        }
        if all_passed:
            proposals.append(
                {
                    "proposal_id": f"promote-{name}",
                    "action": "REVIEW_FOR_PAPER_PROMOTION",
                    "target": name,
                    "rationale": f"Passed all governance gates at N_total={champion['n_total']}.",
                    "auto_applied": False,
                }
            )
        else:
            failed = [k for k, ok in gates.items() if not ok]
            proposals.append(
                {
                    "proposal_id": f"hold-{name}",
                    "action": "KEEP_CURRENT_DEPLOYED",
                    "target": name,
                    "rationale": f"Failed governance gates: {', '.join(failed)}.",
                    "auto_applied": False,
                }
            )

    return {
        "ledger_status": "loaded",
        "entries_count": len(ledger_entries),
        "latest_n_total": latest_n_total,
        "deployed_arm": deployed_arm,
        "deployed_oos_cagr": eff_deployed_cagr,
        "champion": champion,
        "proposals": proposals,
        "live_pause_warnings": _collect_pause_warnings(sleeve_attribution),
    }


def _collect_pause_warnings(
    sleeve_attribution: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    for sid, info in sorted(sleeve_attribution.items()):
        dd = float(info.get("drawdown_pct", 0.0))
        slip = info.get("avg_realized_slippage_bps")
        if dd >= AUTO_PAUSE_DRAWDOWN_PCT:
            warnings.append(
                {
                    "sleeve_id": sid,
                    "kind": "AUTO_PAUSE_DRAWDOWN_WARNING",
                    "metric": round(dd, 4),
                    "threshold": AUTO_PAUSE_DRAWDOWN_PCT,
                    "auto_applied": False,
                }
            )
        if slip is not None and float(slip) > AUTO_PAUSE_SLIPPAGE_BPS:
            warnings.append(
                {
                    "sleeve_id": sid,
                    "kind": "AUTO_PAUSE_SLIPPAGE_WARNING",
                    "metric": float(slip),
                    "threshold": AUTO_PAUSE_SLIPPAGE_BPS,
                    "auto_applied": False,
                }
            )
    return warnings


def _compute_live_attribution(
    db_path: Path,
    latest_prices: Mapping[str, Decimal],
) -> tuple[dict[str, dict[str, Any]], list[sqlite3.Row], bool, str | None, dict[str, str]]:
    if not db_path.exists():
        return {}, [], False, None, {}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        sleeves_rows = conn.execute("SELECT * FROM sleeves ORDER BY sleeve_id ASC").fetchall()
        pos_rows = conn.execute("SELECT sleeve_id, symbol, qty, avg_cost FROM sleeve_positions")
        pos_by_sleeve: dict[str, dict[str, tuple[Decimal, Decimal]]] = {}
        for pr in pos_rows.fetchall():
            qty = _read_decimal(pr["qty"])
            if qty > 0:
                pos_by_sleeve.setdefault(str(pr["sleeve_id"]), {})[str(pr["symbol"]).upper()] = (
                    qty,
                    _read_decimal(pr["avg_cost"]),
                )
        unsettled_rows = conn.execute(
            "SELECT sleeve_id, amount FROM unsettled_cash WHERE settled = 0"
        ).fetchall()
        unsettled_by_sleeve: dict[str, Decimal] = {}
        for ur in unsettled_rows:
            sid = str(ur["sleeve_id"])
            unsettled_by_sleeve[sid] = unsettled_by_sleeve.get(sid, Decimal("0")) + _read_decimal(
                ur["amount"]
            )
        order_rows = conn.execute("SELECT * FROM orders ORDER BY created_at ASC").fetchall()
        risk_rows = conn.execute("SELECT key, value FROM risk_state").fetchall()
        risk_map = {str(r["key"]): str(r["value"]) for r in risk_rows}
        audit_rows = conn.execute(
            "SELECT seq, ts, kind, sleeve_id, payload_json FROM audit_log ORDER BY seq ASC"
        ).fetchall()
    finally:
        conn.close()

    global_halt = "GLOBAL_HALT" in risk_map
    global_halt_reason = risk_map.get("GLOBAL_HALT")

    session_active_by_sleeve: dict[str, set[str]] = {}
    global_exec_dates: set[str] = set()
    for ar in audit_rows:
        kind = str(ar["kind"])
        if kind == "SESSION_ACTIVE":
            ar_sid = str(ar["sleeve_id"] or "")
            if not ar_sid:
                continue
            try:
                ar_payload = json.loads(str(ar["payload_json"]))
                dt_str = (
                    str(ar_payload["session_date"])
                    if isinstance(ar_payload, dict) and ar_payload.get("session_date")
                    else _parse_et_date(str(ar["ts"]))
                )
            except ValueError:
                dt_str = _parse_et_date(str(ar["ts"]))
            session_active_by_sleeve.setdefault(ar_sid, set()).add(dt_str)
        elif kind == "AI_DECISION_PROVENANCE":
            global_exec_dates.add(_parse_et_date(str(ar["ts"])))

    sleeve_attr: dict[str, dict[str, Any]] = {}
    for sr in sleeves_rows:
        sid = str(sr["sleeve_id"])
        allocated = _read_decimal(sr["allocated_cash"])
        settled = _read_decimal(sr["settled_cash"])
        unsettled = unsettled_by_sleeve.get(sid, Decimal("0"))
        peak_nav = _read_decimal(sr["peak_nav"])
        positions = pos_by_sleeve.get(sid, {})
        pos_val = sum(
            (qty * latest_prices.get(sym, avg_cost) for sym, (qty, avg_cost) in positions.items()),
            Decimal("0"),
        )
        nav = settled + unsettled + pos_val
        eff_peak = max(peak_nav, nav)
        ret_pct = float(((nav - allocated) / allocated) * Decimal("100")) if allocated > 0 else 0.0
        dd_pct = float(((eff_peak - nav) / eff_peak) * Decimal("100")) if eff_peak > 0 else 0.0

        filled_orders = [
            o for o in order_rows if str(o["sleeve_id"]) == sid and str(o["state"]) == "filled"
        ]
        slip_bps_list: list[float] = []
        session_dates: set[str] = set()
        for fo in filled_orders:
            session_dates.add(_parse_et_date(str(fo["updated_at"])))
            lim = _read_decimal(fo["limit_price"]) if fo["limit_price"] is not None else None
            avg = (
                _read_decimal(fo["filled_avg_price"])
                if fo["filled_avg_price"] is not None
                else None
            )
            if lim is not None and avg is not None and lim > 0:
                side = str(fo["side"]).lower()
                diff = (avg - lim) if side == "buy" else (lim - avg)
                slip_bps_list.append(float((diff / lim) * Decimal("10000")))

        if str(sr["status"]) == "ACTIVE":
            session_dates |= session_active_by_sleeve.get(sid, set())
            session_dates |= global_exec_dates

        avg_slip = round(sum(slip_bps_list) / len(slip_bps_list), 2) if slip_bps_list else None
        days_elapsed = len(session_dates)
        warnings: list[str] = []
        if dd_pct >= AUTO_PAUSE_DRAWDOWN_PCT:
            warnings.append("AUTO_PAUSE_DRAWDOWN_WARNING")
        if avg_slip is not None and avg_slip > AUTO_PAUSE_SLIPPAGE_BPS:
            warnings.append("AUTO_PAUSE_SLIPPAGE_WARNING")

        sleeve_attr[sid] = {
            "paradigm": str(sr["paradigm"]),
            "status": str(sr["status"]),
            "allocated_cash": format(allocated, "f"),
            "nav": format(nav.quantize(Decimal("0.01")), "f"),
            "return_pct": round(ret_pct, 4),
            "peak_nav": format(eff_peak.quantize(Decimal("0.01")), "f"),
            "drawdown_pct": round(dd_pct, 4),
            "filled_order_count": len(filled_orders),
            "trading_sessions_elapsed": days_elapsed,
            "graduation_target_days": GRADUATION_TRADING_DAYS,
            "graduation_progress_pct": round(
                min(100.0, (days_elapsed / GRADUATION_TRADING_DAYS) * 100.0), 2
            ),
            "avg_realized_slippage_bps": avg_slip,
            "warnings": warnings,
        }

    return sleeve_attr, audit_rows, global_halt, global_halt_reason, risk_map


def render_learning_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Drift v2 Learning & Attribution State",
        "",
        f"- Generated: `{report['generated_at']}`",
        f"- Global Halt: `{report['global_halt']}`",
        f"- Experiment Ledger Status: `{report['governance']['ledger_status']}` "
        f"(`entries={report['governance']['entries_count']}`, "
        f"`N_total={report['governance']['latest_n_total']}`)",
        "",
        "## Live Virtual-Sleeve Attribution (60-Day Paper Gate)",
        "",
        "| Sleeve | Paradigm | NAV | Return % | DD % | Fills | Slippage (bps) "
        "| Days / 60 | Warnings |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for sid, s in sorted(report["sleeves"].items()):
        slip_s = "n/a" if s["avg_realized_slippage_bps"] is None else (
            f"{s['avg_realized_slippage_bps']:.2f}"
        )
        warn_s = ", ".join(s["warnings"]) if s["warnings"] else "none"
        lines.append(
            f"| `{sid}` | `{s['paradigm']}` | ${s['nav']} | {s['return_pct']:+.2f}% | "
            f"-{s['drawdown_pct']:.2f}% | {s['filled_order_count']} | {slip_s} | "
            f"{s['trading_sessions_elapsed']}/{s['graduation_target_days']} | {warn_s} |"
        )
    if not report["sleeves"]:
        lines.append("| *(uninitialized)* | — | — | — | — | — | — | — | — |")

    veto = report["ai_veto_attribution"]
    lines.extend(
        [
            "",
            "## Counterfactual AI Veto Attribution (`HYBRID_CATALYST_AI`)",
            "",
            f"- Total veto events tracked: **{veto['total_veto_events']}**",
            "",
            "| Horizon | Evaluated | Avg Value-Add (bps) | Avoided Loss (bps) | "
            "Missed Gain (bps) | Hit Rate |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for h_key in ("1d", "5d", "20d"):
        h = veto["horizons"][h_key]
        avg_s = "n/a" if h["avg_value_add_bps"] is None else f"{h['avg_value_add_bps']:+.2f}"
        hr_s = "n/a" if h["hit_rate"] is None else f"{h['hit_rate']*100:.1f}%"
        lines.append(
            f"| `+{h_key}` | {h['evaluated_count']} | {avg_s} | "
            f"{h['total_avoided_loss_bps']:.2f} | {h['total_missed_gain_bps']:.2f} | {hr_s} |"
        )

    gov = report["governance"]
    lines.extend(["", "## Governance Proposals (`auto_applied: false`)", ""])
    if gov["proposals"]:
        for prop in gov["proposals"]:
            lines.append(
                f"- **`{prop['action']}`** (`{prop['target']}`): {prop['rationale']} "
                f"(`auto_applied={prop['auto_applied']}`)"
            )
    else:
        lines.append("- No promotion proposals yet (awaiting experiment ledger entries).")

    if gov["live_pause_warnings"]:
        lines.extend(["", "## Live Auto-Pause Warnings", ""])
        for w in gov["live_pause_warnings"]:
            lines.append(
                f"- `{w['sleeve_id']}` **{w['kind']}**: {w['metric']} "
                f"(threshold {w['threshold']}, `auto_applied={w['auto_applied']}`)"
            )
    lines.append("")
    return "\n".join(lines)


def run_learning_review(
    *,
    db_path: Path = DEFAULT_PAPER_DB,
    research_path: Path = DEFAULT_RESEARCH_PACKET,
    ledger_path: Path = DEFAULT_EXPERIMENT_LEDGER,
    out_json: Path = DEFAULT_LEARNING_JSON,
    out_md: Path = DEFAULT_LEARNING_MD,
    price_histories_override: Mapping[str, list[tuple[str, float]]] | None = None,
    deployed_oos_cagr: float | None = None,
    deployed_arm: str | None = None,
) -> dict[str, Any]:
    """Run read-only live attribution, counterfactual AI veto tracking, and governance review."""
    packet = _load_json_dict(research_path)
    latest_prices, packet_histories = _extract_prices_from_research(packet)
    histories = (
        price_histories_override if price_histories_override is not None else packet_histories
    )

    sleeve_attr, audit_rows, global_halt, global_halt_reason, _ = _compute_live_attribution(
        db_path, latest_prices
    )
    veto_events = _extract_veto_events_from_audit(audit_rows)
    veto_attr = compute_counterfactual_veto_attribution(veto_events, histories)
    ledger_entries = _load_experiment_ledger(ledger_path)
    governance = evaluate_governance_proposals(
        ledger_entries,
        sleeve_attr,
        deployed_oos_cagr=deployed_oos_cagr,
        deployed_arm=deployed_arm,
    )

    report: dict[str, Any] = {
        "schema_version": "1.0",
        "generated_at": datetime.now(UTC).isoformat(),
        "db_path": str(db_path),
        "research_packet_path": str(research_path),
        "experiment_ledger_path": str(ledger_path),
        "global_halt": global_halt,
        "global_halt_reason": global_halt_reason,
        "sleeves": sleeve_attr,
        "ai_veto_attribution": veto_attr,
        "governance": governance,
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(
        json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(render_learning_markdown(report), encoding="utf-8")
    return report
