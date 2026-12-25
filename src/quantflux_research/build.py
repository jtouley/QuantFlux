"""Build the warehouse from the lake (`quantflux-build`).

A build pins the newest file of each period of every source a contract reads,
with the contracts, semantic files, dbt project, code and engine versions. The
build id is the hash of that pin (build_manifest.py), so the same inputs always
give the same id, and a build that already passed is checked against the digest
it recorded and reused, not rebuilt, unless --rebuild asks.

`dbt build` then runs every model and every contract test against the pinned
files only, and the gate (release.judge) reads dbt's run record: every model
must have built and every test passed or warned. A build that passes writes
builds/<id>/manifest.json with the pin, the quality results and a digest of
every table, and a diff against the build LATEST names (diff.json). A build
that fails writes builds/<id>/failure.json with what was pinned and what
failed, and LATEST stays where it was, so the research server never reads a
warehouse whose tests did not pass.

LATEST moves only through release.serve, which logs every move in
builds/serving_log.jsonl. A build is held until the owner serves it with
--accept-shrink --reason when more than release.SHRINK_LIMIT of the rows a mart
already had are gone, or changed with no contract to explain it
(row_changes.py). A build that was rolled back is held too: only --rollback
serves it again. --rollback serves an earlier build that passed; --diff compares
two builds. One build runs at a time.
"""

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from quantflux_research import build_manifest, release, row_changes
from quantflux_research.build_manifest import BuildManifestError
from quantflux_research.build_manifest import sha256_file as file_sha256
from quantflux_research.contract_check import git
from quantflux_research.contracts import Contract, contracts_dir, load_contracts
from quantflux_research.csv_file import CsvFile
from quantflux_research.dbt_raw import pin_inputs
from quantflux_research.products import load_products
from quantflux_research.quality import (
    QualityResult,
    checks,
    failures,
    measure,
    read_run_results,
    results,
)
from quantflux_research.sec_datasets import DatasetFile
from quantflux_research.standards import checkout_or_packaged
from quantflux_research.store import lake_root
from quantflux_research.transform_gen import generate, sync, transform_dir
from quantflux_research.vendor_json import JsonFile

# The hash of the build's pin; before that, the time of the build and a random
# suffix. Builds of both forms are read.
PINNED_ID = r"build-[0-9a-f]{64}"
BUILD_ID = rf"^([0-9]{{8}}T[0-9]{{6}}Z-[0-9a-f]{{12}}|{PINNED_ID})$"


class BuildFailed(RuntimeError):
    pass


class BuildHeld(RuntimeError):
    """The build passed its tests, but LATEST was not moved to it."""

    def __init__(self, build_id: str, message: str) -> None:
        super().__init__(message)
        self.build_id = build_id


class BuildManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    build_id: str = Field(pattern=BUILD_ID)
    built_at: AwareDatetime
    contracts: dict[str, str]
    inputs: dict[str, list[DatasetFile | JsonFile | CsvFile]]
    warehouse_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    quality: tuple[QualityResult, ...] = ()
    # Absent from builds made before the id was the hash of the pin.
    pinned: dict[str, Any] | None = None
    outputs: dict[str, Any] | None = None

    def quality_for(self, contract_ids: set[str]) -> list[QualityResult]:
        """The rules of these contracts that did not pass in this build."""
        return [
            r for r in self.quality if r.contract in contract_ids and r.status != "pass"
        ]


def raw_sources() -> list[str]:
    return sorted(
        {
            c.custom("catalogSource")
            for c in load_contracts().values()
            if c.kind_ == "raw"
        }
    )


def _checked_contracts() -> dict[str, Contract]:
    contracts = load_contracts()
    load_products(contracts)
    drift = sync(transform_dir() / "models", generate(contracts), write=False)
    if drift:
        raise BuildFailed(
            "Generated models differ from the contracts; run quantflux-contracts: "
            + ", ".join(drift)
        )
    return contracts


def _run_dbt(directory: Path, lake: Path, build_id: str) -> int:
    project = transform_dir()
    env = {
        **os.environ,
        "QUANTFLUX_WAREHOUSE": str(directory / "warehouse.duckdb"),
        "QUANTFLUX_LAKE": str(lake),
        "QUANTFLUX_BUILD_PIN": str(directory / "pin.json"),
        f"DBT_ENV_CUSTOM_ENV_{build_manifest.BUILD_ID_ENV}": build_id,
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }
    # dbt runs in its own process so DuckDB has closed and checkpointed the
    # warehouse before it is hashed.
    result = subprocess.run(  # noqa: S603  (a fixed command)
        [
            sys.executable,
            "-c",
            "import sys; from dbt.cli.main import cli; sys.exit(cli())",
            "--quiet",
            "build",
            "--project-dir",
            str(project),
            "--profiles-dir",
            str(project),
            "--target-path",
            str(directory / "dbt"),
            "--log-path",
            str(directory / "dbt" / "logs"),
            "--no-partial-parse",
            "--no-use-colors",
        ],
        env=env,
        check=False,
    )
    return result.returncode


