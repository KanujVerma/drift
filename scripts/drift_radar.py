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
    "calendar": "calendar check failed",
    "input_limit": "planner input too large",
    "unsealed": "no sealed decision",
    "unmarked": "closing value unverified",
    "late": "run overdue",
    "missing": "dispatch missing",
    "unknown": "receipt unavailable",
}
OK = {"verified", "scheduled", "starting", "running"}


def morning_text(data: dict[str, Any]) -> str:
    if not data["decision"]:
        return "Settlement finished. No decision was due."
    actions = data.get("actions")
    if actions is None:
        return "Morning was successful. Decision recorded."
    buys, sells, holds = (int(actions[k]) for k in ("buy", "sell", "hold"))
    if buys or sells:
        parts = [
            f"{n} {name}{'s' if n != 1 else ''}"
            for name, n in (("buy", buys), ("sell", sells), ("hold", holds))
            if n
        ]
        return "Morning was successful. Plan · " + ", ".join(parts)
    if holds:
        return (
            f"Morning was successful. Held {holds} position{'s' if holds != 1 else ''}."
        )
    return "Morning was successful. Stayed in cash."


def valuation(data: dict[str, Any]) -> str:
    if data.get("nav") is None:
        return "No verified closing value yet."
    stamp = date.fromisoformat(data["marked"])
    value = Decimal(data["nav"])
    if not value.is_finite() or not 0 <= value < 10**16:
        return "Closing value unavailable."
    label = f"Last close · {stamp:%b} {stamp.day}"
    change = ""
    if data["marked"] == data["day"]:
        label = "Today's close"
        if data.get("daily_return") is not None:
            pct = Decimal(data["daily_return"])
            if pct.is_finite() and abs(pct) < 10**6:
                change = f" ({pct:+.2%})"
    return f"{label} · **${value:,.2f}**{change}"


PROBLEMS = {
    "planner instructions changed": (
        "The planner’s instructions changed. No decision was recorded."
    ),
    "citation rejected": "Drift rejected a plan that cited the wrong holding.",
    "calendar check failed": "Exchange calendar verification failed.",
    "planner input too large": "Planner input exceeded Codex’s 1 MB limit.",
    "no sealed decision": "Drift finished without recording a decision.",
    "closing value unverified": "Drift couldn’t verify the closing value.",
    "dispatch missing": "The expected run hasn’t started.",
    "run overdue": "The run is taking longer than expected.",
    "command failed": "The run failed.",
    "receipt unavailable": "The result couldn’t be verified.",
    "deferred": "The study was deferred.",
    "service unavailable": "The T3 service is unavailable.",
    "repeated restarts": "T3 restarted several times in the past hour.",
    "current book or schedule unavailable": "Portfolio or schedule unavailable.",
    "schedule or binding changed": "A scheduled task changed or was disabled.",
    "simulation window ended": "The simulation calendar needs extending.",
    "compressed swap reserve missing": "The VM’s memory reserve is missing.",
}


