"""Offline shared attempt authority for two study books, not a live adapter.

The authority is local to one fixed study directory; restoration on the same
inode is not detected. A future live adapter must bind its frozen protocol to
that directory, prevent bypass, revalidate both ledger heads before a request,
and preserve the billing gate.
An interruption before commit can roll back. After commit, an attempt remains
consumed even if no result reaches the caller; inspect the authority before retrying.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from drift.domain.events import AuditEvent
from drift.historical.replay import assert_isolated
from drift.information.decision import _book
from drift.information.study_model import _study_attempt_days
from drift.manager.book import (
    INFORMATION_COST_CONFIG,
    INFORMATION_REQUEST_ATTEMPT,
    INGEST,
    MARK,
    OPENED,
    replay,
    take_snapshot,
    thaw,
)
from drift.manager.models import INFORMATION_POST_CLOSE

Arm = Literal["research", "price"]

_TABLES = {
    "books": (
        "CREATE TABLE books (arm TEXT PRIMARY KEY, path TEXT NOT NULL, "
        "device INTEGER NOT NULL, inode INTEGER NOT NULL, opening TEXT NOT NULL)"
    ),
    "attempts": (
        "CREATE TABLE attempts (day TEXT NOT NULL, arm TEXT NOT NULL, "
        "review_hash TEXT NOT NULL, attempt_hash TEXT NOT NULL, "
        "context_hash TEXT NOT NULL, PRIMARY KEY (day, arm))"
    ),
    "dispatches": (
        "CREATE TABLE dispatches (day TEXT NOT NULL, arm TEXT NOT NULL, "
        "review_hash TEXT NOT NULL, attempt_hash TEXT NOT NULL, "
        "context_hash TEXT NOT NULL, PRIMARY KEY (day, arm))"
    ),
    "completions": (
        "CREATE TABLE completions (day TEXT NOT NULL, arm TEXT NOT NULL, "
        "response_id TEXT NOT NULL UNIQUE, receipt_json TEXT NOT NULL, "
        "receipt_hash TEXT NOT NULL, PRIMARY KEY (day, arm))"
    ),
    "authority": (
        "CREATE TABLE authority (path TEXT NOT NULL, device INTEGER NOT NULL, "
        "inode INTEGER NOT NULL)"
    ),
}
_TRIGGERS = {
    f"{table}_no_{operation.lower()}": (
        table,
        f"CREATE TRIGGER {table}_no_{operation.lower()} "
        f"BEFORE {operation} ON {table} BEGIN "
        "SELECT RAISE(ABORT, 'budget is append-only'); END",
    )
    for table, operations in {
        "books": ("INSERT", "UPDATE", "DELETE"),
        "authority": ("INSERT", "UPDATE", "DELETE"),
        "attempts": ("UPDATE", "DELETE"),
        "dispatches": ("UPDATE", "DELETE"),
        "completions": ("UPDATE", "DELETE"),
    }.items()
    for operation in operations
}
_TRIGGERS["attempts_no_replace"] = (
    "attempts",
    "CREATE TRIGGER attempts_no_replace BEFORE INSERT ON attempts "
    "WHEN EXISTS (SELECT 1 FROM attempts WHERE day = NEW.day AND arm = NEW.arm) "
    "BEGIN SELECT RAISE(ABORT, 'budget is append-only'); END",
)
_TRIGGERS["dispatches_no_replace"] = (
    "dispatches",
    "CREATE TRIGGER dispatches_no_replace BEFORE INSERT ON dispatches "
    "WHEN EXISTS (SELECT 1 FROM dispatches WHERE day = NEW.day AND arm = NEW.arm) "
    "BEGIN SELECT RAISE(ABORT, 'budget is append-only'); END",
)
_TRIGGERS["completions_no_replace"] = (
    "completions",
    "CREATE TRIGGER completions_no_replace BEFORE INSERT ON completions "
    "WHEN EXISTS (SELECT 1 FROM completions WHERE "
    "(day = NEW.day AND arm = NEW.arm) OR response_id = NEW.response_id) "
    "BEGIN SELECT RAISE(ABORT, 'budget is append-only'); END",
)


def _verify_budget_schema(db: sqlite3.Connection) -> None:
    rows = db.execute(
        "SELECT type, name, tbl_name, sql FROM main.sqlite_schema "
        "WHERE name NOT LIKE 'sqlite_%'"
    ).fetchall()
    expected = {("table", name, name, sql) for name, sql in _TABLES.items()}
    expected |= {
        ("trigger", name, table, sql) for name, (table, sql) in _TRIGGERS.items()
    }
    if set(rows) != expected:
        raise ValueError("invalid budget schema")


def _book_identity(path: Path) -> tuple[str, int, int, str]:
    path = path.resolve(strict=True)
    ledger, _ = _book(path)
    events = ledger.verified_events()
    _, mandate, *_ = replay(events)
    if INFORMATION_POST_CLOSE not in mandate.acknowledgements:
        raise ValueError("isolated study mandate required")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("study book must be a singly linked regular file")
    return str(path), info.st_dev, info.st_ino, events[0].event_hash


def _open_budget(path: Path) -> sqlite3.Connection:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("invalid budget file")
    assert_isolated(path.parent)
    if path.resolve().is_relative_to(Path(__file__).resolve().parents[3]):
        raise ValueError("budget must be outside the source tree")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)


def create_budget(path: Path, *, research_book: Path, price_book: Path) -> None:
    """Create an offline authority bound to two existing separate study files."""
    assert_isolated(path.parent)
    if path.resolve().is_relative_to(Path(__file__).resolve().parents[3]):
        raise ValueError("budget must be outside the source tree")
    research = _book_identity(research_book)
    price = _book_identity(price_book)
    if research[1:3] == price[1:3]:
        raise ValueError("distinct study books required")
    root = path.parent.resolve()
    if (
        path.name != "budget.sqlite"
        or Path(research[0]) != root / "research" / "book.sqlite"
        or Path(price[0]) != root / "price" / "book.sqlite"
    ):
        raise ValueError("invalid study authority location or book layout")
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    info = path.stat()
    with closing(_open_budget(path)) as db:
        with db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            for sql in _TABLES.values():
                db.execute(sql)
            db.execute(
                "INSERT INTO authority VALUES (?, ?, ?)",
                (str(path.resolve()), info.st_dev, info.st_ino),
            )
            db.executemany(
                "INSERT INTO books VALUES (?, ?, ?, ?, ?)",
                [("research", *research), ("price", *price)],
            )
            for _, sql in _TRIGGERS.values():
                db.execute(sql)


def reserve_pair_attempt(path: Path, arm: Arm, cutoff: datetime) -> dict[str, str]:
    """Consume an arm's daily attempt against its already reserved book review."""
    if arm not in ("research", "price"):
        raise ValueError("invalid study arm")
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("timezone-aware study cutoff required")
    cutoff = cutoff.astimezone(UTC)
    with closing(_open_budget(path)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        _verify_budget_schema(db)
        row = db.execute(
            "SELECT path, device, inode, opening FROM books WHERE arm = ?", (arm,)
        ).fetchone()
        if row is None:
            raise ValueError("budget arm is missing")
        book_path = Path(row[0])
        if _book_identity(book_path) != tuple(row):
            raise ValueError("registered study book changed")
        db.execute(
            "ATTACH DATABASE ? AS study_book", (book_path.as_uri() + "?mode=rw",)
        )
        db.execute("BEGIN IMMEDIATE")
        _verify_budget_schema(db)
        info = path.stat()
        authority = db.execute("SELECT path, device, inode FROM authority").fetchall()
        if authority != [(str(path.resolve()), info.st_dev, info.st_ino)]:
            raise ValueError("budget authority changed")
        current_row = db.execute(
            "SELECT path, device, inode, opening FROM books WHERE arm = ?", (arm,)
        ).fetchone()
        if current_row != row:
            raise ValueError("budget arm changed")
        if _book_identity(book_path) != tuple(row):
            raise ValueError("registered study book changed")
        ledger, _ = _book(book_path)
        events = ledger.verified_events()
        packet, mandate, *_ = replay(events)
        days = _study_attempt_days(events, packet, mandate, book_path)
        day = cutoff.date().isoformat()
        if day not in days or events[-1].event_type != INFORMATION_REQUEST_ATTEMPT:
            raise ValueError("current reserved study review required")
        attempt = events[-1]
        review = events[-2]
        payload = thaw(attempt.payload)
        review_payload = thaw(review.payload)
        if arm == "price":
            from drift.information.price_context import validate_first_price_review

            validate_first_price_review(events[:-1])
        else:
            context = review_payload.get("context")
            if (
                review_payload.get("arm") == "price"
                or not isinstance(context, dict)
                or not isinstance(context.get("research_information"), dict)
            ):
                raise ValueError("research review required for research arm")
        if review.timestamp != cutoff or payload.get("session_day") != day:
            raise ValueError("reserved study cutoff does not match")
        context_hash = payload.get("context_sha256")
        if not isinstance(context_hash, str):
            raise ValueError("reserved context is missing")
        try:
            db.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?)",
                (day, arm, review.event_hash, attempt.event_hash, context_hash),
            )
        except sqlite3.IntegrityError:
            raise ValueError("study arm already attempted for this session") from None
        if ledger.verified_events()[-1].event_hash != attempt.event_hash:
            raise ValueError("study book changed during reservation")
        if _book_identity(book_path) != tuple(row):
            raise ValueError("registered study book changed")
    return {
        "arm": arm,
        "review_hash": review.event_hash,
        "attempt_hash": attempt.event_hash,
        "context_sha256": context_hash,
    }