def _write_json(path: Path, document: Any) -> None:
    path.write_text(json.dumps(document, indent=2))


def _run(
    directory: Path,
    lake: Path,
    pinned: dict[str, Any],
    inputs: dict[str, list[DatasetFile | JsonFile | CsvFile]],
    contracts: dict[str, Contract],
    built_at: datetime,
) -> BuildManifest:
    """Run dbt in `directory` and judge it. A pass writes manifest.json; a
    failure writes failure.json and raises BuildFailed."""
    build_id = build_manifest.build_id_of(pinned)
    if directory.exists():  # what an earlier run that failed left behind
        shutil.rmtree(directory)
    directory.mkdir(parents=True)
    _write_json(directory / "pin.json", {"build_id": build_id, **pinned})
    status = _run_dbt(directory, lake, build_id)
    expected = {
        c.test_name for contract in contracts.values() for c in checks(contract)
    }
    verdict = release.judge(directory / "dbt", expected, build_id)
    if status != 0 and verdict.passed:
        verdict.incomplete.append(f"dbt exited with status {status}")
    warehouse = directory / "warehouse.duckdb"
    statuses = read_run_results(directory / "dbt" / "run_results.json")
    quality = results(contracts, statuses, measure(warehouse, contracts))
    quality_json = [r.model_dump(mode="json") for r in quality]
    _write_json(directory / "quality.json", quality_json)
    if not verdict.passed:
        record = {
            "build_id": build_id,
            "failed_at": built_at.isoformat(),
            "pinned": pinned,
            "verdict": verdict.record(),
            "quality": quality_json,
        }
        why = [verdict.reason(), *failures(quality, contracts, warehouse)]
        _write_json(directory / "failure.json", {**record, "why": why})
        raise BuildFailed(
            f"the build failed; LATEST is unchanged. {'; '.join(why)}. "
            f"Record: {directory / 'failure.json'}; logs: {directory / 'dbt' / 'logs'}"
        )
    manifest = BuildManifest(
        build_id=build_id,
        built_at=built_at,
        contracts={c.id: c.version for c in contracts.values()},
        inputs=inputs,
        warehouse_sha256=file_sha256(warehouse),
        quality=tuple(quality),
        pinned=pinned,
        outputs=build_manifest.output_digest(warehouse, build_id=build_id),
    )
    warehouse.chmod(0o444)
    (directory / "manifest.json").write_text(manifest.model_dump_json(indent=2))
    return manifest


def _reuse(lake: Path, build_id: str) -> BuildManifest:
    """A build that already passed, once its warehouse is still the file it
    recorded and still gives the digest it recorded."""
    manifest = read_manifest(lake, build_id)
    warehouse = lake / "builds" / build_id / "warehouse.duckdb"
    found = build_manifest.output_digest(warehouse, build_id=build_id)
    if (
        manifest.outputs is None
        or found["sha256"] != manifest.outputs["sha256"]
        or file_sha256(warehouse) != manifest.warehouse_sha256
    ):
        raise BuildFailed(
            f"{build_id} already passed, but its warehouse no longer gives the "
            "digest its manifest recorded, so it was changed after it was built; "
            "nothing was served"
        )
    return manifest


def _rebuild(
    lake: Path, kept: BuildManifest, run: tuple[Any, ...], built_at: datetime
) -> BuildManifest:
    """Build a passed build's inputs again, beside it, and compare the digests.
    The kept build is never rewritten."""
    scratch = lake / "builds" / f"{kept.build_id}.rebuild"
    again = _run(scratch, lake, *run, built_at)
    if kept.outputs is None or again.outputs != kept.outputs:
        raise BuildFailed(
            f"the same inputs gave another result: {kept.build_id} was rebuilt "
            f"in {scratch} and its tables differ from the ones first built; "
            "nothing was served. Compare the two with their manifests"
        )
    (scratch / "warehouse.duckdb").chmod(0o644)
    shutil.rmtree(scratch)
    return kept


