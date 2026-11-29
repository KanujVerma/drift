"""Exploratory, offline IEX controls. This is not an execution engine."""

from __future__ import annotations

import argparse
import calendar
import hashlib
import json
from bisect import bisect_right
from collections import Counter
from datetime import date
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any

D = Decimal
CASH = D("10000")
FEE = D("1")
COHORT = (
    "AAPL",
    "MSFT",
    "AMZN",
    "JPM",
    "JNJ",
    "XOM",
    "CAT",
    "PG",
    "NEE",
    "LIN",
    "SPY",
    "QQQ",
    "MDY",
)
BASKET = ("AAPL", "MSFT", "JNJ", "SPY")


def _month_before(day: date, months: int) -> date:
    ordinal = day.year * 12 + day.month - 1 - months
    year, month = divmod(ordinal, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _price_at_or_before(rows: dict[str, tuple[str, str]], day: date) -> Decimal | None:
    days = sorted(rows)
    index = bisect_right(days, day.isoformat()) - 1
    if index < 0:
        return None
    found = date.fromisoformat(days[index])
    if (day - found).days > 5:
        return None
    value = D(str(rows[days[index]][1]))
    return value if value > 0 else None


def _rank(
    adjusted: dict[str, dict[str, tuple[str, str]]],
    when: date,
    missing: list[str] | None = None,
    cohort: tuple[str, ...] = COHORT,
) -> list[str]:
    start, end = _month_before(when, 12), _month_before(when, 1)
    ranked = []
    for symbol in cohort:
        rows = adjusted.get(symbol, {})
        old = _price_at_or_before(rows, start)
        recent = _price_at_or_before(rows, end)
        if old is not None and recent is not None:
            ranked.append((recent / old - 1, symbol))
        elif missing is not None:
            missing.append(symbol)
    return [symbol for _, symbol in sorted(ranked, key=lambda row: (-row[0], row[1]))]


def simulate(
    raw: dict[str, dict[str, tuple[str, str]]],
    adjusted: dict[str, dict[str, tuple[str, str]]],
    actions: list[dict[str, str]],
    year: int,
    strategy: str,
    basis_points: int,
    cohort: tuple[str, ...] = COHORT,
) -> dict[str, Any]:
    """Simulate an annual book with next-open fills and dividend receivables."""
    if strategy not in {
        "cash",
        "limited_spy",
        "unrestricted_spy",
        "basket",
        "momentum",
    }:
        raise ValueError("unknown strategy")
    days = sorted(day for day in raw.get("SPY", {}) if day.startswith(str(year)))
    if not days:
        raise ValueError(f"no benchmark sessions for {year}")
    cash = CASH
    holdings: dict[str, int] = {}
    receivables: list[tuple[str, Decimal, str]] = []
    last_close: dict[str, Decimal] = {}
    fills: list[dict[str, Any]] = []
    warnings: set[str] = set()
    indeterminate = False
    equity_path: list[Decimal] = [CASH]
    exposures: list[Decimal] = []
    slip_rate = D(basis_points) / D("10000")
    fee_total = D("0")
    slip_total = D("0")
    turnover = D("0")
    first = True
    pending: list[str] | None = None
    before_days = sorted(day for day in raw.get("SPY", {}) if day < days[0])
    dividend_counts = Counter(
        (action["symbol"], action["ex_date"])
        for action in actions
        if action["type"] == "dividend"
    )

    def rank_with_gaps(when: date) -> list[str]:
        nonlocal indeterminate
        missing: list[str] = []
        ranked = _rank(adjusted, when, missing, cohort)
        if missing:
            warnings.add(f"missing momentum endpoints at {when}: {', '.join(missing)}")
            indeterminate = True
        return ranked

    if strategy == "momentum" and before_days:
        ranked = rank_with_gaps(date.fromisoformat(before_days[-1]))
        if len(ranked) >= 4:
            pending = ranked[:4]
        else:
            warnings.add("initial signal lacks full twelve-month history")
    elif strategy == "momentum":
        warnings.add("initial signal has no prior benchmark session")
        indeterminate = True

    def mark(field: int, day: str) -> Decimal | None:
        result = D("0")
        for symbol, quantity in holdings.items():
            row = raw.get(symbol, {}).get(day)
            if row is None:
                if field == 0 or symbol not in last_close:
                    return None
                price = last_close[symbol]
                warnings.add(f"missing {symbol} close on {day}; last close used")
            else:
                price = D(str(row[field]))
            result += quantity * price
        return result

    def trade(symbol: str, delta: int, price: Decimal) -> None:
        nonlocal cash, fee_total, slip_total, turnover
        gross = abs(delta) * price
        slippage = gross * slip_rate
        cash += gross - slippage - FEE if delta < 0 else -gross - slippage - FEE
        holdings[symbol] = holdings.get(symbol, 0) + delta
        if holdings[symbol] == 0:
            del holdings[symbol]
        fee_total += FEE
        slip_total += slippage
        turnover += gross
        fills.append(
            {
                "day": day,
                "symbol": symbol,
                "quantity": delta,
                "raw_open": str(price),
                "fee": "1",
                "slippage": str(slippage),
            }
        )

    for index, day in enumerate(days):
        for action in actions:
            if action["type"] == "unresolved":
                if (
                    strategy == "momentum"
                    and action["symbol"] in cohort
                    and action["ex_date"][:4]
                    in {
                        str(year),
                        str(year - 1),
                    }
                ):
                    warnings.add(
                        f"unresolved {action['symbol']} identity action "
                        "may affect momentum signals"
                    )
                    indeterminate = True
                if action["ex_date"] == day and holdings.get(action["symbol"], 0):
                    warnings.add(
                        f"unresolved {action['symbol']} identity action "
                        f"on {day} while held"
                    )
                    indeterminate = True
                continue
            if action.get("ex_date") != day:
                continue
            symbol = action["symbol"]
            qty = holdings.get(symbol, 0)
            if not qty:
                continue
            if action["type"] == "split":
                if day not in raw.get(symbol, {}):
                    raise ValueError(f"missing split-day price for {symbol} on {day}")
                new = D(qty) * D(action["ratio"])
                if new != new.to_integral_value():
                    raise ValueError(
                        f"fractional split unsupported for {symbol} on {day}"
                    )
                holdings[symbol] = int(new)
            elif action["type"] == "dividend":
                if dividend_counts[(symbol, day)] > 1:
                    warnings.add(
                        f"ambiguous {symbol} dividends on {day}; none credited"
                    )
                    indeterminate = True
                    continue
                receivables.append(
                    (action["payable_date"], D(qty) * D(action["rate"]), symbol)
                )
        due = [entry for entry in receivables if entry[0] <= day]
        cash += sum((entry[1] for entry in due), D("0"))
        receivables = [entry for entry in receivables if entry[0] > day]
        receivable = sum((entry[1] for entry in receivables), D("0"))
        targets: dict[str, Decimal] | None = None
        if first and strategy == "limited_spy":
            targets = {"SPY": D(".25")}
        elif first and strategy == "unrestricted_spy":
            targets = {"SPY": D("1")}
        elif first and strategy == "basket":
            targets = {symbol: D(".20") for symbol in BASKET}
        elif strategy == "momentum" and pending is not None:
            targets = {symbol: D(".20") for symbol in pending}
            pending = None
        first = False
        if targets is not None:
            held_value = mark(0, day)
            needed = set(holdings) | set(targets)
            if held_value is None or any(
                day not in raw.get(symbol, {}) for symbol in needed
            ):
                warnings.add(f"missing required open on {day}; rebalance skipped")
                indeterminate = True
            else:
                equity_at_open = cash + receivable + held_value
                desired = {
                    symbol: int(
                        (
                            equity_at_open * weight / D(str(raw[symbol][day][0]))
                        ).to_integral_value(rounding=ROUND_DOWN)
                    )
                    for symbol, weight in targets.items()
                }
                for symbol in sorted(holdings):
                    delta = desired.get(symbol, 0) - holdings.get(symbol, 0)
                    if delta < 0:
                        trade(symbol, delta, D(str(raw[symbol][day][0])))
                for symbol in sorted(targets):
                    price = D(str(raw[symbol][day][0]))
                    delta = max(0, desired[symbol] - holdings.get(symbol, 0))
                    floor = D("0") if strategy == "unrestricted_spy" else D("2000")
                    while delta:
                        gross = price * delta
                        after_cash = cash - gross * (1 + slip_rate) - FEE
                        current_holdings = mark(0, day)
                        if current_holdings is None:
                            raise ValueError(f"missing open while rebalancing on {day}")
                        after_equity = (
                            cash
                            + receivable
                            + current_holdings
                            - FEE
                            - gross * slip_rate
                        )
                        position = price * (holdings.get(symbol, 0) + delta)
                        cap = D("1") if strategy == "unrestricted_spy" else D(".25")
                        if after_cash >= floor and position <= cap * after_equity:
                            break
                        delta -= 1
                    if delta:
                        trade(symbol, delta, price)
        for symbol, quantity in holdings.items():
            row = raw.get(symbol, {}).get(day)
            if row is not None and quantity:
                last_close[symbol] = D(str(row[1]))
        held_close = mark(1, day)
        if held_close is None:
            raise ValueError(f"cannot value holdings on {day}")
        value = cash + sum((entry[1] for entry in receivables), D("0")) + held_close
        equity_path.append(value)
        exposures.append(held_close / value if value else D("0"))
        if strategy == "momentum" and (
            index + 1 == len(days) or days[index + 1][5:7] != day[5:7]
        ):
            ranked = rank_with_gaps(date.fromisoformat(day))
            if len(ranked) < 4:
                warnings.add(f"insufficient momentum history at {day}; no rebalance")
                pending = None
            else:
                retained = [symbol for symbol in ranked[:6] if symbol in holdings]
                pending = (
                    retained + [symbol for symbol in ranked if symbol not in retained]
                )[:4]
    peak = equity_path[0]
    drawdown = D("0")
    for value in equity_path:
        peak = max(peak, value)
        drawdown = min(drawdown, value / peak - 1)
    return {
        "year": year,
        "strategy": strategy,
        "basis_points_per_side": basis_points,
        "ending_equity": equity_path[-1],
        "cash": cash,
        "receivable": sum((entry[1] for entry in receivables), D("0")),
        "shares": holdings,
        "net_return": equity_path[-1] / CASH - 1,
        "mean_exposure": sum(exposures, D("0")) / len(exposures),
        "max_drawdown": drawdown,
        "turnover_notional_over_initial_equity": turnover / CASH,
        "fees": fee_total,
        "slippage": slip_total,
        "fills": len(fills),
        "transactions": fills,
        "warnings": sorted(warnings),
        "indeterminate": indeterminate,
    }


def _load_inputs(
    folder: Path,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, str]], dict[str, str]]:
    hashes: dict[str, str] = {}
    series: dict[str, dict[str, Any]] = {"raw": {}, "split": {}}
    for symbol in COHORT:
        for adjustment in series:
            path = folder / f"{symbol}-{adjustment}.json"
            body = path.read_bytes()
            hashes[path.name] = hashlib.sha256(body).hexdigest()
            payload = json.loads(body)
            if payload["next_page_token"] is not None:
                raise ValueError(f"partial pagination: {path.name}")
            bars = payload["bars"]
            rows = {item["t"][:10]: (str(item["o"]), str(item["c"])) for item in bars}
            if len(rows) != len(bars) or not rows:
                raise ValueError(f"duplicate or empty bars: {path.name}")
            series[adjustment][symbol] = rows
    path = folder / "corporate-actions.json"
    body = path.read_bytes()
    hashes[path.name] = hashlib.sha256(body).hexdigest()
    payload = json.loads(body)
    if payload["next_page_token"] is not None:
        raise ValueError("corporate actions pagination incomplete")
    actions: list[dict[str, str]] = []
    groups = payload["corporate_actions"]
    late_path = folder / "corporate-actions-late-payments.json"
    late_body = late_path.read_bytes()
    hashes[late_path.name] = hashlib.sha256(late_body).hexdigest()
    late = json.loads(late_body)
    if late["next_page_token"] is not None:
        raise ValueError("late dividend pagination incomplete")
    dividends = groups.get("cash_dividends", []) + late["cash_dividends"]
    seen_ids: set[str] = set()
    for row in dividends:
        if row["id"] in seen_ids:
            continue
        seen_ids.add(row["id"])
        if not isinstance(row.get("ex_date"), str):
            raise ValueError("dividend has no ex-date")
        if row["ex_date"] < "2021-01-01":
            continue  # Books begin in 2021 and hold nothing in earlier years.
        if not all(
            row.get(k) is not None
            for k in ("symbol", "ex_date", "payable_date", "rate")
        ):
            raise ValueError("incomplete dividend")
        actions.append(
            {
                "type": "dividend",
                "symbol": row["symbol"],
                "ex_date": row["ex_date"],
                "payable_date": row["payable_date"],
                "rate": str(row["rate"]),
            }
        )
    for kind in ("forward_splits", "reverse_splits"):
        for row in groups.get(kind, []):
            actions.append(
                {
                    "type": "split",
                    "symbol": row["symbol"],
                    "ex_date": row["ex_date"],
                    "ratio": str(D(str(row["new_rate"])) / D(str(row["old_rate"]))),
                }
            )
    handled = {"cash_dividends", "forward_splits", "reverse_splits"}
    for kind, rows in groups.items():
        if kind in handled:
            continue
        for row in rows:
            symbol = row.get("acquiree_symbol") or row.get("symbol")
            if symbol not in COHORT:
                continue
            effective = row.get("ex_date") or row.get("effective_date")
            if not isinstance(effective, str):
                raise ValueError(f"{kind} has no effective date for {symbol}")
            actions.append(
                {
                    "type": "unresolved",
                    "symbol": symbol,
                    "ex_date": effective,
                }
            )
    return series["raw"], series["split"], actions, hashes


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--exclude-lin",
        action="store_true",
        help="Use the post-hoc identity sensitivity cohort in every year",
    )
    args = parser.parse_args()
    raw, adjusted, actions, hashes = _load_inputs(args.inputs)
    cohort = (
        tuple(symbol for symbol in COHORT if symbol != "LIN")
        if args.exclude_lin
        else COHORT
    )
    results = [
        simulate(raw, adjusted, actions, year, strategy, bps, cohort)
        for year in (2021, 2022, 2023, 2024)
        for strategy in (
            "cash",
            "limited_spy",
            "unrestricted_spy",
            "basket",
            "momentum",
        )
        for bps in (0, 10, 25)
    ]
    args.output.write_text(
        json.dumps(
            {
                "protocol": "evaluation/momentum-control/protocol.md",
                "momentum_cohort": cohort,
                "input_sha256": hashes,
                "results": results,
            },
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {len(results)} exploratory book results to {args.output}")


if __name__ == "__main__":
    main()
