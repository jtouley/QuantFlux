"""SEC bulk data sets (insider transactions, Form 13F): the adapter type.

The SEC moves these files between directories, so the link is read from the
SEC's own index page each time, never built from a template. Each file is one
period: re-fetching a period adds a newer version of it; builds read the newest.
"""

import hashlib
import io
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from pydantic import Field, HttpUrl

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
    """The index page lists the files; file_pattern picks them out."""

    file_pattern: str


class DatasetFile(RawPayload):
    period: str = Field(pattern=r"^[0-9a-z_-]{1,64}\.zip$")
    dataset_version: str = Field(pattern=VERSION_PATTERN)
    members: dict[str, int]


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
    members = check_archive(file.content, raw_fields_by_member(source.id))
    return save(
        root,
        source,
        scope["period"],
        HttpUrl(file.url),
        file.retrieved_at,
        file.content,
        members,
    )


def member_name(names: list[str], member: str) -> str:
    """The archive entry for a contracted member.

    Usually the member sits at the top. One 13F file (01jun2025-31aug2025) puts
    every table in a folder, so a single entry with that file name also counts.
    """
    if member in names:
        return member
    found = [name for name in names if name.rsplit("/", 1)[-1] == member]
    if len(found) != 1:
        raise ValueError(f"SEC data set is missing {member}")
    return found[0]


def check_archive(raw: bytes, required: dict[str, list[str]]) -> dict[str, int]:
    """Member sizes, after checking each contracted member's header row."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise ValueError("SEC data set is not a zip file") from None
    with archive:
        sizes = {info.filename: info.file_size for info in archive.infolist()}
        for member, fields in required.items():
            name = member_name(list(sizes), member)
            with archive.open(name) as handle:
                header = handle.readline().decode("utf-8").rstrip("\r\n").split("\t")
            missing = [field for field in fields if field not in header]
            if missing:
                raise ValueError(f"{member} lacks contracted fields: {missing}")
    return sizes


def save(
    root: Path,
    source: Source,
    period: str,
    url: HttpUrl,
    retrieved_at: datetime,
    raw: bytes,
    members: dict[str, int],
) -> DatasetFile:
    entry = DatasetFile(
        source_url=url,
        retrieved_at=retrieved_at,
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        period=period,
        dataset_version=new_version(retrieved_at),
        members=members,
    )
    publish(root / "raw" / entry.raw_sha256, raw)
    return save_manifest(root, source.id, entry)


def newest_per_period(root: Path, source_id: str) -> list[DatasetFile]:
    """The newest version of each period's file, in period order."""
    return store.newest_per_period(root, source_id, DatasetFile)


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
        listing=_listing,
    )
)
