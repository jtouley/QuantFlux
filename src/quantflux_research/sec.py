"""Fetch SEC Company Facts or Submissions into the local raw lake."""

import argparse
import fcntl
import json
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
from pydantic import HttpUrl

from quantflux_research.registry import Source, load_catalog
from quantflux_research.store import (
    SOURCE_ID,
    SUBMISSIONS_ID,
    RawPayload,
    Snapshot,
    lake_root,
    save_archive,
    save_snapshot,
)

_CONTACT = re.compile(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b")


def normalize_cik(cik: str) -> str:
    if not re.fullmatch(r"[0-9]{1,10}", cik) or int(cik) == 0:
        raise ValueError("CIK must be a positive number of at most 10 ASCII digits")
    return cik.zfill(10)


def check_user_agent(user_agent: str) -> None:
    if (
        not user_agent.isascii()
        or not user_agent.isprintable()
        or _CONTACT.search(user_agent) is None
    ):
        raise ValueError("Set QUANTFLUX_SEC_USER_AGENT with a name and contact email")


def ingest(
    root: Path, source: Source, cik: str, user_agent: str, client: httpx.Client
) -> Snapshot:
    cik = normalize_cik(cik)
    if source.id not in (SOURCE_ID, SUBMISSIONS_ID):
        raise ValueError("Unsupported SEC dataset")
    check_user_agent(user_agent)

    url = HttpUrl(source.endpoint_template.format(cik=cik))
    if url.scheme != "https" or url.host != source.host:
        raise ValueError("SEC endpoint does not match the catalog host")
    raw, retrieved_at = _fetch(root, source, url, user_agent, client)
    archives: list[RawPayload] = []
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("Expected an SEC JSON object")
    if source.id == SOURCE_ID:
        if type(payload.get("cik")) is not int or payload["cik"] != int(cik):
            raise ValueError("SEC Company Facts response has the wrong CIK")
        if not isinstance(payload.get("facts"), dict):
            raise ValueError("SEC Company Facts response is missing facts")
    else:
        reported_cik = payload.get("cik")
        if not isinstance(reported_cik, str) or normalize_cik(reported_cik) != cik:
            raise ValueError("SEC Submissions response has the wrong CIK")
        accepted = filing_acceptances(payload)
        entries = payload["filings"].get("files", [])
        if not isinstance(entries, list):
            raise ValueError("Invalid SEC Submissions archive index")
        filenames = []
        for entry in entries:
            name = entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not re.fullmatch(
                rf"CIK{cik}-submissions-[0-9]+\.json", name
            ):
                raise ValueError("Invalid SEC Submissions archive filename")
            if name in filenames:
                raise ValueError("Duplicate SEC Submissions archive filename")
            filenames.append(name)
        for filename in filenames:
            archive_url = HttpUrl(f"https://{source.host}/submissions/{filename}")
            archive_raw, archive_time = _fetch(
                root, source, archive_url, user_agent, client
            )
            merge_acceptances(accepted, acceptance_columns(json.loads(archive_raw)))
            archives.append(save_archive(root, archive_url, archive_time, archive_raw))

    return save_snapshot(
        root, cik, url, retrieved_at, raw, source_id=source.id, archives=tuple(archives)
    )


def _fetch(
    root: Path, source: Source, url: HttpUrl, user_agent: str, client: httpx.Client
) -> tuple[bytes, datetime]:
    headers = {"User-Agent": user_agent, "Accept-Encoding": "identity"}

    root.mkdir(parents=True, exist_ok=True)
    with (root / ".sec-fetch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = time.monotonic()
        try:
            with client.stream(
                "GET", str(url), headers=headers, follow_redirects=False
            ) as res:
                res.raise_for_status()
                if (
                    res.headers.get("Content-Encoding", "identity").lower()
                    != "identity"
                ):
                    raise ValueError("SEC returned an unexpected content encoding")
                raw = bytearray()
                for chunk in res.iter_raw():
                    raw.extend(chunk)
                    if len(raw) > source.max_bytes:
                        raise ValueError("SEC response exceeded the size limit")
                    if time.monotonic() - started > source.max_seconds:
                        raise ValueError("SEC response exceeded the download deadline")
                retrieved_at = datetime.now(UTC)
        finally:
            # Cap all local workers sharing this lake, including failed requests.
            time.sleep(
                max(
                    0.0,
                    1 / min(10, source.requests_per_second)
                    - (time.monotonic() - started),
                )
            )

    return bytes(raw), retrieved_at


def filing_acceptances(payload: dict) -> dict[str, datetime]:
    filings = payload.get("filings")
    recent = filings.get("recent") if isinstance(filings, dict) else None
    if not isinstance(recent, dict):
        raise ValueError("SEC Submissions response is missing recent filings")
    return acceptance_columns(recent)


def acceptance_columns(recent: dict) -> dict[str, datetime]:
    if not isinstance(recent, dict):
        raise ValueError("Invalid SEC filing columns")
    accessions = recent.get("accessionNumber")
    timestamps = recent.get("acceptanceDateTime")
    if not isinstance(accessions, list) or not isinstance(timestamps, list):
        raise ValueError("SEC filing accession and timestamp columns are required")
    if len(accessions) != len(timestamps):
        raise ValueError(
            "SEC filing accession and timestamp columns have different lengths"
        )

    accepted = {}
    for accession, timestamp in zip(accessions, timestamps, strict=True):
        if not isinstance(accession, str) or not isinstance(timestamp, str):
            raise ValueError("Invalid SEC filing accession or acceptance timestamp")
        if not timestamp:
            continue
        available_at = datetime.fromisoformat(timestamp)
        if available_at.utcoffset() is None:
            raise ValueError("SEC acceptance timestamp requires a timezone")
        available_at = available_at.astimezone(UTC)
        if accepted.setdefault(accession, available_at) != available_at:
            raise ValueError("Conflicting acceptance timestamps for an accession")
    return accepted


def merge_acceptances(
    target: dict[str, datetime], incoming: dict[str, datetime]
) -> None:
    for accession, available_at in incoming.items():
        if target.setdefault(accession, available_at) != available_at:
            raise ValueError("Conflicting acceptance timestamps for an accession")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cik", help="SEC Central Index Key")
    parser.add_argument(
        "--dataset", choices=("companyfacts", "submissions"), default="companyfacts"
    )
    args = parser.parse_args()
    source_id = SOURCE_ID if args.dataset == "companyfacts" else SUBMISSIONS_ID

    try:
        with httpx.Client(timeout=20) as client:
            snapshot = ingest(
                lake_root(),
                load_catalog()[source_id],
                args.cik,
                os.environ.get("QUANTFLUX_SEC_USER_AGENT", ""),
                client,
            )
    except (httpx.HTTPError, OSError, ValueError) as exc:
        parser.exit(1, f"SEC refresh failed: {exc}\n")
    print(snapshot.model_dump_json())
