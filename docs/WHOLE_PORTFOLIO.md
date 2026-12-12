# Whole-portfolio simulation v1

Run this path with `python -m drift.prospective --state <separate-directory> whole`.
It opens one local SQLite book with $10,000 of simulated cash. Its files and
mandate are separate from the [v0.6 pilot](V02.md). The 13-symbol prospective
trade universe, the 25% cost-basis position limit, the $1 fee per fill and
whole-share sizing apply. Simulated cash may reach zero after fees. Borrowing,
short sales and leverage are outside the mandate. A market move can take a
marked position above the cost-basis limit without triggering a sale.

## Run a local scenario

Use a new directory outside the checkout and a supplied `ResearchPacket`. The
packet declares the scenario calendar and the 13 trade instruments. Its
opening evidence and baseline levels must have been available by the first
session open. Use the existing `CENT_BASIS_ALLOCATION` packet limitation to
select cent-rounded partial-sale basis. See
[test_prospective_whole.py](../tests/unit/test_prospective_whole.py) for a complete
synthetic packet, plan and sequence of ingest batches.

```sh
uv run --locked python -m drift.prospective --state "$drift_state" whole open "$packet"
uv run --locked python -m drift.prospective --state "$drift_state" whole context --now "$review_time"
uv run --locked python -m drift.prospective --state "$drift_state" whole stage "$plan" --now "$review_time"
uv run --locked python -m drift.prospective --state "$drift_state" whole inspect-stage
uv run --locked python -m drift.prospective --state "$drift_state" whole review-stage "$stage_hash" --actor "$operator" --decision approve --rationale "$judgment" --now "$approval_time"
uv run --locked python -m drift.prospective --state "$drift_state" whole resume-stage "$stage_hash" --now "$seal_time"
uv run --locked python -m drift.prospective --state "$drift_state" whole ingest "$batch"
uv run --locked python -m drift.prospective --state "$drift_state" whole settle --now "$settlement_time"
uv run --locked python -m drift.prospective --state "$drift_state" whole mark --now "$mark_time"
uv run --locked python -m drift.prospective --state "$drift_state" whole status --now "$mark_time"
```

The scenario clock defaults to UTC wall time. Explicit `--now` is for local
scenarios. Submit each `IngestBatch` in availability order. Each batch uses one
availability timestamp and only forward-moving inputs enter the ledger.
A mark requires a close for every holding, observed at the declared close and
received by the mark cutoff. Later benchmark points need an explicit
`session_date` and a receipt at or after that session's close.

One context contains cash, holdings, the mandate, retained outcomes and
evidence, and the JSON schema for a single plan. Copy its receipt hash,
per-symbol proposal IDs, cutoff and model label. Supply one action per holding.
A buy on an existing holding increases it. A sell can reduce or fully close a
holding. A hold keeps the quantity. An empty list means an all-cash hold. Each
leg carries a thesis, horizon and explicit reassessment conditions. Offline scenarios may
use `scripted` inference with a null model identity for deterministic reference
strategies. Evidence citations must be visible in that receipt and concern the
leg's symbol. A local supervisor judges the exact staged plan and records a
rationale for the whole plan and its citations.

The receipt, exact staged proposal, approval, submission intent, recorded
decisions and final seal are linked in the ledger. The final seal authorizes
fills only if every decision was accepted. Any rejection invalidates the
whole submission. After an interruption, resume with the same stage hash
within the receipt's session. Use `whole abort-stage --reason ...` to close an
unsealed plan that cannot resume.

## Settlement and performance

- Both the observation and availability times for each trade must be strictly
  after the plan seal. A trade observation must fall inside a declared session.
  Settle eligible trades in source timestamp order at nanosecond precision,
  with sells before buys at an exact tie and the symbol as a stable tie-break.
  A late print that precedes the last processed print in that order is ineligible.
- Each fill checks the actual cash, holdings and cost basis left by the
  preceding fills. A risk refusal at the first eligible price closes the leg.
  A later sale can fund a later buy, and cannot fund an earlier buy. A leg
  can settle after the next declared session close if the trade was observed
  and received by that close and passes the checks at settlement. A leg without
  an eligible print expires at the cutoff or the first settlement after it.
  A new review waits for the prior plan's legs to settle or expire.
