"""NYSE-backed prospective windows and their immutable state binding."""

import json
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from drift.prospective import config


def test_window_starts_at_next_future_exchange_open() -> None:
    # The early close on November 27 has passed; Friday is not backdated.
    window = config.build_window(
        requested_start=date(2026, 11, 27),
        now=datetime(2026, 11, 27, 20, tzinfo=UTC),
        calendar=config.NYSECalendar(
            years=(2026, 2027),
            holidays=(date(2026, 12, 25), date(2027, 1, 1)),
            early_closes=(date(2026, 11, 27), date(2026, 12, 24)),
        ),
    )
    assert window.observation_dates[0] == date(2026, 11, 30)
    assert len(window.observation_dates) == 20
    assert len(window.settlement_dates) == 5
    assert date(2026, 12, 25) not in window.dates
    assert date(2027, 1, 1) not in window.dates


def test_window_configuration_is_immutable_and_recoverable(
    tmp_path: object, monkeypatch: object
) -> None:
    from pathlib import Path

    import pytest

    from drift.prospective import window

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    received = datetime(2026, 11, 27, 20, tzinfo=UTC)
    monkeypatch.setattr(
        window, "_fetch_nyse", lambda: (_nyse_html(), received), raising=False
    )
    monkeypatch.setattr(window, "_clock", lambda: received, raising=False)
    configure = getattr(window, "configure_window", lambda *_args, **_kwargs: None)
    created = configure(tmp_path, requested_start=date(2026, 11, 27))
    assert created is not None
    assert created.observation_dates[0] == date(2026, 11, 30)
    assert window.load_window(tmp_path) == created
    assert configure(tmp_path, requested_start=date(2026, 11, 27)) == created
    with pytest.raises(ValueError, match="immutable"):
        configure(tmp_path, requested_start=date(2026, 12, 1))


def _nyse_html() -> bytes:
    rows = [
        ("New Year’s Day", "Thursday, January 1", "Friday, January 1", "—*"),
        (
            "Martin Luther King, Jr. Day",
            "Monday, January 19",
            "Monday, January 18",
            "Monday, January 17",
        ),
        (
            "Washington's Birthday",
            "Monday, February 16",
            "Monday, February 15",
            "Monday, February 21",
        ),
        ("Good Friday", "Friday, April 3", "Friday, March 26", "Friday, April 14"),
        ("Memorial Day", "Monday, May 25", "Monday, May 31", "Monday, May 29"),
        (
            "Juneteenth National Independence Day",
            "Friday, June 19",
            "Friday, June 18",
            "Monday, June 19",
        ),
        ("Independence Day", "Friday, July 3", "Monday, July 5", "Tuesday, July 4"),
        (
            "Labor Day",
            "Monday, September 7",
            "Monday, September 6",
            "Monday, September 4",
        ),
        (
            "Thanksgiving Day",
            "Thursday, November 26",
            "Thursday, November 25",
            "Thursday, November 23",
        ),
        (
            "Christmas Day",
            "Friday, December 25",
            "Friday, December 24",
            "Monday, December 25",
        ),
    ]
    table = "<table><tr><th>Holiday</th><th>2026</th><th>2027</th><th>2028</th></tr>"
    table += "".join(
        "<tr>" + "".join(f"<td>{v}</td>" for v in row) + "</tr>" for row in rows
    )
    table += "</table>"
    table += (
        "<p>Each market will close early at 1:00 p.m. on Friday, November 27, 2026, "
        "Friday, November 26, 2027, and Friday, November 24, 2028.</p>"
    )
    table += (
        "<p>Each market will close early at 1:00 p.m. "
        "on Thursday, December 24, 2026.</p>"
    )
    table += "<p>Each market will close early at 1:00 p.m. on Monday, July 3, 2028.</p>"
    trading_hours = (
        '<div data-partial="/partial/trade/trading-hours">'
        '<button><span>NYSE</span></button><div class="overflow-y-auto">'
        "<h6><span>Tape A</span></h6>"
        "<p><strong>Core Trading Session: 9:30 a.m. to 4:00 p.m. ET</strong>"
        "<br/><span>4:00 p.m. ET - Closing Auction</span></p>"
        "<h6><span>Tapes B &amp; C</span></h6>"
        "<p><strong>Core Trading Session: 9:30 a.m. to 4:00 p.m. ET</strong></p>"
        '</div><button><span>NYSE American</span></button><div class="overflow-y-auto">'
        "<p><strong>Core Trading Session: 9:30 a.m. to 4:00 p.m. ET</strong></p>"
        "</div></div>"
    )
    return (table + trading_hours).encode()


def _redesigned_nyse_html() -> bytes:
    source = _nyse_html().replace(
        b"<th>Holiday</th>",
        b"<th><div><style>.container {margin: 0}</style>"
        b"<p><span>Holiday</span><sup><span>1</span></sup></p></div></th>",
    )
    source = source.replace("—*".encode(), "—<sup>2</sup>".encode())
    source = source.replace(
        b"Tuesday, July 4</td>", b"Tuesday, July 4<sup>5</sup></td>"
    )
    source = source.replace(
        b"Friday, December 25</td>",
        b"<div><style>.date {margin: 0}</style>"
        b"<p><span>Friday, December 25</span><sup><span>7</span></sup></p></div></td>",
    )
    source = source.replace(
        b"Friday, December 24</td>",
        b"Friday, December 24<sup>8</sup> (Christmas Day observed)</td>",
    )
    source = source.replace(b"Friday, November 26, 2027", b"November 26, 2027")
    source = source.replace(b"Friday, November 24, 2028.", b"November 24, 2028.")
    source = source.replace(
        b"<p>Each market will close early at 1:00 p.m. "
        b"on Thursday, December 24, 2026.</p>",
        b"<p>******* Each market will close early at 1:00 p.m. "
        b"on Thursday, December 24, 2026.</p>"
        b"<p><sup><span>7 </span></sup><span> Each market will close early at "
        b"1:00 p.m. on Thursday, December 24, 2026.</span></p>",
    )
    return source + b"<p><sup>8</sup> Late trading sessions will close at 5:00 p.m.</p>"


