"""`quantflux-loop`: run an evening, or look at how the strategies stand.

`evening` prints counts and states only, whatever happens, because the job that runs it
writes to a public log. `standings` is for the owner's own shell.
"""

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

import yaml

from quantflux_research import compete, loop
from quantflux_research.project import lake_root

# States that need the owner. The job fails on them, so that GitHub sends its mail.
NEEDS_THE_OWNER = frozenset({"halted", "locked", "missed", "blocked"})


def _contest(folder: loop.Folder) -> compete.Contest | None:
    raw = yaml.safe_load((folder.owner / "settings.yaml").read_text())
    return compete.Contest.model_validate(raw["compete"]) if "compete" in raw else None


def _drops(folder: loop.Folder) -> dict[str, str]:
    """Who goes, by the declared rules, from what the ledgers held before tonight."""
    contest = _contest(folder)
    if contest is None:
        return {}
    tracks = compete.tracks_in(folder.account("x").parent)
    found = compete.standings(contest, tracks)
    return {item.strategy_id: item.drop for item in found if item.drop}


def _unknown_bar(folder: loop.Folder) -> bool:
    """Whether the settings measure against a strategy that has no file."""
    contest = _contest(folder)
    files = {path.stem for path in folder.strategies.glob("*.yaml")}
    return contest is not None and not {contest.index, contest.bar} <= files


def _evening(lake: Path) -> int:
    folder = loop.Folder(lake)
    try:
        drops = _drops(folder)
        found = loop.evening(lake, lambda: datetime.now(UTC), drops.get)
        unknown = _unknown_bar(folder)
    except Exception as exc:  # its text could name what a public log must not
        print(f"The evening did not run: {type(exc).__name__}")
        return 1
    print(loop.public(found))
    needs = not found or any(
        item.failed or item.state in NEEDS_THE_OWNER for item in found
    )
    if unknown:
        print("The settings measure against a strategy that has no file.")
    if needs:
        print("The owner is needed: the newest file in loop/evenings says why.")
    return 1 if needs or unknown else 0


def _standings(lake: Path) -> int:
    folder = loop.Folder(lake)
    contest = _contest(folder)
    if contest is None:
        raise ValueError("loop/owner/settings.yaml has no `compete` part")
    tracks = compete.tracks_in(folder.account("x").parent)
    print(compete.render(compete.standings(contest, tracks)))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("command", choices=("evening", "standings"))
    args = parser.parse_args()
    try:
        lake = lake_root()
        run = _evening if args.command == "evening" else _standings
        sys.exit(run(lake))
    except ValueError as exc:
        sys.exit(f"Refused: {exc}" if args.command == "standings" else "Refused")