- Reports keep fees, cash, exposure, valuation and retained outcomes. They
  compare from the $10,000 opening to the reporting session. The preferred
  series is supplied S&P 500 total return with a level available at opening
  and the reporting session's completed level after its receipt. A complete
  price-only series can substitute with an explicit label. If neither has
  both endpoints, the comparison is unavailable. After close, the report
  continues to refer to that session until the next session opens. Simulated
  holdings do not receive dividends or cash interest.

## Run one supervised live-data cycle

Use a fresh state directory outside the checkout. The commands use wall time
and the retained NYSE source. Configure before the first open. Prepare after
the preceding session's completed bars and benchmark have arrived and before
the first open. A run needs a complete raw Alpaca close feed for the trading
universe, corporate-action coverage and a benchmark close available by
opening. A missed opening needs a fresh window.

```sh
drift_state=/absolute/path/to/new-whole-state
whole() { uv run --locked python -m drift.prospective --state "$drift_state" whole "$@"; }
whole configure-live                       # optional --start YYYY-MM-DD
whole prepare-live                          # after the preceding close
whole open-live                             # during the first NYSE session
whole collect-live                          # current public inputs and coverage
whole screen > screen.json                  # optional, no decision receipt yet
whole ingest-research research.json         # optional, after source vetting
whole context > review.json                 # freezes the final visible evidence
whole claim-turn "$native_session_id" "$prompt_file"
whole stage plan.json --runtime runtime.json # after the verified native reply
whole inspect-stage
whole review-stage "$stage_hash" --actor "$operator" --decision approve --rationale "$judgment"
whole resume-stage "$stage_hash"
whole collect-live                          # after the seal, requests eligible prints
whole settle
whole collect-live                          # after publication of the session close
whole settle                                # process retained trades received by cutoff
whole mark                                  # at each eligible close, including all cash
whole status
```

The decision cutoff is 10:25 a.m. Central. A source-checked live book accepts
one frozen review and at most one sealed plan on a decision date. An aborted
or stale review leaves that attempt closed for the day. Collection, screening,
settlement, closing valuation and escalation can continue after the cutoff.
A later collection, settlement or mark records an expired unsealed intent
before it proceeds, so a partial decision cannot authorize a fill.
Repeat the close mark when a delayed fill changes that session's valuation.
An unadjusted split effective by that close can disqualify a held position's
mark even if the split was reported later.

For each live planning attempt, start an empty dedicated Codex session and
save the exact prompt ending in the raw `whole context` JSON output. Verify the
subscription and requested model before inference. Claim the session before
sending the prompt.

```sh
whole claim-turn "$native_session_id" "$prompt_file"
whole recover-turn "$decision_date"
```

For a T3-managed ChatGPT session, pass
`--model-provider openai_token_sharing` to `whole claim-turn`. Existing
claims and claims without the option use `openai`. Recovery requires the
claimed provider, model and reasoning effort along with the original session
and exact input. Verify subscription and usage controls separately.

Only a new claim authorizes the runner to send once. If the response or turn ID
is lost, recover it from that session. An existing claim, unresolved turn or
mismatched prompt is a stop for a replacement request. Recovery reads native
history, retains the exact answer and can be used after the cutoff for
inspection. The retained reply is checked against native history on recovery
and staging. Thread configuration is not per-turn telemetry. Stage with the
exact saved answer and the separately verified runtime receipt while the
original decision window is open. The native turn itself must start before
10:10 a.m. Central. A late response
does not complete the date.

The initial receipt pins the Alpaca feed. Later collections retain inputs,
coverage, and gaps in an atomic ledger delta. A missing pinned feed or
corporate-action coverage can delay action. The close and benchmark retain their
exchange session and receipt time separately. A SPY opening baseline uses
later SPY closes. Reports disclose missing prices and benchmarks. The book
retains correction IDs from bounded trade queries and flags affected valuations.
The collector's coverage and first-seen prices are limited to its responses.

