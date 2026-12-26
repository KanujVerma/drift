"""Research-only reverse earnings valuation using captured SEC and book data."""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

from drift.manager.issuer import _receipt, investigate
from drift.research.universe import universe_by_symbol

Row = dict[str, Any]
D = Decimal
DEFAULT_HURDLE = D(".10")
ZERO = D(0)


def _one(rows: list[Row]) -> Row:
    if (
        not rows
        or len({(r["accn"], r["start"], r["end"], str(r["val"])) for r in rows}) != 1
    ):
        raise ValueError("Missing or ambiguous diluted EPS period")
    r = rows[0]
    if not D(str(r["val"])).is_finite():
        raise ValueError("Invalid EPS")
    return {k: r[k] for k in ("accn", "start", "end", "filed", "val", "form")}


def earnings(report: Row, payload: Row, *, allow_interim_proxy: bool = False) -> Row:
    """Approximate trailing diluted EPS or optional annualized interim YTD proxy."""
    name = universe_by_symbol()[report["symbol"]]
    if int(payload["cik"]) != int(name.cik):
        raise ValueError("Mismatched issuer")
    end = date.fromisoformat(report["period"][1])
    facts = payload["facts"]["us-gaap"]["EarningsPerShareDiluted"]["units"][
        "USD/shares"
    ]
    rows = [
        r
        for r in facts
        if r.get("start")
        and r["filed"] <= report["filed"]
        and r["form"] in {"10-K", "10-Q", "10-K/A", "10-Q/A"}
    ]
    annual = [
        r
        for r in rows
        if r["form"].startswith("10-K")
        and date.fromisoformat(r["end"]) <= end
        and 350
        <= (date.fromisoformat(r["end"]) - date.fromisoformat(r["start"])).days
        <= 375
    ]
    if not annual:
        if not allow_interim_proxy:
            raise ValueError("No annual EPS for this issuer")
        ytd_rows = [
            r
            for r in rows
            if r["accn"] == report["accession"]
            and r["filed"] == report["filed"]
            and r["form"].startswith("10-Q")
            and r["end"] == end.isoformat()
            and 170 <= (end - date.fromisoformat(r["start"])).days <= 285
        ]
        if not ytd_rows:
            raise ValueError("No annual EPS for this issuer")
        longest_start = min(r["start"] for r in ytd_rows)
        ytd = _one([r for r in ytd_rows if r["start"] == longest_start])
        quarters = round((end - date.fromisoformat(ytd["start"])).days / 91.25)
        if quarters not in {2, 3}:
            raise ValueError("Unexpected interim YTD EPS span")
        annualized = (D(str(ytd["val"])) * 4 / quarters).quantize(D(".0001"))
        if annualized <= 0:
            raise ValueError("Nonpositive annualized interim EPS cannot support P/E")
        return {
            "eps": str(annualized),
            "basis_kind": "annualized_interim_proxy",
            "proxy_note": (
                "No 10-K under current CIK; annualized from interim YTD diluted EPS."
            ),
            "components": {"interim": ytd},
        }
    year_end = max(r["end"] for r in annual)
    fy = _one([r for r in annual if r["end"] == year_end])
    parts = {"annual": fy}
    eps = D(str(fy["val"]))
    if year_end != end.isoformat():
        start = date.fromisoformat(year_end) + timedelta(days=1)
        if not 75 <= (end - start).days <= 285:
            raise ValueError("Annual EPS does not adjoin the interim period")
        interim = [
            r
            for r in rows
            if r["accn"] == report["accession"]
            and r["filed"] == report["filed"]
            and r["form"].startswith("10-Q")
        ]
        current = _one(
            [
                r
                for r in interim
                if r["start"] == start.isoformat() and r["end"] == end.isoformat()
            ]
        )
        prior = _one(
            [
                r
                for r in interim
                if r["start"] == fy["start"]
                and 358 <= (end - date.fromisoformat(r["end"])).days <= 372
                and abs(
                    (
                        (end - start)
                        - (
                            date.fromisoformat(r["end"])
                            - date.fromisoformat(r["start"])
                        )
                    ).days
                )
                <= 7
            ]
        )
        parts.update(current=current, prior=prior)
        eps += D(str(current["val"])) - D(str(prior["val"]))
    elif fy["accn"] != report["accession"]:
        raise ValueError("Annual accession mismatch")
    if eps <= 0:
        raise ValueError("Nonpositive trailing earnings cannot support P/E")
    return {"eps": str(eps), "basis_kind": "trailing_12m", "components": parts}


