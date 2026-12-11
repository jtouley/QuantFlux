"""Fetch SEC bulk data sets (insider transactions, Form 13F) into the raw lake.

The SEC moves these files between directories, so the link is read from the
SEC's own index page each time, never built from a template. Each file is one
period: re-fetching a period adds a newer version of it; builds read the newest.
"""

import argparse
import hashlib
import io
import os
import re
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx
from pydantic import Field, HttpUrl

from quantflux_research.registry import Source, load_catalog
from quantflux_research.sec import _fetch, check_user_agent
from quantflux_research.store import (
    VERSION_PATTERN,
    RawPayload,
    lake_root,
    publish,
)

_HREF = re.compile(r'href="([^"]+\.zip)"')


class DatasetFile(RawPayload):
    period: str = Field(pattern=r"^[0-9a-z_-]{1,64}\.zip$")
    dataset_version: str = Field(pattern=VERSION_PATTERN)
    members: dict[str, int]


def listed_files(
    root: Path, source: Source, user_agent: str, client: httpx.Client
) -> dict[str, HttpUrl]:
    """File name to URL for every matching file the index page links."""
    if source.adapter != "sec_dataset" or source.file_pattern is None:
        raise ValueError("Not an SEC data set source")
    index = HttpUrl(source.endpoint_template)
    page, _ = _fetch(root, source, index, user_agent, client)
    files: dict[str, HttpUrl] = {}
    for href in _HREF.findall(page.decode("utf-8", "replace")):
        url = urljoin(str(index), href)
        parts = urlsplit(url)
        name = parts.path.rsplit("/", 1)[-1]
        if not re.fullmatch(source.file_pattern, name):
            continue
        if parts.scheme != "https" or parts.hostname != source.host:
            raise ValueError("SEC index links a data set off the catalog host")
        if not parts.path.startswith("/files/") or parts.query or parts.fragment:
            raise ValueError("SEC index links a data set outside /files/")
        if files.setdefault(name, HttpUrl(url)) != HttpUrl(url):
            raise ValueError(f"SEC index links {name} twice with different URLs")
    return files


def ingest(
    root: Path,
    source: Source,
    period: str,
    user_agent: str,
    client: httpx.Client,
    required_members: dict[str, list[str]],
) -> DatasetFile:
    """Fetch one period's file and check it holds every contracted table and field."""
    check_user_agent(user_agent)
    links = listed_files(root, source, user_agent, client)
    if period not in links:
        raise ValueError(f"{period} is not listed on the SEC index page")
    raw, retrieved_at = _fetch(root, source, links[period], user_agent, client)
    members = check_archive(raw, required_members)
    return save(root, source, period, links[period], retrieved_at, raw, members)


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
    version = f"{retrieved_at:%Y%m%d%H%M%S%f}-{uuid4().hex}"
    entry = DatasetFile(
        source_url=url,
        retrieved_at=retrieved_at,
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        period=period,
        dataset_version=version,
        members=members,
    )
    publish(root / "raw" / entry.raw_sha256, raw)
    publish(
        root / "manifests" / source.id / f"{version}.json",
        entry.model_dump_json().encode(),
    )
    return entry


def newest_per_period(root: Path, source_id: str) -> list[DatasetFile]:
    """The newest version of each period's file, in period order."""
    newest: dict[str, DatasetFile] = {}
    for path in sorted((root / "manifests" / source_id).glob("*.json")):
        entry = DatasetFile.model_validate_json(path.read_bytes())
        if entry.dataset_version != path.stem:
            raise ValueError("Manifest version does not match its filename")
        newest[entry.period] = entry
    return [newest[period] for period in sorted(newest)]


def file_by_version(root: Path, source_id: str, dataset_version: str) -> DatasetFile:
    if not re.fullmatch(VERSION_PATTERN, dataset_version):
        raise ValueError("Not a dataset version")
    path = root / "manifests" / source_id / f"{dataset_version}.json"
    entry = DatasetFile.model_validate_json(path.read_bytes())
    if entry.dataset_version != dataset_version:
        raise ValueError("Manifest version does not match its filename")
    return entry


def main() -> None:
    from quantflux_research.contracts import raw_fields_by_member

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=("sec-insider-transactions", "sec-form13f"))
    parser.add_argument(
        "periods",
        nargs="*",
        help="File names such as 2026q3_form345.zip. Omit to list what is available.",
    )
    args = parser.parse_args()
    source = load_catalog()[args.source]
    agent = os.environ.get("QUANTFLUX_SEC_USER_AGENT", "")
    try:
        with httpx.Client(timeout=60) as client:
            if not args.periods:
                check_user_agent(agent)
                for name in sorted(listed_files(lake_root(), source, agent, client)):
                    print(name)
                return
            required = raw_fields_by_member(args.source)
            for period in args.periods:
                entry = ingest(lake_root(), source, period, agent, client, required)
                print(entry.model_dump_json())
    except (httpx.HTTPError, OSError, ValueError) as exc:
        parser.exit(1, f"SEC data set refresh failed: {exc}\n")
