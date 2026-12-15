# Drift health in Discord

The Azure VM checks the simulation every five minutes. Discord #radar receives
one routine message at or just after 17:45 America/Chicago, including holidays.
Successful mornings and recoveries stay quiet until that summary. The card
distinguishes a decision to hold from a missing decision, counts simulated
fills separately from planned buys and sells, and dates the last verified
value. Daily change requires consecutive verified closing marks.

New or changed problems still raise an alert with a next step. A stopped T3
service alerts immediately on detection. An isolated restart that recovered
between checks stays quiet. Two observed restarts within an hour alert once
until the condition clears. Cards suppress mentions. The single **Open in T3**
button opens the full report. It cannot trade, relaunch a task or change a PR.

## What counts as success

A completed T3 conversation can contain a failed Drift command. The collector
matches the timer, owner, scheduled message and latest attempt to the native
Codex command output. It checks the portfolio ledger and retained NYSE calendar
independently. An eligible morning needs a verified command and a decision seal.
A settlement-only morning needs a successful command. A close needs a verified
command and a mark for that session. Friday learning also requires that close.
A deferred study stays visible. The last verified closing value is always
dated, including when a newer review has no valuation.

A dispatch missing for 15 minutes or a run still open after 20 minutes
(45 for learning) raises an alert. The collector also checks for changed timer
bindings, a stopped or restarted T3 service, a missing compressed swap reserve,
an expired session window, or an unreadable book or schedule. A successful
check of the same phase clears its incident. Midnight does not turn a missed
decision into a success. Never rerun an investment decision to clear an alert.

## Isolation and operation

The [collector](../scripts/drift_health.py) runs as the existing simulation
user with read-only home access, no external network and no bot credential.
It uses the Drift virtual environment and emits a bounded JSON snapshot. The
[sender](../scripts/drift_radar.py) runs with Ubuntu's Python 3.12 as a separate
systemd dynamic user with no home access. It receives the token and channel
through LoadCredential from a root-only file. Keep both scripts and the
[units](../ops/azure) owned by root. Never commit the credential, private
snapshot, delivery state or native evidence.

For an existing Azure installation, install the two scripts under
`/opt/drift-radar` and the two service units and timer under
`/etc/systemd/system`. The approved Discord configuration at
`/etc/drift-radar/discord.json` contains only the string fields `channel` and
`token`, mode 0600 inside a 0700 root directory. Verify each unit with
`systemd-analyze verify` and run `systemctl daemon-reload`. Start only
`drift-health.service` for a dry check. Inspect `/run/drift-health.json` for
the correct session and outcomes before starting delivery. For the link,
store the owner thread's verified HTTPS link from the T3 CLI in a root-owned
`/opt/drift-radar/report-url` file. Use the bound project thread in the same
Azure environment. The sender omits links outside the supported T3 project
thread format, including links with prompts or tokens. Never put the private
deployment identifiers in Git. Enable the recurring timer
with `systemctl enable --now drift-radar.timer`. Disable it independently with
`systemctl disable --now drift-radar.timer`. Neither operation changes T3 timers.

Check `systemctl list-timers drift-radar.timer` and the two service results
with `systemctl show drift-health.service drift-radar.service -p Result`.
The sender records a pending message before delivery and retains its nonce on
retry. Silent checks update incident state without sending. Only a matching
Discord acknowledgement of the channel, message, card and expected button
advances the delivery receipt in `/var/lib/drift-radar/status.json`. Preserve
that file on upgrades. A second check with no change should keep the same receipt.
A lost acknowledgement beyond Discord's duplicate detection window can still
produce a duplicate. Check the saved message ID in Discord after deployment.

## Limits

The monitor shares the VM with T3. If Azure, networking or the sender itself
goes down, Discord may be silent. An external check for a missing daily report
would cover that gap. This monitor never restarts T3, submits orders, changes
the subscription route or retries an investment inference. Compressed swap
can relieve pressure but cannot guarantee that T3 fits on this machine.