def dividends(report: Row, payload: Row) -> Row:
    """Estimate trailing annual dividends per share from SEC companyfacts."""
    name = universe_by_symbol()[report["symbol"]]
    if int(payload["cik"]) != int(name.cik):
        raise ValueError("Mismatched issuer")
    end = date.fromisoformat(report["period"][1])
    gaap = payload.get("facts", {}).get("us-gaap", {})
    for tag in (
        "CommonStockDividendsPerShareDeclared",
        "CommonStockDividendsPerShareCashPaid",
    ):
        facts = gaap.get(tag, {}).get("units", {}).get("USD/shares", [])
        rows = [
            r
            for r in facts
            if r.get("start")
            and r["filed"] <= report["filed"]
            and date.fromisoformat(r["end"]) <= end
            and r["form"] in {"10-K", "10-Q", "10-K/A", "10-Q/A"}
        ]
        if not rows:
            continue
        annual = [
            r
            for r in rows
            if r["form"].startswith("10-K")
            and 350
            <= (date.fromisoformat(r["end"]) - date.fromisoformat(r["start"])).days
            <= 375
        ]
        if annual:
            year_end = max(r["end"] for r in annual)
            try:
                fy = _one([r for r in annual if r["end"] == year_end])
            except ValueError:
                continue
            dps = D(str(fy["val"]))
            parts: Row = {"annual": fy}
            basis_kind = "annual_10k_fallback"
            if year_end == end.isoformat():
                if fy["accn"] != report["accession"]:
                    continue
                basis_kind = "trailing_12m"
            else:
                start = date.fromisoformat(year_end) + timedelta(days=1)
                if not 75 <= (end - start).days <= 285:
                    continue
                interim = [
                    r
                    for r in rows
                    if r["accn"] == report["accession"]
                    and r["filed"] == report["filed"]
                    and r["form"].startswith("10-Q")
                ]
                current_rows = [
                    r
                    for r in interim
                    if r["start"] == start.isoformat() and r["end"] == end.isoformat()
                ]
                prior_rows = [
                    r
                    for r in interim
                    if r["start"] == fy["start"]
                    and 358 <= (end - date.fromisoformat(r["end"])).days <= 372
                    and abs(
                        (
                            (end - start)
                            - (
                                date.fromisoformat(r["end"])
                                - date.fromisoformat(r["start"])
                            )
                        ).days
                    )
                    <= 7
                ]
                if current_rows or prior_rows:
                    try:
                        current = _one(current_rows)
                        prior = _one(prior_rows)
                    except ValueError:
                        continue
                    dps += D(str(current["val"])) - D(str(prior["val"]))
                    parts.update(current=current, prior=prior)
                    basis_kind = "trailing_12m"
            if dps < 0:
                raise ValueError("Negative dividend per share")
            return {
                "annual_dps": str(dps),
                "tag": tag,
                "basis_kind": basis_kind,
                "components": parts,
            }
        interim = [
            r
            for r in rows
            if r["accn"] == report["accession"]
            and r["filed"] == report["filed"]
            and r["form"].startswith("10-Q")
            and r["end"] == end.isoformat()
            and 170 <= (end - date.fromisoformat(r["start"])).days <= 285
        ]
        if interim:
            longest_start = min(r["start"] for r in interim)
            try:
                ytd = _one([r for r in interim if r["start"] == longest_start])
            except ValueError:
                continue
            quarters = round((end - date.fromisoformat(ytd["start"])).days / 91.25)
            if quarters not in {2, 3}:
                continue
            dps = (D(str(ytd["val"])) * 4 / quarters).quantize(D(".0001"))
            if dps < 0:
                raise ValueError("Negative dividend per share")
            return {
                "annual_dps": str(dps),
                "tag": tag,
                "basis_kind": "annualized_interim_proxy",
                "components": {"interim": ytd},
            }
    return {
        "annual_dps": "0",
        "tag": None,
        "basis_kind": "none_reported",
        "components": {},
    }


def _pct(value: Decimal) -> str:
    return str((value * 100).quantize(D(".01")))