def _tabbed_nyse_html() -> bytes:
    calendar = _redesigned_nyse_html().partition(b"<div data-partial=")[0]
    return (
        calendar
        + b'<div data-partial="/partial/trade/trading-hours"><div role="tablist">'
        b'<button role="tab" id="tab-0" aria-controls="panel-0">NYSE</button>'
        b'<button role="tab" id="tab-1" aria-controls="panel-1">NYSE American</button>'
        b'</div><div><button aria-controls="panel-0"><span>NYSE</span></button>'
        b'<section id="panel-0" role="tabpanel" aria-labelledby="tab-0"><div>'
        b"<h6>Tape A</h6><p><strong>Core Trading Session: 9:30 a.m. to 4:00 p.m. ET"
        b"</strong><br/>4:00 p.m. ET - Closing Auction</p>"
        b"<h6>Tapes B &amp; C</h6>"
        b"<p>Core Trading Session: 9:30 a.m. to 4:00 p.m. ET</p>"
        b"</div></section></div>"
        b'<div><button aria-controls="panel-1">NYSE American</button>'
        b'<section id="panel-1" role="tabpanel" aria-labelledby="tab-1">'
        b"<p>Core Trading Session: 9:30 a.m. to 3:00 p.m. ET</p>"
        b"</section></div></div>"
    )


def test_tabbed_nyse_hours_match_previous_calendar() -> None:
    from drift.prospective.window import parse_nyse_calendar

    current = parse_nyse_calendar(_tabbed_nyse_html(), require_core_hours=True)
    assert current == parse_nyse_calendar(_nyse_html(), require_core_hours=True)


@pytest.mark.parametrize(
    ("original", "changed"),
    [
        (b"4:00 p.m. ET</strong>", b"3:00 p.m. ET</strong>"),
        (b"4:00 p.m. ET</p></div>", b"3:00 p.m. ET</p></div>"),
        (b'aria-controls="panel-0"', b'aria-controls="panel-1"'),
        (b'aria-controls="panel-0"><span>', b'aria-controls="panel-1"><span>'),
        (b'aria-labelledby="tab-0"', b'aria-labelledby="tab-1"'),
        (b'id="tab-1"', b'id="tab-0"'),
        (b'id="panel-1"', b'id="panel-0"'),
        (b"<div data-partial=", b'<section id="panel-0"></section><div data-partial='),
        (b'id="panel-0"', b'id="panel-1" id="panel-0"'),
        (b'aria-controls="panel-1"', b'aria-controls="panel-0"'),
        (b"<span>NYSE</span>", b"<span>NYSE American</span>"),
        (
            b'<div><button aria-controls="panel-0">',
            b'</div><div data-partial="/partial/trade/trading-hours">'
            b'<div><button aria-controls="panel-0">',
        ),
        (
            b"<h6>Tape A</h6>",
            b'<section role="tabpanel" id="foreign"><h6>Tape A</h6></section>',
        ),
        (b"</section>", b""),
    ],
)
def test_tabbed_nyse_hours_reject_changed_or_ambiguous_panel(
    original: bytes, changed: bytes
) -> None:
    from drift.prospective.window import parse_nyse_calendar

    source = _tabbed_nyse_html().replace(original, changed, 1)
    with pytest.raises(ValueError, match="core trading hours"):
        parse_nyse_calendar(source, require_core_hours=True)


@pytest.mark.parametrize("change_other_hours", [False, True])
def test_redesigned_nyse_markup_rechecks_without_rebinding_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change_other_hours: bool
) -> None:
    from drift.prospective import window

    received = datetime(2026, 12, 2, 22, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: received)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), received))
    saved = window.configure_window(tmp_path, requested_start=date(2026, 12, 3))
    record = (tmp_path / "window.json").read_bytes()

    received = datetime(2026, 12, 7, 15, tzinfo=UTC)
    redesigned = _redesigned_nyse_html()
    if change_other_hours:
        redesigned = redesigned.replace(
            b"4:00 p.m. ET - Closing Auction", b"3:00 p.m. ET - Closing Auction"
        ).replace(
            b'<button><span>NYSE American</span></button><div class="overflow-y-auto">'
            b"<p><strong>Core Trading Session: 9:30 a.m. to 4:00 p.m. ET",
            b'<h5>NYSE American</h5><div class="overflow-y-auto">'
            b"<p><strong>Core Trading Session: 9:30 a.m. to 3:00 p.m. ET",
        )
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (redesigned, received))
    window.verify_current_window(tmp_path)

    assert window.parse_nyse_calendar(redesigned) == saved.calendar
    assert window.load_window(tmp_path) == saved
    assert (tmp_path / "window.json").read_bytes() == record
    digest = sha256(redesigned).hexdigest()
    assert (tmp_path / f"nyse-calendar-{digest}.html").read_bytes() == redesigned
    check = next((tmp_path / "calendar-checks").glob("*.json"))
    receipt = json.loads(check.read_bytes())
    assert receipt["status"] == "compatible"
    assert receipt["window_binding"] == saved.binding
    assert receipt["source_sha256"] == digest


