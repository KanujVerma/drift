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
