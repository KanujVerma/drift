# Supervised Alpaca paper trial

Drift can prepare one paper order from a sealed native whole-portfolio buy. The
trial uses one whole share, a dollar limit, DAY time in force, and regular market
hours in one named New York session. Use a dedicated USD Alpaca paper account
with no positions or open orders. During the trial, keep other writers away from
the account. The CLI uses one private journal under
`~/.local/share/drift/paper-trial` across all checkouts and restarts.

## Prepare and approve

Use the existing Alpaca credential source. Give the command a read-only copy of the
whole-portfolio ledger. Preparation verifies the selected proposal and its
complete plan seal, requests account, asset, and session data with GET, and
applies Drift's deterministic cash and position checks at the limit.

```sh
uv run --locked python -m drift.paper prepare \
  --source "$whole_book_copy" --proposal-id "$proposal_id" \
  --session "$session_date" --limit-price "$limit_price"
```

Present the order, account suffix and fingerprint, session, and purpose to the
owner. After explicit approval, the supervisor creates an approval JSON file
with `decision` set to `approve_one_order`, the prepared `intent_sha256`,
the owner's name as `approved_by`, the UTC `approved_at` time, and
`owner_reply_sha256` from the exact approval message. Keep the original
approval privately. The supervisor attests to the owner's approval.

```sh
uv run --locked python -m drift.paper dispatch \
  --approval-file "$approval_file"
```

Dispatch rechecks the account, asset, open orders, positions, risk limits, and
market session. It records the approval and attempt, then checks the clock
again immediately before issuing the single POST to
`paper-api.alpaca.markets`. A timeout, interruption, or rejection consumes the
attempt. The broker lookup uses a stable client order ID derived from the
account and proposal, including if the same candidate is inspected again.

## Read back and recover

```sh
uv run --locked python -m drift.paper status
```

After dispatch, status uses GET by client order ID and compares the matching
fill activity with the cash, positions and open orders in the paper account.
Drift rebuilds the expected cash and position basis from the opening account
cash and the paper fill using the existing accounting kernel. The trial models
zero separate fill fees. A cash difference or incomplete broker readback stays
visible as unreconciled evidence. Status can be repeated after restart and never
submits an order. If a response is missing, retain the ledger and the client ID
for reconciliation. A limit order can finish the session without filling.

The paper journal is separate from the prospective book. Paper lifecycle
evidence measures simulated broker behavior and routing. The documented scope
is one isolated supervised order.

## First supervised result

On December 9, 2026, the approved buy of one XOM share at a $171 DAY limit
produced one recorded submission and one simulated broker fill at $162.42.
A fresh process read back the same fill and reconciled one share, zero open
orders, and $99,837.58 in cash against the $100,000 opening paper balance.
The approval was consumed. A different order requires its own approval and
a paper account that meets the opening checks.

## Bounded portfolio rehearsal

The portfolio commands anchor to the reconciled trial and retain its original
journal and owner approval. They record broader activity in
`paper-portfolio.sqlite` in the same private directory. The first account
check initializes the portfolio journal locally and uses GET at Alpaca.

```sh
uv run --locked python -m drift.paper portfolio-status
```

The approved initial sleeve allocates $3,000 of virtual capital to long,
whole-share XOM, AAPL, MSFT and SPY. Gross exposure is capped at $1,800, one
position at $900, and each order's quantity times its limit at $900. These
limits apply only to the initial validation. Drift derives sleeve cash from
the original $3,000 plus the replayed change in broker cash. It values existing
positions at the greater of Drift's replayed basis or Alpaca's market value for
exposure checks. It reserves outstanding buy quantities at their approved limit
and blocks every new order until the prior one has reconciled to a terminal
state. New buys pause whenever reconciled sleeve equity is at or below $2,850,
including realized and unrealized losses. An approved sale can reduce exposure.
There is no borrowing or shorting. Alpaca's paper equities do not model separate
regulatory fees. Fill prices determine the execution cost and any unexplained
cash difference or extra activity blocks further orders.

Prepare one accepted native simulated buy or sell at a time. Use no more than
its sealed quantity, with a fresh owner approval for the exact prepared order
and regular-session DAY limit. Before dispatch, compare the latest evidence
with the sealed thesis and its reassessment conditions. Preserve the
preparation and approval if a thesis requires review and leave the order
unsubmitted. A changed thesis requires a new sealed decision and exact approval.

```sh
uv run --locked python -m drift.paper portfolio-prepare \
  --source "$whole_book_copy" --proposal-id "$proposal_id" \
  --quantity "$quantity" --session "$session_date" --limit-price "$limit_price"
uv run --locked python -m drift.paper portfolio-dispatch --approval-file "$approval_file"
```

