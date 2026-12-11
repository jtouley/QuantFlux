"""Typed orders, portfolio state and owner configuration for the gate."""

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

BrokerName = Literal["alpaca", "robinhood"]
AssetClass = Literal["stock", "option", "crypto"]
Mode = Literal["paper", "live"]
OPTION_MULTIPLIER = Decimal(100)

Symbol = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9./-]{0,14}$")]
Alias = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{1,31}$")]
Positive = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
Finite = Annotated[Decimal, Field(allow_inf_nan=False)]
Percent = Annotated[Decimal, Field(ge=0, le=1000, allow_inf_nan=False)]


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OptionContract(Frozen):
    expiry: date
    strike: Positive
    right: Literal["call", "put"]


class Leg(Frozen):
    asset_class: AssetClass
    side: Literal["buy", "sell"]
    effect: Literal["open", "close"]
    ratio: Positive = Decimal(1)
    option: OptionContract | None = None

    @model_validator(mode="after")
    def option_matches_class(self) -> "Leg":
        if (self.asset_class == "option") != (self.option is not None):
            raise ValueError("Option legs, and only option legs, carry a contract")
        return self

    @property
    def sign(self) -> int:
        return 1 if self.side == "buy" else -1

    @property
    def multiplier(self) -> Decimal:
        return OPTION_MULTIPLIER if self.asset_class == "option" else Decimal(1)


class Order(Frozen):
    """One order on one underlying.

    A single-leg limit is the price per share, contract unit or coin. A multi-leg
    limit is the net price per unit: positive for a debit, negative for a credit.
    """

    strategy_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,63}$")
    account_alias: Alias
    underlying: Symbol
    legs: tuple[Leg, ...] = Field(min_length=1, max_length=4)
    quantity: Positive
    order_type: Literal["limit", "stop", "stop_limit", "market"]
    limit_price: Finite | None = None
    stop_price: Positive | None = None
    purpose: Literal["entry", "exit", "flatten"]
    attached_stop: Positive | None = None
    source: Literal["llm", "runner"] = "llm"

    @model_validator(mode="after")
    def coherent(self) -> "Order":
        needs_limit = self.order_type in ("limit", "stop_limit")
        needs_stop = self.order_type in ("stop", "stop_limit")
        if needs_limit != (self.limit_price is not None):
            raise ValueError("limit_price is required for, and only for, limit orders")
        if needs_stop != (self.stop_price is not None):
            raise ValueError("stop_price is required for, and only for, stop orders")
        if len(self.legs) == 1 and self.limit_price is not None:
            if self.limit_price <= 0:
                raise ValueError("A single-leg limit price must be positive")
        if len(self.legs) > 1:
            if any(leg.asset_class != "option" for leg in self.legs):
                raise ValueError("Multi-leg orders hold option legs only")
            if len({(leg.option, leg.side) for leg in self.legs}) != len(self.legs):
                raise ValueError("Duplicate legs")
        if self.attached_stop is not None:
            if self.purpose != "entry" or len(self.legs) != 1:
                raise ValueError("Only a single-leg entry carries an attached stop")
            if self.order_type != "limit":
                raise ValueError("An attached stop needs a limit entry")
            buying = self.legs[0].side == "buy"
            if (self.attached_stop < self.limit_price) != buying:
                raise ValueError("An attached stop sits below a buy and above a sell")
        effect = "open" if self.purpose == "entry" else "close"
        if any(leg.effect != effect for leg in self.legs):
            raise ValueError("Entries open every leg; exits and flattens close them")
        return self


def instrument_key(underlying: str, option: OptionContract | None) -> str:
    """The key quotes and positions use for one tradable instrument."""
    if option is None:
        return underlying
    right = option.right[0].upper()
    strike = f"{option.strike.normalize():f}"
    return f"{underlying}:{option.expiry.isoformat()}:{right}:{strike}"


class Quote(Frozen):
    price: Positive
    as_of: AwareDatetime
    delta: Finite | None = None


class Borrow(Frozen):
    shortable: bool
    easy_to_borrow: bool