def _reviewed_prices_match(
    price_context: Mapping[str, object],
    research_context: Mapping[str, object],
    citation_map: dict[str, str],
) -> bool:
    """Compare price rows actually present in the saved public review contexts."""
    price_rows = price_context.get("evidence")
    research_rows = research_context.get("evidence")
    if not isinstance(price_rows, list) or not isinstance(research_rows, list):
        raise ValueError("invalid reviewed price evidence")
    left: list[tuple[str, ...]] = []
    right: list[tuple[str, ...]] = []
    for row in price_rows:
        if not isinstance(row, dict):
            raise ValueError("invalid reviewed price evidence")
        alias = row.get("evidence_id")
        if not isinstance(alias, str) or alias not in citation_map:
            raise ValueError("invalid reviewed price evidence")
        values = (
            citation_map[alias],
            row.get("symbol"),
            row.get("price"),
            row.get("role"),
            row.get("observed_at"),
            row.get("available_at"),
        )
        if not all(isinstance(value, str) for value in values):
            raise ValueError("invalid reviewed price evidence")
        left.append(tuple(str(value) for value in values))
    for row in research_rows:
        if not isinstance(row, dict):
            raise ValueError("invalid reviewed price evidence")
        if row.get("kind") != "observation":
            if row.get("price") is not None or row.get("price_role") is not None:
                raise ValueError("invalid reviewed price evidence")
            continue
        research_values = (
            row.get("evidence_id"),
            row.get("symbol"),
            row.get("price"),
            row.get("price_role"),
            row.get("observed_at"),
            row.get("available_at"),
        )
        if not all(isinstance(value, str) for value in research_values):
            raise ValueError("invalid reviewed price evidence")
        right.append(tuple(str(value) for value in research_values))
    return (
        len(left) == len(set(left))
        and len(right) == len(set(right))
        and set(left) == set(right)
    )


