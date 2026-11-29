"""Experimental official-source cache; never connects to a portfolio or model."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx

from drift.information.collect import collect, collect_sec_exhibit, collect_sec_text
from drift.information.workflow import Store, changes, decision_context, review


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    download = commands.add_parser("collect")
    download.add_argument("source", choices=("sec", "fed", "bls"))
    download.add_argument("--symbol")
    filing = commands.add_parser("collect-filing")
    filing.add_argument("--event-id", required=True)
    exhibit = commands.add_parser("collect-exhibit")
    exhibit.add_argument("--event-id", required=True)
    show = commands.add_parser("review")
    show.add_argument("--mode", choices=("daily", "reassessment"), required=True)
    show.add_argument("--event-id")
    show.add_argument("--as-of")
    show.add_argument("--context", type=Path)
    updates = commands.add_parser("changes")
    updates.add_argument("--since", required=True)
    updates.add_argument("--as-of")
    args = parser.parse_args()
    with Store(args.state / "research.sqlite") as store:
        if args.command in {"collect", "collect-filing", "collect-exhibit"}:
            with httpx.Client(
                timeout=20, follow_redirects=False, trust_env=False
            ) as client:
                if args.command == "collect":
                    result = collect(
                        store, args.source, symbol=args.symbol, client=client
                    )
                elif args.command == "collect-filing":
                    result = collect_sec_text(store, args.event_id, client=client)
                else:
                    result = collect_sec_exhibit(store, args.event_id, client=client)
        elif args.command == "review":
            when = (
                datetime.fromisoformat(args.as_of) if args.as_of else datetime.now(UTC)
            )
            if args.context:
                context = json.loads(args.context.read_text(encoding="utf-8"))
                if not isinstance(context, dict):
                    raise ValueError("decision context must be a JSON object")
                result = decision_context(
                    store, context, when, args.mode, event_id=args.event_id
                )
            else:
                result = review(store, when, args.mode, event_id=args.event_id)
        else:
            when = (
                datetime.fromisoformat(args.as_of) if args.as_of else datetime.now(UTC)
            )
            result = {
                "event_ids": changes(store, datetime.fromisoformat(args.since), when)
            }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