@pytest.mark.parametrize(
    ("original", "changed", "error"),
    [
        (
            b"<p>******* Each market",
            b"<p>NYSE will be closed December 24, 2026.</p><p>******* Each market",
            "closure notice",
        ),
        (
            b"<p>******* Each market",
            b"<p>NYSE equities will close at 3:00 p.m. ET on Monday, December 7, 2026."
            b"</p>"
            b"<p>******* Each market",
            "hours notice",
        ),
        (
            b"<p>******* Each market",
            b"<p>On Monday, December 7, 2026, NYSE equities will close at 3:00 p.m. ET."
            b"</p><p>******* Each market",
            "hours notice",
        ),
        (
            b"<p>******* Each market",
            b"<p>NYSE equities will close at 3:00 pm EST on Monday, December 7, 2026."
            b"</p><p>******* Each market",
            "hours notice",
        ),
        (
            b"<p>******* Each market",
            b"<p>NYSE will be closed on Dec. 24, 2026.</p><p>******* Each market",
            "closure notice",
        ),
        (
            b"<p>******* Each market",
            b"<p>NYSE will not open on December 24, 2026.</p><p>******* Each market",
            "closure notice",
        ),
        (
            b"Core Trading Session: 9:30 a.m. to 4:00 p.m. ET",
            b"Core Trading Session: 9:30 a.m. to 3:00 p.m. ET",
            "core trading hours",
        ),
        (
            b"Core Trading Session: 9:30 a.m. to 4:00 p.m. ET",
            b"Regular hours unavailable",
            "core trading hours",
        ),
        (
            b'<div data-partial="/partial/trade/trading-hours">',
            b"<div>",
            "core trading hours",
        ),
        (
            b"4:00 p.m. ET</strong><br/>",
            b"4:00 p.m. ET</strong></p>"
            b"<p>Core Trading Session: 9:30 a.m. to 3:00 p.m. ET<br/>",
            "core trading hours",
        ),
        (
            b"<h6><span>Tapes B &amp; C</span></h6>"
            b"<p><strong>Core Trading Session: 9:30 a.m. to 4:00 p.m. ET</strong></p>"
            b"</div><button><span>NYSE American</span></button>",
            b"<h6><span>Tapes B &amp; C</span></h6>"
            b"<p><strong>Regular hours unavailable</strong></p>"
            b"</div><h5>NYSE American</h5>",
            "core trading hours",
        ),
        (
            b"<h6><span>Tapes B &amp; C</span></h6>"
            b"<p><strong>Core Trading Session: 9:30 a.m. to 4:00 p.m. ET</strong></p>",
            b"<h6><span>Tapes B &amp; C</span></h6>"
            b"<p><strong>Regular hours unavailable</strong></p>"
            b"<h5>NYSE American</h5>"
            b"<p><strong>Core Trading Session: 9:30 a.m. to 4:00 p.m. ET</strong></p>",
            "core trading hours",
        ),
        (
            b"<h6><span>Tape A</span></h6>",
            b"<h6><span>Tape A</span></h6><h6><span>Tape A</span></h6>",
            "core trading hours",
        ),
    ],
    ids=[
        "weekday-free-closure",
        "dated-close-time",
        "date-first-close-time",
        "dated-close-time-with-est",
        "abbreviated-date-closure",
        "dated-no-open",
        "changed-hours",
        "missing-hours",
        "missing-hours-section",
        "ambiguous-hours",
        "missing-tape-hours-with-adjacent-venue-heading",
        "unsupported-heading-in-nyse-panel",
        "ambiguous-tape-heading",
    ],
)
def test_current_nyse_calendar_records_refusal_without_rebinding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    original: bytes,
    changed: bytes,
    error: str,
) -> None:
    from drift.prospective import window

    received = datetime(2026, 12, 2, 22, tzinfo=UTC)
    pinned = _nyse_html().partition(b"<div data-partial=")[0]
    monkeypatch.setattr(window, "_clock", lambda: received)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (pinned, received))
    bound = window.configure_window(tmp_path, requested_start=date(2026, 12, 3))
    record = (tmp_path / "window.json").read_bytes()
    source = _redesigned_nyse_html()
    changed_source = source.replace(original, changed, 1)
    assert changed_source != source
    received = datetime(2026, 12, 7, 15, tzinfo=UTC)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (changed_source, received))

    with pytest.raises(ValueError, match=error):
        window.verify_current_window(tmp_path)

    digest = sha256(changed_source).hexdigest()
    assert (tmp_path / f"nyse-calendar-{digest}.html").read_bytes() == changed_source
    check = next((tmp_path / "calendar-checks").glob("*.json"))
    receipt = json.loads(check.read_bytes())
    assert receipt["status"] == "refused"
    assert error in receipt["reason"]
    assert receipt["window_binding"] == bound.binding
    assert receipt["source_sha256"] == digest
    assert (tmp_path / "window.json").read_bytes() == record
    assert window.load_window(tmp_path) == bound


@pytest.mark.parametrize(
    ("original", "changed", "error"),
    [
        (
            b"on Thursday, December 24, 2026.</span>",
            b"on Wednesday, December 23, 2026.</span>",
            "ambiguous",
        ),
        (b"1:00 p.m.", b"2:00 p.m.", "early-close notice"),
        (b"November 26, 2027", b"November 25, 2027", "weekday"),
        (b"Friday, December 25</span>", b"Friday, December 257</span>", "holiday date"),
        (b"<tr><td>Christmas Day</td>", b"<tr><td>Extra closure</td>", "unrecognized"),
        (b"<sup><span>1</span></sup>", b"<sup><span>1</span>", "unclosed footnote"),
        (
            b"<tr><td>Labor Day</td><td>Monday, September 7</td>"
            b"<td>Monday, September 6</td><td>Monday, September 4</td></tr>",
            b"",
            "holiday table is incomplete",
        ),
        (
            b"</table>",
            b"</table><table><tr><th>Holiday</th><th>2026</th><th>2027</th></tr></table>",
            "missing or ambiguous",
        ),
    ],
)
def test_redesigned_nyse_markup_refuses_ambiguous_or_invalid_data(
    original: bytes, changed: bytes, error: str
) -> None:
    from drift.prospective.window import parse_nyse_calendar

    source = _redesigned_nyse_html()
    mutated = source.replace(original, changed, 1)
    assert mutated != source
    with pytest.raises(ValueError, match=error):
        parse_nyse_calendar(mutated)


