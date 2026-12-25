"""Shared by the contract-change, build-manifest and release tests.

Everything here is synthetic (hard rule 11): toy dbt run records, tiny DuckDB
files and build folders made by hand.
"""

import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
from covenant.build.manifest import output_digest, sha256_file
from covenant.build.run import BuildManifest

from quantflux_research.project import tables

CHECKOUT = Path(__file__).resolve().parents[1]
BUILD = "build-" + "a" * 64
OLD = "20261101T000000Z-000000000001"
NEW = "20261102T000000Z-000000000002"


def git(root: Path, *args: str) -> str:
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    sign = ("-c", "commit.gpgsign=false")
    done = subprocess.run(
        ["git", "-C", str(root), *who, *sign, *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def repo(tmp_path: Path) -> tuple[Path, str]:
    """A git repository holding a copy of the contracts and products, committed
    as the base."""
    root = tmp_path / "repo"
    for name in ("contracts", "products"):
        shutil.copytree(CHECKOUT / name, root / name)
    shutil.copy(CHECKOUT / "covenant.yaml", root)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    return root, git(root, "rev-parse", "HEAD")


def target(
    tmp_path: Path,
    results: list[tuple[str, str]],
    *,
    declared: tuple[str, ...] = (),
    invocation: str = "inv-1",
    manifest_invocation: str | None = None,
    build_id: str = BUILD,
) -> Path:
    """A dbt target folder: (unique_id, status) per result, as dbt writes them.
    `declared` adds manifest nodes the run has no result for."""
    folder = tmp_path / f"target-{invocation}-{manifest_invocation}"
    folder.mkdir()
    run = {
        "metadata": {
            "invocation_id": invocation,
            "env": {"COVENANT_BUILD_ID": build_id},
        },
        "results": [
            {
                "unique_id": uid,
                "status": status,
                "message": "boom" if status == "error" else None,
            }
            for uid, status in results
        ],
    }
    nodes = {
        uid: {"name": uid.split(".")[2], "resource_type": uid.split(".")[0]}
        for uid in [*(uid for uid, _ in results), *declared]
    }
    meta = {"invocation_id": manifest_invocation or invocation}
    (folder / "run_results.json").write_text(json.dumps(run))
    (folder / "manifest.json").write_text(
        json.dumps({"metadata": meta, "nodes": nodes})
    )
    return folder


GOOD = [
    ("model.quantflux.stg_a", "success"),
    ("test.quantflux.odcs__a__codes.1", "pass"),
    ("test.quantflux.odcs__a__fill.2", "warn"),
]
EXPECTED = {"odcs__a__codes", "odcs__a__fill"}


def warehouse(path: Path, rows: int, extra_column: bool = False) -> Path:
    """A tiny warehouse with one mart of `rows` rows and one staging table."""
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = ", 'x' AS note" if extra_column else ""
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE SCHEMA marts")
        con.execute("CREATE SCHEMA staging")
        select = f"SELECT i AS id{extra} FROM range({rows}) t(i)"
        con.execute(f"CREATE TABLE marts.fct_toy AS {select}")
        con.execute("CREATE TABLE staging.stg_toy AS SELECT 1 AS id")
    return path


def old_build(
    lake: Path, build_id: str, rows: int, *, digest: bool = False, **kw: Any
) -> BuildManifest:
    """A build folder as builds before the pinned id wrote them: a manifest and a
    warehouse. With `digest`, the manifest also records its output digest."""
    directory = lake / "builds" / build_id
    db = warehouse(directory / "warehouse.duckdb", rows, **kw)
    manifest = BuildManifest(
        build_id=build_id,
        built_at=datetime(2026, 11, 1, tzinfo=UTC),
        contracts={c.id: c.version for c in tables().values()},
        inputs={},
        warehouse_sha256=sha256_file(db),
        outputs=output_digest(db, build_id=build_id) if digest else None,
    )
    (directory / "manifest.json").write_text(manifest.model_dump_json(indent=2))
    return manifest
