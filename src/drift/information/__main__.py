"""Experimental official-source cache and scripted simulation review."""

from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx

from drift.information.collect import (
    collect,
    collect_sec_exhibit,
    collect_sec_history,
    collect_sec_text,
)
from drift.information.decision import prepare_review, submit_reviewed_proposal
from drift.information.workflow import Store, changes, decision_context, review
from drift.manager.models import InvestmentProposal


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    download = commands.add_parser("collect")
    download.add_argument("source", choices=("sec", "fed", "bls"))
    download.add_argument("--symbol")
    history = commands.add_parser("collect-sec-history")
    history.add_argument("--symbol", required=True)
    history.add_argument("--max-pages", type=int, default=5)
    history.add_argument("--restart", action="store_true")
    filing = commands.add_parser("collect-filing")
    filing.add_argument("--event-id", required=True)
    exhibit = commands.add_parser("collect-exhibit")
    exhibit.add_argument("--event-id", required=True)
    show = commands.add_parser("review")
    show.add_argument("--mode", choices=("daily", "reassessment"), required=True)
    show.add_argument("--event-id")
    show.add_argument("--as-of")
    show.add_argument("--context", type=Path)
    prepare = commands.add_parser("prepare-decision")
    prepare.add_argument("--book", type=Path, required=True)
    prepare.add_argument("--proposal-id", type=UUID, required=True)
    prepare.add_argument("--as-of", required=True)
    prepare.add_argument("--mode", choices=("daily", "reassessment"), required=True)
    prepare.add_argument("--symbol", required=True)
    prepare.add_argument("--event-id")
    submit = commands.add_parser("submit-decision")
    submit.add_argument("--book", type=Path, required=True)
    submit.add_argument("--proposal", type=Path, required=True)
    updates = commands.add_parser("changes")
    updates.add_argument("--since", required=True)
    updates.add_argument("--as-of")
    args = parser.parse_args()
    contact = os.environ.get("DRIFT_SEC_CONTACT")
    if args.command == "submit-decision":
        proposal = InvestmentProposal.model_validate_json(args.proposal.read_bytes())
        print(json.dumps(submit_reviewed_proposal(args.book, proposal), indent=2))
        return
    with Store(args.state / "research.sqlite") as store:
        if args.command in {
            "collect",
            "collect-sec-history",
            "collect-filing",
            "collect-exhibit",
        }:
            with httpx.Client(
                timeout=20, follow_redirects=False, trust_env=False
            ) as client:
                if args.command == "collect":
                    result = collect(
                        store,
                        args.source,
                        symbol=args.symbol,
                        client=client,
                        contact=contact,
                    )
                elif args.command == "collect-sec-history":
                    result = collect_sec_history(
                        store,
                        args.symbol,
                        client=client,
                        max_pages=args.max_pages,
                        restart=args.restart,
                        contact=contact,
                    )
                elif args.command == "collect-filing":
                    result = collect_sec_text(
                        store, args.event_id, client=client, contact=contact
                    )
                else:
                    result = collect_sec_exhibit(
                        store, args.event_id, client=client, contact=contact
                    )
        elif args.command == "prepare-decision":
            result = prepare_review(
                store,
                args.book,
                args.proposal_id,
                datetime.fromisoformat(args.as_of),
                args.mode,
                symbol=args.symbol,
                event_id=args.event_id,
            )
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
