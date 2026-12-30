"""An immutable prospective window derived from NYSE's published calendar."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from html.parser import HTMLParser
from http.client import HTTPMessage
from pathlib import Path
from typing import IO
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
NYSE_URL = "https://www.nyse.com/trade/hours-calendars"
ALPACA_CALENDAR_URL = "https://paper-api.alpaca.markets/v2/calendar"
PILOT_VERSION = "0.6"
_MONTHS = {
    name: index
    for index, name in enumerate(
        (
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ),
        1,
    )
}
_DATE = re.compile(
    r"(Monday|Tuesday|Wednesday|Thursday|Friday),\s+([A-Za-z]+)\s+(\d{1,2})(?:,\s*(20\d{2}))?"
)
_NOTICE_DATE_TEXT = (
    rf"\b(?:{'|'.join(_MONTHS)}"
    r"|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\.?\s+\d{1,2}\b"
)
_NOTICE_DATE = re.compile(_NOTICE_DATE_TEXT, re.IGNORECASE)
_NOTICE_HOURS = (
    r"\b(?:will (?:open|close)|opens|closes) at \d{1,2}(?::\d{2})? ?[ap]\.?m\.?"
    r"(?: (?:E[DS]?T|Eastern Time))?"
)
# Keep the date and hours in the same clause. Published notices can put a
# dated overnight session in the sentence after an undated late close.
_DATED_HOURS_NOTICE = re.compile(
    rf"{_NOTICE_HOURS} (?:on )?(?:[A-Za-z]+, )?{_NOTICE_DATE_TEXT}"
    rf"|{_NOTICE_DATE_TEXT}, (?:20\d{{2}}, )?[A-Za-z][A-Za-z &-]*? "
    rf"{_NOTICE_HOURS}(?!\w)",
    re.IGNORECASE,
)
_EARLY_CLOSE_NOTICE = re.compile(
    r"Each market will close early at 1:00 p\.m\. "
    r"(?:\(1:15 p\.m\. for eligible options\) )?on ([A-Za-z0-9, ]+)"
    r"(?: \(the day after Thanksgiving\))?\.(?: |$)"
)
_WEEKDAYS = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
_HOLIDAYS = frozenset(
    {
        "New Year's Day",
        "Martin Luther King, Jr. Day",
        "Washington's Birthday",
        "Good Friday",
        "Memorial Day",
        "Juneteenth National Independence Day",
        "Independence Day",
        "Labor Day",
        "Thanksgiving Day",
        "Christmas Day",
    }
)
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_HOURS_PARTIAL = ("data-partial", "/partial/trade/trading-hours")


def _normalize_text(text: str) -> str:
    return text.replace("\u2019", "'")


class _CalendarSourceUnavailable(Exception):
    """Raised when a calendar source cannot be reached or lacks credentials."""


class _WeekdayMismatchError(ValueError):
    """Raised when a published calendar cell has the wrong weekday."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise ValueError("Alpaca calendar redirected outside its authorized origin")


