"""Build the warehouse from the lake (`quantflux-build`).

A build pins the newest file of each period of every source a contract reads,
runs `dbt build` (every model and every contract test) against those files only,
and on success writes builds/<id>/manifest.json and moves builds/LATEST to it.
Every ODCS quality rule's status and measured value is written to
builds/<id>/quality.json and, for a build that passes, into its manifest.
A failed build leaves LATEST where it was, so the research server never reads a
warehouse whose tests did not pass.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from quantflux_research.contracts import load_contracts
from quantflux_research.dbt_raw import pin_inputs
from quantflux_research.products import load_products
from quantflux_research.quality import (
    QualityResult,
    measure,
    read_run_results,
    results,
)
from quantflux_research.sec_datasets import DatasetFile
from quantflux_research.store import lake_root
from quantflux_research.transform_gen import generate, sync, transform_dir
from quantflux_research.vendor_json import JsonFile

BUILD_ID = r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}$"


class BuildFailed(RuntimeError):
    pass


class BuildManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    build_id: str = Field(pattern=BUILD_ID)
    built_at: AwareDatetime
    contracts: dict[str, str]
    inputs: dict[str, list[DatasetFile | JsonFile]]
    warehouse_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    quality: tuple[QualityResult, ...] = ()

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


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _point_latest(builds: Path, build_id: str) -> None:
    with NamedTemporaryFile("w", dir=builds, delete=False) as temporary:
        temporary.write(build_id + "\n")
        temporary.flush()
        os.fsync(temporary.fileno())
    os.replace(temporary.name, builds / "LATEST")


def _failure(
    directory: Path, statuses: dict[str, str], quality: list[QualityResult]
) -> str:
    """Name what failed: each broken quality rule with its value, then other nodes."""
    rules = [r for r in quality if r.status in ("fail", "error")]
    named = {f"odcs__{r.contract}__{r.rule}" for r in quality}
    others = sorted(
        node
        for node, status in statuses.items()
        if status in ("fail", "error") and node not in named
    )
    parts = [
        f"{r.contract}.{r.rule} ({r.dimension}): {r.value}, needs {r.condition}"
        for r in rules
    ] + others
    detail = "; ".join(parts) if parts else "see the logs"
    return (
        f"dbt build failed; LATEST is unchanged. {detail}. "
        f"Logs: {directory / 'dbt' / 'logs'}"
    )


def build(lake: Path, now: datetime | None = None) -> BuildManifest:
    project = transform_dir()
    contracts = load_contracts()
    load_products(contracts)
    drift = sync(project / "models", generate(contracts), write=False)
    if drift:
        raise BuildFailed(
            "Generated models differ from the contracts; run quantflux-contracts: "
            + ", ".join(drift)
        )
    built_at = (now or datetime.now(UTC)).astimezone(UTC)
    build_id = f"{built_at:%Y%m%dT%H%M%SZ}-{uuid4().hex[:12]}"
    builds = lake / "builds"
    directory = builds / build_id
    directory.mkdir(parents=True)
    inputs = pin_inputs(lake, raw_sources())
    pin = directory / "pin.json"
    pin.write_text(
        json.dumps(
            {
                "build_id": build_id,
                "inputs": {
                    s: [e.model_dump(mode="json") for e in entries]
                    for s, entries in inputs.items()
                },
            },
            indent=2,
        )
    )
    warehouse = directory / "warehouse.duckdb"
    env = {
        **os.environ,
        "QUANTFLUX_WAREHOUSE": str(warehouse),
        "QUANTFLUX_LAKE": str(lake),
        "QUANTFLUX_BUILD_PIN": str(pin),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }
    # dbt runs in its own process so DuckDB has closed and checkpointed the
    # warehouse before it is hashed.
    result = subprocess.run(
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
    statuses = read_run_results(directory / "dbt" / "run_results.json")
    quality = results(contracts, statuses, measure(warehouse, contracts))
    (directory / "quality.json").write_text(
        json.dumps([r.model_dump(mode="json") for r in quality], indent=2)
    )
    if result.returncode != 0:
        raise BuildFailed(_failure(directory, statuses, quality))
    manifest = BuildManifest(
        build_id=build_id,
        built_at=built_at,
        contracts={c.id: c.version for c in contracts.values()},
        inputs=inputs,
        warehouse_sha256=file_sha256(warehouse),
        quality=tuple(quality),
    )
    warehouse.chmod(0o444)
    (directory / "manifest.json").write_text(manifest.model_dump_json(indent=2))
    _point_latest(builds, build_id)
    return manifest


def latest_build(lake: Path) -> tuple[BuildManifest, Path] | None:
    """The build LATEST names and its warehouse file, or None before the first build."""
    pointer = lake / "builds" / "LATEST"
    if not pointer.exists():
        return None
    build_id = pointer.read_text().strip()
    if not re.fullmatch(BUILD_ID, build_id):
        raise ValueError("builds/LATEST does not name a build")
    directory = lake / "builds" / build_id
    manifest = BuildManifest.model_validate_json(
        (directory / "manifest.json").read_bytes()
    )
    if manifest.build_id != build_id:
        raise ValueError("Build manifest does not match LATEST")
    return manifest, directory / "warehouse.duckdb"


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        manifest = build(lake_root())
    except (BuildFailed, OSError, ValueError) as exc:
        sys.exit(f"Build failed: {exc}")
    print(f"Built {manifest.build_id}; warehouse sha256 {manifest.warehouse_sha256}")
