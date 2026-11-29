# Post-hoc identity sensitivity — no model calls

This diagnostic applies the fixed protocol in every 2021–2024 year except that LIN is excluded from the momentum ranking cohort in every year because the retained bars do not establish security identity across its March 2023 exchange. This choice was made after the original results were seen, so it is a post-hoc sensitivity, not a preregistered test or evidence of an investment edge. The controls, calendar, accounting and assumptions are otherwise identical. No 2025 return path was inspected.

The [SEC successor filing](https://www.sec.gov/Archives/edgar/data/1707925/000119312523055949/d459315d8k12b.htm) reports a one-for-one exchange on March 1, 2023 and expected successor trading under LIN beginning March 2. The retained action response identifies predecessor CUSIP `G5494J103` and successor `G54950103`, with a blank successor symbol. Its two LIN dividend records for March 13 name those respective CUSIPs and the same rate; this does not establish whether they represent one or two entitlements. The bar rows have a ticker but no security identifier. The filing supports the exchange terms, not how this particular feed mapped every historical bar or dividend.

The original 13-name run is retained separately as `momentum-original-corrected.json`; its 2023 LIN dividends are ambiguous. For a holding with multiple same-symbol same-ex-date dividend records, the engine credits none and flags the book indeterminate. This is an explicit missing-value treatment, not a claim that the entitlement was zero. The 2023 prior report credited both and must not be used. The retained QQQ action response also contains two same-date records in September 2022; the 2022 momentum book did not hold QQQ on that ex-date. Neither pair was automatically deduplicated.

All books start with $10,000 each year. SPY IEX dates define the observed interval: 2021-01-04–2021-12-31 (252 observations), 2022-01-03–2022-12-30 (251), 2023-01-03–2023-12-29 (250), and 2024-01-02–2024-12-31 (252). This is not independent proof of an official exchange calendar or comprehensive venue coverage. All symbols start 2020-07-27; 2021 momentum lacks signal warm-up and is indeterminate. Seven symbols lack bars on 2021-10-25 and 2022-03-08; missing held closes use the last close and missing opens skip rebalancing. IEX opens are not market-wide auction fills. Assumptions and remaining action, rights, survivorship, retrospective-adjustment, cash, terminal-cost and JNJ exchange limitations remain in [the original protocol](protocol.md) and [historical report](results.md). No action-feed completeness or rights to redistribute the market data have been verified.

For each retained symbol, raw and split-adjusted files contain the same dates and report no next page. Every returned in-cohort action with a 2021–2024 ex-date or effective date falls on an observed SPY date. These checks do not prove that unreturned sessions or actions do not exist.

Each row includes the assumed $1 fee per fill and slippage at the stated basis points per side; cost is the sum in dollars, not a market quote. Exposure is the average fraction of closing equity held in securities; drawdown includes initial equity; turnover is gross traded notional divided by initial equity. Fractional rounding occurs only in this table.

| Year | Book | bps/side | Return | Exposure | Max drawdown | Turnover | Fees + slippage | Fills | Indeterminate |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 2021 | cash | 0 | 0.00% | 0.00% | 0.00% | 0.000x | $0.00 | 0 | no |
| 2021 | cash | 10 | 0.00% | 0.00% | 0.00% | 0.000x | $0.00 | 0 | no |
| 2021 | cash | 25 | 0.00% | 0.00% | 0.00% | 0.000x | $0.00 | 0 | no |
| 2021 | limited_spy | 0 | 6.31% | 24.77% | -1.33% | 0.225x | $1.00 | 1 | no |
| 2021 | limited_spy | 10 | 6.29% | 24.77% | -1.33% | 0.225x | $3.25 | 1 | no |
| 2021 | limited_spy | 25 | 6.25% | 24.78% | -1.33% | 0.225x | $6.63 | 1 | no |
| 2021 | unrestricted_spy | 0 | 27.37% | 97.38% | -5.01% | 0.976x | $1.00 | 1 | no |
| 2021 | unrestricted_spy | 10 | 27.28% | 97.46% | -5.01% | 0.976x | $10.76 | 1 | no |
| 2021 | unrestricted_spy | 25 | 27.13% | 97.59% | -5.02% | 0.976x | $25.39 | 1 | no |
| 2021 | basket | 0 | 22.97% | 75.83% | -5.73% | 0.741x | $4.00 | 4 | no |
| 2021 | basket | 10 | 22.90% | 75.88% | -5.74% | 0.741x | $11.41 | 4 | no |
| 2021 | basket | 25 | 22.78% | 75.96% | -5.74% | 0.741x | $22.53 | 4 | no |
| 2021 | momentum | 0 | 3.91% | 32.86% | -5.87% | 1.260x | $12.00 | 12 | yes |
| 2021 | momentum | 10 | 3.79% | 32.89% | -5.88% | 1.260x | $24.60 | 12 | yes |
| 2021 | momentum | 25 | 3.74% | 32.50% | -5.88% | 1.359x | $47.96 | 14 | yes |
| 2022 | cash | 0 | 0.00% | 0.00% | 0.00% | 0.000x | $0.00 | 0 | no |
| 2022 | cash | 10 | 0.00% | 0.00% | 0.00% | 0.000x | $0.00 | 0 | no |
| 2022 | cash | 25 | 0.00% | 0.00% | 0.00% | 0.000x | $0.00 | 0 | no |
| 2022 | limited_spy | 0 | -4.39% | 21.12% | -5.83% | 0.238x | $1.00 | 1 | no |
| 2022 | limited_spy | 10 | -4.41% | 21.12% | -5.83% | 0.238x | $3.38 | 1 | no |
| 2022 | limited_spy | 25 | -4.45% | 21.13% | -5.83% | 0.238x | $6.95 | 1 | no |
| 2022 | unrestricted_spy | 0 | -17.52% | 93.95% | -23.27% | 0.953x | $1.00 | 1 | no |
| 2022 | unrestricted_spy | 10 | -17.61% | 94.06% | -23.30% | 0.953x | $10.53 | 1 | no |
| 2022 | unrestricted_spy | 25 | -17.75% | 94.21% | -23.33% | 0.953x | $24.82 | 1 | no |
| 2022 | basket | 0 | -12.17% | 71.40% | -15.26% | 0.741x | $4.00 | 4 | no |
| 2022 | basket | 10 | -12.25% | 71.46% | -15.27% | 0.741x | $11.41 | 4 | no |
| 2022 | basket | 25 | -12.36% | 71.54% | -15.29% | 0.741x | $22.53 | 4 | no |
| 2022 | momentum | 0 | -0.53% | 76.05% | -14.37% | 2.260x | $33.00 | 33 | no |
| 2022 | momentum | 10 | -0.73% | 76.05% | -14.43% | 2.232x | $54.32 | 32 | no |
| 2022 | momentum | 25 | -0.96% | 75.89% | -14.53% | 2.216x | $87.40 | 32 | no |
| 2023 | cash | 0 | 0.00% | 0.00% | 0.00% | 0.000x | $0.00 | 0 | no |
| 2023 | cash | 10 | 0.00% | 0.00% | 0.00% | 0.000x | $0.00 | 0 | no |
| 2023 | cash | 25 | 0.00% | 0.00% | 0.00% | 0.000x | $0.00 | 0 | no |
| 2023 | limited_spy | 0 | 5.85% | 24.95% | -2.61% | 0.231x | $1.00 | 1 | no |
| 2023 | limited_spy | 10 | 5.83% | 24.95% | -2.61% | 0.231x | $3.31 | 1 | no |
| 2023 | limited_spy | 25 | 5.79% | 24.96% | -2.61% | 0.231x | $6.76 | 1 | no |
| 2023 | unrestricted_spy | 0 | 25.38% | 99.35% | -9.86% | 0.999x | $1.00 | 1 | no |
| 2023 | unrestricted_spy | 10 | 24.31% | 95.99% | -9.55% | 0.961x | $10.61 | 1 | no |
| 2023 | unrestricted_spy | 25 | 24.17% | 96.12% | -9.56% | 0.961x | $25.02 | 1 | no |
| 2023 | basket | 0 | 23.60% | 79.61% | -8.50% | 0.776x | $4.00 | 4 | no |
| 2023 | basket | 10 | 23.52% | 79.67% | -8.51% | 0.776x | $11.76 | 4 | no |
| 2023 | basket | 25 | 23.40% | 79.75% | -8.52% | 0.776x | $23.39 | 4 | no |
| 2023 | momentum | 0 | 2.82% | 75.51% | -11.33% | 3.672x | $36.00 | 36 | no |
| 2023 | momentum | 10 | 2.30% | 75.58% | -11.57% | 3.642x | $71.42 | 35 | no |
| 2023 | momentum | 25 | 1.58% | 75.52% | -11.88% | 3.566x | $122.16 | 33 | no |
| 2024 | cash | 0 | 0.00% | 0.00% | 0.00% | 0.000x | $0.00 | 0 | no |
| 2024 | cash | 10 | 0.00% | 0.00% | 0.00% | 0.000x | $0.00 | 0 | no |
| 2024 | cash | 25 | 0.00% | 0.00% | 0.00% | 0.000x | $0.00 | 0 | no |
| 2024 | limited_spy | 0 | 6.04% | 26.11% | -2.26% | 0.236x | $1.00 | 1 | no |
| 2024 | limited_spy | 10 | 6.02% | 26.11% | -2.26% | 0.236x | $3.36 | 1 | no |
| 2024 | limited_spy | 25 | 5.98% | 26.12% | -2.26% | 0.236x | $6.90 | 1 | no |
| 2024 | unrestricted_spy | 0 | 25.40% | 98.79% | -8.29% | 0.992x | $1.00 | 1 | no |
| 2024 | unrestricted_spy | 10 | 25.30% | 98.87% | -8.30% | 0.992x | $10.92 | 1 | no |
| 2024 | unrestricted_spy | 25 | 25.15% | 99.00% | -8.31% | 0.992x | $25.79 | 1 | no |
| 2024 | basket | 0 | 12.89% | 76.36% | -5.63% | 0.751x | $4.00 | 4 | no |
| 2024 | basket | 10 | 12.81% | 76.42% | -5.63% | 0.751x | $11.51 | 4 | no |
| 2024 | basket | 25 | 12.70% | 76.50% | -5.64% | 0.751x | $22.78 | 4 | no |
| 2024 | momentum | 0 | 15.53% | 74.92% | -9.37% | 2.184x | $20.00 | 20 | no |
| 2024 | momentum | 10 | 15.31% | 75.03% | -9.38% | 2.184x | $41.84 | 20 | no |
| 2024 | momentum | 25 | 15.26% | 74.70% | -9.38% | 2.266x | $78.64 | 22 | no |

The indeterminate field only reflects detected conditions, not a guarantee of complete source coverage or correct security mapping. See the retained JSON for every input hash, full precision, fills and warnings. The input records were retrieved on 2026-11-29 UTC, using IEX raw and split-adjusted bars and a corporate-action query by processing date through 2024 plus a separate early-2025 payment query. `next_page_token` was null for the retained responses; that does not establish completeness, identity continuity, publication rights or point-in-time availability.

Sensitivity JSON SHA-256: `e76967b04999b6a9d4848cb16747b54cab83eec6c30bf07ca4473961e958ac6d`.

Reproduce using the private retained input directory (not included in the public repository):

```sh
uv run pytest -q evaluation/momentum-control/test_simulation.py
uv run python evaluation/momentum-control/simulation.py --inputs ../momentum-inputs --exclude-lin --output ../momentum-exclude-lin.json
uv run python evaluation/momentum-control/simulation.py --inputs ../momentum-inputs --output ../momentum-original-corrected.json
```

Independent financial review and exact-head hosted CI remain outstanding.
