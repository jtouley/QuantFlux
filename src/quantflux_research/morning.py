"""Is everything ready for today (`quantflux-paper morning`)?

It reads files only: the lake, the ledger, the limits and the strategy. It asks no
broker and needs no keys. Each line that is not ready says what to do.
"""

import hashlib
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal, NamedTuple

from quantflux_exec.evidence import Evidence, gather, new_york_day
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import RiskLimits, Strategy, load_limits, load_strategies
from quantflux_exec.reconcile import reconciliation_state
from quantflux_research.backtest import StrategyFile, load_bars, load_strategy
from quantflux_research.calendar import is_session
from quantflux_research.regime import load_rule, query_regime
from quantflux_research.scorecard import session_before
from quantflux_research.status import last_full_session

State = Literal["ready", "look", "NOT READY"]
RECONCILE = "run quantflux-exec-admin reconcile"


class Item(NamedTuple):
    what: str
    state: State
    detail: str


class Desk(NamedTuple):
    """Where everything is, and when it is asked about."""

    lake: Path
    ledger: Ledger
    limits_path: Path
    strategies: Path
    strategy_id: str
    now: datetime

    def limits(self) -> tuple[RiskLimits, bytes]:
        return load_limits(self.limits_path)

    def strategy(self) -> tuple[StrategyFile, str]:
        return load_strategy(self.strategies / f"{self.strategy_id}.yaml")

    def gate_strategy(self) -> Strategy:
        return load_strategies(self.strategies)[self.strategy_id]

    def evidence(self) -> Evidence:
        return gather(self.ledger, self.strategy_id, self.now)


def _today(desk: Desk) -> Item:
    day = new_york_day(desk.now)
    if is_session(day):
        return Item("today", "ready", f"{day} is a trading day")
    return Item("today", "look", f"The market is closed on {day}: nothing to do")


def _regime(desk: Desk) -> Item:
    try:
        found = query_regime(desk.lake, desk.now, desk.now, load_rule())
    except (OSError, ValueError) as exc:
        names = ", ".join(part.source_id for part in load_rule().components)
        todo = f"load {names} with quantflux-ingest"
        return Item("regime", "NOT READY", f"{exc} To do: {todo}")
    if found.state == "stressed" and not desk.gate_strategy().registered_for_stress:
        detail = "Stressed: the gate refuses new entries of this strategy"
        return Item("regime", "look", detail)
    return Item("regime", "ready", f"Fresh, and {found.state}")


def _prices(desk: Desk) -> Item:
    todo = "To do: load the prices with quantflux-ingest, then run quantflux-build"
    strategy, _ = desk.strategy()
    needed = set(strategy.universe) | {strategy.research.benchmark}
    session = last_full_session(desk.now)
    try:
        bars = load_bars(desk.lake, needed)
    except Exception as exc:  # DuckDB's errors share no base with ours
        name = type(exc).__name__
        return Item("prices", "NOT READY", f"Cannot be read ({name}). {todo}")
    behind = sorted(name for name in needed if bars.on(name, session) is None)
    if behind:
        names = ", ".join(behind[:5])
        detail = f"No {session} close for {len(behind)}: {names}. {todo}"
        return Item("prices", "NOT READY", detail)
    return Item("prices", "ready", f"Every close to {session}")


def _reconciled(desk: Desk) -> Item:
    seen, today = desk.evidence(), new_york_day(desk.now)
    if seen.failures:
        detail = "The scorecard has already failed: run quantflux-paper scorecard"
        return Item("reconciliation", "NOT READY", detail)
    waiting = reconciliation_state(desk.ledger).unacknowledged
    if waiting:
        todo = f"acknowledge-reconciliation --id {waiting[0]} --reason ..."
        detail = f"Differences wait for you. To do: quantflux-exec-admin {todo}"
        return Item("reconciliation", "NOT READY", detail)
    if today not in seen.reconciled_on:
        return Item("reconciliation", "NOT READY", f"Not run today. To do: {RECONCILE}")
    if seen.missing:
        detail = f"{seen.missing[0]}. To do: {RECONCILE}, two minutes after the order"
        return Item("reconciliation", "NOT READY", detail)
    before = session_before(today)
    if not any(r.day == today and r.day_start_equity > 0 for r in seen.readings):
        detail = f"The {before} close is not recorded yet. To do: {RECONCILE} later"
        return Item("reconciliation", "NOT READY", detail)
    begun = seen.trades and new_york_day(seen.trades[0].filled_at) <= before
    if begun and before not in seen.reconciled_on:
        detail = f"Done today, but not on {before}: that day does not count"
        return Item("reconciliation", "look", detail)
    return Item("reconciliation", "ready", f"Done today, with the {before} close")