def test_redesigned_nyse_markup_requires_marked_christmas_early_close() -> None:
    from drift.prospective.window import parse_nyse_calendar

    source = _redesigned_nyse_html().replace(
        b"on Thursday, December 24, 2026.", b"on Wednesday, December 23, 2026."
    )
    with pytest.raises(ValueError, match="early-close dates are incomplete"):
        parse_nyse_calendar(source)


def test_nyse_calendar_extracts_holidays_and_early_closes() -> None:
    from drift.prospective import window

    parser = getattr(window, "parse_nyse_calendar", lambda _: None)
    calendar = parser(_nyse_html())
    assert calendar is not None
    assert not calendar.is_session(date(2026, 12, 25))
    assert calendar.close(date(2026, 12, 24)) == datetime(2026, 12, 24, 18, tzinfo=UTC)
    assert calendar.open(date(2027, 3, 15)) == datetime(2027, 3, 15, 13, 30, tzinfo=UTC)
    assert calendar.is_session(date(2028, 1, 3))


def test_nyse_calendar_refuses_incomplete_or_conflicting_source() -> None:
    import pytest

    from drift.prospective.window import parse_nyse_calendar

    source = _nyse_html()
    with pytest.raises(ValueError, match="incomplete|unrecognized"):
        parse_nyse_calendar(source.replace(b"Thanksgiving Day", b"Unknown holiday"))
    with pytest.raises(ValueError, match="weekday"):
        parse_nyse_calendar(
            source.replace(b"Friday, December 25", b"Monday, December 25")
        )
    with pytest.raises(ValueError, match="early-close"):
        parse_nyse_calendar(
            source.replace(b"Each market will close early", b"No early close")
        )


def test_window_rejects_a_calendar_that_does_not_cover_all_sessions() -> None:
    import pytest

    from drift.prospective.window import NYSECalendar, build_window

    calendar = NYSECalendar(years=(2026,), holidays=(), early_closes=())
    with pytest.raises(ValueError, match="does not cover"):
        build_window(
            requested_start=date(2026, 12, 28),
            now=datetime(2026, 12, 27, tzinfo=UTC),
            calendar=calendar,
        )


def test_state_lock_activates_window_and_restores_legacy_context(
    tmp_path: object, monkeypatch: object
) -> None:
    from pathlib import Path

    import pytest

    from drift.prospective import window
    from drift.prospective.locking import pilot_lock

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    received = datetime(2026, 11, 27, 20, tzinfo=UTC)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), received))
    monkeypatch.setattr(window, "_clock", lambda: received)
    saved = window.configure_window(tmp_path)
    legacy = config.observation_dates()
    with pilot_lock(tmp_path):
        assert config.observation_dates() == saved.observation_dates
        assert config.calendar_dates() == saved.dates
        assert config.session_close_utc(date(2026, 12, 24)) == datetime(
            2026, 12, 24, 18, tzinfo=UTC
        )
    assert config.observation_dates() == legacy


def test_cli_refuses_unconfigured_observation_before_data_collection(
    tmp_path: object, monkeypatch: object
) -> None:
    from argparse import Namespace
    from pathlib import Path

    import pytest

    from drift.prospective.__main__ import _run

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    monkeypatch.setattr(
        "drift.prospective.__main__.collect_live",
        lambda *_args, **_kwargs: pytest.fail("unexpected collection"),
    )
    result = _run(
        Namespace(command="daily", role="observation", state=tmp_path, proposal=[])
    )
    assert result["status"] == "window_not_configured"
    assert not (tmp_path / "observation" / "terra.sqlite").exists()


def test_book_rejects_a_different_configured_window_on_restart(
    tmp_path: object, monkeypatch: object
) -> None:
    from dataclasses import replace
    from pathlib import Path

    import pytest
    from test_prospective_pilot_safety import collection

    from drift.manager.service import PortfolioManager
    from drift.prospective import window
    from drift.prospective.collect import Bar, build_packet
    from drift.prospective.locking import pilot_lock
    from drift.prospective.run import open_books

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    received = datetime(2026, 11, 27, 20, tzinfo=UTC)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), received))
    monkeypatch.setattr(window, "_clock", lambda: received)
    first, second = tmp_path / "first", tmp_path / "second"
    window.configure_window(first, requested_start=date(2026, 11, 27))
    window.configure_window(second, requested_start=date(2026, 12, 1))
    as_of = datetime(2026, 11, 30, 16, tzinfo=UTC)
    bar = Bar(
        "AAPL",
        datetime(2026, 11, 25, 14, 30, tzinfo=UTC),
        "100",
        "101",
        as_of,
        "alpaca-bars-v2-iex-raw",
        covered_until=as_of,
    )
    with pilot_lock(first):
        packet = build_packet(replace(collection(as_of), bars=(bar,)), readiness=False)
        open_books(first, "observation", packet)
    manager = PortfolioManager.recover(first / "observation" / "sol.sqlite")
    assert isinstance(manager.context(as_of), dict)
    saved = first / "window-saved.json"
    (first / "window.json").rename(saved)
    with pytest.raises(ValueError, match="window do not match"):
        manager.context(as_of)
    saved.rename(first / "window.json")
    (first / "window.json").write_bytes((second / "window.json").read_bytes())
    with pytest.raises(ValueError, match="window do not match"):
        manager.context(as_of)