def _promote(lake: Path, manifest: BuildManifest, accept_shrink: str | None) -> None:
    """Serve a build that passed, unless a mart shrank and nobody accepted it."""
    builds = lake / "builds"
    current = release.latest_id(builds)
    if current == manifest.build_id:
        return
    if current is None:
        release.serve(builds, manifest.build_id, reason="the first build that passed")
        return
    undone = release.rolled_back(builds, manifest.build_id)
    if undone:
        why = f"it was rolled back: {undone}"
        release.hold(builds, manifest.build_id, why)
        raise BuildHeld(
            manifest.build_id,
            f"LATEST stays on {current}: this gives {manifest.build_id} again, and "
            f"{why}. Set the bad file aside with quantflux-ingest --reject, or serve "
            "this build after all with --rollback and its id",
        )
    changes = build_diff(lake, current, manifest.build_id)
    _write_json(builds / manifest.build_id / "diff.json", changes)
    lost = "; ".join(release.shrunk(changes))
    if lost and accept_shrink is None:
        release.hold(builds, manifest.build_id, lost)
        raise BuildHeld(
            manifest.build_id,
            f"{manifest.build_id} passed its tests, but LATEST stays on {current}: "
            f"{lost}. The limit is {release.SHRINK_LIMIT:.0%} of a mart's rows. "
            "If that is right, run quantflux-build --accept-shrink --reason WHY",
        )
    if lost:
        reason = f"{accept_shrink} [{lost}]"
        release.serve(builds, manifest.build_id, action="accept_shrink", reason=reason)
    else:
        release.serve(builds, manifest.build_id, reason="passed its tests")