For a supervised cancellation, show the open order from `portfolio-status`
to the owner. Record an approval JSON with `decision` set to
`approve_cancel_order`, the prepared `intent_sha256`, the exact
`broker_order_id`, `approved_by`, UTC `approved_at`, and the digest of the
owner's reply as `owner_reply_sha256`.

```sh
uv run --locked python -m drift.paper portfolio-cancel --approval-file "$cancel_file"
```

Both order and cancellation attempts are durable before the broker call.
After interruption, rerun `portfolio-status`. It also returns any latest
unattempted preparation and its approval digest. Resolve by the stable client
order ID and wait for account activity to agree. A lost response can conceal
an order or a cancellation. The journal retains both order observations and
fill activity while the broker's views catch up. It refuses a later readback
that drops known fills or reverses terminal status. The same attempt cannot
be sent again. A broker order can fill while cancellation is pending, and any
partial fill remains in the account after the remainder is canceled.

Reconciliation replays the original fill and all later matched fill activity
into Drift's accounting kernel, then compares cash, every position's asset and
quantity, and the open order set to Alpaca. Both cost bases are reported because
the broker's lot accounting can differ from Drift's pooled basis. Corporate
actions, dividends, fees and other non-fill activity require operator
reconciliation before any further writes. Stop at the first disputed readback
and preserve the ledger. Broker-paper POST and DELETE results for the broader
path still require new supervised evidence. Unattended dispatch requires the
owner's separate authorization after that validation.

### Supervised validation sequence

1. Reconcile the original XOM share and an idle order set. For the next
   supported investment decision that adds a second holding, record the
   sealed proposal, exact order and live risk readback for approval. After
   the fill, reconcile both positions and cash in a fresh process.
2. Reconcile a subsequent approved sale when the thesis or allocation calls
   for reducing exposure. If an approved working order should be withdrawn,
   present its broker order ID for cancellation approval and reconcile any
   fill that preceded the terminal broker state.
3. Keep the offline cases for partial fills and lost POST or DELETE responses.
   Alpaca paper can produce partial fills, but their timing is random. If a
   partial fill or lost response occurs during a necessary order, retain the
   actual broker evidence and recover from a fresh process. An ambiguous
   submission or cancellation blocks further orders while it is reconciled.

Keep the original trial evidence. Require broker observations of a second
position, sell and cancellation with consistent readback before considering
standing paper authority. Use the offline tests to document the remaining
failure paths if the broker does not produce them during necessary trades.

The December 10 GET-only portfolio readback reconciled one XOM share at
$162.42 basis, $2,837.58 sleeve cash and $99,837.58 broker cash. It found
zero open orders or unresolved outcomes. Both journal files retained their
original hashes. The existing evening review identified the changed thesis
for the staged SPY order before its dispatch window. That preparation
remains unsubmitted. Continue with a newly justified decision and exact
approval before the next paper order. Standing paper authority requires a
separate owner decision after the validation above.

### Proposed first standing mandate

Authorize a 30-calendar-day Alpaca paper trial for the existing $3,000 USD
sleeve. Allow one buy order per regular session in AAPL, MSFT, SPY or XOM,
using a whole-share quantity and a DAY limit. At most one order may be working. Keep
the existing $900 per-order and per-position caps, $1,800 gross cap, and $2,850
equity floor. Reserve pending buy notional and check both sleeve cash and
broker buying power. Sales and cancellations continue through exact supervised
approval. The parked SPY preparation does not carry into this mandate.

Limit a standing order to the latest same-session native seal from the
authorized prospective book and the accepted simulated quantity. At dispatch,
verify that the seal and cited price still apply. Limit price may not exceed the
latest valid, cited decision-time price rounded down to a broker-valid tick.
Escalate a changed thesis, newer seal, invalidated price, incomplete source
coverage, trading halt, reconciliation mismatch, loss limit or unknown broker
outcome. Use the existing prelogged attempt and client order ID for
reconciliation. Resume only when full account activity, cash, positions and
orders agree. Include an owner stop that blocks new submissions immediately.

For this narrower authority, the relevant live check is the next justified,
exactly approved buy through the sleeve route and its consistent terminal
readback from a fresh process. A second symbol is necessary to claim live
multi-position coverage. Require it only if the first standing mandate is to
rely on that capability. Keep the offline partial-fill, sell, cancellation and
lost-response proofs. A live sale or cancellation becomes a prerequisite if
the owner grants standing authority for that action.

Activation requires explicit approval of this narrower mandate and a verified
dispatch gate for current seal, qualifying price and owner stop. The approved
supervised route continues to require the operator to recheck the thesis.
