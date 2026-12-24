"""quantflux-status: what is overdue, refused or not yet built. Synthetic lakes only."""

import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from ingest_fixtures import SPLITS_URL
from release_fixtures import NEW, OLD, old_build

from quantflux_research import release, status, vendor_json
from quantflux_research.landing import Landing
from quantflux_research.registry import load_catalog

CATALOG = load_catalog()
DAILY, SPLITS = CATALOG["massive-stocks-daily"], CATALOG["massive-splits"]
INSIDER = CATALOG["sec-insider-transactions"]
# Saturday 14 March 2026, 10 am in New York: the last session was Friday the 13th.
NOW = datetime(2026, 3, 14, 14, tzinfo=UTC)
DAILY_URL = "https://api.massive.com/v2/aggs/grouped/locale/us/market/stocks/"


def _day(lake: Path, day: date, records: int = 1) -> None:
    # An empty answer comes before the day is out, a full one after.
    hour = 23 if records else 12
    fetched = datetime(day.year, day.month, day.day, hour, 59, tzinfo=UTC)
    page = [(f"{DAILY_URL}{day}", b"{}", fetched)]
    vendor_json.save(lake, DAILY, day.isoformat(), page, records)


def _splits(lake: Path, fetched: datetime) -> vendor_json.JsonFile:
    page = [(SPLITS_URL, b'{"results": []}', fetched)]
    return vendor_json.save(lake, SPLITS, "snapshot", page, 0)


def test_the_last_full_session_skips_weekends_and_holidays() -> None:
    assert status.last_full_session(NOW) == date(2026, 3, 13)
    # Friday evening: Friday's own data may not be out yet.
    friday = datetime(2026, 3, 13, 23, tzinfo=UTC)
    assert status.last_full_session(friday) == date(2026, 3, 12)
    # Good Friday 2026 was 3 April.
    monday = datetime(2026, 4, 6, 14, tzinfo=UTC)
    assert status.last_full_session(monday) == date(2026, 4, 2)


def test_a_source_is_overdue_once_a_whole_session_was_missed(tmp_path: Path) -> None:
    assert status.overdue(tmp_path, SPLITS, NOW) is None  # never loaded: not in use
    _splits(tmp_path, datetime(2026, 3, 13, 19, 59, tzinfo=UTC))
    late = status.overdue(tmp_path, SPLITS, NOW)
    assert late is not None and "before the 2026-03-13 close" in late
    _splits(tmp_path, datetime(2026, 3, 13, 20, 0, tzinfo=UTC))  # 4 pm in New York
    assert status.overdue(tmp_path, SPLITS, NOW) is None


def test_daily_bars_name_each_missing_session(tmp_path: Path) -> None:
    for day in (9, 10, 13):
        _day(tmp_path, date(2026, 3, day))
    _day(tmp_path, date(2026, 3, 11), records=0)  # fetched before it was out
    found = status.overdue(tmp_path, DAILY, NOW)
    assert found == "2 missing up to 2026-03-13, the first 2026-03-11"
    for day in (11, 12):
        _day(tmp_path, date(2026, 3, day))
    assert status.overdue(tmp_path, DAILY, NOW) is None


def test_a_quarterly_source_is_overdue_after_a_quarter(tmp_path: Path) -> None:
    from dataset_fixtures import form345, store

    entry = store(tmp_path, INSIDER.id, "2026q1_form345.zip", form345())
    assert status.overdue(tmp_path, INSIDER, entry.retrieved_at + status.QUARTER) is (
        None
    )
    later = entry.retrieved_at + status.QUARTER * 1.01
    assert "last loaded" in (status.overdue(tmp_path, INSIDER, later) or "")


def test_a_refused_or_unfinished_load_shows_until_its_scope_passes(
    tmp_path: Path,
) -> None:
    def land(period: str, **changed: str | None) -> Landing:
        landing = Landing(tmp_path, DAILY, {"period": period}, 1)
        landing.save(**changed)
        return landing

    land("2026-03-10", problem="sent a page that is not JSON")
    land("2026-03-11")  # killed before it said anything
    land("2026-03-12", problem="interrupted: rate limited")
    land("2026-03-12", manifest="20260313000000000000-" + "0" * 32)
    Landing(tmp_path, DAILY, {"list": "index"}, 1).save(fetched_all=True)
    found = status.load_problems(tmp_path, DAILY)
    assert len(found) == 2
    assert found[0].startswith("2026-03-10: sent a page that is not JSON (load ")
    assert found[1].startswith("2026-03-11: never finished (load ")


def test_the_same_symbol_over_another_range_is_the_same_load(tmp_path: Path) -> None:
    alpaca = CATALOG["alpaca-stocks-daily"]
    scope = {"symbol": "SYNA", "adjustment": "raw", "start": "2016-01-01"}
    Landing(tmp_path, alpaca, {**scope, "end": "2026-03-12"}).save(problem="refused")
    accepted = Landing(tmp_path, alpaca, {**scope, "end": "2026-03-13"})
    accepted.save(manifest="20260313000000000000-" + "0" * 32)
    assert status.load_problems(tmp_path, alpaca) == ()


def test_the_build_is_behind_until_it_holds_the_newest_files(tmp_path: Path) -> None:
    assert status.build_status(tmp_path).problems == (
        "no build has passed; run quantflux-build",
    )
    builds = tmp_path / "builds"
    old_build(tmp_path, OLD, 10)
    release.serve(builds, OLD, reason="first")
    assert status.build_status(tmp_path).problems == ()
    _splits(tmp_path, NOW)
    (behind,) = status.build_status(tmp_path).problems
    assert "lacks 1 newer file(s) of massive-splits" in behind


def test_a_held_build_waits_for_the_owner(tmp_path: Path) -> None:
    builds = tmp_path / "builds"
    for build_id in (OLD, NEW):
        old_build(tmp_path, build_id, 10)
    release.serve(builds, OLD, reason="first")
    release.hold(builds, NEW, "marts.m lost 5 of 10 rows")
    (held,) = status.build_status(tmp_path).problems
    assert held == f"{NEW} is held: marts.m lost 5 of 10 rows"
    release.serve(builds, NEW, action="accept_shrink", reason="right")
    assert status.build_status(tmp_path).problems == ()


def test_the_command_exits_1_while_something_needs_attention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setenv("QUANTFLUX_LAKE", str(tmp_path))

    def run(*argv: str) -> tuple[int, str]:
        monkeypatch.setattr(sys, "argv", ["quantflux-status", *argv])
        with pytest.raises(SystemExit) as stopped:
            status.main()
        return stopped.value.code, capsys.readouterr().out

    code, printed = run()
    assert code == 1 and "PROBLEM no build has passed" in printed
    assert "massive-splits: not loaded, weekdays, -" in printed
    old_build(tmp_path, OLD, 10)
    release.serve(tmp_path / "builds", OLD, reason="first")
    code, printed = run("--json")
    assert code == 0 and json.loads(printed)["build"]["build_id"] == OLD
