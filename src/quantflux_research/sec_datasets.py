"""SEC bulk data sets (insiders, Form 13F, fails to deliver): the adapter type.

The SEC moves these files between directories, so the link is read from the
SEC's own index page each time, never built from a template. Each file is one
period: re-fetching a period adds a newer version of it; builds read the newest.
"""

import hashlib
import io
import re
import zipfile
from datetime import date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

from pydantic import AwareDatetime, Field, HttpUrl

from quantflux_research import store
from quantflux_research.registry import (
    AdapterType,
    Get,
    Scope,
    Source,
    Strict,
    register,
)
from quantflux_research.sec import sec_request
from quantflux_research.store import (
    VERSION_PATTERN,
    RawFetch,
    RawPayload,
    new_version,
    publish,
    save_manifest,
)

_HREF = re.compile(r'href="([^"]+\.zip)"')


class SecDatasetConfig(Strict):
    """The index page lists the files; file_pattern picks them out.

    Most hold tab-separated tables under fixed names. The fails-to-deliver files hold
    one table each, named after its half month, pipe-separated, with the number of rows
    written below them, company names in no one encoding, and now and then a pipe
    inside a name."""

    file_pattern: str
    delimiter: Literal["\t", "|"] = "\t"
    # The archive holds one file, which is the contracted member whatever its name.
    one_table: bool = False
    # The line under the rows that says how many there are; everything from it on is
    # not a row. The first group is the number.
    row_count_line: str | None = None
    # latin-1 reads every byte, so one odd letter in a name never stops a file.
    encoding: Literal["utf-8", "latin-1"] = "utf-8"
    # The one field of free text. A row with more delimiters than the header has the
    # surplus ones in it, and they read as spaces.
    text_field: str | None = None
    # How long after the last day a held file covers the next one may take to appear.
    # By default another whole quarter, and half of one more.
    published_within_days: int = Field(default=137, gt=0, le=366)

    @property
    def rewrites(self) -> bool:
        """Whether a table is read through table_text and not copied as it is."""
        return bool(self.row_count_line or self.text_field or self.encoding != "utf-8")


class DatasetFile(RawPayload):
    period: str = Field(pattern=r"^[0-9a-z_-]{1,64}\.zip$")
    dataset_version: str = Field(pattern=VERSION_PATTERN)
    members: dict[str, int]
    # When the SEC's server says it last changed the file. Files moved to a new server
    # in December 2020 carry that day, or 1970, so it is evidence and not a fact.
    last_modified: AwareDatetime | None = None


def links(source: Source, page: bytes) -> dict[str, str]:
    """File name to URL for every matching file the index page links."""
    files: dict[str, str] = {}
    for href in _HREF.findall(page.decode("utf-8", "replace")):
        url = urljoin(source.endpoint_template, href)
        parts = urlsplit(url)
        name = parts.path.rsplit("/", 1)[-1]
        if not re.fullmatch(source.source.file_pattern, name):
            continue
        if parts.scheme != "https" or parts.hostname != source.host:
            raise ValueError("SEC index links a data set off the catalog host")
        if not parts.path.startswith("/files/") or parts.query or parts.fragment:
            raise ValueError("SEC index links a data set outside /files/")
        if files.setdefault(name, url) != url:
            raise ValueError(f"SEC index links {name} twice with different URLs")
    return files


def _listing(source: Source, get: Get) -> list[str]:
    return sorted(links(source, get(source.endpoint_template).content))


def _jobs(source: Source, root: Path, asked: Any) -> list[Scope]:
    if not asked.items:
        raise ValueError(f"{source.id} needs file names; --list shows them")
    return [{"period": name} for name in asked.items]


def _pages(source: Source, scope: Scope, get: Get) -> list[RawFetch]:
    """The index page, then the one period's file it links."""
    index = get(source.endpoint_template)
    found = links(source, index.content)
    if scope["period"] not in found:
        raise ValueError(f"{scope['period']} is not listed on the SEC index page")
    return [index, get(found[scope["period"]])]


def _accept(
    root: Path, source: Source, scope: Scope, fetches: list[RawFetch]
) -> DatasetFile:
    """Check the file holds every contracted table and field, then list it."""
    from quantflux_research.contracts import raw_fields_by_member

    file = fetches[-1]
    fields = raw_fields_by_member(source.id)
    members = check_archive(file.content, fields, source.source)
    return save(
        root,
        source,
        scope["period"],
        HttpUrl(file.url),
        file.retrieved_at,
        file.content,
        members,
        file.last_modified,
    )


# A contract column that reads a fact about the file, not a field of its rows.
FILE_FIELDS = {"file:last_modified": "last_modified"}
TABS = SecDatasetConfig(file_pattern="")


def member_name(names: list[str], member: str, one_table: bool = False) -> str:
    """The archive entry for a contracted member.

    With one_table it is the archive's only file, and a second one is refused.
    Usually the member sits at the top. One 13F file (01jun2025-31aug2025) puts
    every table in a folder, so a single entry with that file name also counts.
    """
    if one_table:
        if len(names) != 1:
            raise ValueError(f"SEC data set holds {len(names)} files, not one")
        return names[0]
    if member in names:
        return member
    found = [name for name in names if name.rsplit("/", 1)[-1] == member]
    if len(found) != 1:
        raise ValueError(f"SEC data set is missing {member}")
    return found[0]


