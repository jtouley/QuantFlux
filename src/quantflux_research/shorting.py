"""The declared rules for short positions (control_plane/shorting.yaml): margin as
the broker publishes it, and borrow fees nobody here has measured."""

from datetime import date
from functools import cache
from importlib.resources import files

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ShortingSource(Strict):
    title: str
    url: HttpUrl
    reviewed: date


class LongRow(Strict):
    under: float | None = Field(gt=0)
    share: float = Field(ge=0, le=1)


class ShortRow(LongRow):
    dollars: float = Field(ge=0)


def _row[Row: LongRow](rows: tuple[Row, ...], price: float) -> Row:
    return next(r for r in rows if r.under is None or price < r.under)


class Shorting(Strict):
    source: ShortingSource
    initial_margin: float = Field(gt=0, le=1)
    long_maintenance: tuple[LongRow, ...] = Field(min_length=1)
    short_maintenance: tuple[ShortRow, ...] = Field(min_length=1)
    borrow_fees: tuple[float, ...] = Field(min_length=2)
    borrow_fee_days: int = Field(gt=0)
    judge_fee: float
    limits: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def in_order(self) -> "Shorting":
        for rows in (self.long_maintenance, self.short_maintenance):
            bounds = [r.under for r in rows]
            if bounds[-1] is not None or None in bounds[:-1]:
                raise ValueError("Only the last maintenance row has no price bound")
            if bounds[:-1] != sorted(bounds[:-1]):
                raise ValueError("Maintenance rows rise in price")
        if list(self.borrow_fees) != sorted(set(self.borrow_fees)):
            raise ValueError("Borrow fees rise")
        if self.borrow_fees[0] != 0 or self.judge_fee not in self.borrow_fees[1:]:
            raise ValueError("Fees start at 0, and a result is never judged under it")
        return self

    def long_share(self, price: float) -> float:
        """Equity needed to keep a long position, per dollar of its value."""
        return _row(self.long_maintenance, price).share

    def short_share(self, price: float) -> float:
        """Equity needed to keep a short position, per dollar of its value."""
        row = _row(self.short_maintenance, price)
        return max(row.dollars / price, row.share)


@cache
def shorting() -> Shorting:
    path = files("quantflux_research").joinpath("control_plane", "shorting.yaml")
    return Shorting.model_validate(yaml.safe_load(path.read_text("utf-8")))
