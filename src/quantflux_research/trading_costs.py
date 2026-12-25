"""What crossing the spread is assumed to cost (control_plane/trading_costs.yaml).

Daily bars do not show a spread, so a backtest charges a declared table by the
median dollars a stock trades a day. It is an assumption with a source, given at
three levels, and it is never read as a measurement.
"""

from datetime import date
from functools import cache
from importlib.resources import files
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

Level = Literal["low", "middle", "high"]
LEVELS: tuple[Level, ...] = ("low", "middle", "high")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CostSource(Strict):
    title: str
    url: HttpUrl
    tables: str
    terms: str
    reviewed: date


class CostRow(Strict):
    """Half-spreads in basis points from a median daily dollar volume upwards."""

    from_dollar_volume: float = Field(ge=0)
    low: float = Field(gt=0)
    middle: float = Field(gt=0)
    high: float = Field(gt=0)

    @model_validator(mode="after")
    def rising(self) -> "CostRow":
        if not self.low <= self.middle <= self.high:
            raise ValueError("low, middle and high rise")
        return self


class TradingCosts(Strict):
    source: CostSource
    judge_under: Level
    half_spread_bps: tuple[CostRow, ...] = Field(min_length=1)
    floor_dollars: float = Field(gt=0)
    limits: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def dearer_as_volume_falls(self) -> "TradingCosts":
        rows = self.half_spread_bps
        volumes = [row.from_dollar_volume for row in rows]
        if volumes != sorted(set(volumes), reverse=True) or volumes[-1] != 0:
            raise ValueError("Rows fall in dollar volume, and the last starts at 0")
        for level in LEVELS:
            costs = [getattr(row, level) for row in rows]
            if costs != sorted(costs):
                raise ValueError(f"{level} falls as dollar volume does")
        return self

    def half_spread(
        self, dollar_volume: float | None, price: float | None, level: Level
    ) -> float | None:
        """Basis points a side, or None when the stock's dollar volume or price is
        not known. No cost means no trade: it is not zero, nor the cheapest row."""
        if dollar_volume is None or price is None:
            return None
        if not price > 0 or not dollar_volume >= 0:
            raise ValueError("A price is above zero and a dollar volume is not below")
        row = next(
            r for r in self.half_spread_bps if dollar_volume >= r.from_dollar_volume
        )
        return max(getattr(row, level), 10_000 * self.floor_dollars / price)


@cache
def trading_costs() -> TradingCosts:
    path = files("quantflux_research").joinpath("control_plane", "trading_costs.yaml")
    return TradingCosts.model_validate(yaml.safe_load(path.read_text("utf-8")))