class _CalendarHTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.paragraph: list[str] | None = None
        self.list_items: list[list[str]] = []
        self.superscript: list[str] | None = None
        self.in_style = False
        self.rows: list[list[str]] = []
        self.paragraphs: list[str] = []
        self.hours_depth = 0
        self.hours_button: dict[str, str | None] = {}
        self.nyse_buttons: list[dict[str, str | None]] = []
        self.hours_refs: Counter[tuple[str, str]] = Counter()
        self.ambiguous_hours = False
        self.after_nyse_button = False
        self.nyse_panel: tuple[str, int] | None = None
        self.nyse_section: dict[str, str | None] | None = None
        self.hours_tag: str | None = None
        self.hours_text: list[str] = []
        self.nyse_hours_elements: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if (self.hours_depth and tag in {"div", "section"}) or (
            tag == "div" and _HOURS_PARTIAL in attrs
        ):
            self.hours_depth += 1
        if _HOURS_PARTIAL in attrs:
            self.hours_refs[_HOURS_PARTIAL] += 1
        for name, value in attrs:
            if value and name in {"id", "aria-controls", "aria-labelledby"}:
                self.hours_refs.update((name, part) for part in value.split())
        if self.hours_depth:
            attributes = dict(attrs)
            if len(attributes) != len(attrs) or (
                self.nyse_panel and attributes.get("role") == "tabpanel"
            ):
                self.ambiguous_hours = True
            if tag == "button":
                self.hours_button = attributes
            if self.after_nyse_button:
                if tag == "section" and ("role", "tabpanel") in attrs:
                    self.nyse_section = attributes
                    self.nyse_panel = (tag, self.hours_depth)
                elif (
                    tag == "div"
                    and "overflow-y-auto" in (attributes.get("class") or "").split()
                ):
                    self.nyse_panel = (tag, self.hours_depth)
        self.after_nyse_button = False
        if (self.hours_depth and tag == "button") or (
            self.nyse_panel and (tag == "p" or tag in _HEADINGS)
        ):
            self.hours_tag = tag
            self.hours_text.clear()
        elif tag == "br" and self.hours_tag == "p":
            self._record_hours_text("p")
        if tag == "style":
            self.in_style = True
        elif tag == "sup":
            if self.superscript is not None:
                raise ValueError("NYSE calendar contains a nested footnote")
            self.superscript = []
        elif tag == "tr":
            self.row = []
        elif self.row is not None and tag in {"th", "td"}:
            self.cell = []
        if tag == "p":
            if self.list_items:
                self._flush_list_item()
            self.paragraph = []
        elif tag == "li":
            if self.list_items:
                self._flush_list_item()
            self.list_items.append([])

    def handle_data(self, data: str) -> None:
        if self.after_nyse_button and data.strip():
            self.after_nyse_button = False
        if self.in_style:
            return
        if self.superscript is not None:
            self.superscript.append(data)
            return
        if self.cell is not None:
            self.cell.append(data)
        if self.paragraph is not None:
            self.paragraph.append(data)
        elif self.list_items:
            self.list_items[-1].append(data)
        if self.hours_tag is not None:
            self.hours_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        self.after_nyse_button = False
        if tag == "style":
            self.in_style = False
        elif tag == "sup" and self.superscript is not None:
            label = "".join(self.superscript).strip()
            self.superscript = None
            # NYSE publishes the numbered references and their star equivalents.
            if re.fullmatch(r"[1-8]", label):
                label = "*" * int(label)
            self.handle_data(label + " ")
        if tag in {"th", "td", "p", "li"} and self.superscript is not None:
            raise ValueError("NYSE calendar contains an unclosed footnote")
        if tag in {"th", "td"} and self.cell is not None and self.row is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        elif tag == "table":
            self.rows.append([])
        if tag == "p" and self.paragraph is not None:
            self.paragraphs.append(" ".join("".join(self.paragraph).split()))
            self.paragraph = None
        elif tag == "li" and self.list_items:
            self._flush_list_item()
            self.list_items.pop()
        if tag == self.hours_tag:
            self._record_hours_text(tag)
            self.hours_tag = None
        if tag in {"div", "section"} and self.hours_depth:
            if self.nyse_panel == (tag, self.hours_depth):
                self.nyse_panel = None
                self.hours_tag = None
            self.hours_depth -= 1

    def _flush_list_item(self) -> None:
        text = " ".join("".join(self.list_items[-1]).split())
        self.list_items[-1].clear()
        if text and text.strip("*"):
            self.paragraphs.append(text)

    def _record_hours_text(self, tag: str) -> None:
        text = " ".join("".join(self.hours_text).split())
        if tag == "button":
            if text == "NYSE":
                self.nyse_buttons.append(self.hours_button)
                self.after_nyse_button = self.hours_button.get("role") != "tab"
        else:
            self.nyse_hours_elements.append((tag, text))
        self.hours_text.clear()


