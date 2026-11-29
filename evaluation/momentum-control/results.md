# Exploratory monthly momentum controls

**Historical, superseded output:** the table below double-counted ambiguous LIN dividend records in the 2023 momentum book. Do not use it as a corrected result. See the [identity sensitivity](identity-sensitivity.md) and the separately retained corrected diagnostic.

The fixed [protocol](protocol.md) was committed at `b3e5f49c` before the
return paths were retrieved. Its SHA-256 is
`e5a6a9b9c099eab80c9ee93f1232a13ecbddc214d16beae0f7b82fe4ff2a0fe5`.
These results are retrospective development evidence, not proof of an edge.
2025 returns remain reserved. Data for 2024 ex-date dividends paid in early
2025 were requested separately; no 2025 price paths were used.

| Calendar year | Book | Net return, 0 / 10 / 25 bps per side | Mean exposure at 10 bps | Max drawdown at 10 bps | Turnover at 10 bps |
| --- | --- | --- | --- | --- | --- |
| 2021 | Cash | 0.00% / 0.00% / 0.00% | 0.0% | 0.00% | 0.00x |
| 2021 | Capped SPY | 6.31% / 6.29% / 6.25% | 24.8% | -1.33% | 0.23x |
| 2021 | Unrestricted SPY | 27.37% / 27.28% / 27.13% | 97.5% | -5.01% | 0.98x |
| 2021 | Passive basket | 22.97% / 22.90% / 22.78% | 75.9% | -5.74% | 0.74x |
| 2021 | Momentum, incomplete warm-up and indeterminate | 3.91% / 3.79% / 3.74% | 32.9% | -5.88% | 1.26x |
| 2022 | Cash | 0.00% / 0.00% / 0.00% | 0.0% | 0.00% | 0.00x |
| 2022 | Capped SPY | -4.39% / -4.41% / -4.45% | 21.1% | -5.83% | 0.24x |
| 2022 | Unrestricted SPY | -17.52% / -17.61% / -17.75% | 94.1% | -23.30% | 0.95x |
| 2022 | Passive basket | -12.17% / -12.25% / -12.36% | 71.5% | -15.27% | 0.74x |
| 2022 | Momentum | 1.95% / 1.65% / 1.32% | 76.1% | -11.13% | 3.45x |
| 2023 | Cash | 0.00% / 0.00% / 0.00% | 0.0% | 0.00% | 0.00x |
| 2023 | Capped SPY | 5.85% / 5.83% / 5.79% | 25.0% | -2.61% | 0.23x |
| 2023 | Unrestricted SPY | 25.38% / 24.31% / 24.17% | 96.0% | -9.55% | 0.96x |
| 2023 | Passive basket | 23.60% / 23.52% / 23.40% | 79.7% | -8.51% | 0.78x |
| 2023 | Momentum, indeterminate | 7.70% / 7.23% / 6.53% | 76.4% | -8.00% | 3.38x |
| 2024 | Cash | 0.00% / 0.00% / 0.00% | 0.0% | 0.00% | 0.00x |
| 2024 | Capped SPY | 6.04% / 6.02% / 5.98% | 26.1% | -2.26% | 0.24x |
| 2024 | Unrestricted SPY | 25.40% / 25.30% / 25.15% | 98.9% | -8.30% | 0.99x |
| 2024 | Passive basket | 12.89% / 12.81% / 12.70% | 76.4% | -5.63% | 0.75x |
| 2024 | Momentum, indeterminate | 15.53% / 15.31% / 15.26% | 75.0% | -9.38% | 2.18x |

The 2021, 2023 and 2024 momentum figures are diagnostics, not accepted
performance. The 2021 strategy skipped rebalances during missing warm-up.
The Alpaca action record identifies a March 2023 LIN reorganization without a
successor ticker. An [SEC filing](https://www.sec.gov/Archives/edgar/data/1707925/000119312523055949/d459315d8k12b.htm)
and [Linde's announcement](https://www.linde.com/news-and-media/2023/linde-plc-linde-prepares-for-last-day-of-trading-on-frankfurt-stock-exchange)
describe a one-for-one exchange and continued LIN ticker. The implementation
leaves quantities unchanged, but the historical price feed does not provide
security identifiers sufficient to independently verify its mapping across
that event; both years' momentum signals can span it. Further identity
validation is required. This warning does not prove the displayed figures are
wrong.

## Limits and accounting

Each year starts afresh with $10,000. The 25% cap is enforced at purchase;
price appreciation can raise a holding above it afterward. Basket positions
start at up to 20% each and are not rebalanced. The unrestricted SPY book is
not mandate-compatible. Whole shares, $1 per fill, and the indicated assumed
spread/slippage are applied; none of the figures models taxes, market impact,
or a terminal liquidation fee. Values include declared cash-dividend
receivables from ex-date and credit cash at payment; the engine handles the
observed ordinary forward splits. Action-feed completeness, changes in
source data, other corporate actions, dividend withholding and share identity
are not independently established.
The 2023 basket assumes its JNJ shares were not tendered into the
[Kenvue exchange offer](https://www.sec.gov/Archives/edgar/data/200406/000162828023030298/a425-pressrelease08232023.htm);
it does not model an election to exchange them or any related tax effect.

The IEX daily bars are single-venue observations, not official market-wide
opening-auction fills. Sizing uses the observed next open, so a real order
could not necessarily achieve this fill. Seven symbols have no IEX bar on
2021-10-25 and 2022-03-08; held positions use their last close for those
marks, while a rebalance with a missing open is skipped. The feed starts on
2020-07-27, leaving the first six months of 2021 without enough signal history.
The fixed 13-name universe and 2024 `asof` mapping are retrospective and
carry selection and survivorship bias. Split-adjusted signal prices are also
retrospectively adjusted. The results are subject to those data limitations.
Unrestricted SPY and the low-exposure controls differ materially in exposure.

The first source query omitted payments processed in early 2025; the source
query was supplemented with 2024 ex-date records whose payments were processed
in January–March 2025 before the final artifact was written. The two added
records affected MDY and SPY. The SHA-256 of the current rerun JSON is
`37d79fb5121758d040bf4d43c33da68b25d86f1cebc846e4deed22034deea57d`.
Raw local input hashes and the individual transactions are inside that JSON.
The connected account returned these observations; subscription cost and
redistribution rights were not independently established. No model call,
order, paid subscription, or real-capital transaction was made for this run.

Independent review identified two gaps in the first implementation: partial
missing ranking inputs and mergers with a named acquirer were not always
reported. The rerun records missing endpoint symbols and marks a book
indeterminate when inputs are missing, including when a rebalance is skipped.
It also flags unsupported
corporate actions when the affected security belongs to the cohort, regardless
of whether an acquirer is named. The 2021 warm-up had missing endpoints for
all names and the book stayed in cash; no partial rankings occurred in the
retained 2022–2024 inputs. The only unsupported action affecting a cohort
security in the retained response was the already-flagged LIN event, which
had a blank acquirer symbol. The corrected and earlier outputs have identical
financial fields and transactions; the updated output adds explicit warnings
and marks all three 2021 momentum cost scenarios indeterminate.

Run from this checkout with the locally retained `momentum-inputs` directory:

```sh
uv run pytest -q evaluation/momentum-control/test_simulation.py
uv run python evaluation/momentum-control/simulation.py --inputs ../momentum-inputs --output ../momentum-results.json
```

The comparison is not independently reviewed and no exact-head remote CI has
yet certified it. A matched Sol evaluation requires verified historical text
availability and a separately established no-spend inference route; neither
is demonstrated here.
