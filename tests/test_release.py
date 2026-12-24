"""The gate, the serving log, rollback, the build diff and the shrink guard.

The gate's cases are ported from health-data-registry's
tests/test_release_gate.py, the rest from coffee-data-tracker's
tests/test_quality.py and tests/test_reproducible.py. No dbt runs here: the run
records and build folders are made by hand, and every row is synthetic.
"""

import json
from pathlib import Path

import duckdb
import pytest
from release_fixtures import BUILD, EXPECTED, GOOD, NEW, OLD, old_build, target

from quantflux_research import release, row_changes
from quantflux_research.build import (
    BuildFailed,
    BuildHeld,
    _one_at_a_time,
    _promote,
    build_diff,
    latest_build,
    read_manifest,
    rollback,
)
from quantflux_research.release import judge, serve, serving_log

# The gate ----------------------------------------------------------------------


def test_a_clean_build_passes_and_a_warning_is_recorded(tmp_path: Path) -> None:
    verdict = judge(target(tmp_path, GOOD), EXPECTED, BUILD)
    assert verdict.passed and verdict.reason() == ""
    assert (verdict.models_built, verdict.tests_passed) == (1, 1)
    assert [w["node"] for w in verdict.warnings] == ["odcs__a__fill"]
    assert verdict.record()["status"] == "pass"


@pytest.mark.parametrize(
    ("result", "sorted_to", "reason"),
    [
        (("model.quantflux.stg_b", "error"), "model_errors", "failed to build"),
        (("model.quantflux.stg_b", "skipped"), "skipped", "skipped after a failure"),
        (("test.quantflux.t.3", "error"), "rule_errors", "could not run"),
        (("test.quantflux.t.3", "skipped"), "skipped", "skipped after a failure"),
        (("test.quantflux.t.3", "runtime error"), "rule_errors", "could not run"),
        (("test.quantflux.t.3", "fail"), "rule_failures", "rule(s) failed"),
        # a resource type the gate does not know fails closed
        (("mystery.quantflux.x", "error"), "model_errors", "failed to build"),
    ],
)
def test_each_failure_is_sorted_under_its_own_label(
    tmp_path: Path, result: tuple[str, str], sorted_to: str, reason: str
) -> None:
    verdict = judge(target(tmp_path, [*GOOD, result]), EXPECTED, BUILD)
    assert not verdict.passed
    assert [i["node"] for i in getattr(verdict, sorted_to)] == [result[0].split(".")[2]]
    labels = {"model_errors", "rule_errors", "rule_failures", "skipped"}
    others = labels - {sorted_to}
    assert all(not getattr(verdict, name) for name in others)
    assert reason in verdict.reason() and verdict.record()["status"] == "hold"


def test_every_test_the_project_declares_must_have_a_result(tmp_path: Path) -> None:
    """A test that never ran (left out, or stopped before it) is never a pass."""
    declared = ("test.quantflux.stg_a_has_rows.9", "model.quantflux.fct_b")
    verdict = judge(target(tmp_path, GOOD, declared=declared), EXPECTED, BUILD)
    assert [i["node"] for i in verdict.rule_errors] == ["stg_a_has_rows"]
    assert [i["node"] for i in verdict.model_errors] == ["fct_b"]
    assert "could not run (stg_a_has_rows)" in verdict.reason()


def test_a_contract_rule_with_no_test_in_the_project_holds(tmp_path: Path) -> None:
    """A renamed or dropped test: dbt is content, the contracts are not."""
    expected = {*EXPECTED, "odcs__a__renamed_away"}
    verdict = judge(target(tmp_path, GOOD), expected, BUILD)
    assert [i["node"] for i in verdict.rule_errors] == ["odcs__a__renamed_away"]
    assert not verdict.passed


def test_results_are_matched_by_name_never_by_position(tmp_path: Path) -> None:
    turned = judge(target(tmp_path, GOOD[::-1]), EXPECTED, BUILD)
    assert turned.passed and turned.tests_passed == 1