def test_window_recovery_refuses_modified_source_and_does_not_overwrite(
    tmp_path: object, monkeypatch: object
) -> None:
    import json
    from pathlib import Path

    import pytest

    from drift.prospective import window

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    received = datetime(2026, 11, 27, 20, tzinfo=UTC)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), received))
    monkeypatch.setattr(window, "_clock", lambda: received)
    window.configure_window(tmp_path)
    record_path = tmp_path / "window.json"
    record_before = record_path.read_bytes()
    document = json.loads(record_before)
    source_path = tmp_path / f"nyse-calendar-{document['source_sha256']}.html"
    assert document["pilot_version"] == "0.6"
    source_path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="hash mismatch"):
        window.load_window(tmp_path)
    with pytest.raises(ValueError, match="hash mismatch"):
        window.configure_window(tmp_path)
    assert record_path.read_bytes() == record_before


def test_unstarted_window_cannot_be_reused_after_its_first_open(
    tmp_path: object, monkeypatch: object
) -> None:
    from pathlib import Path

    import pytest

    from drift.prospective import window

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    received = datetime(2026, 11, 27, 20, tzinfo=UTC)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), received))
    monkeypatch.setattr(window, "_clock", lambda: received)
    window.configure_window(tmp_path)
    monkeypatch.setattr(
        window, "_clock", lambda: datetime(2026, 11, 30, 15, tzinfo=UTC)
    )
    with pytest.raises(ValueError, match="expired"):
        window.configure_window(tmp_path)


def test_status_does_not_report_legacy_dates_as_a_configured_window(
    tmp_path: object,
) -> None:
    from argparse import Namespace
    from pathlib import Path

    from drift.prospective.__main__ import _run

    assert isinstance(tmp_path, Path)
    result = _run(
        Namespace(command="status", role="observation", state=tmp_path, now=None)
    )
    status = result["status"]
    assert isinstance(status, dict)
    assert status["window_configuration"] == "not_configured"
    assert status["observation_dates"] == []


def test_configured_future_window_does_not_collect_before_open(
    tmp_path: object, monkeypatch: object
) -> None:
    from argparse import Namespace
    from pathlib import Path
    from typing import Any

    import pytest

    from drift.prospective import window
    from drift.prospective.__main__ import _run

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    now = datetime(2026, 11, 27, 20, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: now)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), now))
    window.configure_window(tmp_path)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return now

    monkeypatch.setattr("drift.prospective.__main__.datetime", Clock)
    monkeypatch.setattr(
        "drift.prospective.__main__.collect_live",
        lambda *_args, **_kwargs: pytest.fail("unexpected collection"),
    )
    result = _run(
        Namespace(command="daily", role="observation", state=tmp_path, proposal=[])
    )
    assert result["status"] == "not_eligible"
    assert not (tmp_path / "observation" / "terra.sqlite").exists()


def test_missed_first_session_refuses_stale_window_before_collecting(
    tmp_path: object, monkeypatch: object
) -> None:
    from argparse import Namespace
    from pathlib import Path
    from typing import Any

    import pytest

    from drift.prospective import window
    from drift.prospective.__main__ import _run

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    received = datetime(2026, 11, 27, 20, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: received)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), received))
    window.configure_window(tmp_path)
    now = datetime(2026, 12, 1, 16, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: now)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return now

    monkeypatch.setattr("drift.prospective.__main__.datetime", Clock)
    monkeypatch.setattr(
        "drift.prospective.__main__.collect_live",
        lambda *_args, **_kwargs: pytest.fail("unexpected collection"),
    )
    result = _run(
        Namespace(command="daily", role="observation", state=tmp_path, proposal=[])
    )
    assert result["status"] == "fresh_window_required"


def test_changed_exchange_calendar_is_refused_before_daily_collection(
    tmp_path: object, monkeypatch: object
) -> None:
    from argparse import Namespace
    from pathlib import Path
    from typing import Any

    import pytest

    from drift.prospective import window
    from drift.prospective.__main__ import _run

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    received = datetime(2026, 11, 27, 20, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: received)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), received))
    window.configure_window(tmp_path)
    now = datetime(2026, 11, 30, 16, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: now)
    changed = _nyse_html().replace(
        b"Thursday, December 24, 2026", b"Wednesday, December 23, 2026"
    )
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (changed, now))

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return now

    monkeypatch.setattr("drift.prospective.__main__.datetime", Clock)
    monkeypatch.setattr(
        "drift.prospective.__main__.collect_live",
        lambda *_args, **_kwargs: pytest.fail("unexpected collection"),
    )
    with pytest.raises(ValueError, match="calendar changed"):
        _run(
            Namespace(command="daily", role="observation", state=tmp_path, proposal=[])
        )
    assert not (tmp_path / "observation" / "terra.sqlite").exists()


def test_missing_christmas_early_close_is_not_silently_accepted() -> None:
    import pytest

    from drift.prospective.window import parse_nyse_calendar

    source = _nyse_html().replace(
        b"Friday, December 25</td>", b"Friday, December 25****</td>"
    )
    source = source.replace(
        b"Each market will close early at 1:00 p.m. on Thursday, December 24, 2026.",
        b"Unrecognized notice.",
    )
    with pytest.raises(ValueError, match="early-close"):
        parse_nyse_calendar(source)


def test_calendar_source_outage_is_recorded_without_changing_window(
    tmp_path: object, monkeypatch: object
) -> None:
    import json
    from pathlib import Path

    import pytest

    from drift.prospective import window
    from drift.prospective.locking import pilot_lock

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    received = datetime(2026, 11, 27, 20, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: received)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), received))
    window.configure_window(tmp_path)
    before = (tmp_path / "window.json").read_bytes()

    def fail() -> tuple[bytes, datetime]:
        raise OSError("source unavailable")

    monkeypatch.setattr(window, "_fetch_nyse", fail)
    with pilot_lock(tmp_path), pytest.raises(ValueError, match="calendar unavailable"):
        window.verify_current_window(tmp_path)
    records = list((tmp_path / "calendar-checks").glob("*.json"))
    assert len(records) == 1
    assert json.loads(records[0].read_text())["status"] == "unavailable"
    assert (tmp_path / "window.json").read_bytes() == before


