"""Bounded content-addressed cache for verified SQLite ledger event streams."""

import hashlib
import threading
from collections import OrderedDict
from pathlib import Path

from drift.domain.events import AuditEvent
from drift.ledger.sqlite import SQLiteLedger

_MAX_CACHE_ENTRIES = 64
_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")
_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple[Path, str], tuple[AuditEvent, ...]] = OrderedDict()


def _has_sqlite_sidecar(path: Path) -> bool:
    base = str(path)
    return any(Path(f"{base}{suffix}").exists() for suffix in _SIDECAR_SUFFIXES)


def _file_sha256(path: Path) -> str | None:
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return None


def clear_verified_events_cache() -> None:
    """Drop every cached verified event stream."""
    with _LOCK:
        _CACHE.clear()


def verified_events_cached(ledger: SQLiteLedger) -> tuple[AuditEvent, ...]:
    """Return verified events, reusing a digest-matched entry when safe."""
    if type(ledger) is not SQLiteLedger:
        return ledger.verified_events()
    path = ledger.path.resolve()
    if not path.is_file() or _has_sqlite_sidecar(path):
        return ledger.verified_events()
    before_digest = _file_sha256(path)
    if before_digest is None:
        return ledger.verified_events()
    key = (path, before_digest)
    with _LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            _CACHE.move_to_end(key)
            return cached
    events = ledger.verified_events()
    if not _has_sqlite_sidecar(path) and _file_sha256(path) == before_digest:
        with _LOCK:
            stale = [
                existing
                for existing in _CACHE
                if existing[0] == path and existing != key
            ]
            for existing in stale:
                del _CACHE[existing]
            _CACHE[key] = events
            _CACHE.move_to_end(key)
            while len(_CACHE) > _MAX_CACHE_ENTRIES:
                _CACHE.popitem(last=False)
    return events