def test_an_empty_unreadable_or_foreign_run_is_held(tmp_path: Path) -> None:
    empty = judge(target(tmp_path, []), set(), BUILD)
    assert "lists nothing built or tested" in empty.reason()
    assert "could not be read" in judge(tmp_path / "none", EXPECTED, BUILD).reason()
    mixed = target(tmp_path, GOOD, invocation="inv-2", manifest_invocation="inv-3")
    assert "different runs" in judge(mixed, EXPECTED, BUILD).reason()
    other = target(tmp_path, GOOD, invocation="inv-4", build_id="build-" + "b" * 64)
    assert "does not name this build" in judge(other, EXPECTED, BUILD).reason()
    (mixed / "run_results.json").write_text("[1, 2")
    assert not judge(mixed, EXPECTED, BUILD).passed


# The serving log and rollback --------------------------------------------------


def test_latest_moves_only_with_a_log_entry_and_the_log_only_grows(
    tmp_path: Path,
) -> None:
    builds = tmp_path / "builds"
    old_build(tmp_path, OLD, 100)
    old_build(tmp_path, NEW, 100)
    assert release.latest_id(builds) is None and serving_log(builds) == []
    serve(builds, OLD, reason="the first build that passed")
    first = (builds / release.SERVING_LOG).read_text()
    serve(builds, NEW, reason="passed its tests")
    assert (builds / release.SERVING_LOG).read_text().startswith(first)
    assert release.latest_id(builds) == NEW
    one, two = serving_log(builds)
    assert (one["action"], one["from"], one["to"]) == ("serve", None, OLD)
    assert (two["from"], two["to"], two["reason"]) == (OLD, NEW, "passed its tests")
    assert two["who"] and two["at"].endswith("+00:00") and two["build_id"] == NEW
    assert release.replaced_by(builds, NEW) == OLD
    for refused in (
        lambda: serve(builds, OLD, reason=" "),  # no reason
        lambda: serve(builds, OLD, action="quietly", reason="x"),
        lambda: serve(builds, "20260101T000000Z-00000000000f", reason="x"),
    ):
        with pytest.raises(ValueError):
            refused()
    assert release.latest_id(builds) == NEW and len(serving_log(builds)) == 2


def test_builds_from_before_the_pinned_id_are_still_read(tmp_path: Path) -> None:
    manifest = old_build(tmp_path, OLD, 3)
    serve(tmp_path / "builds", OLD, reason="the first build that passed")
    found = latest_build(tmp_path)
    assert found is not None and found[0] == manifest
    assert found[0].pinned is None and found[0].outputs is None
    assert found[1] == tmp_path / "builds" / OLD / "warehouse.duckdb"


def test_a_manifest_that_is_not_its_ids_pin_is_refused(tmp_path: Path) -> None:
    manifest = old_build(tmp_path, OLD, 3)
    forged = tmp_path / "builds" / ("build-" + "c" * 64) / "manifest.json"
    forged.parent.mkdir()
    for pinned in (None, {"inputs": {}}):
        copy = manifest.model_copy(
            update={"build_id": forged.parent.name, "pinned": pinned}
        )
        forged.write_text(copy.model_dump_json())
        with pytest.raises(ValueError, match="not the hash"):
            read_manifest(tmp_path, forged.parent.name)
    with pytest.raises(ValueError, match="not a build id"):
        read_manifest(tmp_path, "../../etc")


