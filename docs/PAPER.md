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

Present the resulting order, account suffix and fingerprint, session, and purpose
for decision-specific owner approval. Retain the approval alongside the exact
intent digest. Run the following command in a supervised terminal during the
approved regular session only after the owner approves those terms.

```sh
uv run --locked python -m drift.paper dispatch \
  --approve "$approval_digest"
```

Dispatch rechecks the account, asset, open orders, positions, risk limits, and
market session. It records the attempt before issuing the single POST to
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