def _validate_nyse_core_hours(parser: _CalendarHTML) -> None:
    error = "NYSE core trading hours are missing, changed, or ambiguous"
    if (
        parser.nyse_panel
        or parser.ambiguous_hours
        or parser.hours_refs[_HOURS_PARTIAL] != 1
    ):
        raise ValueError(error)
    if parser.nyse_section is not None:
        if len(parser.nyse_buttons) != 2:
            raise ValueError(error)
        tab, header = parser.nyse_buttons
        panel_id = parser.nyse_section.get("id")
        tab_id = tab.get("id")
        if (
            not panel_id
            or not tab_id
            or tab.get("role") != "tab"
            or header.get("role") is not None
            or tab.get("aria-controls") != panel_id
            or header.get("aria-controls") != panel_id
            or parser.nyse_section.get("aria-labelledby") != tab_id
            or parser.hours_refs["id", panel_id] != 1
            or parser.hours_refs["id", tab_id] != 1
            or parser.hours_refs["aria-controls", panel_id] != 2
            or parser.hours_refs["aria-labelledby", tab_id] != 1
        ):
            raise ValueError(error)
    elif len(parser.nyse_buttons) != 1 or "aria-controls" in parser.nyse_buttons[0]:
        raise ValueError(error)
    tape = ""
    declarations: dict[str, list[str]] = {}
    for tag, text in parser.nyse_hours_elements:
        if tag in _HEADINGS:
            if not text:
                continue
            if tag != "h6" or text in declarations:
                raise ValueError(error)
            tape = text
            declarations[tape] = []
        elif text.casefold().startswith("core trading session"):
            declarations.setdefault(tape, []).append(text)

    # The bound calendar uses these fixed hours for both NYSE equities tape groups.
    expected = ["Core Trading Session: 9:30 a.m. to 4:00 p.m. ET"]
    if declarations != {
        "Tape A": expected,
        "Tapes B & C": expected,
    }:
        raise ValueError(error)


def _published_date(match: re.Match[str], year: int) -> date:
    weekday, month, day, explicit_year = match.groups()
    if explicit_year is not None and int(explicit_year) != year:
        raise ValueError("NYSE calendar year does not match its column")
    if month not in _MONTHS:
        raise ValueError("NYSE calendar has an unknown month")
    value = date(year, _MONTHS[month], int(day))
    if _WEEKDAYS[value.weekday()] != weekday:
        raise _WeekdayMismatchError("NYSE calendar weekday does not match the date")
    return value


def _early_close_dates(paragraphs: list[str], years: tuple[int, ...]) -> set[date]:
    early: set[date] = set()
    footnotes: dict[str, set[date] | None] = {}
    for paragraph in paragraphs:
        lowered = paragraph.casefold()
        if (
            "closed" in lowered or "closure" in lowered or "will not open" in lowered
        ) and (_DATE.search(paragraph) or _NOTICE_DATE.search(paragraph)):
            raise ValueError("unrecognized NYSE closure notice")
        if _DATED_HOURS_NOTICE.search(paragraph):
            raise ValueError("unrecognized NYSE hours notice")
        prefix, _, text = paragraph.partition(" ")
        marker = prefix if prefix and not prefix.strip("*") else ""
        text = text if marker else paragraph
        notice = _EARLY_CLOSE_NOTICE.match(text)
        dates = None
        if notice is not None:
            if _DATE.search(text, notice.end()):
                raise ValueError("unrecognized NYSE early-close notice")
            dates = set()
            listing = notice[1].strip().removesuffix(", respectively")
            weekday = listing.partition(", ")[0]
            for value in re.split(r"(?<=\d{4})(?:, (?:and )?| and )", listing):
                match = _DATE.fullmatch(value) or _DATE.fullmatch(f"{weekday}, {value}")
                if match is None or match[4] is None:
                    raise ValueError("NYSE early-close dates are incomplete")
                year = int(match[4])
                if year not in years:
                    raise ValueError("NYSE early-close year is outside the table")
                dates.add(_published_date(match, year))
            early.update(dates)
        elif "close early" in lowered:
            raise ValueError("unrecognized NYSE early-close notice")
        if marker and footnotes.setdefault(marker, dates) != dates:
            raise ValueError("NYSE early-close notices are ambiguous")
    return early


