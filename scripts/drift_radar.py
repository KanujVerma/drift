"""Deliver bounded simulation status to one Discord channel, outside Drift and T3."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
from contextlib import suppress
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

CENTRAL = ZoneInfo("America/Chicago")
NAMES = {
    "morning": "Morning",
    "close": "Close",
    "early-close": "Early close",
    "learning": "Friday learning",
}
STATUS = {
    "verified": "verified",
    "scheduled": "scheduled",
    "starting": "waiting for dispatch",
    "running": "running",
    "failed": "command failed",
    "deferred": "deferred",
    "startup": "planner instructions changed",
    "citation": "citation rejected",
    "unsealed": "no sealed decision",
    "unmarked": "closing value unverified",
    "late": "run overdue",
    "missing": "dispatch missing",
    "unknown": "receipt unavailable",
}
OK = {"verified", "scheduled", "starting", "running"}


def update(
    data: dict[str, Any], prior: dict[str, Any], now: datetime
) -> tuple[dict[str, Any], str]:
    today = now.date().isoformat()
    previous = prior.get("open", {})
    issues = dict(previous)
    lines = []

    def check(name: str, problem: str | None) -> None:
        if problem:
            issues[name] = problem
        else:
            issues.pop(name, None)

    instance = prior.get("instance")
    fresh = 0 <= now.timestamp() - data.get("checked", 0) <= 120
    if fresh:
        active = data.get("active") is True
        check("T3", None if active else "service unavailable")
        if active and re.fullmatch("[a-f0-9]{32}", data.get("instance", "")):
            instance = data["instance"]
        if active:
            lines.append(
                f"T3 active · {int(data['restarts'])} restarts since service start"
            )
    complete = (
        fresh and data.get("day") == today and isinstance(data.get("phases"), dict)
    )
    check("Monitor", None if complete else "current book or schedule unavailable")
    if complete:
        check(
            "Timers",
            None if data.get("tasks") is True else "schedule or binding changed",
        )
        check(
            "Calendar",
            None if data.get("window") is True else "simulation window ended",
        )
        check(
            "Memory", None if data.get("reserve") else "compressed swap reserve missing"
        )
        for phase, label in NAMES.items():
            if phase not in data["phases"]:
                continue
            code = data["phases"][phase]
            value = STATUS.get(code, STATUS["unknown"])
            if phase == "morning" and code == "verified":
                value = "decision sealed" if data["decision"] else "settlement only"
            lines.append(f"{label} · {value}")
            key = "Close" if phase == "early-close" else label
            if code == "verified":
                check(key, None)
            elif code not in OK:
                check(key, f"{today} · {value}")
        if not data["phases"]:
            lines.append("Market closed")
        if data.get("nav") is not None:
            stamp = date.fromisoformat(data["marked"])
            amount = Decimal(data["nav"])
            if amount.is_finite() and abs(amount) < 10**16:
                lines.append(f"Last verified close · {stamp} · ${amount:,.2f}")
        lines.append(
            f"Reviews {int(data['reviews'])} · Simulated fills {int(data['fills'])}"
        )
    changed = bool(prior.get("instance") and instance != prior["instance"])
    recovered = sorted(set(previous) - set(issues))
    daily = now.time() >= time(17, 45) and prior.get("daily") != today
    title = ""
    if not prior:
        title = "Monitoring started"
    elif changed or any(previous.get(k) != v for k, v in issues.items()):
        title = "Attention needed"
    elif recovered:
        title = "Recovery"
    elif daily:
        title = "Daily health"
    if not title:
        return prior, ""
    if daily and title != "Daily health":
        title += " · Daily health"
    if changed:
        lines.insert(0, "T3 restarted since the previous check")
    if recovered:
        lines.insert(0, "Recovered · " + ", ".join(recovered))
    for name, reason in issues.items():
        if not complete or name not in NAMES.values() or not reason.startswith(today):
            lines.append(f"{name} · {reason}")
    state = {
        "instance": instance,
        "open": issues,
        "daily": today if daily else prior.get("daily"),
    }
    if issues and not changed:
        lines.insert(0, "Needs review")
    message = f"**Drift · {title}** · {now:%b %d, %H:%M} CT\n" + "\n".join(lines)
    return state, message


def deliver(credentials: dict[str, str], message: str, nonce: str) -> str:
    channel = credentials["channel"]
    if not re.fullmatch(r"[0-9]{15,22}", channel):
        raise ValueError("invalid channel")
    request = json.dumps(
        {
            "content": message,
            "allowed_mentions": {"parse": []},
            "nonce": nonce,
            "enforce_nonce": True,
        }
    )
    client = http.client.HTTPSConnection("discord.com", timeout=15)
    try:
        client.request(
            "POST",
            f"/api/v10/channels/{channel}/messages",
            body=request,
            headers={
                "Authorization": "Bot " + credentials["token"],
                "Content-Type": "application/json",
                "User-Agent": "DiscordBot (https://github.com/KanujVerma/drift, 1.0)",
            },
        )
        response = client.getresponse()
        if response.status != 200:
            raise RuntimeError("Discord delivery refused")
        ack = json.loads(response.read())
        if (
            ack.get("channel_id") != channel
            or ack.get("content") != message
            or not str(ack.get("id")).isdigit()
        ):
            raise RuntimeError("Discord receipt did not match")
        return str(ack["id"])
    finally:
        client.close()


def save(path: Path, data: dict[str, Any]) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data))
    temp.replace(path)


def publish(
    path: Path, data: dict[str, Any], now: datetime, credentials: dict[str, str]
) -> None:
    state = json.loads(path.read_bytes()) if path.exists() else {}
    pending = state.get("pending")
    if not pending:
        new, message = update(data, state, now)
        if not message:
            return
        pending = {
            "next": new,
            "message": message,
            "nonce": hashlib.sha256(message.encode()).hexdigest()[:24],
        }
        save(path, {"pending": pending})
    receipt = deliver(credentials, pending["message"], pending["nonce"])
    save(path, {**pending["next"], "receipt": receipt})


def main() -> None:
    path = Path(os.environ["STATE_DIRECTORY"]) / "status.json"
    secret = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "discord"
    data: dict[str, Any] = {}
    with suppress(ValueError, OSError):
        snapshot = json.loads(Path("/run/drift-health.json").read_bytes())
        if isinstance(snapshot, dict):
            data = snapshot
    publish(path, data, datetime.now(CENTRAL), json.loads(secret.read_bytes()))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Drift monitor could not confirm delivery") from None