def test_recheck_detects_changed_past_session_when_source_still_covers_it(
    tmp_path: object, monkeypatch: object
) -> None:
    from pathlib import Path

    import pytest

    from drift.prospective import window
    from drift.prospective.locking import pilot_lock

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    received = datetime(2026, 11, 27, 20, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: received)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), received))
    window.configure_window(tmp_path)
    later = datetime(2026, 12, 28, 16, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: later)
    changed = _nyse_html().replace(
        b"Thursday, December 24, 2026", b"Wednesday, December 23, 2026"
    )
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (changed, later))
    with pilot_lock(tmp_path), pytest.raises(ValueError, match="calendar changed"):
        window.verify_current_window(tmp_path)


def test_direct_status_recovers_configured_dates_without_caller_scope(
    tmp_path: object, monkeypatch: object
) -> None:
    from pathlib import Path

    import pytest

    from drift.prospective import window
    from drift.prospective.run import status_report

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    received = datetime(2026, 11, 27, 20, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: received)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), received))
    configured = window.configure_window(tmp_path)
    result = status_report(tmp_path, "observation", received)
    assert result["observation_dates"] == [
        day.isoformat() for day in configured.observation_dates
    ]


def test_calendar_rejects_unrecognized_holiday_rows_in_source_table() -> None:
    import pytest

    from drift.prospective.window import parse_nyse_calendar

    source = _nyse_html().replace(
        b"</table>",
        b"<tr><td>New closure</td><td>Friday, December 18</td>"
        b"<td>Friday, December 17</td><td>Friday, December 15</td></tr></table>",
    )
    with pytest.raises(ValueError, match="unrecognized"):
        parse_nyse_calendar(source)


def test_unrecognized_emergency_closure_notice_refuses_calendar() -> None:
    import pytest

    from drift.prospective.window import parse_nyse_calendar

    source = _nyse_html() + b"<p>NYSE will be closed Tuesday, December 1, 2026.</p>"
    with pytest.raises(ValueError, match="closure notice"):
        parse_nyse_calendar(source)


def test_submission_refuses_changed_calendar_before_reading_proposals(
    tmp_path: object, monkeypatch: object
) -> None:
    from argparse import Namespace
    from pathlib import Path

    import pytest

    from drift.prospective import window
    from drift.prospective.__main__ import _run

    assert isinstance(tmp_path, Path)
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    initial = datetime(2026, 11, 27, 20, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: initial)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), initial))
    window.configure_window(tmp_path)
    later = datetime(2026, 11, 30, 16, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: later)
    changed = _nyse_html().replace(
        b"Thursday, December 24, 2026", b"Wednesday, December 23, 2026"
    )
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (changed, later))
    with pytest.raises(ValueError, match="calendar changed"):
        _run(
            Namespace(command="submit", role="observation", state=tmp_path, proposal=[])
        )


def _nyse_2027_rollover_html() -> bytes:
    rows = [
        ("New Year's Day", "Friday, January 1", "--**", "Monday, January 1"),
        (
            "Martin Luther King, Jr. Day",
            "Monday, January 18",
            "Monday, January 17",
            "Monday, January 15",
        ),
        (
            "Washington's Birthday",
            "Monday, February 15",
            "Monday, February 21",
            "Monday, February 19",
        ),
        (
            "Good Friday",
            "Friday, March 26***",
            "Friday, April 14***",
            "Friday, March 30***",
        ),
        (
            "Memorial Day",
            "Monday, May 31",
            "Monday, May 29",
            "Monday, May 28",
        ),
        (
            "Juneteenth National Independence Day",
            "Friday, June 18**** (Juneteenth National Independence Day observed)",
            "Monday, June 19**** (Juneteenth National Independence Day observed)",
            "Tuesday, June 19 **** (Juneteenth National Independence Day observed)",
        ),
        (
            "Independence Day",
            "Monday, July 5(Independence Day observed)",
            "Tuesday, July 5***** (Independence Day observed)",
            "Wednesday, July 5***** (Independence Day observed)",
        ),
        (
            "Labor Day",
            "Monday, September 6",
            "Monday, September 4",
            "Monday, September 3",
        ),
        (
            "Thanksgiving Day",
            "Thursday, November 25******",
            "Thursday, November 23******",
            "Thursday, November 22******",
        ),
        (
            "Christmas Day",
            "Friday, December 24******* (Christmas Day observed)",
            "Monday, December 25",
            "Tuesday, December 25********",
        ),
    ]
    table = (
        "<table><tr><th><p>Holiday<sup>1</sup></p></th>"
        "<th>2027</th><th>2028</th><th>2029</th></tr>"
    )
    table += "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    table += "</table>"
    footnotes = (
        "<ol>"
        "<li>NYSE Arca Equities operates an Overnight Trading Session.</li>"
        "<li>Because the holiday falls on Saturday, January 1, 2028, "
        "no New Year’s Day holiday is observed.</li>"
        "<li>Overnight resumes after Good Friday.</li>"
        "<li>Overnight resumes after Juneteenth.</li>"
        "<li>Each market will close early at 1:00 p.m. "
        "(1:15 p.m. for eligible options) on Monday, July 3, 2028, "
        "and Tuesday, July 3, 2029.</li>"
        "<li>Each market will close early at 1:00 p.m. "
        "(1:15 p.m. for eligible options) on Friday, November 26, 2027, "
        "November 24, 2028, and November 23, 2029, respectively "
        "(the day after Thanksgiving).</li>"
        "<li>Overnight resumes after Christmas.</li>"
        "<li>Each market will close early at 1:00 p.m. "
        "(1:15 p.m. for eligible options) on Monday, December 24, 2029.</li>"
        "</ol>"
    )
    hours = _tabbed_nyse_html().partition(b"<div data-partial=")[2]
    return (table + footnotes).encode() + b"<div data-partial=" + hours


