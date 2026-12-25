"""Whether the weeks of paper trading passed (`quantflux-paper scorecard`).

For one paper account and one strategy it puts two halves together: what the order
ledger proves (`quantflux_exec.evidence`) and how the account's closes compare with
the backtest (`tracking`). The verdict is

- `failed` when something happened that no later day can mend, or when 40 days are in
  and the account did not do what the backtest says;
- `not yet` when days are missing, or anything needed is missing or unreadable;
- `passed` when neither is so.

The import runs one way: this package reads the gateway's ledger through
`quantflux_exec`, and `quantflux_exec` never imports this one, so nothing here can
reach an order. A file handed over between the two would be one more thing to go stale
or be edited. Neither MCP server imports this module: what it prints follows from
Alpaca's prices, which are not for a model.
"""

from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal, NamedTuple

import duckdb

from quantflux_exec.evidence import Evidence, Reading, gather, new_york_day
from quantflux_exec.ledger import Ledger
from quantflux_research.backtest import StrategyFile, Strict
from quantflux_research.calendar import EXCHANGE, close_time, is_session, sessions
from quantflux_research.tracking import Comparison, compare

# Eight weeks of five trading days.
DAYS_NEEDED = 40
# Alpaca may correct a close by a little. A larger difference is no correction.
CORRECTION = 0.001

Verdict = Literal["not yet", "passed", "failed"]


class Scorecard(Strict):
    account: str
    strategy: str
    verdict: Verdict
    # Trading days that count, from the day of the first fill.
    covered: int
    first_day: date | None
    unreconciled: tuple[date, ...]
    failures: tuple[str, ...]
    missing: tuple[str, ...]
    notes: tuple[str, ...]
    evidence: Evidence
    comparison: Comparison | None


def session_before(day: date) -> date:
    day -= timedelta(days=1)
    while not is_session(day):
        day -= timedelta(days=1)
    return day


def last_close(now: datetime) -> datetime:
    """When the exchange last closed."""
    day = new_york_day(now)
    if not is_session(day):
        day = session_before(day)
    closed = datetime.combine(day, close_time(day), EXCHANGE)
    if closed > now:
        day = session_before(day)
        closed = datetime.combine(day, close_time(day), EXCHANGE)
    return closed


def closes_of(
    readings: Iterable[Reading], first_fill: datetime
) -> tuple[dict[date, float], list[str]]:
    """The account's equity at each close, from the close before the first fill on.

    A reading holds the equity at the last close before its day, so each close comes
    from the next day's reading. Before the first fill the account is all cash, which
    gives the first close whatever the broker showed then.
    """
    base = session_before(new_york_day(first_fill))
    found: dict[date, float] = {}
    problems = []
    for reading in readings:
        if reading.at < first_fill and not reading.held:
            found[base] = float(reading.cash)
    for reading in readings:
        close, day = float(reading.day_start_equity), session_before(reading.day)
        if close <= 0 or day <= base:
            continue
        if abs(found.get(day, close) - close) > CORRECTION * close:
            problems.append(f"{day}: two readings give its close differently")
        found[day] = close
    if base not in found:
        problems.append("there is no reading of the account before its first fill")
    return found, problems


def _strategy_problems(
    evidence: Evidence, strategy: str, sha: str
) -> tuple[list[str], list[str], list[str]]:
    """Whether one strategy file was in force from the first order on."""
    if evidence.first_sent is None:
        return [], [], []
    before = [start for start in evidence.starts if start.at <= evidence.first_sent]
    if not before:
        return [], ["no record of the strategy the gateway started with"], []
    later = [start for start in evidence.starts if start.at > evidence.first_sent]
    failures, missing, notes = [], [], []
    versions = {before[-1].strategies.get(strategy)}
    for start in later:
        version = start.strategies.get(strategy)
        if version not in versions:
            day = new_york_day(start.at)
            failures.append(f"{day}: the gateway started with another strategy file")
        versions.add(version)
    if sha not in versions:
        missing.append(
            "the strategy file is not the one that was traded. The ledger's `start` "
            "records hold its text"
        )
    for name in ("limits", "code"):
        changes = len({getattr(start, name) for start in (before[-1], *later)}) - 1
        if changes:
            notes.append(f"the {name} changed after the first order ({changes} times)")
    return failures, missing, notes