def _require_initial_research(
    prior: tuple[AuditEvent, ...], context: Mapping[str, object], cutoff: datetime
) -> None:
    if any(
        event.event_type not in (OPENED, INGEST, MARK, INFORMATION_COST_CONFIG)
        or event.timestamp > cutoff
        or (event.event_type == MARK and thaw(event.payload).get("fill") is not None)
        for event in prior
    ):
        raise ValueError("research arm requires initial book history")
    opening_packet, _, _, _, _, kernel = replay(prior)
    state = take_snapshot(kernel, opening_packet)
    book = context.get("book")
    if (
        prior[0].timestamp != opening_packet.sessions[0].opened_at
        or not isinstance(state, dict)
        or state.get("cash") != opening_packet.portfolio_context.cash
        or state.get("holdings") != []
        or not isinstance(book, dict)
        or book.get("cash") != opening_packet.portfolio_context.cash
        or book.get("holdings") != []
        or context.get("decisions") != []
        or context.get("feedback") != []
        or context.get("reflections") != []
    ):
        raise ValueError("research arm requires initial book state")


def _paired_state(
    db: sqlite3.Connection,
    path: Path,
    rows: list[tuple[object, ...]],
    books: dict[str, tuple[object, ...]],
    cutoff: datetime,
) -> dict[str, dict[str, object]]:
    """Validate both book heads and review contexts while SQLite locks are held."""
    from drift.information.price_context import validate_first_price_review
    from drift.information.study_matching import compare_price_inputs

    _verify_budget_schema(db)
    info = path.stat()
    if db.execute("SELECT path, device, inode FROM authority").fetchall() != [
        (str(path.resolve()), info.st_dev, info.st_ino)
    ]:
        raise ValueError("budget authority changed")
    if (
        db.execute(
            "SELECT arm, path, device, inode, opening FROM books ORDER BY arm"
        ).fetchall()
        != rows
    ):
        raise ValueError("registered study books changed")
    day = cutoff.date().isoformat()
    attempts = db.execute(
        "SELECT arm, review_hash, attempt_hash, context_hash "
        "FROM attempts WHERE day = ?",
        (day,),
    ).fetchall()
    reserved = {row[0]: tuple(row[1:]) for row in attempts}
    if len(attempts) != 2 or set(reserved) != {"price", "research"}:
        raise ValueError("both study arms require shared attempts")
    reviews: dict[str, dict[str, object]] = {}
    citation_map: dict[str, str] = {}
    for name in ("price", "research"):
        identity = books[name]
        book_path = Path(str(identity[0]))
        if _book_identity(book_path) != identity:
            raise ValueError("registered study book changed")
        ledger, _ = _book(book_path)
        events = ledger.verified_events()
        if events[-1].event_hash != reserved[name][1]:
            raise ValueError("study ledger head changed after reservation")
        packet, mandate, *_ = replay(events)
        if day not in _study_attempt_days(events, packet, mandate, book_path):
            raise ValueError("invalid study attempt")
        review, attempt = events[-2:]
        payload = thaw(review.payload)
        context = payload.get("context")
        if (
            review.timestamp != cutoff
            or review.event_hash != reserved[name][0]
            or attempt.event_hash != reserved[name][1]
            or payload.get("context_sha256") != reserved[name][2]
            or not isinstance(context, dict)
        ):
            raise ValueError("reserved study review changed")
        if name == "price":
            citation_map = validate_first_price_review(events[:-1])
        elif payload.get("arm") == "price" or not isinstance(
            context.get("research_information"), dict
        ):
            raise ValueError("research review required for research arm")
        else:
            _require_initial_research(events[:-2], context, cutoff)
        reviews[name] = {
            "context": context,
            "symbol": payload.get("symbol"),
            "proposal_id": payload.get("proposal_id"),
            "as_of": cutoff.isoformat(),
            "attempt_at": attempt.timestamp.isoformat(),
            "next_open": min(
                session.opened_at
                for session in packet.sessions
                if session.opened_at > cutoff
            ).isoformat(),
            "review_hash": review.event_hash,
            "attempt_hash": attempt.event_hash,
            "context_sha256": reserved[name][2],
        }
    if reviews["price"]["symbol"] != reviews["research"]["symbol"]:
        raise ValueError("paired review symbols differ")
    price_context = reviews["price"]["context"]
    research_context = reviews["research"]["context"]
    if (
        not isinstance(price_context, dict)
        or not isinstance(research_context, dict)
        or not _reviewed_prices_match(price_context, research_context, citation_map)
    ):
        raise ValueError("paired reviewed price inputs differ")
    match = compare_price_inputs(
        Path(str(books["research"][0])), Path(str(books["price"][0])), cutoff
    )
    if match.get("status") != "matched_provisional":
        raise ValueError("paired price inputs are not provisionally matched")
    return reviews