def parse_nyse_calendar(
    body: bytes,
    *,
    require_core_hours: bool = False,
    required_years: frozenset[int] | None = None,
) -> NYSECalendar:
    """Parse the official holiday table; refuse incomplete or unfamiliar layouts."""
    parser = _CalendarHTML()
    parser.feed(body.decode("utf-8", errors="strict"))
    parser.close()
    if parser.superscript is not None:
        raise ValueError("NYSE calendar contains an unclosed footnote")
    headers = [
        i
        for i, row in enumerate(parser.rows)
        if row and row[0] in {"Holiday", "Holiday*"}
    ]
    if len(headers) != 1:
        raise ValueError("NYSE holiday table is missing or ambiguous")
    header = parser.rows[headers[0]]
    try:
        years = tuple(int(value) for value in header[1:])
    except ValueError as error:
        raise ValueError("NYSE calendar years are invalid") from error
    if len(years) < 2 or tuple(range(years[0], years[0] + len(years))) != years:
        raise ValueError("NYSE calendar years are incomplete")
    rows: dict[str, list[str]] = {}
    for row in parser.rows[headers[0] + 1 :]:
        if not row:
            break
        norm_name = _normalize_text(row[0])
        if norm_name not in _HOLIDAYS:
            raise ValueError("NYSE holiday table contains an unrecognized row")
        if norm_name in rows or len(row) != len(years) + 1:
            raise ValueError("NYSE holiday rows are ambiguous")
        rows[norm_name] = row[1:]
    if set(rows) != _HOLIDAYS:
        raise ValueError("NYSE holiday table is incomplete")
    valid_years: list[int] = []
    holidays: set[date] = set()
    expected_early: set[date] = set()
    for index, year in enumerate(years):
        year_holidays: set[date] = set()
        year_expected_early: set[date] = set()
        skip_year = False
        for norm_name, values in rows.items():
            cell = values[index]
            match = _DATE.match(cell)
            if match is None:
                if (
                    norm_name == "New Year's Day"
                    and date(year, 1, 1).weekday() == 5
                    and cell in {"—", "—*", "—**", "--", "--*", "--**"}
                ):
                    continue
                raise ValueError("NYSE holiday date is missing")
            suffix = cell[match.end() :].strip()
            norm_suffix = _normalize_text(suffix)
            observed = f"({norm_name} observed)"
            if norm_suffix.endswith(observed):
                marker = suffix[: -len(observed)].strip()
            else:
                marker = suffix
            if marker.strip("*"):
                raise ValueError("NYSE holiday date has an unrecognized suffix")
            try:
                value = _published_date(match, year)
            except _WeekdayMismatchError:
                if required_years is not None and year not in required_years:
                    skip_year = True
                    break
                raise
            if value in year_holidays or value in holidays:
                raise ValueError("NYSE holiday dates are duplicated")
            year_holidays.add(value)
            if norm_name == "Thanksgiving Day":
                year_expected_early.add(value + timedelta(days=1))
            elif (
                norm_name == "Christmas Day"
                and marker
                and value.day == 25
                and (value - timedelta(days=1)).weekday() < 5
            ):
                year_expected_early.add(value - timedelta(days=1))
            elif (
                norm_name == "Independence Day"
                and marker
                and value.day == 4
                and (value - timedelta(days=1)).weekday() < 5
            ):
                year_expected_early.add(value - timedelta(days=1))
        if not skip_year:
            valid_years.append(year)
            holidays.update(year_holidays)
            expected_early.update(year_expected_early)
    if not valid_years:
        raise ValueError("NYSE calendar years are incomplete")
    valid_year_set = set(valid_years)
    early = {
        day
        for day in _early_close_dates(parser.paragraphs, years)
        if day.year in valid_year_set
    }
    if not expected_early.issubset(early):
        raise ValueError("NYSE early-close dates are incomplete")
    if early & holidays or any(day.weekday() >= 5 for day in early):
        raise ValueError("NYSE early-close dates conflict with holidays")
    if require_core_hours:
        _validate_nyse_core_hours(parser)
    return NYSECalendar(
        years=tuple(valid_years),
        holidays=tuple(sorted(holidays)),
        early_closes=tuple(sorted(early)),
    )


@dataclass(frozen=True)
class NYSECalendar:
    years: tuple[int, ...]
    holidays: tuple[date, ...]
    early_closes: tuple[date, ...]

    def is_session(self, day: date) -> bool:
        if day.year not in self.years:
            raise ValueError("NYSE calendar does not cover the requested date")
        return day.weekday() < 5 and day not in self.holidays

    def open(self, day: date) -> datetime:
        if not self.is_session(day):
            raise ValueError("date is not an NYSE session")
        return datetime.combine(day, time(9, 30), tzinfo=NY).astimezone(UTC)

    def close(self, day: date) -> datetime:
        if not self.is_session(day):
            raise ValueError("date is not an NYSE session")
        hour = 13 if day in self.early_closes else 16
        return datetime.combine(day, time(hour), tzinfo=NY).astimezone(UTC)


