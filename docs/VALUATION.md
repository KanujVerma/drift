# What would have to be true to invest?

December 25, 2026 | Retrospective simulation research

## Judgment on the next dollar

**Keep cash as the comparison until repeatable earnings are established.** The strongest research lead is Amazon. It requires less growth than Microsoft or P&G under the same exit assumptions, but its advantage over Microsoft disappears after a relatively small adjustment to the earnings base. The shared assumptions make it possible to compare sensitivities. They do not establish which multiples the companies deserve.

The December 24 closing portfolio reconciled to $9,970.45 with $4,541.41 cash. The December 10 research selection supplied PG and the existing holdings. AMZN was added from the December 24 screen. The SEC receipts were collected December 25. These calculations did not inform the original decisions.

### What the price requires

The table assumes one additional share, a $1 fee on each side, three years and a hypothetical 10% annual price return after fees. The last three columns show annual diluted EPS growth required under different exit P/E assumptions.

| Issuer | Dec 24 close | Approx. trailing EPS | P/E | 15x exit | 20x exit | 25x exit |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| AMZN | $274.28 | $12.37 | 22.17x | 25.57% | 14.09% | 5.91% |
| MSFT | $466.79 | $19.15 | 24.38x | 29.49% | 17.65% | 9.21% |
| PG | $176.37 | $6.64 | 26.56x | 33.52% | 21.31% | 12.61% |

At 20x and 10% annual earnings growth, none earns the full 10% annual return hurdle. Amazon and Microsoft still finish ahead of idle cash. P&G falls slightly behind before dividends. Cash earns zero here. This does not establish that cash will outperform.

| Independent one-share scenario | Cash left | Total three-year price return | Return after a 25% initial EPS cut |
| --- | ---: | ---: | ---: |
| AMZN | $4,266.13 | +19.26% | -10.65% |
| MSFT | $4,073.62 | +8.76% | -18.48% |
| PG | $4,364.04 | -0.91% | -25.82% |

### What could change the judgment?

**Amazon versus Microsoft.** At $274.28 Amazon needs $11.252 in sustainable annual EPS to match Microsoft's current reported P/E at $466.79. That leaves room for a 9.04% cut to Amazon's estimated $12.37, assuming unchanged Microsoft earnings. The [Amazon filing](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000040/amzn-20260930.htm) shows $68.171B in net non-operating income alongside $79.389B of operating income in the nine months ended September 30. The former is a pretax aggregate. Subtracting it directly from diluted EPS would be unsound. Reconcile recurring items, taxes, share count and the [convertible financing](https://www.sec.gov/Archives/edgar/data/1018724/000110465926134848/tm2631152d1_8k.htm) before using that discount. If repeatable earnings come in below the switch point, the relative valuation argument reverses. A stronger growth case could still justify a premium.

**Microsoft.** One extra share moves direct exposure from about 9.36% to 14.05%, excluding holdings inside ETFs. A 25x exit needs 9.21% annual EPS growth, but 20x needs 17.65%. The [September quarter](https://www.sec.gov/Archives/edgar/data/789019/000119312526436133/msft-20260930.htm) showed expanding margins alongside weakening cash after investment. Check new capacity utilization and the next cash-flow statement before relying on a high exit multiple. This comparison evaluates adding a share. Selling the existing position is a separate question.

**P&G.** A 20x exit requires 21.31% annual EPS growth. The [quarterly report](https://www.sec.gov/Archives/edgar/data/80424/000008042426000256/pg-20260930.htm) showed 3.98% sales growth and a 0.65 percentage point margin decline. Revenue growth alone cannot be substituted for an EPS forecast. Look for a credible margin, volume or capital-return explanation. Omitting dividends particularly limits this comparison.

**Exxon and ETFs.** The saved Exxon issuer record lacks a usable annual diluted EPS baseline. No predecessor financials were spliced in. SPY and MDY require fund-level analysis. The out-of-scope NVDA test remained excluded.

## Reproduce

Use the project environment. The [issuer research guide](ISSUER_RESEARCH.md) describes the trusted review and receipt directory. Supply a verified closing snapshot with the ledger head, cash and per-fill fee as decimal strings, a holdings map of symbol to positive share count, and a closes array. Each close contains symbol, price, timezone-aware observation time in `at`, and evidence `id` ending in `:SYMBOL:close:YYYY-MM-DD`. The reader checks consistency but cannot authenticate an arbitrary snapshot.

```sh
python -m drift.manager.valuation review.json receipts/ book.json --years 3 --hurdle 0.10
```

Trailing EPS approximates last fiscal year plus current year to date minus the prior comparable period from the same interim filing. Weighted share counts, splits and rounding can make that approximation differ from actual trailing EPS. The report shows each accession and period. The valuation grid tests annual growth of -5%, 0%, 10% and 20%, with and without a 25% reduction in starting earnings. Each scenario discounts the modeled sale proceeds after fees to derive its maximum hypothetical entry price. These are sensitivity inputs, not estimates of probability or approved investment rules.

The operating review horizon remains days to months. The longer horizon is a way to challenge price assumptions. There is no automated trading signal, target weighting, tax or spread model, dividend forecast, or broker connection in this command.

## December 26 upgrade: dividends, XOM proxy, and 10-stock valuation

The valuation module now extracts trailing annual dividends per share (`CommonStockDividendsPerShareDeclared`, falling back to `CommonStockDividendsPerShareCashPaid`), includes flat cumulative dividends over the scenario horizon (no dividend growth or reinvestment), and supports an explicitly labeled `annualized_interim_proxy` EPS fallback when an issuer has no 10-K under its current CIK (such as ExxonMobil's holding company `0002115436`).

### Before versus after on December 24 closes (3-year, 10% hurdle, 20x exit, 0% haircut)

| Issuer | Price | EPS basis | Trailing DPS (yield) | P/E | Required growth (before -> after div) | 3-yr return at 10% EPS growth (before -> after) |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| AMZN | $274.28 | $12.37 (`trailing_12m`) | $0.00 (0.00%) | 22.17x | 14.09% -> 14.09% | +19.26% -> +19.26% |
| MSFT | $466.79 | $19.15 (`trailing_12m`) | $3.71 (0.79%) | 24.38x | 17.65% -> 16.94% | +8.76% -> +11.14% |
| PG | $176.37 | $6.64 (`trailing_12m`) | $4.2906 (2.43%) | 26.56x | 21.31% -> 19.07% | -0.91% -> +6.35% |
| XOM | $160.16 | $10.9067 (`annualized_interim_proxy`) | $4.1200 (2.57%) | 14.68x | gap -> -2.35% | gap -> +87.20% |

### 10-stock mandate coverage check (December 9 closes, `.local-artifacts/issuer26-all10`)

Nine of ten mandate stocks valued cleanly: `AAPL` (39.24x P/E, 0.30% yield), `AMZN` (20.82x, 0.00%), `CAT` (22.55x, 1.07%), `JNJ` (40.54x, 1.98%), `JPM` (13.12x, 1.97%; note bank P/E requires balance-sheet and credit review), `LIN` (34.53x, 1.21%), `MSFT` (23.91x, 0.81%), `PG` (26.59x, 2.43%), and `XOM` (14.97x, 2.52%, `annualized_interim_proxy`). `NEE` remained honestly excluded because its latest matched SEC filing (`2026-04-23`) fell outside the 150-day comparison window.
