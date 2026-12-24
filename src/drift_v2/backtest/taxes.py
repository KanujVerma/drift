"""Exact FIFO tax-lot ledger with 30-day wash-sale rule, dividend taxes, and carryforwards."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

import pandas as pd

NIIT_RATE = 0.038
ORDINARY_LOSS_OFFSET_CAP = 3000.0


class AssetTaxClass(StrEnum):
    """US federal tax treatment classification per ticker."""

    EQUITY_ETF = "equity_etf"
    COLLECTIBLE = "collectible"
    CASH_PROXY = "cash_proxy"


DEFAULT_TAX_CLASSES: dict[str, AssetTaxClass] = {
    "GLD": AssetTaxClass.COLLECTIBLE,
    "GLDM": AssetTaxClass.COLLECTIBLE,
    "SGOV": AssetTaxClass.CASH_PROXY,
    "BIL": AssetTaxClass.CASH_PROXY,
}


def get_asset_tax_class(ticker: str) -> AssetTaxClass:
    """Return tax class for a ticker (defaults to equity/crypto ETF treatment)."""
    return DEFAULT_TAX_CLASSES.get(ticker.upper(), AssetTaxClass.EQUITY_ETF)


@dataclass(frozen=True)
class TaxRates:
    """Federal marginal tax rates with optional +3.8% NIIT surcharge."""

    stcg: float = 0.35
    ltcg_equity: float = 0.15
    ltcg_collectible: float = 0.28
    ordinary_dividend: float = 0.35
    qualified_dividend: float = 0.15
    include_niit: bool = False

    def effective(self, base_rate: float) -> float:
        return base_rate + (NIIT_RATE if self.include_niit else 0.0)


@dataclass
class TaxLot:
    """Single FIFO lot for a ticker."""

    lot_id: int
    ticker: str
    shares: float
    cost_basis_per_share: float
    acquisition_date: pd.Timestamp
    holding_period_start: pd.Timestamp
    unsettled_until: pd.Timestamp | None = None
    wash_replacement_used_shares: float = 0.0

    @property
    def available_for_wash_match(self) -> float:
        return max(0.0, self.shares - self.wash_replacement_used_shares)


@dataclass
class PendingLoss:
    """Realized loss waiting up to +30 calendar days for a replacement purchase."""

    ticker: str
    sale_date: pd.Timestamp
    loss_per_share: float
    remaining_shares: float
    orig_holding_days: int
    tax_year: int
    category: str  # "st", "lt15", or "lt28"


@dataclass
class YearTaxBucket:
    """Accumulated realized capital gains/losses and dividends for one calendar year."""

    st_gain: float = 0.0
    lt15_gain: float = 0.0
    lt28_gain: float = 0.0
    ordinary_div: float = 0.0
    qualified_div: float = 0.0


@dataclass
class YearTaxSummary:
    """Settled annual tax bill and carryforward state."""

    year: int
    tax_due: float
    capital_gains_tax: float
    dividend_tax: float
    net_st: float
    net_lt15: float
    net_lt28: float
    ordinary_div: float
    qualified_div: float
    st_loss_carryforward_end: float
    lt_loss_carryforward_end: float


@dataclass
class SaleTaxEvent:
    """Summary returned when selling a ticker across FIFO lots."""

    shares_sold: float
    proceeds: float
    realized_gain_gross: float
    disallowed_loss_immediate: float
    wash_sales_triggered: int
    gfv_triggered: bool


@dataclass
class TaxLedger:
    """Per-account FIFO lot tracker implementing IRS 30-day wash sales and annual settlement."""

    rates: TaxRates = field(default_factory=TaxRates)
    ordinary_loss_offset_cap: float = ORDINARY_LOSS_OFFSET_CAP
    lot_selection: Literal["fifo", "tax_optimal"] = "fifo"
    lots: dict[str, list[TaxLot]] = field(default_factory=dict)
    pending_losses: list[PendingLoss] = field(default_factory=list)
    year_buckets: dict[int, YearTaxBucket] = field(default_factory=dict)
    settled_years: dict[int, YearTaxSummary] = field(default_factory=dict)
    st_loss_cf: float = 0.0
    lt_loss_cf: float = 0.0
    total_taxes_paid: float = 0.0
    wash_sales_count: int = 0
    total_disallowed_loss: float = 0.0
    _next_lot_id: int = 1

    def _bucket(self, year: int) -> YearTaxBucket:
        bucket = self.year_buckets.get(year)
        if bucket is None:
            bucket = YearTaxBucket()
            self.year_buckets[year] = bucket
        return bucket

    def _add_gain_loss(self, tax_year: int, category: str, amount: float) -> None:
        # If a cross-year Dec->Jan wash sale disallows a loss from an already-settled year,
        # carry the add-back into the next unsettled year cleanly.
        target_year = tax_year
        while target_year in self.settled_years:
            target_year += 1
        bucket = self._bucket(target_year)
        if category == "st":
            bucket.st_gain += amount
        elif category == "lt28":
            bucket.lt28_gain += amount
        else:
            bucket.lt15_gain += amount

    def _expire_pending_losses(self, current_date: pd.Timestamp) -> None:
        cutoff = current_date - pd.Timedelta(days=30)
        self.pending_losses = [
            pl
            for pl in self.pending_losses
            if pl.sale_date >= cutoff and pl.remaining_shares > 1e-12
        ]

    def total_shares(self, ticker: str) -> float:
        return sum(lot.shares for lot in self.lots.get(ticker, ()))

    def apply_split(self, ticker: str, split_ratio: float) -> None:
        """Adjust open FIFO lot share counts and cost basis for a stock split/reverse split."""
        if split_ratio <= 0.0 or abs(split_ratio - 1.0) < 1e-12:
            return
        for lot in self.lots.get(ticker, ()):
            lot.shares *= split_ratio
            lot.cost_basis_per_share /= split_ratio
            lot.wash_replacement_used_shares *= split_ratio
        for pl in self.pending_losses:
            if pl.ticker == ticker:
                pl.remaining_shares *= split_ratio
                pl.loss_per_share /= split_ratio

    def record_dividend(self, ticker: str, amount: float, pay_date: pd.Timestamp) -> None:
        """Record cash dividend received on pay/ex date for year-end taxation."""
        if amount <= 0.0:
            return
        bucket = self._bucket(int(pay_date.year))
        tclass = get_asset_tax_class(ticker)
        if tclass in (AssetTaxClass.CASH_PROXY, AssetTaxClass.COLLECTIBLE):
            bucket.ordinary_div += amount
        else:
            bucket.qualified_div += amount

    def record_buy(
        self,
        ticker: str,
        shares: float,
        price_per_share: float,
        buy_date: pd.Timestamp,
        unsettled_until: pd.Timestamp | None = None,
    ) -> list[TaxLot]:
        """Record a new purchase lot and match any pending wash-sale losses within +30d."""
        if shares <= 1e-12:
            return []
        buy_ts = pd.Timestamp(buy_date).normalize()
        self._expire_pending_losses(buy_ts)

        created_lots: list[TaxLot] = []
        remaining_buy = float(shares)

        # Match pending loss sales from [buy_date - 30d, buy_date] chronologically.
        eligible_pending = [
            pl
            for pl in self.pending_losses
            if pl.ticker == ticker
            and 0 <= (buy_ts - pl.sale_date).days <= 30
            and pl.remaining_shares > 1e-12
        ]
        for pl in eligible_pending:
            if remaining_buy <= 1e-12:
                break
            matched = min(remaining_buy, pl.remaining_shares)
            disallowed = matched * pl.loss_per_share
            # Reverse previously booked provisional loss from the sale's tax year.
            self._add_gain_loss(pl.tax_year, pl.category, +disallowed)
            self.total_disallowed_loss += disallowed
            self.wash_sales_count += 1

            tacked_start = buy_ts - pd.Timedelta(days=max(0, pl.orig_holding_days))
            rep_lot = TaxLot(
                lot_id=self._next_lot_id,
                ticker=ticker,
                shares=matched,
                cost_basis_per_share=price_per_share + pl.loss_per_share,
                acquisition_date=buy_ts,
                holding_period_start=tacked_start,
                unsettled_until=unsettled_until,
                wash_replacement_used_shares=matched,
            )
            self._next_lot_id += 1
            created_lots.append(rep_lot)

            pl.remaining_shares -= matched
            remaining_buy -= matched

        if remaining_buy > 1e-12:
            plain_lot = TaxLot(
                lot_id=self._next_lot_id,
                ticker=ticker,
                shares=remaining_buy,
                cost_basis_per_share=price_per_share,
                acquisition_date=buy_ts,
                holding_period_start=buy_ts,
                unsettled_until=unsettled_until,
            )
            self._next_lot_id += 1
            created_lots.append(plain_lot)

        self.lots.setdefault(ticker, []).extend(created_lots)
        # Keep FIFO order by (acquisition_date, lot_id) so lookback replacements preserve order.
        self.lots[ticker].sort(key=lambda x: (x.acquisition_date, x.lot_id))
        return created_lots

    def _match_lookback_wash_sale(
        self,
        ticker: str,
        sale_date: pd.Timestamp,
        sold_lot_id: int,
        loss_shares: float,
        loss_per_share: float,
        orig_holding_days: int,
    ) -> tuple[float, int]:
        """Match a loss sale against open lots acquired in [sale_date - 30d, sale_date]."""
        open_lots = self.lots.get(ticker, [])
        matched_total = 0.0
        triggers = 0
        remaining = loss_shares
        new_splits: list[TaxLot] = []

        for candidate in open_lots:
            if remaining <= 1e-12:
                break
            if candidate.lot_id == sold_lot_id:
                continue
            if candidate.shares <= 1e-12:
                continue
            day_diff = (sale_date - candidate.acquisition_date).days
            if day_diff < 0 or day_diff > 30:
                continue
            avail = candidate.available_for_wash_match
            if avail <= 1e-12:
                continue

            m = min(remaining, avail)
            if m < candidate.shares - 1e-12:
                # Split candidate lot so only the matched replacement shares get bumped basis.
                candidate.shares -= m
                rep_lot = TaxLot(
                    lot_id=self._next_lot_id,
                    ticker=ticker,
                    shares=m,
                    cost_basis_per_share=candidate.cost_basis_per_share + loss_per_share,
                    acquisition_date=candidate.acquisition_date,
                    holding_period_start=candidate.acquisition_date
                    - pd.Timedelta(days=max(0, orig_holding_days)),
                    unsettled_until=candidate.unsettled_until,
                    wash_replacement_used_shares=m,
                )
                self._next_lot_id += 1
                new_splits.append(rep_lot)
            else:
                candidate.cost_basis_per_share += loss_per_share
                candidate.holding_period_start = candidate.acquisition_date - pd.Timedelta(
                    days=max(0, orig_holding_days)
                )
                candidate.wash_replacement_used_shares = candidate.shares

            matched_total += m
            remaining -= m
            triggers += 1

        if new_splits:
            open_lots.extend(new_splits)
            open_lots.sort(key=lambda x: (x.acquisition_date, x.lot_id))

        return matched_total, triggers

    def _order_lots_for_sale(
        self,
        open_lots: list[TaxLot],
        price_per_share: float,
        sale_ts: pd.Timestamp,
    ) -> list[TaxLot]:
        """Return lots ordered by configured relief method (FIFO or tax-optimal SpecID).

        ``tax_optimal`` relief priority:
        0. ST loss lots (<=365d, loss), largest loss/share (highest basis) first
        1. LT loss lots (>365d, loss), largest loss/share (highest basis) first
        2. LT gain lots (>365d, gain/flat), highest cost basis first
        3. ST gain lots (<=365d, gain/flat), highest cost basis first
        """
        if self.lot_selection != "tax_optimal":
            return list(open_lots)

        def _rank_key(lot: TaxLot) -> tuple[int, float, pd.Timestamp, int]:
            holding_days = max(0, (sale_ts - lot.holding_period_start).days)
            is_lt = holding_days > 365
            is_loss = price_per_share < lot.cost_basis_per_share - 1e-12
            if is_loss and not is_lt:
                bucket = 0
            elif is_loss and is_lt:
                bucket = 1
            elif (not is_loss) and is_lt:
                bucket = 2
            else:
                bucket = 3
            return (bucket, -lot.cost_basis_per_share, lot.acquisition_date, lot.lot_id)

        return sorted(open_lots, key=_rank_key)

    def record_sell(
        self,
        ticker: str,
        shares: float,
        price_per_share: float,
        sale_date: pd.Timestamp,
        force_tax_year: int | None = None,
    ) -> SaleTaxEvent:
        """Sell shares using FIFO or tax-optimal SpecID with 30-day wash-sale tracking."""
        sale_ts = pd.Timestamp(sale_date).normalize()
        self._expire_pending_losses(sale_ts)

        open_lots = self.lots.get(ticker, [])
        if not open_lots or shares <= 1e-12:
            return SaleTaxEvent(0.0, 0.0, 0.0, 0.0, 0, False)

        remaining = float(shares)
        sold_total = 0.0
        gross_gain_total = 0.0
        disallowed_immediate = 0.0
        wash_triggers = 0
        gfv_hit = False
        tax_year = force_tax_year if force_tax_year is not None else int(sale_ts.year)
        tclass = get_asset_tax_class(ticker)

        # Order lots per configured selection method before popping shares.
        ordered_lots = self._order_lots_for_sale(open_lots, price_per_share, sale_ts)
        consumed: list[tuple[TaxLot, float]] = []
        survivors: list[TaxLot] = []
        for lot in ordered_lots:
            if remaining <= 1e-12:
                survivors.append(lot)
                continue
            take = min(remaining, lot.shares)
            consumed.append((lot, take))
            remaining -= take
            if lot.shares - take > 1e-12:
                # Preserve remaining slice of partially sold lot.
                rem_shares = lot.shares - take
                survivors.append(
                    TaxLot(
                        lot_id=lot.lot_id,
                        ticker=lot.ticker,
                        shares=rem_shares,
                        cost_basis_per_share=lot.cost_basis_per_share,
                        acquisition_date=lot.acquisition_date,
                        holding_period_start=lot.holding_period_start,
                        unsettled_until=lot.unsettled_until,
                        wash_replacement_used_shares=min(
                            lot.wash_replacement_used_shares, rem_shares
                        ),
                    )
                )
        survivors.sort(key=lambda x: (x.acquisition_date, x.lot_id))
        self.lots[ticker] = survivors

        for lot, take in consumed:
            if lot.unsettled_until is not None and sale_ts < lot.unsettled_until:
                gfv_hit = True
            sold_total += take
            holding_days = max(0, (sale_ts - lot.holding_period_start).days)
            is_lt = holding_days > 365
            if not is_lt:
                category = "st"
            elif tclass == AssetTaxClass.COLLECTIBLE:
                category = "lt28"
            else:
                category = "lt15"

            gain_per_share = price_per_share - lot.cost_basis_per_share
            gain_total = gain_per_share * take
            gross_gain_total += gain_total

            if gain_per_share >= 0.0:
                self._add_gain_loss(tax_year, category, gain_total)
                continue

            loss_per_share = -gain_per_share
            matched_back, triggers = self._match_lookback_wash_sale(
                ticker=ticker,
                sale_date=sale_ts,
                sold_lot_id=lot.lot_id,
                loss_shares=take,
                loss_per_share=loss_per_share,
                orig_holding_days=holding_days,
            )
            if triggers > 0:
                disallowed_amt = matched_back * loss_per_share
                disallowed_immediate += disallowed_amt
                self.total_disallowed_loss += disallowed_amt
                self.wash_sales_count += triggers
                wash_triggers += triggers

            unmatched_shares = max(0.0, take - matched_back)
            if unmatched_shares > 1e-12:
                # Book provisional loss; reverse if a replacement buy occurs within +30d.
                self._add_gain_loss(tax_year, category, -(unmatched_shares * loss_per_share))
                self.pending_losses.append(
                    PendingLoss(
                        ticker=ticker,
                        sale_date=sale_ts,
                        loss_per_share=loss_per_share,
                        remaining_shares=unmatched_shares,
                        orig_holding_days=holding_days,
                        tax_year=tax_year,
                        category=category,
                    )
                )

        return SaleTaxEvent(
            shares_sold=sold_total,
            proceeds=sold_total * price_per_share,
            realized_gain_gross=gross_gain_total,
            disallowed_loss_immediate=disallowed_immediate,
            wash_sales_triggered=wash_triggers,
            gfv_triggered=gfv_hit,
        )

    def settle_year(self, year: int) -> YearTaxSummary:
        """Compute and finalize IRS net capital-gain + dividend tax owed for calendar year."""
        if year in self.settled_years:
            return self.settled_years[year]

        bucket = self.year_buckets.get(year, YearTaxBucket())

        net_st = bucket.st_gain - self.st_loss_cf
        net_lt15 = bucket.lt15_gain
        net_lt28 = bucket.lt28_gain

        # Apply LT carryforward against highest-rate LT gains (collectibles 28%) first.
        lt_cf = self.lt_loss_cf
        if lt_cf > 0.0:
            if net_lt28 > 0.0:
                use = min(net_lt28, lt_cf)
                net_lt28 -= use
                lt_cf -= use
            if lt_cf > 0.0 and net_lt15 > 0.0:
                use = min(net_lt15, lt_cf)
                net_lt15 -= use
                lt_cf -= use
            if lt_cf > 0.0:
                net_lt15 -= lt_cf

        # Cross-bucket netting within LT first.
        if net_lt28 < 0.0 and net_lt15 > 0.0:
            off = min(-net_lt28, net_lt15)
            net_lt28 += off
            net_lt15 -= off
        if net_lt15 < 0.0 and net_lt28 > 0.0:
            off = min(-net_lt15, net_lt28)
            net_lt15 += off
            net_lt28 -= off

        # Net ST loss offsets LT28 then LT15.
        if net_st < 0.0:
            if net_lt28 > 0.0:
                off = min(-net_st, net_lt28)
                net_st += off
                net_lt28 -= off
            if net_st < 0.0 and net_lt15 > 0.0:
                off = min(-net_st, net_lt15)
                net_st += off
                net_lt15 -= off

        # Net LT loss offsets ST.
        total_lt_loss = min(0.0, net_lt28) + min(0.0, net_lt15)
        if total_lt_loss < 0.0 and net_st > 0.0:
            off = min(-total_lt_loss, net_st)
            net_st -= off
            rem = off
            if net_lt28 < 0.0:
                u28 = min(-net_lt28, rem)
                net_lt28 += u28
                rem -= u28
            if rem > 0.0 and net_lt15 < 0.0:
                u15 = min(-net_lt15, rem)
                net_lt15 += u15

        # Remaining net capital loss offsets ordinary dividends up to annual cap ($3,000).
        taxable_ord_div = bucket.ordinary_div
        cap_rem = self.ordinary_loss_offset_cap
        if cap_rem > 0.0 and taxable_ord_div > 0.0:
            if net_st < 0.0:
                off = min(-net_st, taxable_ord_div, cap_rem)
                net_st += off
                taxable_ord_div -= off
                cap_rem -= off
            if cap_rem > 0.0 and taxable_ord_div > 0.0 and net_lt28 < 0.0:
                off = min(-net_lt28, taxable_ord_div, cap_rem)
                net_lt28 += off
                taxable_ord_div -= off
                cap_rem -= off
            if cap_rem > 0.0 and taxable_ord_div > 0.0 and net_lt15 < 0.0:
                off = min(-net_lt15, taxable_ord_div, cap_rem)
                net_lt15 += off
                taxable_ord_div -= off

        new_st_cf = max(0.0, -net_st)
        new_lt_cf = max(0.0, -net_lt28) + max(0.0, -net_lt15)

        cap_tax = (
            max(0.0, net_st) * self.rates.effective(self.rates.stcg)
            + max(0.0, net_lt15) * self.rates.effective(self.rates.ltcg_equity)
            + max(0.0, net_lt28) * self.rates.effective(self.rates.ltcg_collectible)
        )
        div_tax = max(0.0, taxable_ord_div) * self.rates.effective(
            self.rates.ordinary_dividend
        ) + max(0.0, bucket.qualified_div) * self.rates.effective(self.rates.qualified_dividend)
        total_tax = cap_tax + div_tax

        self.st_loss_cf = new_st_cf
        self.lt_loss_cf = new_lt_cf
        self.total_taxes_paid += total_tax

        summary = YearTaxSummary(
            year=year,
            tax_due=total_tax,
            capital_gains_tax=cap_tax,
            dividend_tax=div_tax,
            net_st=net_st,
            net_lt15=net_lt15,
            net_lt28=net_lt28,
            ordinary_div=bucket.ordinary_div,
            qualified_div=bucket.qualified_div,
            st_loss_carryforward_end=new_st_cf,
            lt_loss_carryforward_end=new_lt_cf,
        )
        self.settled_years[year] = summary
        return summary
