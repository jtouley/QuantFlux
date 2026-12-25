"""What needs the owner's attention in the lake (`quantflux-status`).

For each source in use: whether it is overdue for the cadence its catalog entry's
`refresh` declares, and which of its loads were refused or never finished. For
the warehouse: whether LATEST exists, holds the newest files, or is waiting for
the owner to accept a held build. It reads the lake and changes nothing.

A source with no accepted load is not in use and is never overdue. This judges
our copy, not the publisher: an overdue source may have nothing new.

The cadence words follow health-data-registry's CATALOG_CADENCE, with one it does
not have: `weekdays`, judged by the exchange's calendar.
"""

import argparse
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from covenant import status as shared
from covenant.build.run import latest_build
from covenant.lake.sources import adapter_type, barred
from covenant.lake.store import manifests
from covenant.project import Strict
from pydantic import AwareDatetime

from quantflux_research import calendar
from quantflux_research.project import context, lake_root, tables
from quantflux_research.registry import Source, load_catalog

# How long after a load the next is due, for the sources not judged by session.
CADENCE = {"quarterly": timedelta(days=92), "twice-monthly": timedelta(days=31)}
DAILY = timedelta(hours=36)  # a day, and half of one for a late run


class SourceStatus(Strict):
    source_id: str
    refresh: str
    last_load: AwareDatetime | None
    overdue: str | None
    # Loads that were refused or did not finish, and have not passed since.
    problems: tuple[str, ...]
    # Why no copy may be kept, where the publisher's terms say so.
    barred: str | None = None


class BuildStatus(Strict):
    build_id: str | None
    built_at: AwareDatetime | None
    problems: tuple[str, ...]
    # Warning rules that did not pass. Recorded, not a reason to act by themselves.
    warnings: tuple[str, ...]


class Status(Strict):
    as_of: AwareDatetime
    sources: tuple[SourceStatus, ...]
    build: BuildStatus

    @property
    def needs_attention(self) -> bool:
        return bool(self.build.problems) or any(
            source.overdue or source.problems for source in self.sources
        )


def last_full_session(now: datetime) -> date:
    """The newest session before today in New York. Today's may not be out yet."""
    day = now.astimezone(calendar.EXCHANGE).date() - timedelta(days=1)
    while not calendar.is_session(day):
        day -= timedelta(days=1)
    return day


def overdue(lake: Path, source: Source, now: datetime) -> str | None:
    """Why the source's copy is older than its cadence allows, or None."""
    kind = adapter_type(source)
    newest = next(manifests(lake, source.id, kind.manifest, newest_first=True), None)
    if newest is None:
        return None
    loaded = f"last loaded {newest.retrieved_at:%Y-%m-%d %H:%M} UTC"
    if source.refresh in CADENCE:
        # Loaded today says nothing about which periods were loaded.
        missing = kind.missing(
            context(source, lake), now.astimezone(calendar.EXCHANGE).date()
        )
        if missing:
            return f"no file covers {', '.join(missing)}"
        late = now - newest.retrieved_at > CADENCE[source.refresh]
        return loaded if late else None
    if source.refresh == "daily":
        return loaded if now - newest.retrieved_at > DAILY else None
    try:
        session = last_full_session(now)
    except ValueError as exc:  # past the calendar's declared range
        return f"{loaded}; cannot be judged: {exc}"
    missing = kind.missing(context(source, lake), session)
    if missing:
        return f"{len(missing)} missing up to {session}, the first {missing[0]}"
    closed = datetime.combine(
        session, calendar.close_time(session), tzinfo=calendar.EXCHANGE
    )
    if newest.retrieved_at < closed:
        return f"{loaded}, before the {session} close"
    return None


def source_status(lake: Path, source: Source, now: datetime) -> SourceStatus:
    model = adapter_type(source).manifest
    newest = next(manifests(lake, source.id, model, newest_first=True), None)
    why = barred(source)
    if why:  # never overdue: it is not to be loaded again
        held = ("a copy is in this lake; delete it",) if newest else ()
        return SourceStatus(
            source_id=source.id,
            refresh=source.refresh,
            last_load=newest.retrieved_at if newest else None,
            overdue=None,
            problems=held,
            barred=why,
        )
    return SourceStatus(
        source_id=source.id,
        refresh=source.refresh,
        last_load=newest.retrieved_at if newest else None,
        overdue=overdue(lake, source, now),
        problems=tuple(shared.load_problems(lake, source)),
    )


def build_status(lake: Path) -> BuildStatus:
    found = latest_build(lake)
    warned = [r for r in found[0].quality if r.status != "pass"] if found else []
    return BuildStatus(
        build_id=found[0].build_id if found else None,
        built_at=found[0].built_at if found else None,
        problems=tuple(shared.build_problems(tables(), lake)),
        warnings=tuple(
            f"{rule.contract}.{rule.rule}: {rule.value}, expected {rule.condition}"
            for rule in warned
        ),
    )


def status(lake: Path, now: datetime) -> Status:
    catalog = load_catalog().values()
    return Status(
        as_of=now,
        sources=tuple(source_status(lake, source, now) for source in catalog),
        build=build_status(lake),
    )


def _when(moment: datetime | None) -> str:
    return f"{moment:%Y-%m-%d %H:%M} UTC" if moment else "-"


def _lines(found: Status) -> list[str]:
    lines = []
    for source in found.sources:
        if source.barred:
            word = "BARRED BY ITS TERMS"
        elif source.overdue:
            word = "OVERDUE"
        elif source.last_load:
            word = "ok"
        else:
            word = "not loaded"
        when = _when(source.last_load)
        lines.append(f"{source.source_id}: {word}, {source.refresh}, {when}")
        lines += [f"  {source.overdue}"] if source.overdue else []
        lines += [f"  {source.barred}"] if source.barred else []
        lines += [f"  PROBLEM {problem}" for problem in source.problems]
    build = found.build
    lines.append(f"LATEST: {build.build_id or 'none'}, {_when(build.built_at)}")
    lines += [f"  PROBLEM {problem}" for problem in build.problems]
    lines += [f"  warning {warning}" for warning in build.warnings]
    return lines


def main() -> None:
    """Exit 0 when nothing needs attention, 1 otherwise."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print the record as JSON")
    args = parser.parse_args()
    try:
        found = status(lake_root(), datetime.now(UTC))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Status failed: {exc}\n")
    print(found.model_dump_json(indent=2) if args.json else "\n".join(_lines(found)))
    sys.exit(1 if found.needs_attention else 0)