def update(
    data: dict[str, Any], prior: dict[str, Any], now: datetime
) -> tuple[dict[str, Any], str]:
    today = now.date().isoformat()
    previous = prior.get("open", {})
    issues = dict(previous)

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
    complete = (
        fresh and data.get("day") == today and isinstance(data.get("phases"), dict)
    )
    check("Monitor", None if complete else "current book or schedule unavailable")
    phases = data["phases"] if complete else {}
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
            if phase not in phases:
                continue
            code = phases[phase]
            key = "Close" if phase == "early-close" else label
            if code == "verified":
                check(key, None)
            elif code not in OK:
                check(key, f"{today} · {STATUS.get(code, STATUS['unknown'])}")

    changed = bool(prior.get("instance") and instance != prior["instance"])
    restarts = [t for t in prior.get("restarts", []) if now.timestamp() - t < 3600]
    if changed:
        restarts.append(int(now.timestamp()))
    if fresh:
        check("Stability", "repeated restarts" if len(restarts) >= 2 else None)
    recovered = sorted(set(previous) - set(issues) - {"Morning"})
    new = [key for key in issues if issues[key] != previous.get(key)]
    daily = now.time() >= time(17, 45) and prior.get("daily") != today
    state = {
        **prior,
        "instance": instance,
        "restarts": restarts,
        "open": issues,
        "daily": today if daily else prior.get("daily"),
    }
    resolved = set(prior.get("resolved", [])) | set(recovered)
    resolved.difference_update(issues)
    state["resolved"] = [] if daily else sorted(resolved)
    if not (new or daily):
        return state, ""

    lines = []
    if daily:
        title = "Daily summary"
    else:
        title = f"{new[0]} needs review"
        if new[0] == "Morning" and phases.get("morning") in {
            "startup",
            "citation",
            "calendar",
            "input_limit",
            "unsealed",
        }:
            title = "Morning decision missed"
    waiting = any(v in {"running", "starting", "scheduled"} for v in phases.values())
    icon = "🔴" if issues else "🟡" if waiting else "✅"
    if daily and resolved:
        lines.append("Recovered · " + ", ".join(sorted(resolved)))
    for key in dict.fromkeys([*new, *issues]):
        prefix, _, reason = issues[key].rpartition(" · ")
        stamp = f" ({prefix})" if prefix and prefix != today else ""
        label = (
            "" if not daily and title.startswith(key + " ") else f"**{key}{stamp}** · "
        )
        lines.append(label + PROBLEMS.get(reason, "Check the latest report in T3."))
    if complete:
        if daily and not phases:
            lines.append("Market closed today.")
        if daily and phases.get("morning") == "verified":
            lines.append(morning_text(data))
        if daily and phases.get("learning") == "verified":
            lines.append("✅ Friday learning check finished.")
        if daily:
            for phase, label in NAMES.items():
                if phases.get(phase) in {"starting", "running", "scheduled"}:
                    lines.append(f"⏳ {label} · {STATUS[phases[phase]]}")
        if daily or "Morning" in issues or "Close" in issues:
            lines.append(valuation(data))
        if phases and (daily or "Morning" in issues or "Close" in issues):
            fills = int(data["fills"])
            lines.append(
                f"{fills} simulated trade{'s' if fills != 1 else ''} filled today."
                if fills
                else "No simulated trades filled today."
            )
        if not daily and (
            phases.get("close") == "scheduled"
            or phases.get("early-close") == "scheduled"
        ):
            clock = "12:45" if "early-close" in phases else "3:45"
            lines.append(f"🕒 Closing report at {clock} PM CT.")
    if issues:
        action = {
            "T3": "Check the Azure service before the next run.",
            "Stability": "Check Azure memory before the next run.",
            "Timers": "Review the Drift schedules in T3.",
            "Memory": "Check the VM’s compressed swap settings.",
            "Calendar": "Check the trading calendar before the next session.",
            "Close": "Check the price data and valuation in T3.",
            "Morning": "Check the error in T3. Don’t rerun the decision.",
            "Friday learning": "Review the study result in T3.",
        }
        lines.append(
            action.get((new or list(issues))[0], "Check the monitor on Azure.")
        )
    elif not waiting:
        lines.append("No action needed.")
    return state, "\n".join(
        [
            f"{icon} **Drift · {title}**",
            *lines,
            f"Simulation · {now:%b %d, %I:%M %p} CT",
        ]
    )


def report_link(path: Path) -> str | None:
    try:
        link = path.read_text().strip()
    except OSError:
        return None
    uuid = r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}"
    if re.fullmatch(
        rf"https://app\.t3\.codes/threads/{uuid}/thread%3Aproject%3A{uuid}%3A{uuid}",
        link,
    ):
        return link
    return None


def card(message: str, link: str | None) -> dict[str, Any]:
    payload: dict[str, Any] = {"content": message, "allowed_mentions": {"parse": []}}
    lines = message.splitlines()
    colors = {"🔴": 0xED4245, "🟡": 0xFEE75C, "✅": 0x57F287}
    if len(lines) < 3 or message[:1] not in colors:
        return payload
    payload["content"] = lines[0]
    payload["embeds"] = [
        {
            "color": colors[message[0]],
            "description": "\n".join(lines[1:-1]),
            "footer": {"text": lines[-1]},
        }
    ]
    if link:
        payload["components"] = [
            {
                "type": 1,
                "components": [
                    {"type": 2, "style": 5, "label": "Open in T3", "url": link}
                ],
            }
        ]
    return payload


def confirmed(ack: dict[str, Any], payload: dict[str, Any], channel: str) -> bool:
    if (
        ack.get("channel_id") != channel
        or ack.get("content") != payload["content"]
        or not str(ack.get("id")).isdigit()
    ):
        return False
    if "embeds" in payload:
        if len(ack.get("embeds", [])) != 1:
            return False
        got = ack["embeds"][0]
        expected = payload["embeds"][0]
        if any(got.get(k) != expected[k] for k in ("description", "color", "footer")):
            return False
    if "components" in payload:
        rows = ack.get("components", [])
        if (
            len(rows) != 1
            or rows[0].get("type") != 1
            or len(rows[0].get("components", [])) != 1
        ):
            return False
        button = rows[0]["components"][0]
        target = payload["components"][0]["components"][0]
        if button.get("disabled") or any(button.get(k) != v for k, v in target.items()):
            return False
    return True


def deliver(credentials: dict[str, str], message: str, nonce: str) -> str:
    channel = credentials["channel"]
    if not re.fullmatch(r"[0-9]{15,22}", channel):
        raise ValueError("invalid channel")
    payload = card(message, report_link(Path(__file__).with_name("report-url")))
    request = json.dumps({**payload, "nonce": nonce, "enforce_nonce": True})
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
        if not confirmed(ack, payload, channel):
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
            if new != state:
                save(path, new)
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
