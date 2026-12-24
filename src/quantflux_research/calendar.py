"""The NYSE trading calendar: which days the exchange opened, and when it closed.

calendars/nyse.yaml is a reviewed declaration of every full closure and early
close over a stated range. A day outside that range raises: nothing here guesses
a holiday. quantflux-contracts writes the sessions into the dbt project
(transform_gen), so the quality rules on daily bars read the same calendar.
"""

from datetime import date, datetime, time, timedelta
from functools import cache, cached_property
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

# The exchange's own clock: sessions, closing times and bars are dated by it.
EXCHANGE = ZoneInfo("America/New_York")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SpecialDay(Strict):
    day: date
    reason: str = Field(min_length=1)
    source: str | None = None


class TradingCalendar(Strict):
    id: str
    name: str
    source: str = Field(min_length=1)
    source_url: HttpUrl
    reviewed: date
    review: str = Field(min_length=1)
    first_day: date
    last_day: date
    regular_close: time
    early_close: time
    closures: tuple[SpecialDay, ...]
    early_closes: tuple[SpecialDay, ...]

    @model_validator(mode="after")
    def consistent(self) -> "TradingCalendar":
        listed = [d.day for d in (*self.closures, *self.early_closes)]
        if len(set(listed)) != len(listed):
            raise ValueError("A day is listed twice")
        for day in listed:
            if not self.first_day <= day <= self.last_day:
                raise ValueError(f"{day} is outside the declared range")
            if day.weekday() > 4:
                raise ValueError(f"{day} is a weekend, which is never a session")
        for days in (self.closures, self.early_closes):
            if [d.day for d in days] != sorted(d.day for d in days):
                raise ValueError("Days are listed in order")
        return self

    @cached_property
    def closed_days(self) -> frozenset[date]:
        return frozenset(closure.day for closure in self.closures)

    def is_session(self, day: date) -> bool:
        # A datetime is a date to Python, but never equal to one: it would read as open.
        if isinstance(day, datetime):
            raise TypeError("Ask about a date, not a moment")
        if not self.first_day <= day <= self.last_day:
            raise ValueError(
                f"{day} is outside {self.id}'s declared range, {self.first_day} to "
                f"{self.last_day}: extend calendars/{self.id}.yaml"
            )
        return day.weekday() < 5 and day not in self.closed_days

    def sessions(self, start: date, end: date) -> list[date]:
        """Every session from start to end, both included."""
        span = (start + timedelta(days=n) for n in range((end - start).days + 1))
        return [day for day in span if self.is_session(day)]

    def close_time(self, day: date) -> time:
        """The New York time the regular session ends on a session."""
        if not self.is_session(day):
            raise ValueError(f"{day} is not a session")
        early = day in {short.day for short in self.early_closes}
        return self.early_close if early else self.regular_close


def calendars_dir() -> Path:
    """calendars/ in a checkout, else the copy packaged with the wheel."""
    from importlib.resources import files

    checkout = Path(__file__).resolve().parents[2] / "calendars"
    if checkout.is_dir():
        return checkout
    return Path(str(files("quantflux_research").joinpath("calendars")))


@cache
def load_calendar(directory: Path | None = None) -> TradingCalendar:
    path = (directory or calendars_dir()) / "nyse.yaml"
    return TradingCalendar.model_validate(yaml.safe_load(path.read_text()))


def is_session(day: date) -> bool:
    """Whether the NYSE opened on this day; raises outside the declared range."""
    return load_calendar().is_session(day)


def sessions(start: date, end: date) -> list[date]:
    """Every NYSE session from start to end, both included."""
    return load_calendar().sessions(start, end)


def close_time(day: date) -> time:
    """The New York time a session's regular trading ended (13:00 on an early close)."""
    return load_calendar().close_time(day)
