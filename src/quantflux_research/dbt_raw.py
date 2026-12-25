"""The dbt-duckdb plugin that hands dbt each raw table from the lake.

It is configured in transform/profiles.yml.

Each generated staging model reads `source('raw', <contract id>)`. The source's
meta names the catalog source, the archive member and, for each contract column,
the publisher field it reads. This plugin resolves it to the data set files the
build pin names (QUANTFLUX_BUILD_PIN, written by `quantflux-build` before dbt
runs), or, without a pin, the newest file of each period with a warning that
such a run is never published as a build. raw.<id> carries the contract's
column names, since two publisher fields may differ only in case (Massive's T
and t) and DuckDB names do not; the values stay exactly as sent.

Each file is read from the lake's content-addressed raw store into memory, its
SHA-256 checked against the pin, and the member extracted from those same bytes
into a private folder: the bytes dbt reads are the bytes that were hashed. Every
field arrives as published text; typing happens in staging (hard rule 5). Every
row carries its file's dataset version, raw SHA-256 and period, so every model
built on it can name its source (hard rule 3).

A source whose adapter type writes JsonFile manifests (see vendor_json) is read
the same way, page by page: each page's bytes are hash-checked, the contract's
`member` names the page's list of records, and each sourceField is a record key,
or `page:<key>` for a field of the page itself (Alpaca's symbol). Numbers keep
the exact text the vendor sent; the row's _raw_sha256 is its own page's.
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
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import duckdb
import pyarrow
from dbt.adapters.duckdb.plugins import BasePlugin
from dbt.adapters.duckdb.utils import SourceConfig

from quantflux_research import sec_datasets, store
from quantflux_research.contracts import Contract
from quantflux_research.csv_file import CsvFile
from quantflux_research.registry import adapter_type, load_catalog
from quantflux_research.sec_datasets import DatasetFile, SecDatasetConfig
from quantflux_research.vendor_json import JsonFile

PinnedFile = DatasetFile | JsonFile | CsvFile

PROVENANCE = ("_snapshot_id", "_raw_sha256", "_period")


class PinnedLoadRefused(RuntimeError):
    """A pinned file is missing or no longer holds the pinned bytes."""


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def empty_sql(names: Sequence[str]) -> str:
    columns = ", ".join(
        f"CAST(NULL AS VARCHAR) AS {_q(f)}" for f in [*names, *PROVENANCE]
    )
    return f"SELECT {columns} WHERE false"


def manifest_model(source: str) -> type[PinnedFile]:
    """The manifest the source's adapter type writes; it must be one dbt reads."""
    model = adapter_type(load_catalog()[source]).manifest
    if not issubclass(model, (DatasetFile, JsonFile, CsvFile)):
        raise PinnedLoadRefused(f"{source} has no files a build can read")
    return model


def newest_per_period(lake: Path, source: str) -> list[PinnedFile]:
    return list(store.newest_per_period(lake, source, manifest_model(source)))


def read_pin(path: Path) -> dict[str, list[PinnedFile]]:
    data = json.loads(path.read_text())
    return {
        source: [manifest_model(source).model_validate(entry) for entry in entries]
        for source, entries in data["inputs"].items()
    }


def pin_inputs(lake: Path, sources: Sequence[str]) -> dict[str, list[PinnedFile]]:
    """The newest file of each period of each source, as a build pins them."""
    return {source: newest_per_period(lake, source) for source in sorted(set(sources))}


def _checked(lake: Path, sha256: str, period: str) -> bytes:
    try:
        raw = (lake / "raw" / sha256).read_bytes()
    except OSError:
        raw = b""
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise PinnedLoadRefused(
            f"raw/{sha256} ({period}) is missing or changed; "
            "nothing was read and the build fails"
        )
    return raw


def _text(value: Any) -> str | None:
    """A JSON value as the vendor wrote it (numbers were parsed as their text)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True)


def json_rows(
    lake: Path, entry: JsonFile, member: str, fields: dict[str, str]
) -> dict[str, list[str | None]]:
    """Every contracted field of every record of every page, as text.

    `fields` maps each contract column to the vendor field it reads.
    """
    columns: dict[str, list[str | None]] = {f: [] for f in [*fields, *PROVENANCE]}
    for page in entry.pages:
        raw = _checked(lake, page.raw_sha256, entry.period)
        body = json.loads(raw, parse_float=str, parse_int=str)
        if not isinstance(body, dict):
            raise PinnedLoadRefused(f"raw/{page.raw_sha256} is not a JSON object")
        records = body.get(member) or []
        if not isinstance(records, list):
            raise PinnedLoadRefused(f"raw/{page.raw_sha256}: {member} is not a list")
        for record in records:
            if not isinstance(record, dict):
                raise PinnedLoadRefused(
                    f"raw/{page.raw_sha256}: a {member} record is not an object"
                )
            for name, field in fields.items():
                if field.startswith("page:"):
                    columns[name].append(_text(body.get(field[5:])))
                else:
                    columns[name].append(_text(record.get(field)))
            columns[PROVENANCE[0]].append(entry.dataset_version)
            columns[PROVENANCE[1]].append(page.raw_sha256)
            columns[PROVENANCE[2]].append(entry.period)
    return columns


def contract_fields(contract: Contract) -> tuple[dict[str, str], list[str]]:
    """Each column's publisher field, and the columns a file may lack."""
    columns = contract.table.properties
    return (
        {p.name: str(p.custom("sourceField")) for p in columns},
        [p.name for p in columns if p.custom("mayBeAbsent")],
    )


