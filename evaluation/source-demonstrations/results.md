# Bounded source demonstrations

These are two manually chosen source checks, not a broad availability test or
a production event feed. No model call or trading decision was made.

The [CAT 8-K earnings exhibit](https://www.sec.gov/Archives/edgar/data/18230/000001823024000016/ex991toformcat1q2024earnin.htm)
was manually identified from its filing. A fresh SEC request on 2026-11-29
at 02:57:27 UTC produced the opening excerpt in about 1.14 seconds; it
contained the reported $15.8 billion revenue figure. The captured body hash
was `2224c498b3721b87b46b0729ae25e3572954bb655755acc4c8230ece49ef2beb`;
the extracted text hash was
`d6544168252c8e987881a8a730ddb0d44182a1a482af5c7eff5cffb4f1fb8312`.
Only the extracted text, its receipt and the full-body hash were retained by
the cache, not the full response bytes. The metadata row remains visible at
the 2024-04-25 22:00 UTC decision; the retrospectively received excerpt is
excluded there and included after its recorded receipt. Filing acceptance is
not proof of historical exhibit availability or byte identity. A second
cached read took about 0.0015 seconds; that is not a network-latency result.

The [Federal Reserve statement](https://www.federalreserve.gov/newsevents/pressreleases/monetary20240918a.htm)
states a 2024-09-18 2:00 p.m. Eastern release, 18:00 UTC. A fresh retrospective
fetch on 2026-11-29 at 03:02:33 UTC took about 0.33 seconds; its receipt,
not the 2024 schedule, is the conservative availability time for these bytes.
The current response is retained locally with SHA-256
`4d8bb055de4a741698954a27f4e27a58292a432e6c80e5f8de0fa1f86745126e`.
An earlier fetch of the same URL produced a different body hash; the cause
was not investigated. Current page content and a scheduled publication time
do not authenticate historical bytes.

The demonstration applies two simple, source-specific string checks for an
earnings release and an FOMC statement. They are labels on these examples,
not a general materiality detector, sentiment model or evidence that news
improves returns. The CAT exhibit link was supplied manually. Automatic
attachment selection, amendments, missing files, other issuers, feed coverage,
copyright/redistribution terms and long-run reliability remain unresolved.
Alpaca news queries for CAT in April 2024 and for three names in October 2025
returned no articles; those responses do not establish entitlement or coverage.
No paid subscription was created; any existing service billing is unknown.

Historical replay prompts and isolated research views now reject malformed
SEC metadata and require a receipt and matching text digest for filing text.
Metadata carrying unrecognized free-text limitations is rejected with a gap;
serialized historical metadata and filing-text limitations must match a small
set of fixed, conservative notices and the bound receipt. This prevents
unreceipted narrative, including text without an excerpt marker, from being
passed through that field. Historical legacy rows with other limitation text
are omitted rather than silently stripped of their caveats.
The receipt is a local record, not authenticated historical provenance. The
general-purpose compact and brief helpers keep a compatibility mode for the
prospective workflow, which was not changed or deployed in this work. A
caller using that mode can still present legacy filing-text rows without a
verified receipt; it must not be treated as safe for historical replay.
Moreover, content whose SEC origin is concealed behind an unrelated identity
and lacks a recognizable excerpt marker cannot be attributed from text alone.
Authenticated source identity and broader ingestion controls remain open.

The model catalog listed GPT-6.2 Sol at extra high on Codex and the ChatGPT
plan during this work, but that listing did not establish zero incremental
cost. The retained 2024 source text was retrieved in 2026, so the conditions
for a matched historical Sol test were not met. No investment-model call was
made.

The local receipt cache and Federal Reserve body live in the task's sibling
`source-demo` folder. `official.py --state ../source-demo` repeats the cache
check and fetches the Federal Reserve page again. It may create a new response
and receipt, so the output hashes and timing can differ.

## Existing tools considered

[EdgarTools](https://github.com/dgunning/edgartools/blob/main/docs/eightk-filings.md)
exposes typed 8-K exhibits and is a possible future attachment resolver, but
does not itself establish historical receipt of exact bytes. The
[Alpaca Python SDK](https://github.com/alpacahq/alpaca-py/blob/master/docs/market_data.rst)
supports paginated bars; the bounded connected-account samples here returned
no next-page token. [OpenBB](https://github.com/OpenBB-finance/openbb-docs/blob/main/content-odp/python/faqs/data_providers.mdx)
is a provider interface, so installation alone would not establish source
entitlement. [PRAW](https://praw.readthedocs.io/en/stable/getting_started/quick_start.html)
requires Reddit application credentials and [Tweepy](https://docs.tweepy.org/en/stable/authentication.html)
uses X authentication. Neither was set up or queried during this work.
[FinGPT](https://github.com/AI4Finance-Foundation/FinGPT) adds model and
training workflows outside the designated investment-model constraint.
[TradingAgents](https://github.com/TauricResearch/TradingAgents) demonstrates
multi-source research, but does not remove the need to verify each source's
rights and point-in-time provenance. [feedparser](https://github.com/kurtmckee/feedparser)
parses feeds; a parsed publication timestamp is not a receipt or release-time
guarantee. The RSSHub documentation request returned HTTP 403, so its routes
were not assessed. No new dependency, account or provider was installed.
