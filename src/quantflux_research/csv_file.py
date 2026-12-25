"""One CSV file a publisher replaces in place: the adapter type.

Each load is the whole file as it stood that day, kept as sent. A tool that reads
it as of a moment takes the newest load retrieved by then, so a value the
publisher corrected later is never read as known at the time.

get_regime reads a load straight from the lake, with no build between them. So a
load is accepted only once it passes every error rule of its contract, measured
here on the same typed table a build would make of it.
"""

import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import Field, HttpUrl

from quantflux_research import store
from quantflux_research.registry import (
    AdapterType,
    Get,
    Request,
    Scope,
    Source,
    Strict,
    register,
)
from quantflux_research.store import (
    VERSION_PATTERN,
    RawFetch,
    RawPayload,
    new_version,
    save_manifest,
)
from quantflux_research.vendor_json import check_drop

PERIOD = "snapshot"


class CsvConfig(Strict):
    """Nothing to set: the contract names the fields."""


class CsvFile(RawPayload):
    period: str = Field(pattern=r"^[0-9a-z_-]{1,64}$")
    dataset_version: str = Field(pattern=VERSION_PATTERN)
    records: int = Field(ge=1)


def _request(source: Source, env: Mapping[str, str]) -> Request:
    return Request(headers={"Accept-Encoding": "identity"})


def _jobs(source: Source, root: Path, asked: Any) -> list[Scope]:
    return [{"period": PERIOD}]


def _pages(source: Source, scope: Scope, get: Get) -> list[RawFetch]:
    return [get(source.endpoint_template)]


def _contract(source_id: str) -> Any:
    from quantflux_research.contracts import load_contracts

    (contract,) = (
        c for c in load_contracts().values() if c.custom("catalogSource") == source_id
    )
    return contract


def _one_name_each(raw: bytes, contract: Any) -> None:
    """A name sent twice, in any case, does not say which column is meant."""
    header = raw.split(b"\n", 1)[0].decode("utf-8", "replace")
    names = [name.strip(' "\r').casefold() for name in header.split(",")]
    if len(set(names)) != len(names):
        raise ValueError(f"{contract.id}: the file names a column twice")


@contextmanager
def _staged(entry: CsvFile, raw: bytes, contract: Any) -> Iterator[Any]:
    """The file as the typed table a build makes of it, in memory. The rules judge
    this table and the tools read it, so what is read is what was judged."""
    import duckdb

    from quantflux_research.dbt_raw import PinnedLoadRefused, contract_fields, read_sql
    from quantflux_research.quality import relation
    from quantflux_research.staging import raw_relation
    from quantflux_research.transform_gen import staging_sql

    _one_name_each(raw, contract)
    raw_table = raw_relation(contract)
    source = f"{{{{ source('raw', '{contract.id}') }}}}"
    with tempfile.TemporaryDirectory() as folder, duckdb.connect() as con:
        path = Path(folder) / "file.csv"
        path.write_bytes(raw)
        con.execute("create schema raw; create schema staging")
        try:
            rows = read_sql(path, entry, *contract_fields(contract), delimiter=",")
            con.execute(f"create table {raw_table} as {rows}")
        except (duckdb.Error, PinnedLoadRefused, UnicodeDecodeError) as exc:
            raise ValueError(
                f"{contract.id} cannot be read as its contract ({type(exc).__name__})"
            ) from None
        typed = staging_sql(contract).replace(source, raw_table)
        con.execute(f"create table {relation(contract)} as {typed}")
        yield con


def broken_rules(con: Any, contract: Any) -> list[str]:
    """The names of the contract's error rules a staged file breaks, measured as a
    build measures them. Names only: the refresh's log is public."""
    from quantflux_research.calendar import load_calendar
    from quantflux_research.quality import CALENDAR_RELATION, checks, relation

    calendar = load_calendar()
    con.execute("create schema calendar")
    con.execute(
        f"create table {CALENDAR_RELATION} as select unnest($1::DATE[]) as day",
        [calendar.sessions(calendar.first_day, calendar.last_day)],
    )
    con.execute(
        "create table raw.pinned_files as select $1 as source, 1 as files",
        [contract.custom("catalogSource")],
    )
    broken = []
    for check in checks(contract):
        (value,) = con.execute(check.sql(relation(contract))).fetchone()
        if check.severity == "error" and not check.passes(value):
            broken.append(check.name)
    return broken


def _values(con: Any, contract: Any, column: str) -> list[tuple[date, Decimal]]:
    from quantflux_research.quality import relation
    from quantflux_research.staging import quote

    (key,) = contract.key
    rows = con.execute(
        f"select {quote(key.name)}, {quote(contract.column(column).name)} "  # noqa: S608
        f"from {relation(contract)} order by 1"
    ).fetchall()
    return [(day, Decimal(str(value))) for day, value in rows]


def _check_not_older(root: Path, source_id: str, entry: CsvFile, last: date) -> None:
    """Refuse a file that ends before the one held: the publisher, or a cache in
    front of it, sent an old copy, and it would take a newer reading back."""
    before = held_at(root, source_id, entry.retrieved_at)
    if before is None:
        return
    held = series(root, before, source_id)[-1][0]
    if last < held:
        raise ValueError(
            f"{source_id} ends before the accepted copy does. If that is right, take "
            "it with --reparse and --accept-drop WHY"
        )


def _accept(
    root: Path, source: Source, scope: Scope, fetches: list[RawFetch]
) -> CsvFile:
    from quantflux_research.quality import relation

    (fetch,) = fetches
    contract = _contract(source.id)
    entry = CsvFile(
        source_url=HttpUrl(fetch.url),
        retrieved_at=fetch.retrieved_at,
        raw_sha256=fetch.sha256,
        period=scope["period"],
        dataset_version=new_version(fetch.retrieved_at),
        records=max(1, len(fetch.content.splitlines()) - 1),
    )
    (key,) = contract.key
    with _staged(entry, fetch.content, contract) as con:
        broken = broken_rules(con, contract)
        if broken:
            raise ValueError(f"{contract.id} breaks its contract: {', '.join(broken)}")
        (last,) = con.execute(
            f"select max({key.name}) from {relation(contract)}"  # noqa: S608
        ).fetchone()
    if "accept_drop" not in scope:
        check_drop(root, source.id, entry.period, entry.records, CsvFile)
        _check_not_older(root, source.id, entry, last)
    return save_manifest(root, source.id, entry)


register(
    AdapterType(
        name="csv_file",
        config_model=CsvConfig,
        manifest=CsvFile,
        request=_request,
        jobs=_jobs,
        pages=_pages,
        accept=_accept,
        expected=lambda _source: 1,
    )
)


def held_at(root: Path, source_id: str, moment: datetime) -> CsvFile | None:
    """The newest load fetched by a moment, leaving out what was set aside by then."""
    for entry in store.manifests(
        root, source_id, CsvFile, newest_first=True, decided_by=moment
    ):
        if entry.retrieved_at <= moment:
            return entry
    return None


def series(
    root: Path, entry: CsvFile, source_id: str, column: str | None = None
) -> list[tuple[date, Decimal]]:
    """One contracted column of an accepted load by day, in day order; by default the
    first after the day."""
    contract, raw = _contract(source_id), store.read_payload(root, entry)
    with _staged(entry, raw, contract) as con:
        return _values(con, contract, column or contract.table.properties[1].name)