def scenarios(
    price: Decimal,
    eps: Decimal,
    fee: Decimal,
    years: int = 3,
    hurdle: Decimal = DEFAULT_HURDLE,
    annual_dps: Decimal = ZERO,
) -> Row:
    """One additional share, one purchase fee, flat dividends and terminal sale fee."""
    if (
        not all(x.is_finite() for x in (price, eps, fee, hurdle, annual_dps))
        or min(price, eps) <= 0
        or fee < 0
        or annual_dps < 0
        or not 1 <= years <= 10
        or not 0 <= hurdle <= 1
    ):
        raise ValueError("Invalid valuation assumptions")
    cum_div = annual_dps * years
    out = []
    with localcontext() as ctx:
        ctx.prec = 36
        for pe in (15, 20, 25):
            for haircut in (D(0), D(".25")):
                base = eps * (1 - haircut)
                cost = price + fee
                terminal = cost * (1 + hurdle) ** years + fee - cum_div
                if terminal <= 0:
                    required_growth: str | None = None
                    clears = True
                    required_terminal = "0"
                else:
                    required = (terminal / (pe * base)) ** (D(1) / years) - 1
                    required_growth = _pct(required)
                    clears = base * (D("1.10") ** years) * pe >= terminal
                    required_terminal = str(round(terminal / pe, 3))
                outcomes = []
                for growth in (D("-.05"), D("0"), D(".10"), D(".20")):
                    proceeds = base * (1 + growth) ** years * pe + cum_div - fee
                    outcomes.append(
                        dict(
                            growth_pct=_pct(growth),
                            pnl_vs_idle_cash=str(round(proceeds - cost, 2)),
                            total_return_pct=_pct(proceeds / cost - 1),
                            max_entry_at_hurdle=str(
                                round(proceeds / (1 + hurdle) ** years - fee, 2)
                            ),
                        )
                    )
                out.append(
                    dict(
                        exit_pe=pe,
                        haircut_pct=_pct(haircut),
                        required_growth_pct=required_growth,
                        clears_at_ten_pct=clears,
                        required_terminal_eps=required_terminal,
                        outcomes=outcomes,
                    )
                )
    return dict(trailing_pe=str(round(price / eps, 2)), grid=out)


def assess(report: Row, model: Row) -> Row:
    base, stress = [x for x in model["grid"] if x["exit_pe"] == 20]
    checks = list(report["case"]["unresolved"])
    cash = report["signals"].get("cash_after_investment_usd")
    if not cash:
        checks.append("Cash generation cannot be reconciled.")
    elif cash["current"] <= 0 or cash["current"] < cash["prior"]:
        checks.append("Explain negative or weakening cash generation.")
    for event in report.get("follow_up", {}).get("disclosures", []):
        if "convertible" in event.get("topic", ""):
            checks.append("Quantify potential dilution before using current EPS.")
    if report["older_than_150_days"]:
        checks.append("Refresh stale accounts.")

    def clears(row: Row) -> bool:
        return bool(row["clears_at_ten_pct"])

    label = (
        "requires more than 10% growth at 20x"
        if not clears(base)
        else "sensitive to earnings quality"
        if not clears(stress)
        else "clears both 20x scenarios at 10% growth"
    )
    return dict(
        scenario_read=label,
        open_questions=checks,
        disposition="retain cash comparator pending evidence"
        if checks or not clears(stress)
        else "investigate relative value before allocating",
        next_test=report["case"]["next_filing_test"],
        counterargument=report["case"]["counterargument"],
    )


def _quality(payload: Row, basis: Row) -> Row:
    parts = basis["components"]
    span = parts.get("current") or parts.get("annual") or parts["interim"]
    values: Row = {}
    for tag in ("OperatingIncomeLoss", "NonoperatingIncomeExpense"):
        facts = payload["facts"]["us-gaap"].get(tag, {}).get("units", {}).get("USD", [])
        matches = {
            D(str(r["val"]))
            for r in facts
            if all(
                r.get(k) == span[k] for k in ("accn", "start", "end", "filed", "form")
            )
        }
        if len(matches) != 1:
            return {"gap": f"Missing or conflicting {tag} for the EPS period"}
        values[tag] = matches.pop()
    return dict(
        period=[span["start"], span["end"]],
        accession=span["accn"],
        operating_usd=str(values["OperatingIncomeLoss"]),
        nonoperating_usd=str(values["NonoperatingIncomeExpense"]),
    )


def relative(results: Row) -> list[Row]:
    """How far can candidate EPS fall before its P/E equals a holding's?"""
    pairs = []
    for candidate, a in results.items():
        if "basis" not in a or a["shares"] or a["cash_after_one_share"] is None:
            continue
        for holding, b in results.items():
            if not b.get("shares") or "basis" not in b:
                continue
            equal = (
                D(a["close"]["price"]) * D(b["basis"]["eps"]) / D(b["close"]["price"])
            )
            eps = D(a["basis"]["eps"])
            pairs.append(
                dict(
                    candidate=candidate,
                    holding=holding,
                    eps_at_equal_pe=str(round(equal, 3)),
                    candidate_discount_pct=_pct(1 - equal / eps),
                    cheaper_after_25pct_eps_cut=eps * D(".75") > equal,
                    condition="Holding earnings and both prices fixed. No fees in P/E.",
                )
            )
    return pairs