def test_nyse_parser_still_refuses_weekday_typos_without_required_years() -> None:
    from drift.prospective.window import parse_nyse_calendar

    with pytest.raises(ValueError, match="weekday"):
        parse_nyse_calendar(_nyse_2027_rollover_html(), require_core_hours=True)


def test_verify_current_window_handles_nyse_year_rollover_and_closure_notices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.prospective import window

    initial = datetime(2026, 12, 2, 22, tzinfo=UTC)
    monkeypatch.delenv("DRIFT_CALENDAR_SOURCE", raising=False)
    monkeypatch.setattr(window, "_clock", lambda: initial)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), initial))
    bound = window.configure_window(tmp_path, requested_start=date(2026, 12, 3))
    assert bound.dates[0] == date(2026, 12, 3)
    assert bound.all_dates[-1] == date(2027, 1, 8)

    later = datetime(2026, 12, 29, 21, 45, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: later)
    monkeypatch.setattr(
        window, "_fetch_nyse", lambda: (_nyse_2027_rollover_html(), later)
    )
    calendar, _digest, _received = window.verify_current_window(tmp_path)
    assert calendar.is_session(date(2026, 12, 30)) is True
    assert calendar.close(date(2026, 12, 30)) == datetime(2026, 12, 30, 21, tzinfo=UTC)
    assert calendar.is_session(date(2027, 1, 1)) is False
    assert calendar.is_session(date(2027, 1, 8)) is True

    emergency = _nyse_2027_rollover_html() + (
        b"<p>NYSE will be closed Wednesday, December 30, 2026.</p>"
    )
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (emergency, later))
    with pytest.raises(ValueError, match="closure notice"):
        window.verify_current_window(tmp_path)


def _alpaca_calendar_payload(
    calendar: config.NYSECalendar,
    start: date,
    end: date,
    *,
    drop: frozenset[date] = frozenset(),
    early_override: frozenset[date] = frozenset(),
) -> bytes:
    from datetime import timedelta

    rows = []
    day = start
    while day <= end:
        if calendar.is_session(day) and day not in drop:
            close_text = (
                "13:00"
                if (day in calendar.early_closes or day in early_override)
                else "16:00"
            )
            rows.append({"date": day.isoformat(), "open": "09:30", "close": close_text})
        day += timedelta(days=1)
    return json.dumps(rows).encode()


def test_alpaca_calendar_primary_and_fail_closed_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.prospective import window

    initial = datetime(2026, 12, 2, 22, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: initial)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), initial))
    bound = window.configure_window(tmp_path, requested_start=date(2026, 12, 3))

    later = datetime(2026, 12, 29, 21, 45, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: later)
    monkeypatch.setenv("DRIFT_CALENDAR_SOURCE", "alpaca")

    def fail_nyse() -> tuple[bytes, datetime]:
        raise AssertionError("NYSE fallback should not be called")

    monkeypatch.setattr(window, "_fetch_nyse", fail_nyse)

    valid_body = _alpaca_calendar_payload(
        bound.calendar, date(2026, 12, 3), date(2027, 12, 31)
    )
    monkeypatch.setattr(
        window, "_fetch_alpaca_calendar", lambda _start, _end: (valid_body, later)
    )
    calendar, digest, _received = window.verify_current_window(tmp_path)
    assert (tmp_path / f"alpaca-calendar-{digest}.json").read_bytes() == valid_body
    assert calendar.is_session(date(2026, 12, 30)) is True
    assert calendar.is_session(date(2027, 1, 1)) is False
    checks = sorted((tmp_path / "calendar-checks").glob(f"*-{digest}.json"))
    assert len(checks) == 1
    assert json.loads(checks[0].read_bytes())["status"] == "compatible"

    dropped = _alpaca_calendar_payload(
        bound.calendar,
        date(2026, 12, 3),
        date(2027, 12, 31),
        drop=frozenset({date(2026, 12, 30)}),
    )
    monkeypatch.setattr(
        window, "_fetch_alpaca_calendar", lambda _start, _end: (dropped, later)
    )
    with pytest.raises(ValueError, match="NYSE calendar changed for 2026-12-30"):
        window.verify_current_window(tmp_path)

    early = _alpaca_calendar_payload(
        bound.calendar,
        date(2026, 12, 3),
        date(2027, 12, 31),
        early_override=frozenset({date(2026, 12, 30)}),
    )
    monkeypatch.setattr(
        window, "_fetch_alpaca_calendar", lambda _start, _end: (early, later)
    )
    with pytest.raises(ValueError, match="NYSE calendar changed for 2026-12-30"):
        window.verify_current_window(tmp_path)

    def unavailable(_start: date, _end: date) -> tuple[bytes, datetime]:
        raise OSError("network down")

    monkeypatch.setattr(window, "_fetch_alpaca_calendar", unavailable)
    monkeypatch.setattr(
        window, "_fetch_nyse", lambda: (_nyse_2027_rollover_html(), later)
    )
    fallback_cal, _, _ = window.verify_current_window(tmp_path)
    assert fallback_cal.is_session(date(2026, 12, 30)) is True
    unavailable_logs = list(
        (tmp_path / "calendar-checks").glob("*-alpaca-unavailable.json")
    )
    assert len(unavailable_logs) == 1
    assert json.loads(unavailable_logs[0].read_bytes())["status"] == "unavailable"