Use the screening context to identify material events, evidence gaps and
counter-theses. A supervised native session can check issuer releases,
regulatory filings and primary macro releases. Point-in-time FRED or ALFRED
vintages are relevant where the hypothesis depends on data as originally
released. Each `research.json` item has `symbol`, `kind` (`fundamental` or
`news`), `canonical_url`, `observed_at`, `received_at`, `summary`, and
`limitations`. The receipt also carries `vetted_by`, `rationale`, and a
`runtime` object with `engine` (`codex`), `model` (`gpt-6.2-sol`),
`reasoning_effort` (`xhigh`), `session_id`, `completed_at`, and
`trace_sha256`. Use timezone-aware timestamps. Record the actual release
and receipt. The operator checks each URL, claim and source limitation.
Notes and hypothetical research remain outside the evidence receipt.

Give the final `review.json` to the authorized native session and use its
`plan_schema` for `plan.json`. The stage `runtime.json` has the same runtime
fields plus the final `receipt_hash` and `plan_sha256`. Compute the plan hash
from the validated JSON with the locked repository environment.

```sh
uv run --locked python -c 'import sys; from pathlib import Path; from drift.manager.book import identity_hash; from drift.prospective.whole import PortfolioPlan; print(identity_hash(PortfolioPlan.model_validate_json(Path(sys.argv[1]).read_bytes())))' plan.json
```

Keep the native trace in its authorized local location and record its SHA-256 in
`trace_sha256`. The ledger binds the supplied runtime record to the exact plan
and review. The operator checks the trace and supervises the recorded stage.
Copy its `stage_hash` into the approval and resume commands. If resume is
interrupted inside the session, use the same hash. To stop the unsealed plan,
run `whole abort-stage --reason "$judgment"`. Model calls, account verification,
order placement and scheduling are outside this CLI.

## T3 Code operation and calendar continuation

Keep all reports in the designated owner conversation. The morning
task runs at 9:10 a.m. Central. The regular-close task runs at 3:45 p.m. Central
and skips early closes. The December 24, 2026 one-time task covers the noon
Central close at 12:45 p.m. Central. Drift checks the retained book and the
current NYSE calendar at dispatch. Settlement-only sessions still get settlement
and valuation. The Friday result also reports the week's eligible sessions,
seals, missed dates and simulated fills. Its `learning_review` checks sealed
buy decisions against their simulated fills. It uses only price evidence cited
in the frozen review. A fill at least 5% above the most recent cited price
with at least $25 in additional position cost yields a replay candidate. The
report identifies the largest such entry and links it to its ledger events.
The comparison requires a price citation that remains valid and on the same
share basis as the fill. An unmarked close or an unresolved sealed leg defers
the review.