def evaluate(
    inputs: Row,
    folder: Path,
    book: Row,
    years: int = 3,
    hurdle: Decimal = DEFAULT_HURDLE,
    *,
    max_candidates: int = 1,
    all_stocks: bool = False,
) -> Row:
    reports = investigate(
        inputs["context"],
        folder,
        tuple(inputs.get("suggestions", [])),
        max_candidates=max_candidates,
        all_stocks=all_stocks,
    )
    prices = {r["symbol"]: r for r in book["closes"]}
    stamps = {datetime.fromisoformat(r["at"]) for r in book["closes"]}
    if (
        len(stamps) != 1
        or len(prices) != len(book["closes"])
        or not set(book["holdings"]) <= prices.keys()
    ):
        raise ValueError("Need unique same-session closes covering all positions")
    stamp = stamps.pop()
    if stamp.tzinfo is None or any(
        not D(r["price"]).is_finite() or D(r["price"]) <= 0 for r in prices.values()
    ):
        raise ValueError("Invalid close or timestamp")
    fee = D(book["fee"])
    cash = D(book["cash"])
    if not cash.is_finite() or cash < 0 or not fee.is_finite() or fee < 0:
        raise ValueError("Invalid cash or fee")
    if any(type(n) is not int or n <= 0 for n in book["holdings"].values()):
        raise ValueError("Invalid holdings")
    for symbol, row in prices.items():
        if not row["id"].endswith(f":{symbol}:close:{stamp.date()}"):
            raise ValueError("Price evidence does not match symbol or session")
    nav = cash + sum(D(prices[s]["price"]) * n for s, n in book["holdings"].items())
    min_cash = D(str(inputs["context"]["mandate"].get("min_cash_after", "0")))
    if not min_cash.is_finite() or min_cash < 0:
        raise ValueError("Invalid min_cash_after")
    results: Row = {}
    for symbol, report in reports["issuers"].items():
        try:
            if "gap" in report:
                raise ValueError(report["gap"])
            if symbol not in prices:
                raise ValueError("Missing closing price")
            if (
                not 0
                <= (stamp.date() - date.fromisoformat(report["filed"])).days
                <= 150
            ):
                raise ValueError("Filing outside price comparison window")
            cik = universe_by_symbol()[symbol].cik
            receipt = _receipt(
                folder / f"{symbol}.json",
                f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json",
                False,
            )
            if receipt["sha256"] != report["sha256"]:
                raise ValueError("Issuer snapshot changed")
            payload = json.loads(receipt["raw"], parse_float=D)
            basis = earnings(report, payload, allow_interim_proxy=True)
            div = dividends(report, payload)
            quality = _quality(payload, basis)
            if "gap" in quality:
                report["case"]["unresolved"].append(quality["gap"])
            elif D(quality["nonoperating_usd"]) > 0:
                report["case"]["unresolved"].append(
                    "Check recurring versus one-time nonoperating income."
                )
            price = D(prices[symbol]["price"])
            annual_dps = D(div["annual_dps"])
            model = scenarios(price, D(basis["eps"]), fee, years, hurdle, annual_dps)
            shares = book["holdings"].get(symbol, 0)
            remaining = cash - price - fee
            affordable = remaining >= min_cash
            results[symbol] = dict(
                shares=shares,
                close=prices[symbol],
                basis=basis,
                dividend=dict(
                    annual_dps=div["annual_dps"],
                    dividend_yield_pct=_pct(annual_dps / price),
                    horizon_dividends=str(annual_dps * years),
                    tag=div["tag"],
                    basis_kind=div["basis_kind"],
                    components=div["components"],
                ),
                earnings_quality=quality,
                model=model,
                cash_after_one_share=str(remaining) if affordable else None,
                weight_after_one_share_pct=_pct(price * (shares + 1) / (nav - fee))
                if affordable
                else None,
                judgment=assess(report, model),
                filing=report["filing"],
                received=report["received_at"],
            )
        except (ValueError, KeyError) as exc:
            results[symbol] = {"gap": str(exc)}
    return dict(
        as_of=stamp.isoformat(),
        book_head=book["head"],
        nav=str(nav),
        cash=str(cash),
        fee=str(fee),
        years=years,
        hurdle_pct=_pct(hurdle),
        selection_as_of=reports["selection_as_of"],
        results=results,
        comparisons=relative(results),
        limits=(
            "Illustrative one-share scenarios. Idle cash earns zero. "
            "Includes flat trailing annual DPS with no dividend growth or "
            "reinvestment. No taxes, spreads or execution approval. "
            "Research received after pricing is retrospective."
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("review", type=Path)
    parser.add_argument("receipts", type=Path)
    parser.add_argument("book", type=Path)
    parser.add_argument("--years", type=int, default=3)
    parser.add_argument("--hurdle", type=D, default=D(".10"))
    parser.add_argument("--top-candidates", type=int, default=1)
    parser.add_argument("--all-stocks", action="store_true")
    args = parser.parse_args()
    print(
        json.dumps(
            evaluate(
                json.loads(args.review.read_text()),
                args.receipts,
                json.loads(args.book.read_text()),
                args.years,
                args.hurdle,
                max_candidates=args.top_candidates,
                all_stocks=args.all_stocks,
            ),
            default=str,
            indent=2,
        )
    )
