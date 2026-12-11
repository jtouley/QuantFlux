"""The dbt-duckdb plugin that hands dbt each raw table from the lake.

It is configured in transform/profiles.yml.

Each generated staging model reads `source('raw', <contract id>)`. The source's
meta names the catalog source, the archive member and the publisher fields its
contract reads. This plugin resolves it to the data set files the build pin
names (QUANTFLUX_BUILD_PIN, written by `quantflux-build` before dbt runs), or,
without a pin, the newest file of each period with a warning that such a run is
never published as a build.

Each file is read from the lake's content-addressed raw store into memory, its
SHA-256 checked against the pin, and the member extracted from those same bytes
into a private folder: the bytes dbt reads are the bytes that were hashed. Every
field arrives as published text; typing happens in staging (hard rule 5). Every
row carries its file's dataset version, raw SHA-256 and period, so every model
built on it can name its source (hard rule 3).
"""

from __future__ import annotations

import atexit
import hashlib
import io
import json
import shutil
import sys
import tempfile
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import duckdb
import pyarrow
from dbt.adapters.duckdb.plugins import BasePlugin
from dbt.adapters.duckdb.utils import SourceConfig

from quantflux_research.sec_datasets import DatasetFile, newest_per_period

PROVENANCE = ("_snapshot_id", "_raw_sha256", "_period")


class PinnedLoadRefused(RuntimeError):
    """A pinned file is missing or no longer holds the pinned bytes."""


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def empty_sql(fields: Sequence[str]) -> str:
    columns = ", ".join(
        f"CAST(NULL AS VARCHAR) AS {_q(f)}" for f in [*fields, *PROVENANCE]
    )
    return f"SELECT {columns} WHERE false"


def read_pin(path: Path) -> dict[str, list[DatasetFile]]:
    data = json.loads(path.read_text())
    return {
        source: [DatasetFile.model_validate(entry) for entry in entries]
        for source, entries in data["inputs"].items()
    }


def pin_inputs(lake: Path, sources: Sequence[str]) -> dict[str, list[DatasetFile]]:
    """The newest file of each period of each source, as a build pins them."""
    return {source: newest_per_period(lake, source) for source in sorted(set(sources))}


def extract(lake: Path, entry: DatasetFile, member: str, into: Path) -> Path:
    """Write one member of a stored file to `into`, from hash-checked bytes."""
    try:
        raw = (lake / "raw" / entry.raw_sha256).read_bytes()
    except OSError:
        raw = b""
    if hashlib.sha256(raw).hexdigest() != entry.raw_sha256:
        raise PinnedLoadRefused(
            f"raw/{entry.raw_sha256} ({entry.period}) is missing or changed; "
            "nothing was read and the build fails"
        )
    target = into / f"{entry.raw_sha256}.{member}"
    with zipfile.ZipFile(io.BytesIO(raw)) as archive, archive.open(member) as src:
        with target.open("wb") as out:
            shutil.copyfileobj(src, out)
    return target


def read_sql(path: Path, entry: DatasetFile, fields: Sequence[str]) -> str:
    """Every contracted field of one member as text, with the file's provenance."""
    select = ", ".join(
        [
            *(_q(f) for f in fields),
            f"{_lit(entry.dataset_version)} AS {_q(PROVENANCE[0])}",
            f"{_lit(entry.raw_sha256)} AS {_q(PROVENANCE[1])}",
            f"{_lit(entry.period)} AS {_q(PROVENANCE[2])}",
        ]
    )
    return (
        f"SELECT {select} FROM read_csv({_lit(str(path))}, delim='\\t', header=true, "  # noqa: S608
        "all_varchar=true, quote='', escape='', auto_detect=true)"
    )


class Plugin(BasePlugin):
    """Resolves `source('raw', <id>)` to the pinned files (module docstring)."""

    def initialize(self, plugin_config: dict[str, Any]) -> None:
        self.lake = Path(str(plugin_config.get("lake") or "")).expanduser()
        if not str(self.lake):
            raise PinnedLoadRefused("No lake configured (QUANTFLUX_LAKE)")
        pin = str(plugin_config.get("pin") or "")
        self.inputs: dict[str, list[DatasetFile]] | None = None
        if pin:
            self.inputs = read_pin(Path(pin))
        else:
            print(
                "WARNING: no build pin (QUANTFLUX_BUILD_PIN): reading the newest "
                "file of each period. Run quantflux-build for a build the research "
                "server will read.",
                file=sys.stderr,
            )
        self.copies = Path(tempfile.mkdtemp(prefix="quantflux-raw-"))
        atexit.register(shutil.rmtree, self.copies, True)
        # The plugin reads with its own in-memory DuckDB and streams Arrow batches
        # to dbt-duckdb, which writes them into the warehouse as raw.<id>.
        self._con = duckdb.connect()

    def configure_connection(self, conn: duckdb.DuckDBPyConnection) -> None:
        conn.execute("CREATE SCHEMA IF NOT EXISTS raw")

    def load(self, source_config: SourceConfig) -> pyarrow.RecordBatchReader:
        meta = source_config.meta
        source = str(meta["catalog_source"])
        member = str(meta["member"])
        fields = [str(f) for f in meta.get("source_fields") or []]
        if self.inputs is None:
            entries = newest_per_period(self.lake, source)
        elif source in self.inputs:
            entries = self.inputs[source]
        else:
            raise PinnedLoadRefused(f"{source} is not in the build pin")
        if not entries:
            print(
                f"WARNING: {source} has no files in the lake; "
                f"raw.{source_config.identifier} is empty",
                file=sys.stderr,
            )
            return self._read(empty_sql(fields))
        parts = [
            read_sql(extract(self.lake, entry, member, self.copies), entry, fields)
            for entry in entries
        ]
        return self._read(" UNION ALL ".join(parts))

    def _read(self, sql: str) -> pyarrow.RecordBatchReader:
        return self._con.cursor().sql(sql).fetch_arrow_reader()