def test_alpaca_malformed_and_edge_cases_fail_closed_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.prospective import window

    initial = datetime(2026, 12, 2, 22, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: initial)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), initial))
    bound = window.configure_window(tmp_path, requested_start=date(2026, 12, 3))
    later = datetime(2026, 12, 29, 21, 45, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: later)
    monkeypatch.setenv("DRIFT_CALENDAR_SOURCE", "alpaca")

    def fail_nyse() -> tuple[bytes, datetime]:
        raise AssertionError("NYSE fallback must not be called")

    monkeypatch.setattr(window, "_fetch_nyse", fail_nyse)

    for bad_body, match in (
        (b"{not json", "not valid JSON"),
        (b"[]", "empty or invalid"),
        (
            json.dumps(
                [{"date": "2026-12-30", "open": "10:00", "close": "16:00"}]
            ).encode(),
            "open hours changed",
        ),
        (
            json.dumps(
                [{"date": "2026-12-26", "open": "09:30", "close": "16:00"}]
            ).encode(),
            "weekend",
        ),
        (
            json.dumps(
                [{"date": "20261230", "open": "09:30", "close": "16:00"}]
            ).encode(),
            "date is invalid",
        ),
        (
            json.dumps(
                [
                    {"date": "2026-12-30", "open": "09:30", "close": "16:00"},
                    {"date": "2026-12-30", "open": "09:30", "close": "16:00"},
                ]
            ).encode(),
            "duplicate dates",
        ),
    ):
        monkeypatch.setattr(
            window, "_fetch_alpaca_calendar", lambda _s, _e, b=bad_body: (b, later)
        )
        with pytest.raises(ValueError, match=match):
            window.verify_current_window(tmp_path)

    def redirect_error(_s: date, _e: date) -> tuple[bytes, datetime]:
        raise ValueError("Alpaca calendar redirected outside its authorized origin")

    monkeypatch.setattr(window, "_fetch_alpaca_calendar", redirect_error)
    with pytest.raises(ValueError, match="redirected outside"):
        window.verify_current_window(tmp_path)

    monkeypatch.setenv("DRIFT_CALENDAR_SOURCE", "bogus")
    with pytest.raises(ValueError, match="unsupported calendar source"):
        window.verify_current_window(tmp_path)

    monkeypatch.setenv("DRIFT_CALENDAR_SOURCE", "alpaca")
    monkeypatch.setattr(
        window, "_fetch_nyse", lambda: (_nyse_2027_rollover_html(), later)
    )
    with pytest.raises(ValueError, match="weekday"):
        window.verify_current_window(tmp_path, require_nyse_html=True)

    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), later))
    nyse_cal, _, _ = window.verify_current_window(tmp_path, require_nyse_html=True)
    assert nyse_cal.is_session(date(2026, 12, 30)) is True
    assert bound.dates[0] == date(2026, 12, 3)


def test_alpaca_missing_credentials_falls_back_to_nyse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.prospective import window

    initial = datetime(2026, 12, 2, 22, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: initial)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), initial))
    window.configure_window(tmp_path, requested_start=date(2026, 12, 3))

    later = datetime(2026, 12, 29, 21, 45, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: later)
    monkeypatch.setenv("DRIFT_CALENDAR_SOURCE", "alpaca")
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    monkeypatch.delenv("ALPACA_API_KEY_ID", raising=False)
    monkeypatch.delenv("ALPACA_API_SECRET_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        window, "_fetch_nyse", lambda: (_nyse_2027_rollover_html(), later)
    )
    cred_fallback, _, _ = window.verify_current_window(tmp_path)
    assert cred_fallback.is_session(date(2026, 12, 30)) is True
    assert any(
        json.loads(p.read_bytes())["reason"] == "_CalendarSourceUnavailable"
        for p in (tmp_path / "calendar-checks").glob("*-alpaca-unavailable.json")
    )


def test_nyse_mixed_li_notice_and_rolled_off_year_holiday_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.prospective import window

    mixed = _nyse_2027_rollover_html().replace(
        b"<li>Overnight resumes after Good Friday.</li>",
        b"<li>NYSE will be closed Wednesday, December 30, 2026.<p>Details</p></li>",
    )
    with pytest.raises(ValueError, match="closure notice"):
        window.parse_nyse_calendar(mixed, required_years=frozenset({2026, 2027}))

    bare_sup = _nyse_2027_rollover_html().replace(
        b"<li>Overnight resumes after Good Friday.</li>",
        b"<li><sup>5</sup><p>Overnight resumes.</p></li>",
    )
    assert window.parse_nyse_calendar(
        bare_sup, required_years=frozenset({2026, 2027})
    ).is_session(date(2027, 1, 4))

    corrupted_future = _nyse_2027_rollover_html().replace(
        b"Monday, May 29", b"Monday, February 30"
    )
    with pytest.raises(ValueError, match="must be in range|out of range"):
        window.parse_nyse_calendar(
            corrupted_future, required_years=frozenset({2026, 2027})
        )

    initial = datetime(2026, 12, 2, 22, tzinfo=UTC)
    monkeypatch.delenv("DRIFT_CALENDAR_SOURCE", raising=False)
    monkeypatch.setattr(window, "_clock", lambda: initial)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), initial))
    window.configure_window(tmp_path, requested_start=date(2026, 12, 3))

    before_christmas = datetime(2026, 12, 22, 16, tzinfo=UTC)
    monkeypatch.setattr(window, "_clock", lambda: before_christmas)
    monkeypatch.setattr(
        window, "_fetch_nyse", lambda: (_nyse_2027_rollover_html(), before_christmas)
    )
    with pytest.raises(ValueError, match="does not cover"):
        window.verify_current_window(tmp_path)


def test_no_redirect_handler_blocks_cross_origin_redirects() -> None:
    import urllib.request
    from http.client import HTTPMessage
    from io import BytesIO

    from drift.prospective.window import _NoRedirect

    req = urllib.request.Request(
        "https://paper-api.alpaca.markets/v2/calendar",
        headers={"APCA-API-KEY-ID": "k", "APCA-API-SECRET-KEY": "s"},
    )
    with pytest.raises(ValueError, match="redirected outside"):
        _NoRedirect().redirect_request(
            req, BytesIO(b""), 302, "Found", HTTPMessage(), "https://evil.example/"
        )
