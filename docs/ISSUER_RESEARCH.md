# Issuer research before an allocation decision

The command takes a verified whole-portfolio review on stdin. It investigates the top unheld candidate, existing stock holdings and requested in-mandate names. No broker, model call, cloud deployment or ledger write occurs. A fresh collection sends public issuer requests to the SEC. It does not send positions, prompts or portfolio data.

From the project environment, run the following with a new local receipt directory. The input requires a frozen `context` and optionally a `suggestions` array of symbols.

```sh
python -m drift.manager.issuer .local-artifacts/investigation-01 --refresh < review.json
python -m drift.manager.issuer .local-artifacts/investigation-01 < review.json
```

The second command reads only the saved files. Preserve the input and receipts together. Check the output for gaps even on a successful exit. Do not reuse a partially filled directory for a fresh collection. Receipt hashes establish local consistency only. The input must have enough closing history for the research screen. Newly retrieved material belongs to a separate analysis dated by receipt, never a reconstruction of what the model knew earlier.

## What it does

- Uses the existing screen, security identities, SEC transport and filing URL builder. The [Krish branch](https://github.com/KanujVerma/drift/tree/3c802b6ef9189f56fb2ef7d5070d63222b21ab01) already handles indicators, portfolio tournaments, filing metadata, execution and AI veto attribution. This command answers a narrower question about the operating evidence behind a thesis.
- Matches SEC company facts by issuer, filing accession, concept, USD unit and comparable reporting periods. The best covered current span wins, with the shortest span breaking ties. Missing comparisons stay missing. The output supplies both periods and underlying dollar values. Duration tolerance allows different fiscal calendars. No automatic annualization.
- Decomposes operating margin and the change in operating cash less selected investment. This is a proxy. The investment tag can differ across issuers. Check the filing's definition, segment mix, working capital and financing before drawing conclusions.
- Looks up the primary document for the exact accession. Selects short passages on investment, demand, risks and cash. Reads up to three recent 8-K or 8-K/A primary documents per issuer from the filing date onward. Topics use item codes and text patterns. The selected passages are untrusted leads. Exhibits, full legal terms, older omissions and information outside the recent submissions list require separate review.
- Returns supporting and conflicting observations, a competing explanation and an observable next-filing test. These are deterministic research prompts. They do not establish causation, valuation or trade eligibility. ETF and macro research remain open. The command runs on demand and is separate from Azure's scheduled planner.

## December 25 research note

The worked run used the December 10 archived review for selection, added AMZN from the December 24 screen and used NVDA as an outside-mandate check. The selection date does not date the new evidence. Four issuer filings and seven subsequent disclosures were retrieved December 25. SPY and MDY were routed to fund research. No external request was made for NVDA.

### Does adding Amazon improve on the existing Microsoft exposure?

Both ended September with faster year-over-year sales and expanding operating margins. Both also spent more incremental dollars on investment than they generated in additional operating cash. That makes spending productivity the first question before arguing that a new position diversifies the portfolio.

| Quarter ended September 30 | Amazon | Microsoft |
| --- | ---: | ---: |
| Sales growth | 12.09% | 18.80% |
| Operating margin, prior year | 9.67% | 48.87% |
| Operating margin, current | 13.90% | 49.76% |
| Change in operating cash | +$6.897B | +$12.943B |
| Change in selected investment | +$42.164B | +$19.973B |
| Change in cash after investment | -$35.267B | -$7.030B |

[Amazon's filing](https://www.sec.gov/Archives/edgar/data/1018724/000110465926134848/tm2631152d1_8k.htm) reports a $13B convertible financing. Review conversion conditions and use of proceeds before estimating dilution. The [September quarter filing](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000040/amzn-20260930.htm) describes cash capital spending of $75.9B. The tagged productive-asset purchases were $77.259B. The proxy uses the latter. Even the lower figure exceeds the quarter's $42.422B of operating cash. Greater future utilization could justify the spending. The competing explanation is that growth requires permanently higher capital intensity. Check whether the year-over-year cash gap narrows while sales continue to grow.

[Microsoft's filing](https://www.sec.gov/Archives/edgar/data/789019/000119312526436133/msft-20260930.htm) shows $58B operating cash and $39.367B of property and equipment purchases. The $18.633B remainder was positive but down from $25.663B. The later [shareholder vote](https://www.sec.gov/Archives/edgar/data/789019/000119312526492053/d189247d8k.htm) does not resolve the prior thesis question about a capacity delay affecting Azure guidance. Check actual delivery schedules and updated guidance. Do not infer that the absence of confirmation disproves a delay.

### Other research priorities

[Procter & Gamble](https://www.sec.gov/Archives/edgar/data/80424/000008042426000256/pg-20260930.htm) grew quarterly sales 3.98% and generated $193M more cash after investment, while operating margin fell 0.65 percentage points. Check whether pricing can recover margin without harming volume. The three subsequent financing notices do not settle that question.

[ExxonMobil](https://www.sec.gov/Archives/edgar/data/2115436/000211543626000020/xom-20260930.htm) is a nine-month comparison. The cash proxy improved $19.352B, including $18.619B more operating cash and $733M less investment. Operating income was missing under the selected tag. Check realizations, refining margins and working capital before treating the improvement as durable. Do not rank this nine-month change beside the quarterly numbers.

No valuation comparison or independent evidence of expected outperformance was established. Keep these findings separate from the study's historical decisions.

## December 26 upgrade: footnotes, exhibits, and 10-stock screening

The issuer collector now extracts a `nonoperating` 10-Q/10-K passage, fetches up to two prioritized 8-K exhibits per disclosure (preferring `99.2` and `99.1` press releases over `4.1` indentures while skipping legal-opinion `5.x` files), and supports `--top-candidates N` and `--all-stocks`. Offline replay stays graceful when an older receipt directory lacks exhibit files.

Measured on fresh December 26 receipts (`.local-artifacts/issuer26-v2`, `.local-artifacts/issuer26-all10`):

- **Amazon non-operating footnote:** Extracted the `$62.9 billion` nine-month 2026 upward adjustment (`$7.3 billion` nine-month 2025, `$7.2 billion` Q3 2025) relating to equity investments in private companies, primarily nonvoting preferred stock in Anthropic.
- **Amazon 8-K exhibit (`tm2631152d1_ex99-2.htm`):** Extracted pricing terms for `$13.0 billion` of 0.75% Convertible Senior Notes due 2030 at roughly a 30% premium over the `$262.48` December 1 close, plus a `$2.0 billion` purchaser option, capped call transactions, and `$12.96 billion` estimated net proceeds.
- **Microsoft non-operating footnote and exhibit:** Extracted Note 3 showing `$272 million` net OpenAI gains in Q3 2026 versus `$4.1 billion` net losses in Q3 2025, plus the `d178557dex41.htm` debt indenture excerpt.
- **P&G non-operating footnote:** Extracted fiscal 2026 restructuring charges of `$1.2 billion`, including `$165 million` in other non-operating income/expense.
- **ExxonMobil note:** Extracted the 2026 `$(1,897) million` impairment and Middle East supply-disruption loss note.
- **10-stock mandate screen:** `--all-stocks` investigated all 10 configured mandate stocks (`AAPL`, `AMZN`, `CAT`, `JNJ`, `JPM`, `LIN`, `MSFT`, `NEE`, `PG`, `XOM`) alongside `SPY`, `MDY` (fund research), and `NVDA` (out-of-mandate escalation). `NEE` stopped at its `2026-04-23` filing, older than the 150-day window.
