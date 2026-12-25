"""SEC bulk data sets (insiders, Form 13F, fails to deliver): the adapter type.

The SEC moves these files between directories, so the link is read from the
SEC's own index page each time, never built from a template. Each file is one
period: re-fetching a period adds a newer version of it; builds read the newest.
"""

import re
from datetime import date, datetime, timedelta
from itertools import pairwise
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

from covenant.lake.accept import accept_load
from covenant.lake.formats import Format
from covenant.lake.sources import AdapterType, Context, Get, Scope, Source, register
from covenant.lake.store import Load, RawFetch, newest_per_period
from pydantic import Field

from quantflux_research.sec import sec_request

_HREF = re.compile(r'href="([^"]+\.zip)"')


class SecDatasetConfig(Format):
    """The index page lists the files; file_pattern picks them out. Each is a zip of
    tables, tab-separated unless its entry gives a delimiter, whose quotes are plain
    characters."""

    file_pattern: str
    format: Literal["tsv"] = "tsv"
    zip: Literal[True] = True
    # How long after the last day a held file covers the next one may take to appear.
    # By default another whole quarter, and half of one more.
    published_within_days: int = Field(default=137, gt=0, le=366)


def links(source: Source, page: bytes) -> dict[str, str]:
    """File name to URL for every matching file the index page links."""
    files: dict[str, str] = {}
    for href in _HREF.findall(page.decode("utf-8", "replace")):
        url = urljoin(source.endpoint_template, href)
        parts = urlsplit(url)
        name = parts.path.rsplit("/", 1)[-1]
        if not re.fullmatch(source.config.file_pattern, name):
            continue
        if parts.scheme != "https" or parts.hostname != source.host:
            raise ValueError("SEC index links a data set off the catalog host")
        if not parts.path.startswith("/files/") or parts.query or parts.fragment:
            raise ValueError("SEC index links a data set outside /files/")
        if files.setdefault(name, url) != url:
            raise ValueError(f"SEC index links {name} twice with different URLs")
    return files


def _listing(context: Context, get: Get) -> list[str]:
    source = context.source
    return sorted(links(source, get(source.endpoint_template).content))


def _jobs(context: Context, asked: Any) -> list[Scope]:
    if not asked.items:
        raise ValueError(f"{context.source.id} needs file names; --list shows them")
    return [{"period": name} for name in asked.items]


def _pages(context: Context, scope: Scope, get: Get) -> list[RawFetch]:
    """The index page, then the one period's file it links."""
    source = context.source
    index = get(source.endpoint_template)
    found = links(source, index.content)
    if scope["period"] not in found:
        raise ValueError(f"{scope['period']} is not listed on the SEC index page")
    return [index, get(found[scope["period"]])]


def _accept(context: Context, scope: Scope, fetches: list[RawFetch]) -> Load:
    """Check the file holds every contracted table, field and row, then list it."""
    return accept_load(context, scope, fetches[-1:], context.config)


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


def _missing(context: Context, until: date) -> list[str]:
    """The stretches no file covers between the first held and the last one the SEC
    must have published by `until`."""
    held = sorted(
        span
        for entry in newest_per_period(context.lake, context.source.id)
        if (span := covered(entry.period))
    )
    gaps = [
        f"{before[1] + timedelta(days=1)} to {after[0] - timedelta(days=1)}"
        for before, after in pairwise(held)
        if after[0] - before[1] > timedelta(days=1)
    ]
    within = timedelta(days=context.config.published_within_days)
    if held and until - held[-1][1] > within:
        gaps.append(f"after {held[-1][1]}")
    return gaps


register(
    AdapterType(
        name="sec_dataset",
        config_model=SecDatasetConfig,
        request=sec_request,
        jobs=_jobs,
        pages=_pages,
        accept=_accept,
        expected=lambda _source: 2,
        missing=_missing,
        listing=_listing,
    )
)
