"""Reproducible builds end to end, with dbt, on the synthetic SEC lake.

Ported from coffee-data-tracker's tests/test_reproducible.py (the same inputs
give the same tables) and health-data-registry's tests/test_build_manifest.py
(a rebuild gives the same id). One lake serves every step, since each dbt run
takes a while; every row is synthetic.
"""

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from covenant.build import manifest as build_manifest
from covenant.build import release, run
from covenant.build.run import BuildFailed, BuildHeld, build_diff, latest_build
from covenant.versions import git as read_git
from dataset_fixtures import form345, store, synthetic_lake

from quantflux_research.build import build, main
from quantflux_research.project import project, tables

NOW = datetime(2026, 11, 2, tzinfo=UTC)


def test_every_step_of_a_build_keeps_to_one_memory_limit() -> None:
    """dbt run by hand reads the profile's own limit, a build covenant.yaml's."""
    here = project()
    profile = yaml.safe_load((here.root / here.config.dbt / "profiles.yml").read_text())
    said = profile["quantflux"]["outputs"]["local"]["settings"]["memory_limit"]
    assert f"'{here.config.build.memory_limit}'" in said


def test_a_loss_is_accepted_for_the_build_it_was_seen_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    lost, asked = f"build-{'a' * 64}", {}

    def held(*_: object, **given: object) -> None:
        asked.update(given)
        raise BuildHeld(lost, "a mart lost rows")

    def command(*arguments: str) -> None:
        monkeypatch.setattr(sys, "argv", ["quantflux-build", *arguments])
        main()

    monkeypatch.setattr(run, "build", held)
    monkeypatch.setenv("QUANTFLUX_LAKE", str(tmp_path))
    with pytest.raises(SystemExit, match="Build held: a mart lost rows"):
        command("--accept-shrink", lost, "--reason", "the vendor withdrew them")
    assert asked == {
        "rebuild": False,
        "accept_shrink": "the vendor withdrew them",
        "accept_id": lost,
    }
    with pytest.raises(SystemExit):
        command("--accept-shrink", lost)
    assert "need --reason" in capsys.readouterr().err
    # What covenant tells the owner to run is this command.
    assert project().config.build.command == "quantflux-build"


def _one_at_a_time_and_private_numbers_hidden(built: Path) -> None:
    """covenant.yaml's one thread reached dbt. A rule on a table that a private
    source reaches holds no number; one on public sources alone holds its own."""
    ran = json.loads((built / "dbt" / "run_results.json").read_text())
    assert project().config.build.threads == ran["args"]["threads"] == 1
    said: dict[str, set[tuple[bool, bool]]] = {}
    for rule in json.loads((built / "quality.json").read_text()):
        number = (rule["value_hidden"], rule["value"] is not None)
        said.setdefault(rule["contract"], set()).add(number)
    assert said["fct_13f_holdings"] == {(False, True)}  # SEC filings, public
    assert said["fct_daily_bars"] == {(True, False)}  # Massive's bars, private


def test_the_same_inputs_give_the_same_build_and_a_failure_leaves_a_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The id includes the checkout's uncommitted changes; hold them, so that an edit
    # made while this test runs does not give its later builds another id.
    here = project()
    code = build_manifest.code_state(
        here.checkout or here.root, git=read_git, adapters=here.config.adapters
    )
    monkeypatch.setattr(build_manifest, "code_state", lambda *_, **__: code)
    lake = tmp_path / "lake"
    builds = lake / "builds"
    synthetic_lake(lake)
    first = build(lake, NOW)
    assert first.build_id.startswith("build-") and len(first.build_id) == 70
    assert first.pinned is not None and first.outputs is not None
    assert {Path(p).name.split(".")[0] for p in first.pinned["contracts"]} == set(
        first.contracts
    )
    assert set(first.outputs["tables"]) >= {
        "marts.fct_insider_transactions",
        "staging.stg_sec_form345_submission",
    }
    assert [e["action"] for e in release.serving_log(builds)] == ["serve"]
    _one_at_a_time_and_private_numbers_hidden(builds / first.build_id)

    # The same inputs later: the same id, reused after its digest is checked.
    again = build(lake, NOW + timedelta(days=1))
    assert again == first  # built_at too: dbt did not run again
    assert len(release.serving_log(builds)) == 1

    # Built again from scratch, the tables are the same, row for row.
    assert build(lake, NOW + timedelta(days=2), rebuild=True) == first
    assert [p.name for p in builds.iterdir() if p.is_dir()] == [first.build_id]

    # Other inputs: another id. A broken key fails a test, so LATEST stays and
    # the failed build leaves what it pinned and what failed.
    duplicate = ["0000000001-26-000001", "0000000901", "Officer One", "Officer", "CEO"]
    store(lake, "sec-insider-transactions", "2026q4_form345.zip", form345([duplicate]))
    with pytest.raises(BuildFailed, match=r"rule\(s\) failed"):
        build(lake, NOW)
    found = latest_build(lake)
    assert found is not None and found[0].build_id == first.build_id
    (record,) = builds.glob("*/failure.json")
    failure = json.loads(record.read_text())
    assert failure["build_id"] == record.parent.name != first.build_id
    assert failure["pinned"]["inputs"]["sec-insider-transactions"][-1]["period"] == (
        "2026q4_form345.zip"
    )
    verdict = failure["verdict"]
    assert verdict["status"] == "hold" and verdict["rule_failures"]
    assert all("unique_key" in item["node"] for item in verdict["rule_failures"])
    # what dbt skipped after the failed key is not read as failed models
    assert verdict["skipped"] and not verdict["model_errors"]
    assert not verdict["rule_errors"] and not verdict["incomplete"]
    assert not (record.parent / "manifest.json").exists()
    assert len(release.serving_log(builds)) == 1
    with pytest.raises(ValueError, match="passed its tests"):
        build_diff(here, tables(), lake, first.build_id, record.parent.name)

    # The same failing inputs again: the same id, and the record is rewritten.
    with pytest.raises(BuildFailed):
        build(lake, NOW)
    assert [p.parent.name for p in builds.glob("*/failure.json")] == [
        record.parent.name
    ]

    # Back to the first inputs, with a warehouse that changed after it was
    # built: it is never reused.
    warehouse = found[1]
    warehouse.chmod(0o644)
    warehouse.write_bytes(warehouse.read_bytes() + b"\0")
    for entry in (lake / "manifests" / "sec-insider-transactions").iterdir():
        if "2026q4" in entry.read_text():
            entry.unlink()
    with pytest.raises(BuildFailed, match="no longer gives the digest"):
        build(lake, NOW)
