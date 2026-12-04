"""Point-in-time SEC fundamentals joined by accession number."""

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from quantflux_research.sec import (
    acceptance_columns,
    filing_acceptances,
    merge_acceptances,
    normalize_cik,
)
from quantflux_research.store import (
    SOURCE_ID,
    SUBMISSIONS_ID,
    Snapshot,
    get_snapshot,
    read_payload,
)

Revision = Literal["first_filed", "latest_as_of"]
MAX_ROWS = 500


class FilingFact(BaseModel):
    accession: str = Field(pattern=r"^[0-9]{10}-[0-9]{2}-[0-9]{6}$", alias="accn")
    period_start: date | None = Field(default=None, alias="start")
    period_end: date = Field(alias="end")
    value: Decimal = Field(alias="val", allow_inf_nan=False)


class Fundamental(BaseModel):
    accession: str
    period_start: date | None
    period_end: date
    value: Decimal
    available_at: AwareDatetime


class FundamentalsResult(BaseModel):
    cik: str
    taxonomy: str
    concept: str
    unit: str
    as_of: AwareDatetime
    revision: Revision
    rows: list[Fundamental]
    excluded_without_acceptance: int
    companyfacts: Snapshot
    submissions: Snapshot
    method: str
    result_id: str | None = None


def query_fundamentals(
    root: Path,
    *,
    cik: str,
    taxonomy: str,
    concept: str,
    unit: str,
    as_of: datetime,
    period_start: date,
    period_end: date,
    revision: Revision,
    companyfacts_version: str | None = None,
    submissions_version: str | None = None,
) -> FundamentalsResult:
    cik = normalize_cik(cik)
    if as_of.utcoffset() is None:
        raise ValueError("as_of requires an explicit timezone")
    if period_start > period_end:
        raise ValueError("period_start must precede or equal period_end")
    if (companyfacts_version is None) != (submissions_version is None):
        raise ValueError("Provide both SEC dataset versions to replay a query")
    companyfacts = get_snapshot(root, SOURCE_ID, cik, companyfacts_version)
    submissions = get_snapshot(root, SUBMISSIONS_ID, cik, submissions_version)
    if companyfacts is None or submissions is None:
        raise ValueError("Refresh both SEC Company Facts and Submissions for this CIK")

    facts = json.loads(read_payload(root, companyfacts), parse_float=Decimal)["facts"]
    items = facts.get(taxonomy, {}).get(concept, {}).get("units", {}).get(unit)
    if not isinstance(items, list):
        raise ValueError("No SEC facts for this taxonomy, concept, and unit")

    accepted = filing_acceptances(json.loads(read_payload(root, submissions)))
    for archive in submissions.archives:
        merge_acceptances(
            accepted, acceptance_columns(json.loads(read_payload(root, archive)))
        )
    eligible: dict[tuple[date | None, date, str], Fundamental] = {}
    missing = 0
    for item in items:
        fact = FilingFact.model_validate(item)
        if not period_start <= fact.period_end <= period_end:
            continue
        available_at = accepted.get(fact.accession)
        if available_at is None:
            missing += 1
            continue
        if available_at > as_of:
            continue
        key = (fact.period_start, fact.period_end, fact.accession)
        row = Fundamental(**fact.model_dump(), available_at=available_at)
        if eligible.setdefault(key, row).value != row.value:
            raise ValueError(
                "Conflicting SEC fact values within an accession and period"
            )

    selected: dict[tuple[date | None, date], Fundamental] = {}
    for row in sorted(
        eligible.values(),
        key=lambda row: (row.available_at, row.accession),
        reverse=revision == "latest_as_of",
    ):
        selected.setdefault((row.period_start, row.period_end), row)
    if len(selected) > MAX_ROWS:
        raise ValueError("Too many fiscal periods. Narrow the period window.")

    return FundamentalsResult(
        cik=cik,
        taxonomy=taxonomy,
        concept=concept,
        unit=unit,
        as_of=as_of,
        revision=revision,
        rows=sorted(
            selected.values(),
            key=lambda row: (row.period_end, row.period_start or date.min),
        ),
        excluded_without_acceptance=missing,
        companyfacts=companyfacts,
        submissions=submissions,
        method="Joined by accession and filtered by SEC acceptance time. "
        "Selected one filing per fiscal period from covered accessions.",
    )