Use a candidate to start the [isolated historical review](HISTORICAL.md#whole-portfolio-learning).
The close checks for evidence automatically. Historical inference requires
fresh scenarios, a frozen protocol and a subscription reserve check.

Standing authorization covers routine research, included-usage inference,
portfolio decisions, simulated execution, settlement and reporting inside the
existing mandate. Escalate material mandate changes, consequential exceptions,
unauthorized actions and spending issues.

### Unattended command

The owner conversation uses T3 Supervised mode with fresh sessions. Allow the
fixed absolute path to `scripts/drift-simulation` with one named phase:
`morning`, `close`, or `early-close`. Use `readback` for a bound verification
task. The launcher accepts exactly one phase and starts with a clean environment.
The owner's private `~/.local/share/drift/scheduled.json` binds the original
book path and UUID, the owner thread, project, managed coordinator provider,
and exact T3 task IDs and prompt hashes. The command requires one recent,
native timer run with an active attempt that started in Supervised mode.
Apply a trusted project rule so unrelated user-level command grants still
require approval in the Drift checkout. Qualify this rule on the native T3
caller before enabling writes.
Manual launches, edited prompts and other books fail that check. The coordinator
issues the matching command and relays its result in the owner conversation.

The morning command collects sources and settles any previous legs before it
freezes the review. The standalone subscription worker receives the review as
input. It uses GPT-6.2 Sol Extra High and the qualified `driftcycle` read-only
profile with network, shell, code mode and MCP disabled. The worker checks the
ChatGPT sign-in and included usage before dispatch and checks quota and credits
again at completion. Drift claims the exact request and persists it before
inference. A repeated invocation recovers that native turn. An unresolved or
interrupted turn escalates and retains the claim for that date.

Staging checks the native trace alongside the native turn record. Drift binds
the worker configuration, frozen review, request ID, session, turn, trace hash
and exact reply to the stage. The stage and the seal require matching evidence.
Unexpected actions, extra inputs, altered permissions, incomplete traces and
unresolved turns stop before a seal can authorize simulated fills. Existing
sealed events remain available for replay. The recorded standing authorization
lets Drift apply the same deterministic risk checks to the exact staged plan.

Relay the morning report's investment conclusion, holdings and cash, reasoning,
cited evidence, risks and reassessment conditions. Targets describe what changes
if a sealed trade fills. Report recorded fills and unresolved trades separately.
Morning allocation weights use cash plus recorded cost basis.

The close command collects, settles and marks in that order. Copy the first
output line verbatim. It gives the dated closing NAV or the reason it is
unavailable. Relay cash, holdings, returns, recorded fills and fees, unresolved
trades, and material data gaps. Daily return requires consecutive verified
closing marks. The benchmark comparison uses the same dates and series.

The first unattended morning run on December 10 recovered the original native
worker reply and sealed holds in SPY, MDY, MSFT and XOM. The owner report arrived
in the bound conversation. Ledger readback confirmed zero fills and zero pending
trades that morning. Qualify the first unattended close and Friday learning
report from their natural timer runs. [Operating record](https://github.com/KanujVerma/drift/issues/693)

### Check a scheduled run

T3 reports whether the conversation turn completed. A completed turn can
deliver a Drift failure. Check the operation line and the final JSON status.
A skipped exchange holiday requires no decision. A failed command can leave
partial work, so check the ledger before recovery. A closing NAV requires
a verified mark for the requested session. Keep a missed decision even if
a later collection recovers that close.

If T3 reports a session startup or connection failure before the command,
check provider and network availability. No Drift report exists for that
attempt. If there is no dispatch, check the server and Mac sleep history.
Keep the bound conversation in Supervised mode on the approved managed
provider. A fresh session still uses the conversation's settings.

The planner prefers the unmodified qualified release in
`~/.local/share/drift/codex-0.175.0/bin/codex`. If that release directory
is absent, Drift checks the usual standalone installation. Both paths
require the same pinned binary hash. A global CLI update cannot qualify a
new planner.

Keep the Mac awake and online with T3 running through each reporting window.
T3 Code 0.1.15 skips fixed times more than ten minutes late. A maintenance
wake can dispatch a timer before DNS works. A failed turn advances to the
next occurrence. After a missed close, use supervised collection, settlement
and marking with the wall clock while that session is still the latest.
Verify the valuation date and actual receipt times. Never replay a missed
morning decision.

### Subscription and supervised recovery

The two superseded v0.2 schedules are retired. On T3 Code 0.1.15, a one-time
probe bound to the owner conversation authenticated and ran GPT-6.2 Sol Extra
High through the [T3-managed ChatGPT connection](https://t3.codes/docs/providers-codex#connect-a-chatgpt-account)
using a fresh session. Its reply appeared in the owner conversation. The
attempts to continue the old CLI-native session returned HTTP 401 in both the
scheduled and interactive paths. Codex resumed its stored `openai` provider,
while the fresh run used `openai_token_sharing`. For a one-time native
scheduler check in the owner conversation, use T3's fresh-session option.

Keep the owner-approved 100% weekly T3 cap, app credit use off and automatic
credit purchases off. The managed runtime uses OpenAI token sharing and drops
ambient API key overrides. OpenAI's [usage controls](https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites)
document that app usage stops at the included limit when credit use is off.
The December 9 settings readback recorded both switches off and one unused
banked reset.

Initial quota acceptance requires the documented provider restriction,
verified account settings and a tested fail-closed quota path. The test
injects a usage-limit failure into native history and verifies that the
original claim prevents a replacement and cannot produce a reply or stage.
Record a real refusal if one occurs during authorized usage. Preserve banked
resets and avoid retries or paid fallback after refusal. Report documented
enforcement, settings, simulated handling and live provider results separately.

Keep the supervised CLI path while qualifying managed scheduling. A managed
idle T3 thread allocates its native session when it first runs. For a review
that exceeds T3's message limit, freeze the live context and durably claim a
unique request before sending the shorter reader prompt to a dedicated,
managed GPT-6.2 Sol Extra High thread. This path uses the installed T3 runtime.

```sh
if whole claim-file-turn --cwd "$project_root" > file-claim.json &&
   message=$(jq -er 'select(.status == "claimed") | .message | strings | select(length > 0)' file-claim.json); then
  printf '%s' "$message" | t3 thread send "$idle_t3_thread" -
fi
```

The claim writes the exact frozen review to its private state directory.
Only a new claim authorizes sending. If the send is lost or refused, inspect
the original request and stop that date before considering later work.
For a native timer, prepare a disabled one-time task first. Claim with
`--timer-task-id "$scheduled_task_id"`, save the exact prompt to that task,
check the destination and prompt, then arm it. The task ID binds T3's native
timer envelope and the timer-originated run. The coordination turn does no
investment inference.

Approve only the claimed reader for that invocation in T3 Supervised mode.
After the native turn completes, run
`whole recover-turn "$decision_date" > recovered.json`.
If a relayed planning request needs owner authorization, bind the exact source
message with `--authority THREAD_ID ITEM_ID` when claiming. Recovery allows that
single matching lookup and the fixed reader and its output polls. It checks
the installed T3 host's one-time approval records and the native read-only
sandbox and model. Missing local approval evidence fails recovery. It verifies
all original pages in model-visible history, including order and SHA-256,
and refuses unrelated tools, changed files, incomplete output and ambiguous
sessions or replies. Unrelated tools remain blocked for an inline plan.
Use the native session and raw trace hash returned by recovery when preparing
the stage runtime receipt. For an unstaged inline turn with a previously
prepared notification-log receipt, refresh the trace hash from recovery. Drift
rechecks the raw trace for a stage already recorded with the earlier receipt.
Stage and supervise the exact recovered JSON.

The installed T3 Supervised planner route uses a read-only sandbox and the
exact one-time reader approval. Keep this route for supervised recovery.
The unattended worker uses the qualified standalone profile with the frozen
review as inline input. Its recovery checks the raw trace for shell and code-mode
actions that can be absent from the normalized history. Keep the worker proof,
raw trace and exact reply private in their retained host locations.

For a supervised run, use the original book and verify the subscription and
quota before claiming or sending a turn. After the decision cutoff, read back
the ledger first. Report a missed decision only for an eligible date without
a sealed plan. Run collection and settlement, then mark once the completed
close and its source receipts are available.

After the current segment's settlement tail closes, verify outstanding legs
and assemble the complete supervisor qualification list. Each qualifying
row supplies `session`, `seal_hash`, `mark_hash` and
`subscription_receipt_sha256`. Save each corresponding
`subscription-<sha256>.json` alongside the list. The receipt names the
`session`, `seal_hash`, `native_session_id`, `native_trace_sha256` and
`verified_by`, with `included_chatgpt_only` set to true and
`additional_charge` set to false. The supervisor must verify the original
runtime and account evidence before recording those attestations. The
command checks and archives the receipt with the calendar evidence. The
initial parent is the original window binding. For subsequent segments use
the last extension hash.

```sh
whole extend-live --actor "$operator" --parent "$parent" --qualification "$rows"
```

The command captures the source calendar and appends only future decision and
settlement sessions for the verified shortfall. The opening packet, original
calendar and earlier decision and settlement history remain the replay basis
for their original dates. The cutoff applies to future decision writes.
Historical qualification still uses each original session's rules. If a later
split disqualifies a previously certified close, omit that row from the next
list. The next extension records the loss of credit and preserves the earlier
extension and its archived receipt.