def _covered(
    evidence: Evidence, days: Iterable[date], closes: Mapping[date, float]
) -> list[date]:
    """Days with a reconciliation, a look at the stops, and both of their closes."""
    looked = {r.day for r in evidence.readings if r.without_stop is not None}
    return [
        day
        for day in days
        if day in evidence.reconciled_on
        and day in looked
        and day in closes
        and session_before(day) in closes
    ]


def _compared(
    lake: Path,
    strategy: StrategyFile,
    sha: str,
    closes: Mapping[date, float],
    evidence: Evidence,
) -> tuple[Comparison | None, list[str]]:
    try:
        return compare(lake, strategy, sha, closes, evidence), []
    except (ArithmeticError, OSError, ValueError, duckdb.Error) as exc:
        return None, [f"no comparison with the backtest: {exc}"]


def _judged(
    lake: Path,
    strategy: StrategyFile,
    sha: str,
    closes: Mapping[date, float],
    evidence: Evidence,
    end: date,
    whole: Comparison,
) -> tuple[list[str], list[str]]:
    """What the comparison says once enough days are in, and what kept it from saying.

    It is judged over the first 40 days, so going on until it looks right does not
    help, and over every day since, so what came after does not hide.
    """
    first: Comparison | None = whole
    problems: list[str] = []
    if end < whole.end:
        early = {day: close for day, close in closes.items() if day <= end}
        first, problems = _compared(lake, strategy, sha, early, evidence)
    if any(part is not None and not part.can_judge for part in (first, whole)):
        problems.append(
            "the backtest held something on too few days (or never moved), so "
            "following it cannot be told from doing nothing"
        )
    found = [f"over all {whole.days} days, {text}" for text in whole.problems]
    if first is not None and first is not whole:
        found += [f"over the first {first.days} days, {t}" for t in first.problems]
    return found, problems


def _other_notes(ledger: Ledger, comparison: Comparison | None) -> list[str]:
    found = []
    others = [path for path in ledger.root.parent.glob("paper-*") if path.is_dir()]
    if len(others) > 1:
        found.append(
            f"{len(others)} paper accounts have a ledger here. Starting over until one "
            "passes is not a pass"
        )
    if comparison is not None and comparison.without_every_price:
        count = comparison.without_every_price
        found.append(f"{count} stocks of the universe lack a price on some day")
    return found


def _verdict(failures: list[str], missing: list[str]) -> Verdict:
    if failures:
        return "failed"
    return "not yet" if missing else "passed"


class _Tracked(NamedTuple):
    """The days since the first fill, and how they compare with the backtest."""

    days: list[date]
    covered: list[date]
    comparison: Comparison | None
    failures: list[str]
    missing: list[str]


def _unread(
    evidence: Evidence, closed: datetime, closes: Mapping[date, float]
) -> list[str]:
    """Whether the last session went by with nobody looking after it."""
    if evidence.last_reconciled is None or evidence.last_reconciled < closed:
        return [f"nothing was reconciled since the {closed.date()} close"]
    if closed.date() not in closes:
        return [f"the {closed.date()} close is not recorded yet"]
    return []


def _tracked(
    lake: Path, strategy: StrategyFile, sha: str, evidence: Evidence, closed: datetime
) -> _Tracked:
    first_fill = evidence.trades[0].filled_at
    days = sessions(new_york_day(first_fill), closed.date())
    closes, missing = closes_of(evidence.readings, first_fill)
    covered = _covered(evidence, days, closes)
    unread = _unread(evidence, closed, closes)
    if missing:
        return _Tracked(days, covered, None, [], missing + unread)
    comparison, missing = _compared(lake, strategy, sha, closes, evidence)
    missing += unread
    if comparison is None:
        return _Tracked(days, covered, None, [], missing)
    covered = [day for day in covered if day <= comparison.end]
    if comparison.end < max(closes):
        missing.append(
            f"prices reach {comparison.end} only, and the account's closes "
            f"{max(closes)}"
        )
    failures: list[str] = []
    if len(covered) >= DAYS_NEEDED:
        end = covered[DAYS_NEEDED - 1]
        failures, problems = _judged(
            lake, strategy, sha, closes, evidence, end, comparison
        )
        missing += problems
    return _Tracked(days, covered, comparison, failures, missing)