@dataclass(frozen=True)
class ProspectiveWindow:
    calendar: NYSECalendar
    dates: tuple[date, ...]
    source_sha256: str = ""
    source_received_at: datetime | None = None
    requested_start: date | None = None
    mode: str = "paired"
    added_decision_dates: tuple[date, ...] = ()
    added_settlement_dates: tuple[date, ...] = ()

    @property
    def observation_dates(self) -> tuple[date, ...]:
        return self.dates[:20] + self.added_decision_dates

    @property
    def settlement_dates(self) -> tuple[date, ...]:
        return self.dates[20:] + self.added_settlement_dates

    @property
    def all_dates(self) -> tuple[date, ...]:
        return tuple(
            sorted(self.dates + self.added_decision_dates + self.added_settlement_dates)
        )

    @property
    def binding(self) -> str:
        if (
            not self.source_sha256
            or self.source_received_at is None
            or self.requested_start is None
        ):
            raise ValueError("window is not bound to a retained NYSE source")
        body = {
            "pilot_version": PILOT_VERSION,
            "source_sha256": self.source_sha256,
            "source_received_at": self.source_received_at.astimezone(UTC).isoformat(),
            "requested_start": self.requested_start.isoformat(),
            "dates": [day.isoformat() for day in self.dates],
        }
        if self.mode == "single-sol":
            body["mode"] = self.mode
        return hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


_ACTIVE_WINDOW: ContextVar[ProspectiveWindow | None] = ContextVar(
    "prospective_window", default=None
)


def active_window() -> ProspectiveWindow | None:
    return _ACTIVE_WINDOW.get()


@contextmanager
def window_scope(
    state: Path, *, effective: ProspectiveWindow | None = None
) -> Iterator[None]:
    token = _ACTIVE_WINDOW.set(effective or load_window(state))
    try:
        yield
    finally:
        _ACTIVE_WINDOW.reset(token)


def build_window(
    *, requested_start: date, now: datetime, calendar: NYSECalendar
) -> ProspectiveWindow:
    if now.tzinfo is None:
        raise ValueError("window clock must be timezone-aware")
    day = max(requested_start, now.astimezone(NY).date())
    dates: list[date] = []
    while len(dates) < 25:
        if calendar.is_session(day) and calendar.open(day) > now.astimezone(UTC):
            dates.append(day)
        day += timedelta(days=1)
    return ProspectiveWindow(calendar=calendar, dates=tuple(dates))


def _clock() -> datetime:
    return datetime.now(UTC)