def table_text(raw: bytes, config: SecDatasetConfig) -> str:
    """A member's header and rows, one record a line, as its settings say to read it.

    Refuses a table whose row count is not the one the publisher wrote under it: a
    file cut short, or one with a line broken in two. The raw file stays as sent."""
    text = raw.decode(config.encoding).replace("\0", "")  # NUL bytes pad some tickers
    if config.row_count_line is not None:
        found = list(re.finditer(rf"(?m)^{config.row_count_line}\r?$", text))
        if len(found) != 1:
            raise ValueError("SEC data set does not say how many rows it has")
        said, text = int(found[0][1]), text[: found[0].start()]
        held = len([line for line in text.split("\n") if line.strip()]) - 1
        if held != said:
            raise ValueError(f"SEC data set has {held} rows and says it has {said}")
    if config.text_field is None:
        return text
    mark, (header, *rows) = config.delimiter, text.split("\n")
    fields = header.rstrip("\r").split(mark)
    before = fields.index(config.text_field)
    after = len(fields) - before - 1
    for number, row in enumerate(rows):
        if row.count(mark) > len(fields) - 1:
            parts = row.split(mark)
            kept = " ".join(parts[before : len(parts) - after])
            rows[number] = mark.join([*parts[:before], kept, *parts[-after:]])
    return "\n".join([header, *rows])


def check_archive(
    raw: bytes, required: dict[str, list[str]], config: SecDatasetConfig = TABS
) -> dict[str, int]:
    """Member sizes, after checking each contracted member's header row, that rows
    follow it and, where the publisher says how many, that all of them do."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise ValueError("SEC data set is not a zip file") from None
    with archive:
        sizes = {info.filename: info.file_size for info in archive.infolist()}
        for member, fields in required.items():
            name = member_name(list(sizes), member, config.one_table)
            with archive.open(name) as handle:
                header = handle.readline().decode("utf-8").rstrip("\r\n")
                empty = not handle.readline().strip()
            named = [*header.split(config.delimiter), *FILE_FIELDS]
            missing = [field for field in fields if field not in named]
            if missing:
                raise ValueError(f"{member} lacks contracted fields: {missing}")
            if empty:
                raise ValueError(f"{member} has a header and no rows")
            if config.rewrites:
                table_text(archive.read(name), config)
    return sizes


def save(
    root: Path,
    source: Source,
    period: str,
    url: HttpUrl,
    retrieved_at: datetime,
    raw: bytes,
    members: dict[str, int],
    last_modified: datetime | None = None,
) -> DatasetFile:
    entry = DatasetFile(
        source_url=url,
        retrieved_at=retrieved_at,
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        period=period,
        dataset_version=new_version(retrieved_at),
        members=members,
        last_modified=last_modified,
    )
    publish(root / "raw" / entry.raw_sha256, raw)
    return save_manifest(root, source.id, entry)


def newest_per_period(root: Path, source_id: str) -> list[DatasetFile]:
    """The newest version of each period's file, in period order."""
    return store.newest_per_period(root, source_id, DatasetFile)


_QUARTER_FILE = re.compile(r"([0-9]{4})q([1-4])_")
_RANGE_FILE = re.compile(r"([0-9]{2}[a-z]{3}[0-9]{4})-([0-9]{2}[a-z]{3}[0-9]{4})_")
_HALF_MONTH_FILE = re.compile(r"cnsfails([0-9]{4})([0-9]{2})([ab])[._]")


def covered(name: str) -> tuple[date, date] | None:
    """The first and last day a file covers, from the SEC's own file name."""
    if quarter := _QUARTER_FILE.match(name):
        year, number = int(quarter[1]), int(quarter[2])
        following = date(year + number // 4, number % 4 * 3 + 1, 1)
        return date(year, number * 3 - 2, 1), following - timedelta(days=1)
    if span := _RANGE_FILE.match(name):
        first, last = (datetime.strptime(day, "%d%b%Y").date() for day in span.groups())
        return first, last
    if half := _HALF_MONTH_FILE.match(name):
        first = date(int(half[1]), int(half[2]), 1)
        if half[3] == "a":
            return first, first.replace(day=14)
        following = (first + timedelta(days=31)).replace(day=1)
        return first.replace(day=15), following - timedelta(days=1)
    return None


def _missing(source: Source, root: Path, until: date) -> list[str]:
    """The stretches no file covers between the first held and the last one the SEC
    must have published by `until`."""
    held = sorted(filter(None, map(covered, _periods(root, source.id))))
    gaps = [
        f"{before[1] + timedelta(days=1)} to {after[0] - timedelta(days=1)}"
        for before, after in pairwise(held)
        if after[0] - before[1] > timedelta(days=1)
    ]
    within = timedelta(days=source.source.published_within_days)
    if held and until - held[-1][1] > within:
        gaps.append(f"after {held[-1][1]}")
    return gaps


def _periods(root: Path, source_id: str) -> list[str]:
    return [entry.period for entry in newest_per_period(root, source_id)]


register(
    AdapterType(
        name="sec_dataset",
        config_model=SecDatasetConfig,
        manifest=DatasetFile,
        request=sec_request,
        jobs=_jobs,
        pages=_pages,
        accept=_accept,
        expected=lambda _source: 2,
        missing=_missing,
        listing=_listing,
    )
)