def test_rollback_serves_an_earlier_build_that_passed(tmp_path: Path) -> None:
    builds = tmp_path / "builds"
    old_build(tmp_path, OLD, 100)
    old_build(tmp_path, NEW, 100)
    serve(builds, OLD, reason="the first build that passed")
    serve(builds, NEW, reason="passed its tests")
    rollback(tmp_path, OLD, "the new bars look wrong")
    assert release.latest_id(builds) == OLD
    last = serving_log(builds)[-1]
    assert (last["action"], last["from"], last["to"]) == ("rollback", NEW, OLD)
    assert last["reason"] == "the new bars look wrong"
    with pytest.raises(ValueError, match="already"):
        rollback(tmp_path, OLD, "again")
    # a build that failed has no manifest, so it is never served
    failed = builds / "20261103T000000Z-000000000003"
    failed.mkdir()
    (failed / "failure.json").write_text("{}")
    with pytest.raises(ValueError, match="passed its tests"):
        rollback(tmp_path, failed.name, "try it anyway")
    # nor is a build whose warehouse changed after it was built
    warehouse = builds / NEW / "warehouse.duckdb"
    warehouse.write_bytes(warehouse.read_bytes() + b"\0")
    with pytest.raises(ValueError, match="differs"):
        rollback(tmp_path, NEW, "back again")
    assert release.latest_id(builds) == OLD and len(serving_log(builds)) == 3


# The diff and the shrink guard -------------------------------------------------


def test_the_diff_names_contracts_inputs_rows_and_columns(tmp_path: Path) -> None:
    old_build(tmp_path, OLD, 100)
    old_build(tmp_path, NEW, 120, extra_column=True, digest=True)
    with pytest.raises(ValueError, match="need two builds"):
        build_diff(tmp_path)
    changes = build_diff(tmp_path, OLD, NEW)
    mart = changes["tables"]["marts.fct_toy"]
    assert mart["rows"] == {"old": 100, "new": 120} and not mart["same"]
    assert mart["columns"] == {"added": ["note"], "removed": [], "retyped": []}
    assert changes["tables"]["staging.stg_toy"]["same"]
    assert changes["contracts"] == {"added": {}, "removed": {}, "changed": {}}
    lines = release.describe(changes)
    assert "marts.fct_toy: rows 100 -> 120, content differs, columns: 1 added" in lines
    assert "staging.stg_toy: rows 1 -> 1, same content" in lines


def test_the_diff_compares_pinned_contracts_and_inputs() -> None:
    def side(build_id: str, version: str, sha: str | None, files: list) -> dict:
        contracts = {
            "kept": {"version": "1.0.0", "sha256": "k"},
            "edited": {"version": version, "sha256": sha},
            build_id: {"version": "1.0.0", "sha256": None},
        }
        entries = [{"period": p, "raw_sha256": h} for p, h in files]
        return {
            "build_id": build_id,
            "contracts": contracts,
            "inputs": {"prices": entries, "same": [{"period": "p", "raw_sha256": "s"}]},
            "tables": {},
        }

    old = side("a", "1.0.0", "x", [("d1", "1"), ("d2", "2"), ("d3", "3")])
    new = side("b", "1.1.0", "y", [("d2", "2"), ("d3", "changed"), ("d4", "4")])
    changes = release.diff(old, new)
    assert changes["contracts"] == {
        "added": {"b": "1.0.0"},
        "removed": {"a": "1.0.0"},
        "changed": {"edited": {"old": "1.0.0", "new": "1.1.0"}},
    }
    counts = {"old": 3, "new": 3, "added": 1, "removed": 1, "changed": 1}
    assert changes["inputs"] == {"prices": counts}
    # the same version with other bytes is a change; an unknown hash is not
    unbumped = release.diff(old, side("b", "1.0.0", "y", []))
    assert "edited" in unbumped["contracts"]["changed"]
    unknown = release.diff(old, side("b", "1.0.0", None, []))
    assert "edited" not in unknown["contracts"]["changed"]


@pytest.mark.parametrize(
    ("rows", "held"), [(1000, False), (990, False), (989, True), (0, True)]
)
def test_a_mart_that_loses_over_one_percent_of_its_rows_is_a_shrink(
    rows: int, held: bool
) -> None:
    assert release.SHRINK_LIMIT == 0.01
    table = {"rows": {"old": 1000, "new": rows}}
    changes = {
        "contracts": {"removed": {}},
        "tables": {"marts.fct_toy": table, "staging.stg_toy": table},
    }
    found = release.shrunk(changes)
    assert bool(found) == held
    if held:  # only the mart is named, with what it lost
        assert found == [
            f"marts.fct_toy lost {1000 - rows:,} of 1,000 rows "
            f"({(1000 - rows) / 1000:.1%})"
        ]


