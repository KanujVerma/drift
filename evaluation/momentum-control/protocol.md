# Exploratory momentum control protocol

Recorded before this experiment's return paths were retrieved or calculated.
These are retrospective, exploratory comparisons, not evidence of an edge.
Earlier work already inspected portions of 2021–2024 and a four-day 2023
price sample; those periods are development data, not a blind test. Do not
inspect or report the reserved 2025 period as part of this experiment.

## Books and dates

Run independent $10,000 cash-starting calendar-year books for 2021, 2022,
2023 and 2024. Use the following fixed 13-name research cohort: AAPL, MSFT,
AMZN, JPM, JNJ, XOM, CAT, PG, NEE, LIN, SPY, QQQ and MDY. This cohort was
selected retrospectively and is not a point-in-time universe; survivorship,
selection and ticker-identity bias must be disclosed. Data before each year
may only warm up the signal. Do not condition the choice of period on returns.

At each month's final close, rank eligible names by return from the last
available close at or before the calendar date 12 months earlier to the last
available close at or before the calendar date one month earlier. Break ties
alphabetically. Retain existing positions ranking in the top six; fill empty
slots from highest rank. Hold up to four names; target 20% of equity per name
and leave 20% or more in cash where feasible. Execute changes at the next
available session open using whole shares, a $1 fee per fill, a $2,000 cash
floor, and a 25% position limit. Signal calculations must not use future
observations. A missing bar, uncertain action or unsupported security is a
reported gap, not an inferred zero, and results affected by it are qualified.

Compare identical periods with cash, a one-shot SPY hold capped at 25%, an
unrestricted SPY hold, and an equal 20%-per-name passive basket of AAPL, MSFT,
JNJ and SPY. The unrestricted SPY control intentionally does not follow the
25% cap or $2,000 floor. All other books observe them on fills. Use the same
opening and closing valuation times and applicable fees for each book. Keep
cost scenarios separate: $1 per fill plus 0, 10 or 25 basis points per side
of turnover for spread/slippage sensitivity; these are assumptions, not
observed execution costs. No intraday liquidity, taxes or market impact model.

Use source-provided split-adjusted signals only if the adjustment basis is
understood and disclose retrospective adjustments. Use raw prices for fills.
Account for supported splits and cash dividends from source data when their
identities, dates and terms are available; distinguish dividend entitlement
from payment and avoid spending an unpaid receivable. Explicitly flag other
corporate actions, incomplete pagination, missing prices and unresolved
source adjustments. Do not silently compare a price-only portfolio with a
total-return benchmark. Report net return, mean daily exposure, maximum
close-to-close drawdown and traded notional / initial equity; include fill
counts, costs and relevant action gaps. No model calls, trading or broker
orders are part of this control. Preserve inputs and code or a clear
reproduction route and record their hashes and source/receipt limits.
