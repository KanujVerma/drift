"""Collect a privacy-limited status snapshot independently of the T3 scheduler."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from drift.ledger.sqlite import SQLiteLedger
from drift.manager._verified_cache import verified_events_cached
from drift.manager.book import (
    FILL,
    MARK,
    PROSPECTIVE_REVIEW,
    PROSPECTIVE_SEAL,
    replay,
    thaw,
)
from drift.manager.service import PortfolioManager
from drift.prospective import scheduled, whole, whole_market
from drift.prospective.window import NYSECalendar, active_window

CENTRAL = ZoneInfo("America/Chicago")
FIXED = {"morning": "09:10", "close": "15:45", "learning": "17:00"}


def due(calendar: NYSECalendar, day: date) -> dict[str, datetime]:
    if not calendar.is_session(day):
        return {}
    result = {"morning": datetime.combine(day, time(9, 10), CENTRAL)}
    close = "early-close" if day in calendar.early_closes else "close"
    result[close] = calendar.close(day).astimezone(CENTRAL) + timedelta(minutes=45)
    if day.weekday() == 4:
        result["learning"] = datetime.combine(day, time(17), CENTRAL)
    return result


def _extract_output_text(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts: list[str] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            text = entry.get("text")
            if not isinstance(text, str):
                continue
            parts.append(text)
            stripped = text.strip()
            if stripped.startswith("{"):
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(parsed, dict) and isinstance(parsed.get("output"), str):
                    parts.append(parsed["output"])
        return "\n".join(parts)
    return str(raw)


def receipt(home: Path, session: str, day: date) -> str:
    try:
        session = str(UUID(session))
    except TypeError, ValueError, AttributeError:
        return "unknown"
    folder = home / ".codex/sessions" / day.strftime("%Y/%m/%d")
    paths = list(folder.glob(f"rollout-*-{session}.jsonl"))
    if len(paths) != 1:
        return "unknown"
    result = "unknown"
    with paths[0].open("rb") as stream:
        for line in stream:
            row = json.loads(line)
            item = row["payload"]
            if (
                row["type"] != "response_item"
                or item.get("type") != "custom_tool_call_output"
            ):
                continue
            output = _extract_output_text(item.get("output"))
            if "Drift command reached. Operation failed." in output:
                if "native planner bootstrap instructions changed" in output:
                    return "startup"
                if "action cites evidence outside its symbol" in output:
                    return "citation"
                if (
                    "NYSE calendar" in output
                    or "Alpaca calendar" in output
                    or "verified NYSE session" in output
                    or "unsupported calendar source" in output
                ):
                    return "calendar"
                if (
                    "planner input too large" in output
                    or "input_too_large" in output
                    or "turn/start: standalone Codex RPC failed (code -32602)" in output
                    or "turn/start: Codex RPC error -32602" in output
                ):
                    return "input_limit"
                return "failed"
            if "Timer verified. Drift operation failed" in output:
                return "failed"
            if "Timer verified. Drift operation deferred" in output:
                return "deferred"
            if "Timer verified. Drift operation succeeded" in output:
                result = "verified"
    return result


def outcome(
    phase: str, elapsed: timedelta, run: str | None, result: str, evidence: bool
) -> str:
    if elapsed < timedelta():
        return "scheduled"
    if run is None:
        return "missing" if elapsed >= timedelta(minutes=15) else "starting"
    if run in {"running", "starting", "queued", "preparing", "waiting"}:
        limit = 45 if phase == "learning" else 20
        return "late" if elapsed >= timedelta(minutes=limit) else "running"
    if run != "completed":
        return "failed"
    if result in {
        "failed",
        "startup",
        "citation",
        "calendar",
        "input_limit",
        "deferred",
    }:
        return result
    if not evidence:
        return "unsealed" if phase == "morning" else "unmarked"
    return "verified" if result == "verified" else "unknown"


def timers_ok(
    db: sqlite3.Connection,
    cfg: scheduled.Deployment,
    calendar: NYSECalendar,
    now: datetime,
) -> bool:
    rows = db.execute(
        """SELECT task_id, thread_id, project_id, prompt, enabled, thread_mode,
           runtime_mode, schedule_json FROM scheduled_tasks"""
    ).fetchall()
    tasks = {row[0]: row[1:] for row in rows}
    required = {b.task_id for name, b in cfg.tasks.items() if name != "early-close"}
    if not required <= tasks.keys() or set(tasks) - {
        b.task_id for b in cfg.tasks.values()
    }:
        return False
    if not set(FIXED) <= cfg.tasks.keys():
        return False
    for phase, binding in cfg.tasks.items():
        if phase == "early-close" and binding.task_id not in tasks:
            if any(
                d >= now.date() for d in calendar.early_closes if d.year == now.year
            ):
                return False
            continue
        thread, project, prompt, enabled, mode, runtime, spec = tasks[binding.task_id]
        schedule = json.loads(spec)
        if phase == "early-close":
            when = datetime.fromisoformat(schedule["runAt"])
            if when + timedelta(minutes=15) < now:
                continue
            if (
                schedule["type"] != "once"
                or due(calendar, when.astimezone(CENTRAL).date()).get(phase) != when
            ):
                return False
        elif schedule != {
            "type": "fixed_time",
            "timeOfDay": FIXED[phase],
            "weekdays": [5] if phase == "learning" else [1, 2, 3, 4, 5],
        }:
            return False
        if (thread, project, enabled, mode, runtime) != (
            cfg.owner_thread_id,
            cfg.project_id,
            1,
            "fresh_session",
            "approval-required",
        ) or hashlib.sha256(prompt.encode()).hexdigest() != binding.prompt_sha256:
            return False
    return (
        db.execute(
            """SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id=?
        AND project_id=? AND runtime_mode='approval-required' AND deleted_at IS NULL
        AND archived_at IS NULL""",
            (cfg.owner_thread_id, cfg.project_id),
        ).fetchone()
        is not None
    )


def snapshot(home: Path, now: datetime) -> dict[str, Any]:
    cfg = scheduled.Deployment.model_validate_json(
        (home / ".local/share/drift/scheduled.json").read_bytes()
    )
    database = home / ".t3/userdata/statev2.sqlite"
    today = now.date()
    with (
        whole_market.live_scope(cfg.state),
        closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db,
    ):
        window = active_window()
        ledger = SQLiteLedger.open_existing(cfg.state / whole.BOOK)
        events = verified_events_cached(ledger)
        if (
            window is None
            or events[0].entity_id != cfg.book_id
            or not whole_market.is_live_open(events)
        ):
            raise ValueError("unexpected simulation book")
        packet, *_ = replay(events)
        calendar = window.calendar
        db.execute("BEGIN")
        tasks = timers_ok(db, cfg, calendar, now)
        phases = {}
        trade_day = today in window.observation_dates
        todays = [e for e in events if e.timestamp.astimezone(CENTRAL).date() == today]
        marks = [e for e in events if e.event_type == MARK]
        nav = marked = daily_return = None
        if marks:
            last = marks[-1]
            through = events[: events.index(last) + 1]
            report = whole._object(
                PortfolioManager(ledger)._report_from_events(through, last.timestamp)
            )
            day = date.fromisoformat(str(report["book_session"]))
            value = scheduled._closing_nav(report, day, through)
            if value is not None:
                marked, nav = day.isoformat(), str(value)
                if day == today:
                    returns = scheduled._closing_returns(
                        PortfolioManager(ledger),
                        through,
                        day,
                        last.timestamp,
                        value,
                        report,
                    )
                    if returns["daily_portfolio"] is not None:
                        daily_return = str(returns["daily_portfolio"])
        for phase, when in due(calendar, today).items():
            if phase not in cfg.tasks:
                phases[phase] = "missing"
                continue
            binding = cfg.tasks[phase]
            runs = db.execute(
                """SELECT r.status,json_extract(a.payload_json,'$.nativeThreadId')
                FROM orchestration_v2_projection_runs r
                JOIN orchestration_v2_projection_messages m ON m.thread_id=r.thread_id
                AND m.message_id=json_extract(r.payload_json,'$.userMessageId')
                LEFT JOIN orchestration_v2_projection_run_attempts a
                ON a.run_id=r.run_id
                AND a.thread_id=r.thread_id
                WHERE r.thread_id=? AND m.role='user'
                AND json_extract(m.payload_json,'$.scheduledTaskId')=?
                AND m.message_id LIKE 'scheduled-task-message:' || ? || ':%:scheduled'
                AND julianday(r.requested_at) >= julianday(?)
                AND julianday(r.requested_at) <= julianday(?)
                ORDER BY r.requested_at DESC,a.attempt_ordinal DESC LIMIT 1""",
                (
                    cfg.owner_thread_id,
                    binding.task_id,
                    binding.task_id,
                    when.isoformat(),
                    now.isoformat(),
                ),
            ).fetchone()
            run, session = runs if runs else (None, None)
            result = (
                receipt(home, str(session), today) if run == "completed" else "unknown"
            )
            if phase == "morning":
                evidence = today in packet.settlement_only_dates or any(
                    e.event_type == PROSPECTIVE_SEAL for e in todays
                )
            else:
                evidence = marked == today.isoformat()
            phases[phase] = outcome(phase, now - when, run, result, evidence)
        actions = None
        if trade_day and phases.get("morning") == "verified":
            (plan,) = (
                plan
                for seal, plan in whole._sealed_plans(events, now)
                if seal.timestamp.astimezone(CENTRAL).date() == today
            )
            actions = {
                kind: sum(leg.proposal.action == kind for leg in plan.actions)
                for kind in ("buy", "sell", "hold")
            }
        return dict(
            actions=actions,
            daily_return=daily_return,
            day=today.isoformat(),
            tasks=tasks,
            phases=phases,
            nav=nav,
            marked=marked,
            decision=trade_day,
            window=today <= max(window.all_dates),
            reviews=sum(e.event_type == PROSPECTIVE_REVIEW for e in todays),
            fills=sum(
                e.event_type == FILL
                and whole._object(thaw(e.payload))["status"] == "filled"
                for e in todays
            ),
        )


def collect() -> None:
    now = datetime.now(CENTRAL)
    data: dict[str, Any] = {"checked": int(now.timestamp())}
    try:
        info = subprocess.check_output(
            [
                "systemctl",
                "--user",
                "show",
                "t3code.service",
                "-p",
                "ActiveState",
                "-p",
                "InvocationID",
                "-p",
                "NRestarts",
            ],
            env={**os.environ, "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"},
            text=True,
            timeout=8,
        )
        service = dict(line.split("=", 1) for line in info.splitlines())
        data.update(
            active=service["ActiveState"] == "active",
            instance=service["InvocationID"],
            restarts=int(service["NRestarts"]),
        )
    except OSError, subprocess.SubprocessError, KeyError, ValueError:
        data.update(active=False)
    try:
        swap = [
            line.split() for line in Path("/proc/swaps").read_text().splitlines()[1:]
        ]
        data["reserve"] = (
            sum(int(row[2]) for row in swap if row[0].startswith("/dev/zram"))
            >= 1024000
        )
        data.update(snapshot(Path.home(), now))
    except Exception:
        data.update(unavailable=True)
    print(json.dumps(data))


if __name__ == "__main__":
    collect()