@contextmanager
def _one_at_a_time(lake: Path) -> Iterator[None]:
    """Hold builds/.lock: two builds would write one folder, or move LATEST by turns."""
    builds = lake / "builds"
    builds.mkdir(parents=True, exist_ok=True)
    with (builds / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BuildFailed("another build of this lake is running") from None
        yield


def build(
    lake: Path,
    now: datetime | None = None,
    *,
    rebuild: bool = False,
    accept_shrink: str | None = None,
) -> BuildManifest:
    """Build (or reuse) the warehouse for the lake's current inputs and serve it.

    `rebuild` builds inputs that already passed again and checks the result is
    the same. `accept_shrink` is the owner's reason to serve a build in which a
    mart lost more rows than the shrink guard allows.
    """
    contracts = _checked_contracts()
    built_at = (now or datetime.now(UTC)).astimezone(UTC)
    inputs = pin_inputs(lake, raw_sources())
    code = build_manifest.code_state(build_manifest.checkout(), git=git)
    if code["commit"] is None:
        print(
            "WARNING: no git checkout, so the build records no commit; the hash "
            "of the installed package stands for the code",
            file=sys.stderr,
        )
    pinned = build_manifest.pin(
        inputs,
        contracts=contracts_dir(),
        semantic=checkout_or_packaged("semantic"),
        transform=transform_dir(),
        code=code,
    )
    build_id = build_manifest.build_id_of(pinned)
    directory = lake / "builds" / build_id
    run = (pinned, inputs, contracts)
    with _one_at_a_time(lake):
        try:
            if not (directory / "manifest.json").is_file():
                manifest = _run(directory, lake, *run, built_at)
            elif rebuild:
                manifest = _rebuild(lake, read_manifest(lake, build_id), run, built_at)
            else:
                manifest = _reuse(lake, build_id)
        except BuildManifestError as exc:
            raise BuildFailed(str(exc)) from exc
        _promote(lake, manifest, accept_shrink)
    return manifest


def read_manifest(lake: Path, build_id: str) -> BuildManifest:
    """The manifest of a build that passed, checked against its own id."""
    if not re.fullmatch(BUILD_ID, build_id):
        raise ValueError(f"{build_id!r} is not a build id")
    path = lake / "builds" / build_id / "manifest.json"
    if not path.is_file():
        raise ValueError(f"no build {build_id} that passed its tests")
    manifest = BuildManifest.model_validate_json(path.read_bytes())
    if manifest.build_id != build_id:
        raise ValueError(f"the manifest in builds/{build_id} names another build")
    if re.fullmatch(PINNED_ID, build_id) and (
        manifest.pinned is None
        or build_manifest.build_id_of(manifest.pinned) != build_id
    ):
        raise ValueError(
            f"{build_id} is not the hash of what its manifest says it read, so "
            "the manifest was changed after it was written"
        )
    return manifest


def latest_build(lake: Path) -> tuple[BuildManifest, Path] | None:
    """The build LATEST names and its warehouse file, or None before the first build."""
    build_id = release.latest_id(lake / "builds")
    if build_id is None:
        return None
    if not re.fullmatch(BUILD_ID, build_id):
        raise ValueError("builds/LATEST does not name a build")
    manifest = read_manifest(lake, build_id)
    return manifest, lake / "builds" / build_id / "warehouse.duckdb"


def rollback(lake: Path, build_id: str, reason: str) -> BuildManifest:
    """Serve an earlier build that passed, once its warehouse is the one it
    recorded."""
    builds = lake / "builds"
    manifest = read_manifest(lake, build_id)
    if release.latest_id(builds) == build_id:
        raise ValueError(f"{build_id} is already the build LATEST names")
    if file_sha256(builds / build_id / "warehouse.duckdb") != manifest.warehouse_sha256:
        raise ValueError(
            f"the warehouse of {build_id} differs from the one its build recorded"
        )
    with _one_at_a_time(lake):
        release.serve(builds, build_id, action="rollback", reason=reason)
    return manifest


def _side(lake: Path, build_id: str) -> dict[str, Any]:
    """One build as release.diff reads it. A build from before digests were
    recorded has its warehouse digested now."""
    manifest = read_manifest(lake, build_id)
    pinned = (manifest.pinned or {}).get("contracts") or {}
    outputs = manifest.outputs or build_manifest.output_digest(
        lake / "builds" / build_id / "warehouse.duckdb", build_id=build_id
    )
    return {
        "build_id": build_id,
        "contracts": {
            cid: {"version": version, "sha256": pinned.get(cid, {}).get("sha256")}
            for cid, version in manifest.contracts.items()
        },
        "inputs": {
            source: [entry.model_dump(mode="json") for entry in entries]
            for source, entries in manifest.inputs.items()
        },
        "tables": outputs["tables"],
    }


def build_diff(
    lake: Path, old: str | None = None, new: str | None = None
) -> dict[str, Any]:
    """What changed between two builds that passed: by default the build LATEST
    names against the one it replaced; given one id, that build against LATEST."""
    builds = lake / "builds"
    new = new or release.latest_id(builds)
    old = old or (release.replaced_by(builds, new) if new else None)
    if not (old and new):
        raise ValueError(
            "need two builds to compare; name them, or serve a second build first"
        )
    changes = release.diff(_side(lake, old), _side(lake, new))
    row_changes.add(
        changes,
        lake / "builds" / old / "warehouse.duckdb",
        lake / "builds" / new / "warehouse.duckdb",
    )
    return changes


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="build inputs that already passed again and check the result is the same",
    )
    parser.add_argument(
        "--accept-shrink",
        action="store_true",
        help="serve the build although a mart lost rows; needs --reason",
    )
    parser.add_argument("--rollback", metavar="BUILD_ID", help="serve an earlier build")
    parser.add_argument("--reason", help="why, for the serving log")
    parser.add_argument(
        "--diff",
        nargs="*",
        metavar="BUILD_ID",
        help="compare two builds (default: LATEST with the build it replaced)",
    )
    args = parser.parse_args()
    if (args.rollback or args.accept_shrink) and not (args.reason or "").strip():
        parser.error("--rollback and --accept-shrink need --reason")
    if args.diff is not None and len(args.diff) > 2:
        parser.error("--diff takes at most two build ids")
    return args


def _print_diff(lake: Path, build_id: str) -> None:
    path = lake / "builds" / build_id / "diff.json"
    if path.is_file():
        print("\n".join(release.describe(json.loads(path.read_text()))))


def main() -> None:
    args = _arguments()
    try:
        lake = lake_root()
        if args.diff is not None:
            print("\n".join(release.describe(build_diff(lake, *args.diff))))
            return
        if args.rollback:
            rollback(lake, args.rollback, args.reason)
            print(f"LATEST now names {args.rollback}")
            return
        manifest = build(
            lake,
            rebuild=args.rebuild,
            accept_shrink=args.reason if args.accept_shrink else None,
        )
    except BuildHeld as exc:
        _print_diff(lake, exc.build_id)
        sys.exit(f"Build held: {exc}")
    except (BuildFailed, OSError, ValueError) as exc:
        sys.exit(f"Build failed: {exc}")
    _print_diff(lake, manifest.build_id)
    outputs = manifest.outputs or {}
    print(f"Built {manifest.build_id}; output digest {outputs.get('sha256')}")
