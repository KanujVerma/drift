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
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from drift.historical.replay import assert_isolated
from drift.information.decision import _book
from drift.information.study_model import _study_attempt_days
from drift.manager.book import INFORMATION_REQUEST_ATTEMPT, replay, thaw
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
    }.items()
    for operation in operations
}
_TRIGGERS["attempts_no_replace"] = (
    "attempts",
    "CREATE TRIGGER attempts_no_replace BEFORE INSERT ON attempts "
    "WHEN EXISTS (SELECT 1 FROM attempts WHERE day = NEW.day AND arm = NEW.arm) "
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