def extract(
    lake: Path,
    entry: DatasetFile | CsvFile,
    member: str,
    into: Path,
    config: SecDatasetConfig = sec_datasets.TABS,
) -> Path:
    """Write one member of a stored file to `into`, from hash-checked bytes."""
    raw = _checked(lake, entry.raw_sha256, entry.period)
    target = into / f"{entry.raw_sha256}.{member}"
    if isinstance(entry, CsvFile):  # the file is the table
        target.write_bytes(raw)
        return target
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        name = sec_datasets.member_name(archive.namelist(), member, config.one_table)
    with (
        zipfile.ZipFile(io.BytesIO(raw)) as archive,
        archive.open(name) as src,
        target.open("wb") as out,
    ):
        if config.rewrites:
            out.write(sec_datasets.table_text(src.read(), config).encode())
        else:
            shutil.copyfileobj(src, out)
    return target


def read_sql(
    path: Path,
    entry: DatasetFile | CsvFile,
    fields: dict[str, str],
    may_be_absent: Sequence[str] = (),
    delimiter: str = "\t",
) -> str:
    """Every contracted field of one member as text, with the file's provenance.

    A field of sec_datasets.FILE_FIELDS is a fact the manifest holds about the file.

    A field the file's header lacks reads as NULL if its column may be absent
    (the publisher added it later); any other missing field fails the build.
    """
    with path.open("rb") as handle:
        header = handle.readline().decode("utf-8").rstrip("\r\n").split(delimiter)
    columns = []
    for name, field in fields.items():
        if field in sec_datasets.FILE_FIELDS:
            fact = getattr(entry, sec_datasets.FILE_FIELDS[field])
            text = "NULL" if fact is None else _lit(fact.isoformat())
            columns.append(f"CAST({text} AS VARCHAR) AS {_q(name)}")
        elif field in header:
            columns.append(f"{_q(field)} AS {_q(name)}")
        elif name in may_be_absent:
            columns.append(f"CAST(NULL AS VARCHAR) AS {_q(name)}")
        else:
            raise PinnedLoadRefused(f"{entry.period} lacks field {field}")
    select = ", ".join(
        [
            *columns,
            f"{_lit(entry.dataset_version)} AS {_q(PROVENANCE[0])}",
            f"{_lit(entry.raw_sha256)} AS {_q(PROVENANCE[1])}",
            f"{_lit(entry.period)} AS {_q(PROVENANCE[2])}",
        ]
    )
    return (
        f"SELECT {select} FROM read_csv({_lit(str(path))}, "  # noqa: S608
        f"delim={_lit(delimiter)}, header=true, "
        "all_varchar=true, quote='', escape='', auto_detect=true)"
    )


class Plugin(BasePlugin):
    """Resolves `source('raw', <id>)` to the pinned files (module docstring)."""

    def initialize(self, plugin_config: dict[str, Any]) -> None:
        self.lake = Path(str(plugin_config.get("lake") or "")).expanduser()
        if not str(self.lake):
            raise PinnedLoadRefused("No lake configured (QUANTFLUX_LAKE)")
        pin = str(plugin_config.get("pin") or "")
        self.inputs: dict[str, list[PinnedFile]] | None = None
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
        fields = {str(k): str(v) for k, v in (meta.get("columns") or {}).items()}
        absent = [str(name) for name in meta.get("may_be_absent") or []]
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
        if isinstance(entries[0], JsonFile):
            return self._json(entries, member, fields)
        config = load_catalog()[source].source
        return self._datasets(entries, member, fields, absent, config)

    def _datasets(
        self,
        entries: Sequence[PinnedFile],
        member: str,
        fields: dict[str, str],
        absent: Sequence[str],
        config: Any,
    ) -> pyarrow.RecordBatchReader:
        """The member's rows, file after file. Each copy is removed once it is read:
        with every 13F file at once they took 14 GB. DuckDB also holds 32 MB for every
        file a query names, 11 GB for the 334 of the fails-to-deliver data."""
        zipped = isinstance(config, SecDatasetConfig)
        shape = config if zipped else sec_datasets.TABS
        delimiter = config.delimiter if zipped else ","

        def batches() -> Iterator[pyarrow.RecordBatch]:
            for entry in entries:
                copy = extract(self.lake, entry, member, self.copies, shape)
                try:
                    rows = read_sql(copy, entry, fields, absent, delimiter)
                    yield from self._read(rows)
                finally:
                    copy.unlink()

        return pyarrow.RecordBatchReader.from_batches(
            self._read(empty_sql(fields)).schema, batches()
        )

    def _json(
        self, entries: Sequence[PinnedFile], member: str, fields: dict[str, str]
    ) -> pyarrow.RecordBatchReader:
        batches = []
        for entry in entries:
            if not isinstance(entry, JsonFile):
                raise PinnedLoadRefused(f"{entry.period} is not a vendor JSON file")
            columns = json_rows(self.lake, entry, member, fields)
            batches.append(
                pyarrow.RecordBatch.from_pydict(
                    columns,
                    schema=pyarrow.schema(
                        [(name, pyarrow.string()) for name in columns]
                    ),
                )
            )
        schema = batches[0].schema
        return pyarrow.RecordBatchReader.from_batches(schema, batches)

    def _read(self, sql: str) -> pyarrow.RecordBatchReader:
        return self._con.cursor().sql(sql).fetch_arrow_reader()