def test_a_missing_mart_is_a_shrink_unless_its_contract_was_removed() -> None:
    gone = {"rows": {"old": 5, "new": None}, "missing_from": "new", "same": False}
    changes = {"contracts": {"removed": {}}, "tables": {"marts.fct_toy": gone}}
    assert release.shrunk(changes) == ["marts.fct_toy lost 5 of 5 rows (100.0%)"]
    changes["contracts"]["removed"] = {"fct_toy": "1.0.0"}
    assert release.shrunk(changes) == []


def test_a_shrunk_build_is_held_until_the_owner_accepts_it(tmp_path: Path) -> None:
    builds = tmp_path / "builds"
    first = old_build(tmp_path, OLD, 1000)
    shrunk = old_build(tmp_path, NEW, 900)
    _promote(tmp_path, first, None)  # a first build has nothing to compare with
    assert release.latest_id(builds) == OLD
    with pytest.raises(BuildHeld, match="lost 100 of 1,000 rows") as held:
        _promote(tmp_path, shrunk, None)
    assert held.value.build_id == NEW and "--accept-shrink" in str(held.value)
    assert release.latest_id(builds) == OLD
    entry = serving_log(builds)[-1]
    assert (entry["action"], entry["from"], entry["to"]) == ("hold", OLD, OLD)
    assert entry["build_id"] == NEW and "lost 100" in entry["reason"]
    written = json.loads((builds / NEW / "diff.json").read_text())
    assert written["tables"]["marts.fct_toy"]["rows"] == {"old": 1000, "new": 900}
    _promote(tmp_path, shrunk, "ten delisted symbols were dropped upstream")
    assert release.latest_id(builds) == NEW
    entry = serving_log(builds)[-1]
    assert (entry["action"], entry["from"], entry["to"]) == ("accept_shrink", OLD, NEW)
    assert entry["reason"].startswith("ten delisted symbols were dropped upstream [")
    assert "lost 100 of 1,000 rows" in entry["reason"]
    assert build_diff(tmp_path) == written  # LATEST against the build it replaced


def test_a_build_that_grew_is_served_and_serving_it_again_logs_nothing(
    tmp_path: Path,
) -> None:
    builds = tmp_path / "builds"
    _promote(tmp_path, old_build(tmp_path, OLD, 1000), None)
    grown = old_build(tmp_path, NEW, 1010)
    _promote(tmp_path, grown, None)
    _promote(tmp_path, grown, None)
    assert release.latest_id(builds) == NEW
    assert [e["action"] for e in serving_log(builds)] == ["serve", "serve"]


def test_a_build_that_was_rolled_back_is_not_served_again(tmp_path: Path) -> None:
    builds = tmp_path / "builds"
    _promote(tmp_path, old_build(tmp_path, OLD, 100), None)
    newer = old_build(tmp_path, NEW, 100)
    _promote(tmp_path, newer, None)
    rollback(tmp_path, OLD, "the new bars look wrong")
    # The same inputs give the same build, so the next run would undo the rollback.
    with pytest.raises(BuildHeld, match="rolled back: the new bars look wrong"):
        _promote(tmp_path, newer, None)
    assert release.latest_id(builds) == OLD
    rollback(tmp_path, NEW, "they were right")
    _promote(tmp_path, newer, None)
    assert release.latest_id(builds) == NEW


def test_two_builds_of_one_lake_never_run_together(tmp_path: Path) -> None:
    with _one_at_a_time(tmp_path):
        with (
            pytest.raises(BuildFailed, match="another build"),
            _one_at_a_time(tmp_path),
        ):
            pass
    with _one_at_a_time(tmp_path):  # let go once the first is done
        pass


