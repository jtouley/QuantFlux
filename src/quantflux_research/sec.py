"""SEC Company Facts and Submissions, one document per CIK: the adapter type."""

import json
import re
from datetime import UTC, datetime
from typing import Any, Literal

from covenant.lake.sources import AdapterType, Context, Get, Request, Scope, register
from covenant.lake.store import RawFetch, RawPayload, new_version, save_manifest
from covenant.project import Strict
from pydantic import HttpUrl

from quantflux_research.store import Snapshot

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


class HttpsJsonConfig(Strict):
    """Which SEC document per CIK. Submissions also lists older archives."""

    document: Literal["companyfacts", "submissions"]


def sec_request(context: Context) -> Request:
    user_agent = context.env.get("QUANTFLUX_SEC_USER_AGENT", "")
    check_user_agent(user_agent)
    return Request(headers={"User-Agent": user_agent, "Accept-Encoding": "identity"})


def _jobs(context: Context, asked: Any) -> list[Scope]:
    if not asked.items:
        raise ValueError(f"{context.source.id} needs one or more CIKs")
    return [{"cik": normalize_cik(cik)} for cik in asked.items]


def _object(raw: bytes) -> dict:
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("Expected an SEC JSON object")
    return payload


def _archive_names(payload: dict, cik: str) -> list[str]:
    filings = payload.get("filings")
    entries = filings.get("files", []) if isinstance(filings, dict) else []
    if not isinstance(entries, list):
        raise ValueError("Invalid SEC Submissions archive index")
    filenames: list[str] = []
    for entry in entries:
        name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not re.fullmatch(
            rf"CIK{cik}-submissions-[0-9]+\.json", name
        ):
            raise ValueError("Invalid SEC Submissions archive filename")
        if name in filenames:
            raise ValueError("Duplicate SEC Submissions archive filename")
        filenames.append(name)
    return filenames


def _pages(context: Context, scope: Scope, get: Get) -> list[RawFetch]:
    """The document, then each older archive a Submissions document lists."""
    cik = normalize_cik(scope["cik"])
    source = context.source
    fetches = [get(source.endpoint_template.format(cik=cik))]
    if context.config.document == "submissions":
        for name in _archive_names(_object(fetches[0].content), cik):
            fetches.append(get(f"https://{source.host}/submissions/{name}"))
    return fetches


def _accept(context: Context, scope: Scope, fetches: list[RawFetch]) -> Snapshot:
    cik = normalize_cik(scope["cik"])
    main, older = fetches[0], fetches[1:]
    payload = _object(main.content)
    if context.config.document == "companyfacts":
        if type(payload.get("cik")) is not int or payload["cik"] != int(cik):
            raise ValueError("SEC Company Facts response has the wrong CIK")
        if not isinstance(payload.get("facts"), dict):
            raise ValueError("SEC Company Facts response is missing facts")
    else:
        reported_cik = payload.get("cik")
        if not isinstance(reported_cik, str) or normalize_cik(reported_cik) != cik:
            raise ValueError("SEC Submissions response has the wrong CIK")
        accepted = filing_acceptances(payload)
        if len(older) != len(_archive_names(payload, cik)):
            raise ValueError("SEC Submissions archives are not all saved")
        for archive in older:
            merge_acceptances(accepted, acceptance_columns(json.loads(archive.content)))
    archives = tuple(
        RawPayload(
            source_url=HttpUrl(f.url), retrieved_at=f.retrieved_at, raw_sha256=f.sha256
        )
        for f in older
    )
    if main.retrieved_at.utcoffset() is None:
        raise ValueError("Retrieval timestamp requires a timezone")
    snapshot = Snapshot(
        cik=cik,
        source_url=HttpUrl(main.url),
        retrieved_at=main.retrieved_at.astimezone(UTC),
        raw_sha256=main.sha256,
        dataset_version=new_version(main.retrieved_at),
        archives=archives,
    )
    return save_manifest(context.lake, context.source.id, snapshot)


register(
    AdapterType(
        name="https_json",
        config_model=HttpsJsonConfig,
        manifest=Snapshot,
        request=sec_request,
        jobs=_jobs,
        pages=_pages,
        accept=_accept,
        expected=lambda source: 1 if source.config.document == "companyfacts" else None,
    )
)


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

    accepted: dict[str, datetime] = {}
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
