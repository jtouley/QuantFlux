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
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict

from quantflux_research import calendar, release
from quantflux_research.build import latest_build, raw_sources
from quantflux_research.contracts import load_contracts, stale_contracts
from quantflux_research.dbt_raw import newest_per_period
from quantflux_research.landing import landings
from quantflux_research.registry import Source, adapter_type, barred, load_catalog
from quantflux_research.store import lake_root, manifests

# How long after a load the next is due, for the sources not judged by session.
CADENCE = {"quarterly": timedelta(days=92), "twice-monthly": timedelta(days=31)}
DAILY = timedelta(hours=36)  # a day, and half of one for a late run


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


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
        missing = kind.missing(source, lake, now.astimezone(calendar.EXCHANGE).date())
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
    missing = kind.missing(source, lake, session)
    if missing:
        return f"{len(missing)} missing up to {session}, the first {missing[0]}"
    closed = datetime.combine(
        session, calendar.close_time(session), tzinfo=calendar.EXCHANGE
    )
    if newest.retrieved_at < closed:
        return f"{loaded}, before the {session} close"
    return None


def load_problems(lake: Path, source: Source) -> tuple[str, ...]:
    """Each scope whose newest load has no manifest, and why."""
    newest: dict[str, dict] = {}
    for name, doc in landings(lake, source.id):
        if "list" in doc["scope"]:  # the publisher's index, fetched to be read
            continue
        # A symbol asked for over another range is the same thing to load.
        asked = {k: v for k, v in doc["scope"].items() if k not in ("start", "end")}
        newest[json.dumps(asked, sort_keys=True)] = {**doc, "load": name}
    return tuple(
        f"{' '.join(doc['scope'].values())}: {doc['problem'] or 'never finished'} "
        f"(load {doc['load']})"
        for doc in newest.values()
        if doc["manifest"] is None
    )


def source_status(lake: Path, source: Source, now: datetime) -> SourceStatus:
    model = adapter_type(source).manifest
    newest = next(manifests(lake, source.id, model, newest_first=True), None)
    why = barred(source)
    if why:  # never overdue: it is not to be loaded again
        held = ("a copy is in this lake; delete it",) if newest else ()
        return SourceStatus(
            source_id=source.id,
            refresh=source.refresh,
            last_load=newest and newest.retrieved_at,
            overdue=None,
            problems=held,
            barred=why,
        )
    return SourceStatus(
        source_id=source.id,
        refresh=source.refresh,
        last_load=newest and newest.retrieved_at,
        overdue=overdue(lake, source, now),
        problems=load_problems(lake, source),
    )


def _failed_since(lake: Path, passed: str) -> list[str]:
    """The newest failed build, unless one has passed or been served since."""
    failures = [
        json.loads(path.read_text())
        for path in (lake / "builds").glob("*/failure.json")
    ]
    newest = max(failures, key=lambda doc: doc["failed_at"], default=None)
    if newest is None or datetime.fromisoformat(
        newest["failed_at"]
    ) <= datetime.fromisoformat(passed):
        return []
    why = "; ".join(newest.get("why", ["see its failure.json"]))
    return [f"the last build, {newest['build_id']}, failed: {why}"]


def build_status(lake: Path) -> BuildStatus:
    problems = []
    log = release.serving_log(lake / "builds")
    if log and log[-1]["action"] == "hold":
        problems.append(f"{log[-1]['build_id']} is held: {log[-1]['reason']}")
    problems += _failed_since(lake, log[-1]["at"] if log else "0001-01-01T00:00Z")
    found = latest_build(lake)
    if found is None:
        problems.append("no build has passed; run quantflux-build")
        return BuildStatus(
            build_id=None, built_at=None, problems=tuple(problems), warnings=()
        )
    manifest = found[0]
    stale = stale_contracts(manifest.contracts, load_contracts().values())
    if stale:
        problems.append(
            f"LATEST was built under other contracts; run quantflux-build "
            f"({len(stale)}: {stale[0]})"
        )
    for source in raw_sources():
        held = {entry.dataset_version for entry in manifest.inputs.get(source, [])}
        newer = {e.dataset_version for e in newest_per_period(lake, source)} - held
        if newer:
            problems.append(
                f"LATEST lacks {len(newer)} newer file(s) of {source}; "
                "run quantflux-build"
            )
    return BuildStatus(
        build_id=manifest.build_id,
        built_at=manifest.built_at,
        problems=tuple(problems),
        warnings=tuple(
            f"{rule.contract}.{rule.rule}: {rule.value}, expected {rule.condition}"
            for rule in manifest.quality
            if rule.status != "pass"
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
