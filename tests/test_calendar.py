"""The NYSE session calendar: the declaration, its checks and the generated seed."""

from datetime import date, datetime, time
from pathlib import Path

import pytest
import yaml

from quantflux_research import calendar
from quantflux_research.calendar import TradingCalendar, load_calendar

CHECKOUT = Path(__file__).resolve().parents[1]


def test_weekends_holidays_and_special_closures_are_not_sessions() -> None:
    for closed in (
        date(2026, 4, 3),  # Good Friday
        date(2026, 7, 3),  # Independence Day, on the Friday before
        date(2026, 4, 4),  # a Saturday
        date(2018, 12, 5),  # day of mourning
        date(2025, 1, 9),  # day of mourning
        date(2021, 6, 18),
    ):
        expected = closed == date(2021, 6, 18)  # Juneteenth was first kept in 2022
        assert calendar.is_session(closed) is expected
    assert calendar.is_session(date(2026, 4, 7))
    assert calendar.sessions(date(2026, 4, 2), date(2026, 4, 7)) == [
        date(2026, 4, 2),
        date(2026, 4, 6),
        date(2026, 4, 7),
    ]


def test_sessions_close_at_four_or_at_one() -> None:
    assert calendar.close_time(date(2026, 11, 25)) == time(16)
    assert calendar.close_time(date(2026, 11, 27)) == time(13)
    with pytest.raises(ValueError, match="not a session"):
        calendar.close_time(date(2026, 11, 26))


@pytest.mark.parametrize("day", [date(2015, 12, 31), date(2029, 1, 2)])
def test_a_day_nobody_declared_is_refused(day: date) -> None:
    for ask in (calendar.is_session, calendar.close_time):
        with pytest.raises(ValueError, match="outside nyse's declared range"):
            ask(day)
    with pytest.raises(ValueError, match="extend calendars/nyse.yaml"):
        calendar.sessions(day, day)


def test_a_moment_is_not_a_day() -> None:
    with pytest.raises(TypeError, match="not a moment"):
        calendar.is_session(datetime(2026, 4, 3, 12))


def _document() -> dict:
    return yaml.safe_load((CHECKOUT / "calendars" / "nyse.yaml").read_text())


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d["closures"].append(d["closures"][-1]), "listed twice"),
        (lambda d: d["early_closes"].append(d["closures"][0]), "listed twice"),
        (lambda d: d.update(last_day=date(2027, 1, 1)), "outside the declared range"),
        (lambda d: d["closures"][0].update(day=date(2016, 1, 2)), "weekend"),
        (lambda d: d["closures"].reverse(), "in order"),
        (lambda d: d.pop("reviewed"), "reviewed"),
    ],
)
def test_a_wrong_declaration_is_refused(change, message: str) -> None:
    document = _document()
    TradingCalendar.model_validate(document)
    change(document)
    with pytest.raises(ValueError, match=message):
        TradingCalendar.model_validate(document)


def test_special_closures_cite_the_exchange() -> None:
    cited = {c.day for c in load_calendar().closures if c.source}
    assert cited == {date(2018, 12, 5), date(2025, 1, 9)}