def scorecard(
    lake: Path,
    ledger: Ledger,
    account: str,
    strategy: StrategyFile,
    sha: str,
    now: datetime,
) -> Scorecard:
    evidence = gather(ledger, strategy.id, now)
    failures, missing = list(evidence.failures), list(evidence.missing)
    files = _strategy_problems(evidence, strategy.id, sha)
    failures += files[0]
    missing += files[1]
    judged: list[str] = []
    covered: list[date] = []
    days: list[date] = []
    comparison = None
    if not evidence.trades:
        missing.append("no order has filled, so no trading day counts yet")
    else:
        found = _tracked(lake, strategy, sha, evidence, last_close(now))
        missing += found.missing
        covered, days = found.covered, found.days
        comparison, judged = found.comparison, found.failures
    if len(covered) < DAYS_NEEDED:
        missing.append(f"{len(covered)} of {DAYS_NEEDED} trading days are covered")
    failures += judged
    return Scorecard(
        account=account,
        strategy=strategy.id,
        verdict=_verdict(failures, missing),
        covered=len(covered),
        first_day=days[0] if days else None,
        unreconciled=tuple(d for d in days if d not in evidence.reconciled_on),
        failures=tuple(failures),
        missing=tuple(missing),
        notes=(*files[2], *evidence.notes, *_other_notes(ledger, comparison)),
        evidence=evidence,
        comparison=comparison,
    )


def _comparison_lines(found: Comparison) -> list[str]:
    signal = f"{found.signal.feature}, {found.signal.select} {found.signal.count}"
    return [
        f"Against the backtest ({signal}), {found.days} days to the {found.end} close:",
        f"  account {found.account:+.2%}, backtest {found.backtest.estimate:+.2%} "
        f"(95% interval {found.backtest.low:+.2%} to {found.backtest.high:+.2%})",
        f"  tracking error {found.tracking_error:.1%} a year; an idle account's would "
        f"be {found.idle.estimate:.1%} ({found.idle.low:.1%} to {found.idle.high:.1%}),"
        f" so {found.allowed:.1%} is allowed",
        "  the backtest takes over the account's stop-outs and the "
        f"{found.locked} days the gate's loss limits kept entries out",
        f"  without those two it made {found.undisturbed:+.2%}",
    ]


def render(card: Scorecard) -> str:
    seen, absent = card.evidence, card.unreconciled
    cash = "-" if seen.lowest_cash is None else f"{seen.lowest_cash:,.2f}"
    dates = ", ".join(str(day) for day in absent[:5]) + (", ..." * (len(absent) > 5))
    named = f" ({dates})" if absent else ""
    allowed = ", as the limits allowed. For those this shows no person's confirmation"
    unasked = allowed if seen.unattended else ""
    lines = [
        f"Paper account {card.account}, strategy {card.strategy}: {card.verdict}",
        "",
        f"Trading days covered: {card.covered} of {DAYS_NEEDED}, since "
        f"{card.first_day or 'no fill yet'}",
        f"Days without a reconciliation: {len(absent)}{named}",
        f"Orders with the whole chain behind them: {seen.proven} of {seen.orders}",
        f"Orders sent with nobody asked: {seen.unattended}{unasked}",
        f"Lowest cash: {cash} (below zero is borrowed money)",
        f"Entries: {seen.entries}, {seen.entries_without_stop} of them without a stop",
        f"Orders rejected: {seen.rejected}. Answers lost: {seen.lost}, later found: "
        f"{seen.found}. Kill switch used: {seen.kills}",
    ]
    if card.comparison is not None:
        lines += _comparison_lines(card.comparison)
    for title, items in (
        ("Failed:", card.failures),
        ("Missing, and it counts against passing:", card.missing),
        ("To know:", card.notes),
    ):
        lines += ["", title, *(f"- {item}" for item in items)] if items else []
    return "\n".join(lines)