# Past rows, matched by key ------------------------------------------------------

BARS = "marts.fct_daily_bars"


def _bars(path: Path, closes: dict[int, float]) -> Path:
    """A warehouse whose daily bars are one symbol's, by day of January."""
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE SCHEMA marts")
        con.execute(f"CREATE TABLE {BARS} (symbol TEXT, day DATE, close DOUBLE)")
        con.executemany(
            f"INSERT INTO {BARS} VALUES ('SYNA', DATE '2026-01-01' + ?::INT, ?)",
            [[day, close] for day, close in closes.items()],
        )
    return path


def _changes(old: int, new: int) -> dict:
    return {
        "contracts": {"added": {}, "removed": {}, "changed": {}},
        "tables": {BARS: {"rows": {"old": old, "new": new}, "same": False}},
    }


@pytest.mark.parametrize("pass_rows", [1_000, 7])
def test_every_kind_of_change_is_counted_once_in_however_many_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pass_rows: int
) -> None:
    monkeypatch.setattr(row_changes, "PASS_ROWS", pass_rows)
    paths = [tmp_path / "old.db", tmp_path / "new.db"]
    for path in paths:
        with duckdb.connect(str(path)) as con:
            con.execute("CREATE SCHEMA marts")
            con.execute(
                f"CREATE TABLE {BARS} AS SELECT 'SYN' || i % 3 AS symbol, "
                "DATE '2026-01-01' + i::INT AS day, i * 1.5::DOUBLE AS close, "
                "i AS volume, CASE WHEN i % 2 = 0 THEN 'x' END AS note "
                "FROM range(60) t(i)"
            )
    day = "day = DATE '2026-01-01' +"
    with duckdb.connect(str(paths[1])) as con:
        con.execute(f"DELETE FROM {BARS} WHERE {day} 1 OR {day} 2")
        con.execute(f"UPDATE {BARS} SET note = 'y' WHERE {day} 4")
        con.execute(f"UPDATE {BARS} SET note = NULL WHERE {day} 6")
        con.execute(f"UPDATE {BARS} SET note = '' WHERE {day} 7")
        con.execute(f"UPDATE {BARS} SET volume = -8, close = 0 WHERE {day} 8")
        con.execute(f"UPDATE {BARS} SET close = NULL WHERE {day} 9")
        con.execute(f"UPDATE {BARS} SET close = close * (1 + 1e-15) WHERE {day} 10")
    changes = _changes(60, 58)
    row_changes.add(changes, *paths)
    past = changes["tables"][BARS]["past"]
    assert past == {"gone": 2, "changed": 5, "pooled": False}


def test_past_rows_that_went_or_changed_are_not_hidden_by_new_ones(
    tmp_path: Path,
) -> None:
    before = {day: 10.0 for day in range(200)}
    after = before | {day: 10.0 for day in range(200, 260)}
    del after[0], after[1], after[2]
    after |= {5: 11.0, 6: 11.0, 7: 11.0, 8: 10.0 * (1 + 1e-15)}
    old, new = _bars(tmp_path / "old.db", before), _bars(tmp_path / "new.db", after)
    changes = _changes(200, 257)
    row_changes.add(changes, old, new)
    past = changes["tables"][BARS]["past"]
    # A last digit that moved with the order of a sum is not a change.
    assert past == {"gone": 3, "changed": 3, "pooled": False}
    assert release.shrunk(changes) == [
        f"{BARS} lost 3 of 200 rows (1.5%)",
        f"{BARS} changed 3 of 200 rows (1.5%)",
    ]
    # A changed contract explains changed values, never missing rows.
    changes["contracts"]["changed"] = {"fct_daily_bars": {"old": "1", "new": "2"}}
    assert release.shrunk(changes) == [f"{BARS} lost 3 of 200 rows (1.5%)"]