@contextmanager
def _paired_request_transaction(
    path: Path, arm: Arm, cutoff: datetime
) -> Iterator[tuple[dict[str, object], sqlite3.Connection]]:
    """Consume one offline dispatch and hold both books during snapshot use.

    No model is called. A dispatch is spent before the context is yielded, even
    if a later check or caller fails. This is not evidence of source rights,
    origin, actual time, or a later model request using this snapshot.
    """
    if arm not in ("research", "price"):
        raise ValueError("invalid study arm")
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("timezone-aware study cutoff required")
    cutoff = cutoff.astimezone(UTC)
    with closing(_open_budget(path)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        _verify_budget_schema(db)
        rows = db.execute(
            "SELECT arm, path, device, inode, opening FROM books ORDER BY arm"
        ).fetchall()
        books = {row[0]: tuple(row[1:]) for row in rows}
        if len(rows) != 2 or set(books) != {"price", "research"}:
            raise ValueError("invalid paired study books")
        root = path.parent.resolve()
        for name in ("price", "research"):
            identity = books[name]
            book_path = Path(identity[0])
            if (
                book_path != root / name / "book.sqlite"
                or _book_identity(book_path) != identity
            ):
                raise ValueError("registered study book changed")
            db.execute(
                f"ATTACH DATABASE ? AS {name}_book",
                (book_path.as_uri() + "?mode=rw",),
            )
        db.execute("BEGIN IMMEDIATE")
        reviews = _paired_state(db, path, rows, books, cutoff)
        selected = reviews[arm]
        try:
            db.execute(
                "INSERT INTO dispatches VALUES (?, ?, ?, ?, ?)",
                (
                    cutoff.date().isoformat(),
                    arm,
                    selected["review_hash"],
                    selected["attempt_hash"],
                    selected["context_sha256"],
                ),
            )
        except sqlite3.IntegrityError:
            raise ValueError("study arm already dispatched for this session") from None
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        reviews = _paired_state(db, path, rows, books, cutoff)
        selected = reviews[arm]
        dispatch = db.execute(
            "SELECT review_hash, attempt_hash, context_hash FROM dispatches "
            "WHERE day = ? AND arm = ?",
            (cutoff.date().isoformat(), arm),
        ).fetchone()
        if dispatch != (
            selected["review_hash"],
            selected["attempt_hash"],
            selected["context_sha256"],
        ):
            raise ValueError("study dispatch changed")
        yield {"arm": arm, **selected}, db


@contextmanager
def paired_request_snapshot(
    path: Path, arm: Arm, cutoff: datetime
) -> Iterator[dict[str, object]]:
    """Consume a dispatch and hold both books while using one offline snapshot."""
    with _paired_request_transaction(path, arm, cutoff) as (snapshot, _):
        yield snapshot