class Regime(Frozen):
    state: Literal["calm", "stressed"]
    as_of: AwareDatetime


class LossSale(Frozen):
    underlying: Symbol
    sold_on: date


class Position(Frozen):
    account_alias: Alias
    broker: BrokerName
    underlying: Symbol
    asset_class: AssetClass
    option: OptionContract | None = None
    quantity: Finite
    cost_basis: Finite
    price: Positive
    delta: Finite | None = None
    opened_on: date

    @property
    def key(self) -> str:
        return instrument_key(self.underlying, self.option)

    @property
    def multiplier(self) -> Decimal:
        return OPTION_MULTIPLIER if self.asset_class == "option" else Decimal(1)

    @property
    def value(self) -> Decimal:
        return self.quantity * self.multiplier * self.price


class Portfolio(Frozen):
    as_of: AwareDatetime
    equity: Finite
    cash: Finite
    day_start_equity: Finite
    peak_equity: Finite
    maintenance_requirement: Finite
    positions: tuple[Position, ...] = ()


class Strategy(Frozen):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,63}$")
    asset_classes: frozenset[Literal["stock", "option", "crypto", "short"]]
    universe: frozenset[Symbol] = Field(min_length=1)
    allow_short_expiry: bool = False
    registered_for_stress: bool = False
    runner_orders_per_day: int = Field(default=0, ge=0)
    # The research backtester's section (signal, costs, time splits). The gate
    # never reads it; quantflux_research.backtest validates it.
    research: dict[str, Any] | None = None


class OptionLimits(Frozen):
    max_premium_per_trade_pct: Percent
    max_premium_total_pct: Percent
    min_days_to_expiry: int = Field(ge=0)


class ShortLimits(Frozen):
    max_per_name_pct: Percent
    max_gross_pct: Percent


class MarginLimits(Frozen):
    max_gross_exposure_ratio: Annotated[Decimal, Field(ge=0, le=10)]
    min_maintenance_cushion_pct: Percent
    assumed_maintenance_rate_pct: Percent


class OrderLimits(Frozen):
    max_limit_distance_pct: Percent
    llm_orders_per_day: int = Field(ge=0)
    proposal_ttl_seconds: int = Field(gt=0)


class LossLimits(Frozen):
    max_daily_loss_pct: Percent
    max_drawdown_pct: Percent


class DayTradeLimits(Frozen):
    max_per_5_days: int = Field(ge=0)
    exempt_brokers: frozenset[BrokerName] = frozenset()


class FreshnessLimits(Frozen):
    llm_quote_seconds: int = Field(gt=0)
    runner_quote_seconds: int = Field(gt=0)
    regime_seconds: int = Field(gt=0)


class WashSaleLimits(Frozen):
    window_days: int = Field(ge=0)
    advisory: bool


class RiskLimits(Frozen):
    """Owner limits. Every field is required, so a partial file fails closed."""

    mode: Mode
    accounts: dict[BrokerName, Alias] = Field(min_length=1)
    options: OptionLimits
    shorts: ShortLimits
    margin: MarginLimits
    crypto_max_pct: Percent
    position_max_per_underlying_pct: Percent
    order: OrderLimits
    loss: LossLimits
    day_trades: DayTradeLimits
    freshness: FreshnessLimits
    wash_sale: WashSaleLimits
    near_limit_fraction: Annotated[Decimal, Field(gt=0, le=1)]


def load_limits(path: Path) -> tuple[RiskLimits, bytes]:
    """Read owner limits and return them with the exact bytes for hashing."""
    raw = path.read_bytes()
    return RiskLimits.model_validate(yaml.safe_load(raw)), raw


def load_strategies(directory: Path) -> dict[str, Strategy]:
    strategies: dict[str, Strategy] = {}
    for path in sorted(directory.glob("*.yaml")):
        strategy = Strategy.model_validate(yaml.safe_load(path.read_bytes()))
        if path.stem != strategy.id:
            raise ValueError(f"Strategy filename does not match its ID: {path.name}")
        strategies[strategy.id] = strategy
    return strategies