def _kill_switch(desk: Desk) -> Item:
    if desk.ledger.kill_switch_on():
        todo = "find out why, then quantflux-exec-admin clear-kill-switch --reason ..."
        return Item("kill switch", "NOT READY", f"It is on. To do: {todo}")
    return Item("kill switch", "ready", "Off")


def _limits(desk: Desk) -> Item:
    limits, raw = desk.limits()
    closed = [
        name
        for name, value in (
            ("position_max_per_underlying_pct", limits.position_max_per_underlying_pct),
            ("margin.max_gross_exposure_ratio", limits.margin.max_gross_exposure_ratio),
            ("order.llm_orders_per_day", limits.order.llm_orders_per_day),
        )
        if value == 0
    ]
    if limits.mode != "paper" or closed:
        why = f"{', '.join(closed)} at 0 refuse every entry" if closed else "not paper"
        return Item("limits", "NOT READY", f"{why}. To do: set them in the limits file")
    return _loaded(desk, "limits", hashlib.sha256(raw).hexdigest())


def _loaded(desk: Desk, what: str, sha: str) -> Item:
    """Whether the gateway last started with the file as it is now."""
    starts = desk.evidence().starts
    if not starts:
        detail = "Valid, and the gateway has not started yet"
        return Item(what, "look", detail)
    last = starts[-1]
    loaded = last.limits if what == "limits" else last.strategies.get(desk.strategy_id)
    if loaded != sha:
        detail = "The file changed since the gateway started. To do: restart it"
        return Item(what, "NOT READY", detail)
    return Item(what, "ready", "Valid, and what the gateway started with")


def _strategy(desk: Desk) -> Item:
    strategy, sha = desk.strategy()
    gate = desk.gate_strategy()
    if "stock" not in gate.asset_classes:
        detail = "It trades no stock, and the paper account trades nothing else"
        return Item("strategy", "NOT READY", detail)
    sealed = strategy.research.split.sealed.end
    first = desk.evidence().first_sent
    if sealed >= new_york_day(first or desk.now):
        detail = f"Its own windows run to {sealed}: paper days before that cannot count"
        return Item("strategy", "look", detail)
    return _loaded(desk, "strategy", sha)


def _room(desk: Desk) -> Item:
    """Whether the limits let the account hold what the backtester would."""
    strategy, _ = desk.strategy()
    limits, _ = desk.limits()
    fewest = min(signal.count for signal in strategy.research.variants())
    picks = min(fewest, len(strategy.universe))
    share = min(
        Decimal(1),
        limits.margin.max_gross_exposure_ratio,
        picks * limits.position_max_per_underlying_pct / 100,
    )
    if share < 1:
        detail = (
            f"With {picks} stocks at a time your limits allow {share:.0%} invested. "
            "The backtest always has 100%. At 80% one account in five that "
            "follows it faithfully fails, and at 60% nearly all"
        )
        return Item("room to track", "look", detail)
    return Item("room to track", "ready", "The limits allow what the backtest holds")


ITEMS: tuple[tuple[str, Callable[[Desk], Item]], ...] = (
    ("today", _today),
    ("regime", _regime),
    ("prices", _prices),
    ("reconciliation", _reconciled),
    ("kill switch", _kill_switch),
    ("limits", _limits),
    ("strategy", _strategy),
    ("room to track", _room),
)


def morning(desk: Desk) -> list[Item]:
    """Every item, in the order to deal with them. One that cannot be read is not
    ready, and says so without repeating what a file holds."""
    found = []
    for what, look in ITEMS:
        try:
            found.append(look(desk))
        except (ArithmeticError, KeyError, OSError, TypeError, ValueError) as exc:
            # A plain ValueError is our own words. Any other can quote a file.
            why = str(exc) if type(exc) is ValueError else type(exc).__name__
            detail = f"Cannot be read: {why}. To do: check its file"
            found.append(Item(what, "NOT READY", detail))
    return found


def render(items: list[Item]) -> str:
    return "\n".join(f"{item.state:<10}{item.what}: {item.detail}" for item in items)
