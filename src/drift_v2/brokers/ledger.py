"""SQLite WAL virtual-sleeve ledger enforcing risk, T+1 cash settlement, and disjoint tickers."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import exchange_calendars as xcals
from pydantic import BaseModel, ConfigDict

from drift_v2.brokers.protocol import (
    ACTIVE_ORDER_STATES,
    TERMINAL_ORDER_STATES,
    AccountTradingType,
    OrderRecord,
    OrderSide,
    OrderSpec,
    OrderState,
    OrderType,
    TimeInForce,
)

_XNYS_CALENDAR: Any | None = None
_ACTIVE_STATE_VALUES: tuple[str, ...] = tuple(sorted(s.value for s in ACTIVE_ORDER_STATES))
_ORDER_RATE_KEY = "ORDER_RATE_TIMESTAMPS"
_GLOBAL_HALT_KEY = "GLOBAL_HALT"
_SLEEVE_HALT_PREFIX = "SLEEVE_HALT:"
_PENDING_APPROVAL_PREFIX = "PENDING_APPROVAL:"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _dec(value: str | None) -> Decimal:
    if value is None or value == "":
        return Decimal("0")
    return Decimal(value)


def _dec_str(value: Decimal) -> str:
    return format(value, "f")


def _get_xnys() -> Any:
    global _XNYS_CALENDAR
    if _XNYS_CALENDAR is None:
        _XNYS_CALENDAR = xcals.get_calendar("XNYS")
    return _XNYS_CALENDAR


def next_trading_day(trade_date: date) -> date:
    """Return the next NYSE trading day (T+1) using exchange-calendars with weekday fallback."""
    cal = _get_xnys()
    candidate = trade_date + timedelta(days=1)
    for _ in range(10):
        try:
            if bool(cal.is_session(candidate.isoformat())):
                return candidate
        except Exception:
            if candidate.weekday() < 5:
                return candidate
        candidate += timedelta(days=1)
    raise RuntimeError(f"Could not find next NYSE trading day after {trade_date}")


class LedgerRejectionError(RuntimeError):
    """Order or operation rejected by virtual-sleeve risk/settlement invariants."""


class GFVRiskError(LedgerRejectionError):
    """Buy order blocked because settled cash is insufficient (T+1 GFV prevention)."""


class DisjointTickerError(LedgerRejectionError):
    """Symbol is already held or pending in another active sleeve (1099-B parity)."""


class ExposureLimitError(LedgerRejectionError):
    """Order plus open reserved notional exceeds sleeve max_gross_exposure."""


class PendingApprovalBlockedError(LedgerRejectionError):
    """Dependent or same-leg order blocked while another order awaits Robinhood approval."""


class RateLimitError(LedgerRejectionError):
    """Persisted rolling-window order rate limit exceeded."""


class SleeveState(BaseModel):
    model_config = ConfigDict(frozen=True)

    sleeve_id: str
    paradigm: str
    peak_nav: Decimal
    session_start_nav: Decimal
    session_date: date
    allocated_cash: Decimal
    settled_cash: Decimal
    status: str
    short_hold: bool
    account_trading_type: AccountTradingType = "cash"
    max_drawdown_pct: Decimal
    max_daily_loss_pct: Decimal
    max_gross_exposure: Decimal
    updated_at: datetime


class VirtualSleeveLedger:
    """Durable SQLite WAL ledger shared across all virtual trading sleeves."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        default_account_trading_type: AccountTradingType = "cash",
    ) -> None:
        self.db_path = Path(db_path)
        self.default_account_trading_type: AccountTradingType = default_account_trading_type
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_and_migrate()

    def _configure_and_migrate(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.execute("PRAGMA synchronous=FULL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sleeves (
                sleeve_id TEXT PRIMARY KEY,
                paradigm TEXT NOT NULL,
                peak_nav TEXT NOT NULL,
                session_start_nav TEXT NOT NULL,
                session_date TEXT NOT NULL,
                allocated_cash TEXT NOT NULL,
                settled_cash TEXT NOT NULL,
                status TEXT NOT NULL,
                short_hold INTEGER NOT NULL DEFAULT 0,
                account_trading_type TEXT NOT NULL DEFAULT 'cash',
                max_drawdown_pct TEXT NOT NULL DEFAULT '0.15',
                max_daily_loss_pct TEXT NOT NULL DEFAULT '0.03',
                max_gross_exposure TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS unsettled_cash (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sleeve_id TEXT NOT NULL REFERENCES sleeves(sleeve_id),
                amount TEXT NOT NULL,
                settle_date TEXT NOT NULL,
                source_order_id TEXT NOT NULL,
                settled INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS sleeve_positions (
                sleeve_id TEXT NOT NULL REFERENCES sleeves(sleeve_id),
                symbol TEXT NOT NULL,
                qty TEXT NOT NULL,
                avg_cost TEXT NOT NULL,
                PRIMARY KEY (sleeve_id, symbol)
            );

            CREATE TABLE IF NOT EXISTS orders (
                client_order_id TEXT PRIMARY KEY,
                sleeve_id TEXT NOT NULL REFERENCES sleeves(sleeve_id),
                broker_order_id TEXT,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                order_type TEXT NOT NULL,
                qty TEXT,
                notional TEXT,
                limit_price TEXT,
                time_in_force TEXT NOT NULL DEFAULT 'day',
                state TEXT NOT NULL,
                filled_qty TEXT NOT NULL DEFAULT '0',
                filled_avg_price TEXT,
                reserved_notional TEXT NOT NULL DEFAULT '0',
                depends_on_client_order_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS events_seen (
                source TEXT NOT NULL,
                dedup_key TEXT NOT NULL,
                received_at TEXT NOT NULL,
                PRIMARY KEY (source, dedup_key)
            );

            CREATE TABLE IF NOT EXISTS risk_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                kind TEXT NOT NULL,
                sleeve_id TEXT,
                payload_json TEXT NOT NULL
            );
            """
        )
        cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(sleeves);").fetchall()
        }
        if "account_trading_type" not in cols:
            self._conn.execute(
                "ALTER TABLE sleeves "
                "ADD COLUMN account_trading_type TEXT NOT NULL DEFAULT 'cash';"
            )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> VirtualSleeveLedger:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _begin(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE;")

    def _commit(self) -> None:
        self._conn.execute("COMMIT;")

    def _rollback(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK;")

    def _audit(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        sleeve_id: str | None = None,
        ts: datetime | None = None,
    ) -> None:
        timestamp = (ts or _utc_now()).isoformat()
        self._conn.execute(
            "INSERT INTO audit_log (ts, kind, sleeve_id, payload_json) VALUES (?, ?, ?, ?)",
            (timestamp, kind, sleeve_id, json.dumps(payload, sort_keys=True, default=str)),
        )

    def append_audit(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        sleeve_id: str | None = None,
        ts: datetime | None = None,
    ) -> None:
        self._begin()
        try:
            self._audit(kind, payload, sleeve_id=sleeve_id, ts=ts)
            self._commit()
        except Exception:
            self._rollback()
            raise

    def audit_entries(self, kind: str | None = None) -> list[dict[str, Any]]:
        if kind is None:
            rows = self._conn.execute(
                "SELECT seq, ts, kind, sleeve_id, payload_json FROM audit_log ORDER BY seq ASC"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT seq, ts, kind, sleeve_id, payload_json "
                "FROM audit_log WHERE kind = ? ORDER BY seq ASC",
                (kind,),
            ).fetchall()
        return [
            {
                "seq": int(r["seq"]),
                "ts": str(r["ts"]),
                "kind": str(r["kind"]),
                "sleeve_id": r["sleeve_id"],
                "payload": json.loads(str(r["payload_json"])),
            }
            for r in rows
        ]

    def register_sleeve(
        self,
        sleeve_id: str,
        paradigm: str,
        allocated_cash: Decimal,
        *,
        session_date: date,
        max_gross_exposure: Decimal | None = None,
        short_hold: bool = False,
        account_trading_type: AccountTradingType | None = None,
        max_drawdown_pct: Decimal = Decimal("0.15"),
        max_daily_loss_pct: Decimal = Decimal("0.03"),
    ) -> SleeveState:
        if allocated_cash <= 0:
            raise ValueError("allocated_cash must be > 0")
        trading_type: AccountTradingType = (
            account_trading_type
            if account_trading_type is not None
            else self.default_account_trading_type
        )
        exposure = max_gross_exposure if max_gross_exposure is not None else allocated_cash
        now = _utc_now().isoformat()
        self._begin()
        try:
            row = self._conn.execute(
                "SELECT * FROM sleeves WHERE sleeve_id = ?", (sleeve_id,)
            ).fetchone()
            if row is not None:
                if str(row["paradigm"]) != paradigm:
                    raise ValueError(
                        f"Sleeve {sleeve_id} already registered as "
                        f"{row['paradigm']}, not {paradigm}"
                    )
                self._commit()
                return self._row_to_sleeve(row)
            self._conn.execute(
                """
                INSERT INTO sleeves (
                    sleeve_id, paradigm, peak_nav, session_start_nav, session_date,
                    allocated_cash, settled_cash, status, short_hold, account_trading_type,
                    max_drawdown_pct, max_daily_loss_pct, max_gross_exposure, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?)
                """,
                (
                    sleeve_id,
                    paradigm,
                    _dec_str(allocated_cash),
                    _dec_str(allocated_cash),
                    session_date.isoformat(),
                    _dec_str(allocated_cash),
                    _dec_str(allocated_cash),
                    1 if short_hold else 0,
                    trading_type,
                    _dec_str(max_drawdown_pct),
                    _dec_str(max_daily_loss_pct),
                    _dec_str(exposure),
                    now,
                ),
            )
            self._audit(
                "SLEEVE_REGISTERED",
                {
                    "paradigm": paradigm,
                    "allocated_cash": _dec_str(allocated_cash),
                    "account_trading_type": trading_type,
                },
                sleeve_id=sleeve_id,
            )
            created = self._conn.execute(
                "SELECT * FROM sleeves WHERE sleeve_id = ?", (sleeve_id,)
            ).fetchone()
            self._commit()
            return self._row_to_sleeve(created)
        except Exception:
            self._rollback()
            raise

    def list_sleeves(self) -> list[SleeveState]:
        rows = self._conn.execute("SELECT * FROM sleeves ORDER BY sleeve_id ASC").fetchall()
        return [self._row_to_sleeve(r) for r in rows]

    def list_open_orders(self, sleeve_id: str | None = None) -> list[OrderRecord]:
        placeholders = ",".join("?" for _ in _ACTIVE_STATE_VALUES)
        if sleeve_id is not None:
            rows = self._conn.execute(
                f"SELECT * FROM orders WHERE sleeve_id = ? AND state IN ({placeholders}) "
                f"ORDER BY created_at ASC",
                (sleeve_id, *_ACTIVE_STATE_VALUES),
            ).fetchall()
        else:
            rows = self._conn.execute(
                f"SELECT * FROM orders WHERE state IN ({placeholders}) ORDER BY created_at ASC",
                _ACTIVE_STATE_VALUES,
            ).fetchall()
        return [self._row_to_order(r) for r in rows]

    def get_sleeve(self, sleeve_id: str) -> SleeveState:
        row = self._conn.execute(
            "SELECT * FROM sleeves WHERE sleeve_id = ?", (sleeve_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown sleeve: {sleeve_id}")
        return self._row_to_sleeve(row)

    def _row_to_sleeve(self, row: sqlite3.Row) -> SleeveState:
        raw_type = str(row["account_trading_type"])
        trading_type: AccountTradingType = (
            "limited_margin"
            if raw_type == "limited_margin"
            else ("margin" if raw_type == "margin" else "cash")
        )
        return SleeveState(
            sleeve_id=str(row["sleeve_id"]),
            paradigm=str(row["paradigm"]),
            peak_nav=Decimal(str(row["peak_nav"])),
            session_start_nav=Decimal(str(row["session_start_nav"])),
            session_date=date.fromisoformat(str(row["session_date"])),
            allocated_cash=Decimal(str(row["allocated_cash"])),
            settled_cash=Decimal(str(row["settled_cash"])),
            status=str(row["status"]),
            short_hold=bool(row["short_hold"]),
            account_trading_type=trading_type,
            max_drawdown_pct=Decimal(str(row["max_drawdown_pct"])),
            max_daily_loss_pct=Decimal(str(row["max_daily_loss_pct"])),
            max_gross_exposure=Decimal(str(row["max_gross_exposure"])),
            updated_at=datetime.fromisoformat(str(row["updated_at"])),
        )

    def _set_risk_key(self, key: str, value: str, now_iso: str) -> None:
        self._conn.execute(
            """
            INSERT INTO risk_state (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, now_iso),
        )

    def _get_risk_key(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM risk_state WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def set_global_halt(self, reason: str, *, ts: datetime | None = None) -> None:
        now = ts or _utc_now()
        self._begin()
        try:
            self._set_risk_key(_GLOBAL_HALT_KEY, reason, now.isoformat())
            self._audit("GLOBAL_HALT", {"reason": reason}, ts=now)
            self._commit()
        except Exception:
            self._rollback()
            raise

    def is_global_halt(self) -> bool:
        return self._get_risk_key(_GLOBAL_HALT_KEY) is not None

    def get_global_halt_reason(self) -> str | None:
        return self._get_risk_key(_GLOBAL_HALT_KEY)

    def get_risk_value(self, key: str) -> str | None:
        return self._get_risk_key(key)

    def set_risk_value(self, key: str, value: str, *, ts: datetime | None = None) -> None:
        now = ts or _utc_now()
        self._begin()
        try:
            self._set_risk_key(key, value, now.isoformat())
            self._commit()
        except Exception:
            self._rollback()
            raise

    def list_all_orders(self) -> list[OrderRecord]:
        rows = self._conn.execute("SELECT * FROM orders ORDER BY created_at ASC").fetchall()
        return [self._row_to_order(r) for r in rows]

    def all_positions_by_symbol(self) -> dict[str, dict[str, tuple[Decimal, Decimal]]]:
        rows = self._conn.execute(
            "SELECT sleeve_id, symbol, qty, avg_cost FROM sleeve_positions"
        ).fetchall()
        out: dict[str, dict[str, tuple[Decimal, Decimal]]] = {}
        for r in rows:
            qty = Decimal(str(r["qty"]))
            if qty <= 0:
                continue
            sym = str(r["symbol"])
            sid = str(r["sleeve_id"])
            out.setdefault(sym, {})[sid] = (qty, Decimal(str(r["avg_cost"])))
        return out

    def credit_dividend(
        self,
        sleeve_id: str,
        symbol: str,
        amount: Decimal,
        event_key: str,
        *,
        ts: datetime | None = None,
    ) -> bool:
        """Idempotently credit a dividend to sleeve settled_cash via events_seen."""
        if amount == 0:
            return False
        now = ts or _utc_now()
        self._begin()
        try:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO events_seen (source, dedup_key, received_at) "
                "VALUES ('alpaca_activity', ?, ?)",
                (event_key, now.isoformat()),
            )
            if cur.rowcount == 0:
                self._commit()
                return False
            row = self._conn.execute(
                "SELECT settled_cash FROM sleeves WHERE sleeve_id = ?", (sleeve_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown sleeve: {sleeve_id}")
            new_settled = Decimal(str(row["settled_cash"])) + amount
            self._conn.execute(
                "UPDATE sleeves SET settled_cash = ?, updated_at = ? WHERE sleeve_id = ?",
                (_dec_str(new_settled), now.isoformat(), sleeve_id),
            )
            self._audit(
                "DIVIDEND_CREDITED",
                {"symbol": symbol.upper(), "amount": _dec_str(amount), "event_key": event_key},
                sleeve_id=sleeve_id,
                ts=now,
            )
            self._commit()
            return True
        except Exception:
            self._rollback()
            raise

    def apply_split(
        self,
        sleeve_id: str,
        symbol: str,
        ratio: Decimal,
        event_key: str,
        *,
        ts: datetime | None = None,
    ) -> bool:
        """Idempotently apply a stock split ratio (new_qty = qty * ratio) to a sleeve position."""
        if ratio <= 0:
            raise ValueError(f"Split ratio must be > 0 (got {ratio})")
        now = ts or _utc_now()
        sym = symbol.upper()
        self._begin()
        try:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO events_seen (source, dedup_key, received_at) "
                "VALUES ('alpaca_activity', ?, ?)",
                (event_key, now.isoformat()),
            )
            if cur.rowcount == 0:
                self._commit()
                return False
            row = self._conn.execute(
                "SELECT qty, avg_cost FROM sleeve_positions WHERE sleeve_id = ? AND symbol = ?",
                (sleeve_id, sym),
            ).fetchone()
            if row is None:
                self._commit()
                return False
            old_qty = Decimal(str(row["qty"]))
            old_cost = Decimal(str(row["avg_cost"]))
            new_qty = old_qty * ratio
            new_cost = old_cost / ratio
            self._conn.execute(
                "UPDATE sleeve_positions SET qty = ?, avg_cost = ? "
                "WHERE sleeve_id = ? AND symbol = ?",
                (_dec_str(new_qty), _dec_str(new_cost), sleeve_id, sym),
            )
            self._audit(
                "SPLIT_APPLIED",
                {
                    "symbol": sym,
                    "ratio": _dec_str(ratio),
                    "old_qty": _dec_str(old_qty),
                    "new_qty": _dec_str(new_qty),
                    "event_key": event_key,
                },
                sleeve_id=sleeve_id,
                ts=now,
            )
            self._commit()
            return True
        except Exception:
            self._rollback()
            raise

    def set_sleeve_halt(
        self, sleeve_id: str, reason: str, *, ts: datetime | None = None
    ) -> None:
        now = ts or _utc_now()
        self._begin()
        try:
            self._set_risk_key(f"{_SLEEVE_HALT_PREFIX}{sleeve_id}", reason, now.isoformat())
            self._conn.execute(
                "UPDATE sleeves SET status = 'HALTED', updated_at = ? WHERE sleeve_id = ?",
                (now.isoformat(), sleeve_id),
            )
            self._audit("SLEEVE_HALT", {"reason": reason}, sleeve_id=sleeve_id, ts=now)
            self._commit()
        except Exception:
            self._rollback()
            raise

    def is_sleeve_halt(self, sleeve_id: str) -> bool:
        return self._get_risk_key(f"{_SLEEVE_HALT_PREFIX}{sleeve_id}") is not None

    def record_event_seen(
        self, source: str, dedup_key: str, *, ts: datetime | None = None
    ) -> bool:
        now_iso = (ts or _utc_now()).isoformat()
        self._begin()
        try:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO events_seen (source, dedup_key, received_at) "
                "VALUES (?, ?, ?)",
                (source, dedup_key, now_iso),
            )
            self._commit()
            return cur.rowcount == 1
        except Exception:
            self._rollback()
            raise

    def update_sleeve_nav(
        self,
        sleeve_id: str,
        current_nav: Decimal,
        session_date: date,
        *,
        ts: datetime | None = None,
    ) -> SleeveState:
        """Persist peak NAV (HWM) and daily start NAV; latch SLEEVE_HALT on breach."""
        now = ts or _utc_now()
        self._begin()
        try:
            row = self._conn.execute(
                "SELECT * FROM sleeves WHERE sleeve_id = ?", (sleeve_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown sleeve: {sleeve_id}")
            sleeve = self._row_to_sleeve(row)
            peak_nav = max(sleeve.peak_nav, current_nav)
            session_start_nav = sleeve.session_start_nav
            stored_date = sleeve.session_date
            if session_date > stored_date:
                session_start_nav = current_nav
                stored_date = session_date

            status = sleeve.status
            halt_reason: str | None = None
            if peak_nav > 0:
                drawdown = (peak_nav - current_nav) / peak_nav
                if drawdown >= sleeve.max_drawdown_pct:
                    halt_reason = (
                        f"Max drawdown breach: {drawdown:.4f} >= {sleeve.max_drawdown_pct:.4f}"
                    )
            if halt_reason is None and session_start_nav > 0:
                daily_loss = (session_start_nav - current_nav) / session_start_nav
                if daily_loss >= sleeve.max_daily_loss_pct:
                    halt_reason = (
                        f"Daily loss breach: {daily_loss:.4f} >= {sleeve.max_daily_loss_pct:.4f}"
                    )
            if halt_reason is not None and status == "ACTIVE":
                status = "HALTED"
                self._set_risk_key(
                    f"{_SLEEVE_HALT_PREFIX}{sleeve_id}", halt_reason, now.isoformat()
                )
                self._audit(
                    "SLEEVE_HALT",
                    {
                        "reason": halt_reason,
                        "peak_nav": _dec_str(peak_nav),
                        "session_start_nav": _dec_str(session_start_nav),
                        "current_nav": _dec_str(current_nav),
                    },
                    sleeve_id=sleeve_id,
                    ts=now,
                )

            self._conn.execute(
                """
                UPDATE sleeves
                SET peak_nav = ?, session_start_nav = ?, session_date = ?,
                    status = ?, updated_at = ?
                WHERE sleeve_id = ?
                """,
                (
                    _dec_str(peak_nav),
                    _dec_str(session_start_nav),
                    stored_date.isoformat(),
                    status,
                    now.isoformat(),
                    sleeve_id,
                ),
            )
            updated = self._conn.execute(
                "SELECT * FROM sleeves WHERE sleeve_id = ?", (sleeve_id,)
            ).fetchone()
            self._commit()
            return self._row_to_sleeve(updated)
        except Exception:
            self._rollback()
            raise

    def settle_due_cash(self, as_of_date: date, *, ts: datetime | None = None) -> Decimal:
        """Move T+1 unsettled cash entries with settle_date <= as_of_date into settled_cash."""
        now = ts or _utc_now()
        total_settled = Decimal("0")
        self._begin()
        try:
            rows = self._conn.execute(
                "SELECT id, sleeve_id, amount FROM unsettled_cash "
                "WHERE settled = 0 AND settle_date <= ? ORDER BY id ASC",
                (as_of_date.isoformat(),),
            ).fetchall()
            for r in rows:
                amount = Decimal(str(r["amount"]))
                sleeve_id = str(r["sleeve_id"])
                sleeve_row = self._conn.execute(
                    "SELECT settled_cash FROM sleeves WHERE sleeve_id = ?", (sleeve_id,)
                ).fetchone()
                new_settled = Decimal(str(sleeve_row["settled_cash"])) + amount
                self._conn.execute(
                    "UPDATE sleeves SET settled_cash = ?, updated_at = ? WHERE sleeve_id = ?",
                    (_dec_str(new_settled), now.isoformat(), sleeve_id),
                )
                self._conn.execute(
                    "UPDATE unsettled_cash SET settled = 1 WHERE id = ?", (int(r["id"]),)
                )
                self._audit(
                    "CASH_SETTLED",
                    {"amount": _dec_str(amount), "as_of_date": as_of_date.isoformat()},
                    sleeve_id=sleeve_id,
                    ts=now,
                )
                total_settled += amount
            self._commit()
            return total_settled
        except Exception:
            self._rollback()
            raise

    def unsettled_cash_total(self, sleeve_id: str) -> Decimal:
        rows = self._conn.execute(
            "SELECT amount FROM unsettled_cash WHERE sleeve_id = ? AND settled = 0",
            (sleeve_id,),
        ).fetchall()
        return sum((Decimal(str(r["amount"])) for r in rows), Decimal("0"))

    def get_positions(self, sleeve_id: str) -> dict[str, tuple[Decimal, Decimal]]:
        rows = self._conn.execute(
            "SELECT symbol, qty, avg_cost FROM sleeve_positions WHERE sleeve_id = ?",
            (sleeve_id,),
        ).fetchall()
        return {
            str(r["symbol"]): (Decimal(str(r["qty"])), Decimal(str(r["avg_cost"])))
            for r in rows
            if Decimal(str(r["qty"])) > 0
        }

    def get_order(self, client_order_id: str) -> OrderRecord | None:
        row = self._conn.execute(
            "SELECT * FROM orders WHERE client_order_id = ?", (client_order_id,)
        ).fetchone()
        return None if row is None else self._row_to_order(row)

    def _row_to_order(self, row: sqlite3.Row) -> OrderRecord:
        return OrderRecord(
            client_order_id=str(row["client_order_id"]),
            broker_order_id=row["broker_order_id"],
            sleeve_id=str(row["sleeve_id"]),
            symbol=str(row["symbol"]),
            side=OrderSide(str(row["side"])),
            order_type=OrderType(str(row["order_type"])),
            qty=None if row["qty"] is None else Decimal(str(row["qty"])),
            notional=None if row["notional"] is None else Decimal(str(row["notional"])),
            limit_price=None if row["limit_price"] is None else Decimal(str(row["limit_price"])),
            time_in_force=TimeInForce(str(row["time_in_force"])),
            state=OrderState(str(row["state"])),
            filled_qty=Decimal(str(row["filled_qty"])),
            filled_avg_price=(
                None if row["filled_avg_price"] is None else Decimal(str(row["filled_avg_price"]))
            ),
            submitted_at=datetime.fromisoformat(str(row["created_at"])),
            updated_at=datetime.fromisoformat(str(row["updated_at"])),
        )

    def _active_ticker_owner(self, symbol: str) -> str | None:
        pos_rows = self._conn.execute(
            """
            SELECT sp.sleeve_id, sp.qty FROM sleeve_positions sp
            JOIN sleeves s ON s.sleeve_id = sp.sleeve_id
            WHERE sp.symbol = ? AND s.status != 'CLOSED'
            """,
            (symbol,),
        ).fetchall()
        for pos_row in pos_rows:
            if Decimal(str(pos_row["qty"])) > 0:
                return str(pos_row["sleeve_id"])
        placeholders = ",".join("?" for _ in _ACTIVE_STATE_VALUES)
        ord_row = self._conn.execute(
            f"""
            SELECT o.sleeve_id FROM orders o
            JOIN sleeves s ON s.sleeve_id = o.sleeve_id
            WHERE o.symbol = ? AND s.status != 'CLOSED' AND o.state IN ({placeholders})
            LIMIT 1
            """,
            (symbol, *_ACTIVE_STATE_VALUES),
        ).fetchone()
        return None if ord_row is None else str(ord_row["sleeve_id"])

    def reserved_buy_notional(self, sleeve_id: str) -> Decimal:
        placeholders = ",".join("?" for _ in _ACTIVE_STATE_VALUES)
        rows = self._conn.execute(
            f"SELECT reserved_notional FROM orders "
            f"WHERE sleeve_id = ? AND side = 'buy' AND state IN ({placeholders})",
            (sleeve_id, *_ACTIVE_STATE_VALUES),
        ).fetchall()
        return sum((Decimal(str(r["reserved_notional"])) for r in rows), Decimal("0"))

    def has_pending_approval(self, sleeve_id: str, symbol: str | None = None) -> bool:
        if symbol is not None:
            row = self._conn.execute(
                "SELECT 1 FROM orders WHERE sleeve_id = ? AND symbol = ? "
                "AND state = 'pending_approval' LIMIT 1",
                (sleeve_id, symbol.upper()),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT 1 FROM orders WHERE sleeve_id = ? AND state = 'pending_approval' LIMIT 1",
                (sleeve_id,),
            ).fetchone()
        return row is not None

    def _prune_and_record_rate(
        self, now: datetime, max_orders_per_window: int, window_seconds: int
    ) -> None:
        raw = self._get_risk_key(_ORDER_RATE_KEY)
        cutoff = now - timedelta(seconds=window_seconds)
        timestamps: list[datetime] = []
        if raw:
            for item in json.loads(raw):
                parsed = datetime.fromisoformat(str(item))
                if parsed >= cutoff:
                    timestamps.append(parsed)
        if len(timestamps) >= max_orders_per_window:
            raise RateLimitError(
                f"Order rate limit breached: {len(timestamps)} orders in last {window_seconds}s"
            )
        timestamps.append(now)
        self._set_risk_key(
            _ORDER_RATE_KEY,
            json.dumps([t.isoformat() for t in timestamps]),
            now.isoformat(),
        )

    def reserve_order(
        self,
        spec: OrderSpec,
        ref_price: Decimal,
        *,
        marks: dict[str, Decimal] | None = None,
        as_of: datetime | None = None,
        max_orders_per_window: int = 10,
        rate_window_seconds: int = 60,
        depends_on: str | None = None,
        allow_unsettled_buy: bool = False,
    ) -> tuple[OrderRecord, bool]:
        """Atomically validate invariants and reserve order notional.

        Returns ``(order_record, created_new)``. If ``client_order_id`` already exists,
        returns the persisted record with ``created_new=False`` without resubmitting.
        """
        if ref_price <= 0:
            raise ValueError("ref_price must be > 0")
        now = as_of or _utc_now()
        self._begin()
        try:
            existing = self._conn.execute(
                "SELECT * FROM orders WHERE client_order_id = ?", (spec.client_order_id,)
            ).fetchone()
            if existing is not None:
                self._commit()
                return self._row_to_order(existing), False

            if self._get_risk_key(_GLOBAL_HALT_KEY) is not None:
                raise LedgerRejectionError("GLOBAL_HALT is active; new orders blocked")
            if self._get_risk_key(f"{_SLEEVE_HALT_PREFIX}{spec.sleeve_id}") is not None:
                raise LedgerRejectionError(f"SLEEVE_HALT active for {spec.sleeve_id}")

            sleeve_row = self._conn.execute(
                "SELECT * FROM sleeves WHERE sleeve_id = ?", (spec.sleeve_id,)
            ).fetchone()
            if sleeve_row is None:
                raise KeyError(f"Unknown sleeve: {spec.sleeve_id}")
            sleeve = self._row_to_sleeve(sleeve_row)
            if sleeve.status != "ACTIVE":
                raise LedgerRejectionError(
                    f"Sleeve {spec.sleeve_id} is {sleeve.status}; new orders blocked"
                )

            if depends_on is not None:
                parent = self._conn.execute(
                    "SELECT state FROM orders WHERE client_order_id = ?", (depends_on,)
                ).fetchone()
                if parent is None:
                    raise PendingApprovalBlockedError(f"Parent order {depends_on} not found")
                parent_state = OrderState(str(parent["state"]))
                if parent_state == OrderState.PENDING_APPROVAL:
                    self._audit(
                        "DEPENDENT_LEG_BLOCKED",
                        {"depends_on": depends_on, "reason": "parent pending_approval"},
                        sleeve_id=spec.sleeve_id,
                        ts=now,
                    )
                    self._commit()
                    raise PendingApprovalBlockedError(
                        f"Order blocked: parent {depends_on} is pending_approval"
                    )
                if parent_state != OrderState.FILLED:
                    raise PendingApprovalBlockedError(
                        f"Order blocked: parent {depends_on} state is {parent_state.value}"
                    )

            pending_row = self._conn.execute(
                "SELECT client_order_id FROM orders "
                "WHERE sleeve_id = ? AND symbol = ? AND state = 'pending_approval' LIMIT 1",
                (spec.sleeve_id, spec.symbol),
            ).fetchone()
            if pending_row is not None:
                self._audit(
                    "PENDING_APPROVAL_BLOCKED",
                    {"blocking_order": str(pending_row["client_order_id"]), "symbol": spec.symbol},
                    sleeve_id=spec.sleeve_id,
                    ts=now,
                )
                self._commit()
                raise PendingApprovalBlockedError(
                    f"Order for {spec.symbol} blocked: "
                    f"{pending_row['client_order_id']} awaiting approval"
                )

            owner = self._active_ticker_owner(spec.symbol)
            if owner is not None and owner != spec.sleeve_id:
                raise DisjointTickerError(
                    f"Ticker {spec.symbol} already owned/active in sleeve {owner}; "
                    f"rejected for {spec.sleeve_id} (1099-B parity)"
                )

            self._prune_and_record_rate(now, max_orders_per_window, rate_window_seconds)

            order_notional = (
                spec.notional
                if spec.notional is not None
                else (spec.qty or Decimal("0")) * (spec.limit_price or ref_price)
            )
            open_reserved = self.reserved_buy_notional(spec.sleeve_id)
            reserved_for_row = Decimal("0")

            if spec.side == OrderSide.BUY:
                unsettled_sum = self.unsettled_cash_total(spec.sleeve_id)
                available_settled = sleeve.settled_cash - open_reserved
                if order_notional > available_settled:
                    total_available = sleeve.settled_cash + unsettled_sum - open_reserved
                    if sleeve.account_trading_type in ("limited_margin", "margin"):
                        if order_notional > total_available:
                            raise LedgerRejectionError(
                                f"Insufficient total cash for {spec.sleeve_id}: "
                                f"need {order_notional}, available {total_available}"
                            )
                        self._audit(
                            "UNSETTLED_ROTATION_MARGIN_OK",
                            {
                                "symbol": spec.symbol,
                                "account_trading_type": sleeve.account_trading_type,
                                "order_notional": _dec_str(order_notional),
                                "available_settled": _dec_str(available_settled),
                                "unsettled_cash": _dec_str(unsettled_sum),
                            },
                            sleeve_id=spec.sleeve_id,
                            ts=now,
                        )
                    else:
                        if sleeve.short_hold or not allow_unsettled_buy:
                            self._rollback()
                            self.append_audit(
                                "GFV_BLOCKED",
                                {
                                    "symbol": spec.symbol,
                                    "order_notional": _dec_str(order_notional),
                                    "available_settled": _dec_str(available_settled),
                                    "unsettled_cash": _dec_str(unsettled_sum),
                                },
                                sleeve_id=spec.sleeve_id,
                                ts=now,
                            )
                            raise GFVRiskError(
                                f"GFV blocked for {spec.sleeve_id}: need {order_notional}, "
                                f"settled available {available_settled}, unsettled {unsettled_sum}"
                            )
                        if order_notional > total_available:
                            raise LedgerRejectionError(
                                f"Insufficient total cash for {spec.sleeve_id}: "
                                f"need {order_notional}, available {total_available}"
                            )
                        self._audit(
                            "GFV_WARNING",
                            {
                                "symbol": spec.symbol,
                                "order_notional": _dec_str(order_notional),
                                "available_settled": _dec_str(available_settled),
                            },
                            sleeve_id=spec.sleeve_id,
                            ts=now,
                        )

                mark_map = marks or {}
                positions = self.get_positions(spec.sleeve_id)
                current_exposure = sum(
                    (
                        qty * mark_map.get(sym, avg_cost)
                        for sym, (qty, avg_cost) in positions.items()
                    ),
                    Decimal("0"),
                )
                projected_exposure = current_exposure + open_reserved + order_notional
                if projected_exposure > sleeve.max_gross_exposure:
                    self._rollback()
                    self.append_audit(
                        "EXPOSURE_BLOCKED",
                        {
                            "symbol": spec.symbol,
                            "current_exposure": _dec_str(current_exposure),
                            "open_reserved": _dec_str(open_reserved),
                            "order_notional": _dec_str(order_notional),
                            "max_gross_exposure": _dec_str(sleeve.max_gross_exposure),
                        },
                        sleeve_id=spec.sleeve_id,
                        ts=now,
                    )
                    raise ExposureLimitError(
                        f"Exposure breach for {spec.sleeve_id}: "
                        f"{projected_exposure} > {sleeve.max_gross_exposure}"
                    )
                reserved_for_row = order_notional
            else:
                positions = self.get_positions(spec.sleeve_id)
                held_qty = positions.get(spec.symbol, (Decimal("0"), Decimal("0")))[0]
                placeholders = ",".join("?" for _ in _ACTIVE_STATE_VALUES)
                open_sells = self._conn.execute(
                    f"SELECT qty, notional FROM orders WHERE sleeve_id = ? AND symbol = ? "
                    f"AND side = 'sell' AND state IN ({placeholders})",
                    (spec.sleeve_id, spec.symbol, *_ACTIVE_STATE_VALUES),
                ).fetchall()
                committed_sell_qty = sum(
                    (
                        Decimal(str(r["qty"]))
                        if r["qty"] is not None
                        else Decimal(str(r["notional"])) / ref_price
                        for r in open_sells
                    ),
                    Decimal("0"),
                )
                req_qty = spec.qty if spec.qty is not None else order_notional / ref_price
                if committed_sell_qty + req_qty > held_qty + Decimal("1e-9"):
                    raise LedgerRejectionError(
                        f"Insufficient position in {spec.symbol}: held {held_qty}, "
                        f"committed_sells {committed_sell_qty}, requested {req_qty}"
                    )

            self._conn.execute(
                """
                INSERT INTO orders (
                    client_order_id, sleeve_id, broker_order_id, symbol, side, order_type,
                    qty, notional, limit_price, time_in_force, state, filled_qty,
                    filled_avg_price, reserved_notional, depends_on_client_order_id,
                    created_at, updated_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, 'pending_new', '0', NULL, ?, ?, ?, ?)
                """,
                (
                    spec.client_order_id,
                    spec.sleeve_id,
                    spec.symbol,
                    spec.side.value,
                    spec.order_type.value,
                    None if spec.qty is None else _dec_str(spec.qty),
                    None if spec.notional is None else _dec_str(spec.notional),
                    None if spec.limit_price is None else _dec_str(spec.limit_price),
                    spec.time_in_force.value,
                    _dec_str(reserved_for_row),
                    depends_on,
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
            self._audit(
                "ORDER_RESERVED",
                {
                    "client_order_id": spec.client_order_id,
                    "symbol": spec.symbol,
                    "side": spec.side.value,
                    "reserved_notional": _dec_str(reserved_for_row),
                },
                sleeve_id=spec.sleeve_id,
                ts=now,
            )
            created = self._conn.execute(
                "SELECT * FROM orders WHERE client_order_id = ?", (spec.client_order_id,)
            ).fetchone()
            self._commit()
            return self._row_to_order(created), True
        except Exception:
            self._rollback()
            raise

    def record_order_update(
        self,
        record: OrderRecord,
        *,
        trade_date: date | None = None,
        settle_date: date | None = None,
    ) -> None:
        """Apply broker order status/fill update atomically, enforcing T+1 sale settlement."""
        now = record.updated_at
        self._begin()
        try:
            row = self._conn.execute(
                "SELECT * FROM orders WHERE client_order_id = ?", (record.client_order_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Order not reserved in ledger: {record.client_order_id}")

            sleeve_id = str(row["sleeve_id"])
            symbol = str(row["symbol"])
            side = OrderSide(str(row["side"]))
            prev_state = OrderState(str(row["state"]))
            prev_filled_qty = Decimal(str(row["filled_qty"]))
            prev_avg_price = (
                Decimal("0")
                if row["filled_avg_price"] is None
                else Decimal(str(row["filled_avg_price"]))
            )
            prev_reserved = Decimal(str(row["reserved_notional"]))

            if record.filled_qty < prev_filled_qty:
                self._rollback()
                self.append_audit(
                    "ORDER_FILL_REGRESSION_REJECTED",
                    {
                        "client_order_id": record.client_order_id,
                        "prev_filled_qty": _dec_str(prev_filled_qty),
                        "new_filled_qty": _dec_str(record.filled_qty),
                    },
                    sleeve_id=sleeve_id,
                    ts=now,
                )
                raise LedgerRejectionError(
                    f"Non-monotonic filled_qty for {record.client_order_id}: "
                    f"{record.filled_qty} < {prev_filled_qty}"
                )

            if prev_state in TERMINAL_ORDER_STATES:
                if record.state == prev_state and record.filled_qty == prev_filled_qty:
                    self._commit()
                    return
                self._rollback()
                self.append_audit(
                    "ORDER_TERMINAL_REGRESSION_REJECTED",
                    {
                        "client_order_id": record.client_order_id,
                        "prev_state": prev_state.value,
                        "new_state": record.state.value,
                        "prev_filled_qty": _dec_str(prev_filled_qty),
                        "new_filled_qty": _dec_str(record.filled_qty),
                    },
                    sleeve_id=sleeve_id,
                    ts=now,
                )
                raise LedgerRejectionError(
                    f"Cannot regress terminal order {record.client_order_id} "
                    f"from {prev_state.value} to {record.state.value}"
                )

            delta_qty = record.filled_qty - prev_filled_qty
            new_avg = (
                record.filled_avg_price
                if record.filled_avg_price is not None
                else (prev_avg_price if record.filled_qty > 0 and prev_filled_qty > 0 else None)
            )
            if delta_qty > 0 and new_avg is None:
                self._rollback()
                self.append_audit(
                    "ORDER_FILL_MISSING_AVG_PRICE",
                    {
                        "client_order_id": record.client_order_id,
                        "prev_filled_qty": _dec_str(prev_filled_qty),
                        "new_filled_qty": _dec_str(record.filled_qty),
                    },
                    sleeve_id=sleeve_id,
                    ts=now,
                )
                raise LedgerRejectionError(
                    f"Fill update for {record.client_order_id} missing filled_avg_price"
                )
            fill_cost_delta = Decimal("0")
            if delta_qty > 0 and new_avg is not None:
                new_total = record.filled_qty * new_avg
                prev_total = prev_filled_qty * prev_avg_price
                fill_cost_delta = max(Decimal("0"), new_total - prev_total)

            if record.state in TERMINAL_ORDER_STATES:
                new_reserved = Decimal("0")
            elif side == OrderSide.BUY:
                new_reserved = max(Decimal("0"), prev_reserved - fill_cost_delta)
            else:
                new_reserved = Decimal("0")

            self._conn.execute(
                """
                UPDATE orders
                SET broker_order_id = ?, state = ?, filled_qty = ?, filled_avg_price = ?,
                    reserved_notional = ?, updated_at = ?
                WHERE client_order_id = ?
                """,
                (
                    record.broker_order_id,
                    record.state.value,
                    _dec_str(record.filled_qty),
                    None if new_avg is None else _dec_str(new_avg),
                    _dec_str(new_reserved),
                    now.isoformat(),
                    record.client_order_id,
                ),
            )

            if delta_qty > 0 and fill_cost_delta > 0:
                sleeve_row = self._conn.execute(
                    "SELECT settled_cash FROM sleeves WHERE sleeve_id = ?", (sleeve_id,)
                ).fetchone()
                settled_cash = Decimal(str(sleeve_row["settled_cash"]))
                pos_row = self._conn.execute(
                    "SELECT qty, avg_cost FROM sleeve_positions "
                    "WHERE sleeve_id = ? AND symbol = ?",
                    (sleeve_id, symbol),
                ).fetchone()
                old_qty = Decimal("0") if pos_row is None else Decimal(str(pos_row["qty"]))
                old_cost = Decimal("0") if pos_row is None else Decimal(str(pos_row["avg_cost"]))

                if side == OrderSide.BUY:
                    if fill_cost_delta <= settled_cash:
                        new_settled = settled_cash - fill_cost_delta
                    else:
                        new_settled = Decimal("0")
                        overflow = fill_cost_delta - settled_cash
                        unsettled_rows = self._conn.execute(
                            "SELECT id, amount FROM unsettled_cash "
                            "WHERE sleeve_id = ? AND settled = 0 "
                            "ORDER BY settle_date ASC, id ASC",
                            (sleeve_id,),
                        ).fetchall()
                        for urow in unsettled_rows:
                            if overflow <= 0:
                                break
                            u_amt = Decimal(str(urow["amount"]))
                            if u_amt <= overflow:
                                overflow -= u_amt
                                self._conn.execute(
                                    "UPDATE unsettled_cash SET amount = '0', settled = 1 "
                                    "WHERE id = ?",
                                    (int(urow["id"]),),
                                )
                            else:
                                rem = u_amt - overflow
                                overflow = Decimal("0")
                                self._conn.execute(
                                    "UPDATE unsettled_cash SET amount = ? WHERE id = ?",
                                    (_dec_str(rem), int(urow["id"])),
                                )
                        if overflow > 0:
                            new_settled = -overflow
                            self._audit(
                                "CASH_OVERDRAFT_ALERT",
                                {
                                    "severity": "CRITICAL",
                                    "symbol": symbol,
                                    "client_order_id": record.client_order_id,
                                    "overdraft": _dec_str(overflow),
                                },
                                sleeve_id=sleeve_id,
                                ts=now,
                            )
                    self._conn.execute(
                        "UPDATE sleeves SET settled_cash = ?, updated_at = ? WHERE sleeve_id = ?",
                        (_dec_str(new_settled), now.isoformat(), sleeve_id),
                    )
                    new_qty = old_qty + delta_qty
                    new_cost = ((old_qty * old_cost) + fill_cost_delta) / new_qty
                    self._conn.execute(
                        """
                        INSERT INTO sleeve_positions (sleeve_id, symbol, qty, avg_cost)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(sleeve_id, symbol) DO UPDATE
                        SET qty = excluded.qty, avg_cost = excluded.avg_cost
                        """,
                        (sleeve_id, symbol, _dec_str(new_qty), _dec_str(new_cost)),
                    )
                else:
                    new_qty = max(Decimal("0"), old_qty - delta_qty)
                    if new_qty == 0:
                        self._conn.execute(
                            "DELETE FROM sleeve_positions WHERE sleeve_id = ? AND symbol = ?",
                            (sleeve_id, symbol),
                        )
                    else:
                        self._conn.execute(
                            "UPDATE sleeve_positions SET qty = ? "
                            "WHERE sleeve_id = ? AND symbol = ?",
                            (_dec_str(new_qty), sleeve_id, symbol),
                        )
                    t_date = trade_date or now.date()
                    s_date = settle_date or next_trading_day(t_date)
                    self._conn.execute(
                        "INSERT INTO unsettled_cash (sleeve_id, amount, settle_date, "
                        "source_order_id, settled) VALUES (?, ?, ?, ?, 0)",
                        (sleeve_id, _dec_str(fill_cost_delta), s_date.isoformat(),
                         record.client_order_id),
                    )
                    self._audit(
                        "UNSETTLED_PROCEEDS_RECORDED",
                        {
                            "symbol": symbol,
                            "amount": _dec_str(fill_cost_delta),
                            "settle_date": s_date.isoformat(),
                        },
                        sleeve_id=sleeve_id,
                        ts=now,
                    )

            pending_key = f"{_PENDING_APPROVAL_PREFIX}{record.client_order_id}"
            if record.state == OrderState.PENDING_APPROVAL:
                self._set_risk_key(pending_key, symbol, now.isoformat())
                self._audit(
                    "ORDER_PENDING_APPROVAL",
                    {
                        "client_order_id": record.client_order_id,
                        "broker_order_id": record.broker_order_id,
                        "symbol": symbol,
                    },
                    sleeve_id=sleeve_id,
                    ts=now,
                )
            else:
                self._conn.execute("DELETE FROM risk_state WHERE key = ?", (pending_key,))

            self._audit(
                "ORDER_UPDATED",
                {
                    "client_order_id": record.client_order_id,
                    "state": record.state.value,
                    "filled_qty": _dec_str(record.filled_qty),
                },
                sleeve_id=sleeve_id,
                ts=now,
            )
            self._commit()
        except Exception:
            self._rollback()
            raise