def _fetch_nyse() -> tuple[bytes, datetime]:
    request = urllib.request.Request(
        NYSE_URL, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"}
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        final_url = urllib.parse.urlsplit(response.geturl())
        if final_url.scheme != "https" or final_url.hostname != "www.nyse.com":
            raise ValueError("NYSE calendar redirected outside its authorized origin")
        body = response.read(5_000_001)
    received_at = _clock()
    if len(body) > 5_000_000:
        raise ValueError("NYSE calendar response is too large")
    return body, received_at


def _fetch_alpaca_calendar(start: date, end: date) -> tuple[bytes, datetime]:
    from drift.historical.sources import _dotenv
    from drift.prospective.collect import USER_AGENT

    env = dict(os.environ)
    env.update(_dotenv(Path(".env")))
    names = next(
        (
            pair
            for pair in (
                ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY"),
                ("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"),
            )
            if env.get(pair[0]) and env.get(pair[1])
        ),
        None,
    )
    if names is None:
        raise _CalendarSourceUnavailable("Alpaca calendar credentials are unavailable")
    query = urllib.parse.urlencode({"start": start.isoformat(), "end": end.isoformat()})
    request = urllib.request.Request(
        f"{ALPACA_CALENDAR_URL}?{query}",
        headers={
            "APCA-API-KEY-ID": env[names[0]],
            "APCA-API-SECRET-KEY": env[names[1]],
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(request, timeout=30) as response:
        final_url = urllib.parse.urlsplit(response.geturl())
        if (
            final_url.scheme != "https"
            or final_url.hostname != "paper-api.alpaca.markets"
        ):
            raise ValueError("Alpaca calendar redirected outside its authorized origin")
        body = response.read(5_000_001)
    received_at = _clock()
    if len(body) > 5_000_000:
        raise ValueError("Alpaca calendar response is too large")
    return body, received_at


def parse_alpaca_calendar(body: bytes, *, start: date, end: date) -> NYSECalendar:
    """Parse Alpaca's structured trading calendar strictly."""
    if start > end:
        raise ValueError("Alpaca calendar range is invalid")
    try:
        payload = json.loads(body.decode("utf-8", errors="strict"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("Alpaca calendar response is not valid JSON") from error
    if not isinstance(payload, list) or not payload:
        raise ValueError("Alpaca calendar response is empty or invalid")
    session_days: set[date] = set()
    early_closes: set[date] = set()
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("Alpaca calendar entry is invalid")
        raw_date = item.get("date")
        if not isinstance(raw_date, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}", raw_date
        ):
            raise ValueError("Alpaca calendar entry date is invalid")
        day = date.fromisoformat(raw_date)
        if not start <= day <= end:
            raise ValueError("Alpaca calendar entry is outside the requested range")
        if day.weekday() >= 5:
            raise ValueError("Alpaca calendar entry falls on a weekend")
        if day in session_days:
            raise ValueError("Alpaca calendar response contains duplicate dates")
        if item.get("open") != "09:30":
            raise ValueError("Alpaca calendar open hours changed")
        close_time = item.get("close")
        if close_time == "13:00":
            early_closes.add(day)
        elif close_time != "16:00":
            raise ValueError("Alpaca calendar close hours changed")
        session_days.add(day)
    holidays: list[date] = []
    cursor = start
    while cursor <= end:
        if cursor.weekday() < 5 and cursor not in session_days:
            holidays.append(cursor)
        cursor += timedelta(days=1)
    return NYSECalendar(
        years=tuple(range(start.year, end.year + 1)),
        holidays=tuple(holidays),
        early_closes=tuple(sorted(early_closes)),
    )


def _immutable_write(path: Path, body: bytes) -> bool:
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
            return True
        except FileExistsError:
            if path.read_bytes() != body:
                raise ValueError(
                    "prospective window evidence conflicts with the existing file"
                ) from None
            return False
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_window(state: Path) -> ProspectiveWindow | None:
    path = state / "window.json"
    if not path.exists():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(document, dict)
            or document.get("schema_version") != "1"
            or document.get("pilot_version") != PILOT_VERSION
            or document.get("source_url") != NYSE_URL
        ):
            raise ValueError("invalid prospective window record")
        mode = document.get("mode", "paired")
        if mode not in {"paired", "single-sol"}:
            raise ValueError("invalid prospective pilot mode")
        digest = document.get("source_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("invalid NYSE source hash")
        source = (state / f"nyse-calendar-{digest}.html").read_bytes()
        if hashlib.sha256(source).hexdigest() != digest:
            raise ValueError("NYSE calendar source hash mismatch")
        received = datetime.fromisoformat(document["source_received_at"])
        requested = date.fromisoformat(document["requested_start"])
        if received.tzinfo is None or received > _clock():
            raise ValueError("NYSE calendar receipt is invalid")
        derived = build_window(
            requested_start=requested,
            now=received,
            calendar=parse_nyse_calendar(source),
        )
        if document.get("dates") != [day.isoformat() for day in derived.dates]:
            raise ValueError("prospective window dates do not match the source")
    except (KeyError, TypeError, OSError, json.JSONDecodeError) as error:
        raise ValueError("prospective window record cannot be recovered") from error
    return ProspectiveWindow(
        derived.calendar, derived.dates, digest, received, requested, mode
    )


def configure_window(
    state: Path, *, requested_start: date | None = None
) -> ProspectiveWindow:
    """Capture NYSE data and establish one immutable, future-only window."""
    from drift.prospective.locking import pilot_lock

    state = state.resolve()
    source_tree = Path(__file__).resolve().parents[3]
    if state.is_relative_to(source_tree):
        raise ValueError("prospective state must be outside the source tree")
    with pilot_lock(state):
        existing = load_window(state)
        if existing is not None:
            if (
                requested_start is not None
                and existing.requested_start != requested_start
            ):
                raise ValueError(
                    "prospective window is immutable; use a new state directory"
                )
            if (
                not any(
                    (state / "observation" / f"{name}.sqlite").exists()
                    for name in ("terra", "sol")
                )
                and existing.calendar.open(existing.dates[0]) <= _clock()
            ):
                raise ValueError(
                    "unstarted window has expired; use a new state directory"
                )
            return existing
        if any(
            (state / "observation" / f"{name}.sqlite").exists()
            for name in ("terra", "sol")
        ):
            raise ValueError(
                "existing observation books require a versioned transition"
            )
        source, received = _fetch_nyse()
        if received.tzinfo is None or received > _clock():
            raise ValueError("NYSE calendar receipt is invalid")
        requested = requested_start or received.astimezone(NY).date()
        selected = build_window(
            requested_start=requested,
            now=received,
            calendar=parse_nyse_calendar(source),
        )
        digest = hashlib.sha256(source).hexdigest()
        document = {
            "schema_version": "1",
            "pilot_version": PILOT_VERSION,
            "mode": "single-sol",
            "source_url": NYSE_URL,
            "source_received_at": received.astimezone(UTC).isoformat(),
            "source_sha256": digest,
            "requested_start": requested.isoformat(),
            "dates": [day.isoformat() for day in selected.dates],
        }
        _immutable_write(state / f"nyse-calendar-{digest}.html", source)
        _immutable_write(
            state / "window.json",
            (json.dumps(document, indent=2, sort_keys=True) + "\n").encode(),
        )
        recovered = load_window(state)
        if recovered is None:
            raise ValueError("prospective window was not retained")
        return recovered


def _verify_alpaca_window(
    state: Path, configured: ProspectiveWindow
) -> tuple[NYSECalendar, str, datetime]:
    start = date(configured.dates[0].year, 1, 1)
    end = date(configured.all_dates[-1].year, 12, 31)
    try:
        source, received = _fetch_alpaca_calendar(start, end)
    except (OSError, _CalendarSourceUnavailable) as error:
        observed = _clock().astimezone(UTC)
        checks = state / "calendar-checks"
        checks.mkdir(parents=True, exist_ok=True)
        stamp = observed.strftime("%Y%m%dT%H%M%S.%fZ")
        failure_record = {
            "pilot_version": PILOT_VERSION,
            "source_url": ALPACA_CALENDAR_URL,
            "failure_observed_at": observed.isoformat(),
            "window_binding": configured.binding,
            "status": "unavailable",
            "reason": type(error).__name__,
        }
        _immutable_write(
            checks / f"{stamp}-alpaca-unavailable.json",
            (json.dumps(failure_record, indent=2, sort_keys=True) + "\n").encode(),
        )
        raise _CalendarSourceUnavailable("Alpaca calendar unavailable") from error
    if received.tzinfo is None or received > _clock():
        raise ValueError("NYSE calendar receipt is invalid")
    digest = hashlib.sha256(source).hexdigest()
    _immutable_write(state / f"alpaca-calendar-{digest}.json", source)
    reason: str | None = None
    current: NYSECalendar | None = None
    try:
        current = parse_alpaca_calendar(source, start=start, end=end)
        day = configured.dates[0]
        while day <= configured.all_dates[-1]:
            old_session = configured.calendar.is_session(day)
            new_session = current.is_session(day)
            if old_session != new_session or (
                old_session
                and (
                    configured.calendar.open(day) != current.open(day)
                    or configured.calendar.close(day) != current.close(day)
                )
            ):
                reason = f"NYSE calendar changed for {day.isoformat()}"
                break
            day += timedelta(days=1)
    except (UnicodeError, ValueError) as error:
        reason = f"NYSE calendar could not be verified: {error}"
    checks = state / "calendar-checks"
    checks.mkdir(parents=True, exist_ok=True)
    stamp = received.astimezone(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    record = {
        "pilot_version": PILOT_VERSION,
        "source_url": ALPACA_CALENDAR_URL,
        "source_received_at": received.astimezone(UTC).isoformat(),
        "source_sha256": digest,
        "window_binding": configured.binding,
        "status": "compatible" if reason is None else "refused",
        "reason": reason,
    }
    _immutable_write(
        checks / f"{stamp}-{digest}.json",
        (json.dumps(record, indent=2, sort_keys=True) + "\n").encode(),
    )
    if reason is not None:
        raise ValueError(reason)
    assert current is not None
    return current, digest, received


def verify_current_window(
    state: Path, *, require_nyse_html: bool = False
) -> tuple[NYSECalendar, str, datetime]:
    """Recheck remaining sessions and retain the source response before use."""
    configured = active_window() or load_window(state)
    if configured is None:
        raise ValueError("prospective window is not configured")
    mode = os.environ.get("DRIFT_CALENDAR_SOURCE", "nyse").strip().lower()
    if mode not in {"nyse", "alpaca"}:
        raise ValueError("unsupported calendar source")
    if mode == "alpaca" and not require_nyse_html:
        try:
            return _verify_alpaca_window(state, configured)
        except _CalendarSourceUnavailable:
            pass
    try:
        source, received = _fetch_nyse()
    except (OSError, ValueError) as error:
        observed = _clock().astimezone(UTC)
        checks = state / "calendar-checks"
        checks.mkdir(parents=True, exist_ok=True)
        stamp = observed.strftime("%Y%m%dT%H%M%S.%fZ")
        failure_record = {
            "pilot_version": PILOT_VERSION,
            "source_url": NYSE_URL,
            "failure_observed_at": observed.isoformat(),
            "window_binding": configured.binding,
            "status": "unavailable",
            "reason": type(error).__name__,
        }
        _immutable_write(
            checks / f"{stamp}-unavailable.json",
            (json.dumps(failure_record, indent=2, sort_keys=True) + "\n").encode(),
        )
        raise ValueError("NYSE calendar unavailable; no run was started") from error
    if received.tzinfo is None or received > _clock():
        raise ValueError("NYSE calendar receipt is invalid")
    digest = hashlib.sha256(source).hexdigest()
    _immutable_write(state / f"nyse-calendar-{digest}.html", source)
    reason: str | None = None
    carried_years: set[int] = set()
    current: NYSECalendar | None = None
    try:
        today = received.astimezone(NY).date()
        required_years = (
            None
            if require_nyse_html
            else frozenset(day.year for day in configured.all_dates if day >= today)
        )
        # Require current source evidence while preserving historical window replay.
        current = parse_nyse_calendar(
            source, require_core_hours=True, required_years=required_years
        )
        day = configured.dates[0]
        while day <= configured.all_dates[-1]:
            if day.year not in current.years:
                if day < today:
                    day += timedelta(days=1)
                    continue
                rolled_off = (
                    not require_nyse_html
                    and day.year < current.years[0]
                    and not any(
                        h >= today and h.year == day.year
                        for h in configured.calendar.holidays
                    )
                    and not any(
                        e >= today and e.year == day.year
                        for e in configured.calendar.early_closes
                    )
                )
                if rolled_off:
                    carried_years.add(day.year)
                    day += timedelta(days=1)
                    continue
            old_session = configured.calendar.is_session(day)
            new_session = current.is_session(day)
            if old_session != new_session or (
                old_session
                and (
                    configured.calendar.open(day) != current.open(day)
                    or configured.calendar.close(day) != current.close(day)
                )
            ):
                reason = f"NYSE calendar changed for {day.isoformat()}"
                break
            day += timedelta(days=1)
    except (UnicodeError, ValueError) as error:
        reason = f"NYSE calendar could not be verified: {error}"
    checks = state / "calendar-checks"
    checks.mkdir(parents=True, exist_ok=True)
    stamp = received.astimezone(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    record = {
        "pilot_version": PILOT_VERSION,
        "source_url": NYSE_URL,
        "source_received_at": received.astimezone(UTC).isoformat(),
        "source_sha256": digest,
        "window_binding": configured.binding,
        "status": "compatible" if reason is None else "refused",
        "reason": reason,
    }
    _immutable_write(
        checks / f"{stamp}-{digest}.json",
        (json.dumps(record, indent=2, sort_keys=True) + "\n").encode(),
    )
    if reason is not None:
        raise ValueError(reason)
    assert current is not None
    if carried_years:
        current = NYSECalendar(
            years=tuple(sorted(set(current.years) | carried_years)),
            holidays=tuple(
                sorted(
                    set(current.holidays)
                    | {
                        h
                        for h in configured.calendar.holidays
                        if h.year in carried_years
                    }
                )
            ),
            early_closes=tuple(
                sorted(
                    set(current.early_closes)
                    | {
                        e
                        for e in configured.calendar.early_closes
                        if e.year in carried_years
                    }
                )
            ),
        )
    return current, digest, received
