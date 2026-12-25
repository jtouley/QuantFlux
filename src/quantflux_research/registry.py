"""Load packaged source declarations, and the adapter types that read them.

Catalog metadata is independent of lake state. Every source is read by one
registered adapter type; what differs between two sources of a type is their
catalog entry, whose `source:` block holds the type's own settings.

The registration is ported from health-data-registry's adapters/__init__.py.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from importlib import import_module
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SerializeAsAny,
    WithJsonSchema,
    model_validator,
)

from quantflux_research.store import RawFetch, RawPayload

# The modules that register an adapter type when imported.
ADAPTER_MODULES = ("sec", "sec_datasets", "fred", "vendor_json", "csv_file")

Scope = dict[str, str]  # what one load asks for: a period, a CIK, a symbol
Get = Callable[[str], RawFetch]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Request(Strict):
    """What every request of a source carries besides its URL.

    `secret` holds query parameters added to the request only, never recorded.
    """

    headers: dict[str, str]
    secret: dict[str, str] = {}


@dataclass(frozen=True)
class AdapterType:
    """One adapter type: its config, and how a load is fetched then accepted."""

    name: str
    config_model: type[Strict]
    # What an accepted load writes under manifests/<source>/.
    manifest: type[RawPayload]
    # Headers and keys, from the environment. Refuses a missing required one.
    request: Callable[["Source", Mapping[str, str]], Request]
    # The loads a run is asked for (ingest.Asked), as scopes, given the lake.
    jobs: Callable[["Source", Path, Any], list[Scope]]
    # Fetch every response of one load. Reads a page only to find the next.
    pages: Callable[["Source", Scope, Get], list[RawFetch]]
    # Check one load's saved responses, then write its manifest.
    accept: Callable[[Path, "Source", Scope, list[RawFetch]], RawPayload]
    # How many responses one load is, where that is known before the first.
    expected: Callable[["Source"], int | None] = lambda _source: None
    # The periods up to a day that the lake should hold and does not, where the
    # type can tell; a source's age says the rest (status.py).
    missing: Callable[["Source", Path, date], list[str]] = lambda *_: []
    # File names the publisher's index lists (--list), where the type has one.
    listing: Callable[["Source", Get], list[str]] | None = None


TYPES: dict[str, AdapterType] = {}


def register(kind: AdapterType) -> AdapterType:
    if kind.name in TYPES:
        raise ValueError(f"adapter type {kind.name} is registered twice")
    TYPES[kind.name] = kind
    return kind


def _types() -> dict[str, AdapterType]:
    for module in ADAPTER_MODULES:
        import_module(f"quantflux_research.{module}")
    return TYPES


class Terms(Strict):
    """What the publisher's own terms let us do, as read on a day (hard rule 7)."""

    read_on: date
    # Whether we may keep a copy at all. Without that nothing is fetched, backed up or
    # read, and only a new review of the terms changes it.
    may_store: bool
    # Each page read, and the sentence the answer rests on.
    basis: tuple[str, ...] = Field(min_length=1)


class Source(Strict):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]+$")
    title: str = Field(min_length=1)
    source_url: HttpUrl
    endpoint_template: str
    host: str
    adapter: str
    # The adapter type's own settings, checked by its config model.
    source: Annotated[SerializeAsAny[Strict], WithJsonSchema({"type": "object"})]
    access: Literal["public", "private"]
    max_bytes: int = Field(default=32 * 1024 * 1024, gt=0, le=512 * 1024 * 1024)
    max_seconds: int = Field(default=60, gt=0, le=1800)
    # Seconds between requests to this host from this lake, on top of
    # requests_per_second, for plans that count requests per minute.
    min_interval_seconds: float = Field(default=0, ge=0, le=120)
    # False when the licence bars handing the data itself to an AI model or
    # through an MCP server: tools may then return only derived results.
    raw_to_model: bool = True
    license_url: HttpUrl
    # Absent where nobody has recorded a reading; the caveats then say what is known.
    terms: Terms | None = None
    requests_per_second: int = Field(gt=0)
    rate_limit_scope: str = Field(min_length=1)
    user_agent_required: bool
    # How often the source is to be loaded again; quantflux-status judges it.
    # weekdays: once each trading session has closed. daily: every day, at any hour.
    refresh: Literal["daily", "weekdays", "twice-monthly", "quarterly"]
    row_grain: str = Field(min_length=1)
    caveats: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def read_source_block(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        kind = _types().get(str(data.get("adapter")))
        if kind is None:
            raise ValueError(f"No adapter type is named {data.get('adapter')!r}")
        block = data.get("source") or {}
        if not isinstance(block, kind.config_model):
            block = kind.config_model.model_validate(block)
        return {**data, "source": block}

    @model_validator(mode="after")
    def validate_endpoint(self) -> "Source":
        endpoint = HttpUrl(self.endpoint_template)
        if endpoint.scheme != "https" or endpoint.host != self.host:
            raise ValueError("Endpoint must use HTTPS and match the declared host")
        if endpoint.username or endpoint.password or endpoint.port != 443:
            raise ValueError("Endpoint must use standard HTTPS without credentials")
        return self


def barred(source: Source) -> str | None:
    """Why no copy of the source may be kept, or None."""
    if source.terms is None or source.terms.may_store:
        return None
    return (
        f"{source.id}: its publisher's terms, read {source.terms.read_on}, do not "
        "allow a stored copy; see terms in its catalog entry"
    )


def refuse_barred(sources: Iterable[Source]) -> None:
    refused = [why for source in sources if (why := barred(source))]
    if refused:
        raise ValueError("; ".join(refused))


def adapter_type(source: Source) -> AdapterType:
    return _types()[source.adapter]


def load_catalog() -> dict[str, Source]:
    catalog = files("quantflux_research").joinpath("catalog")
    sources: dict[str, Source] = {}
    for entry in sorted(catalog.iterdir(), key=lambda entry: entry.name):
        if not entry.name.endswith(".yaml"):
            continue
        source = Source.model_validate(
            yaml.safe_load(entry.read_text(encoding="utf-8"))
        )
        if entry.name != f"{source.id}.yaml":
            raise ValueError(f"Catalog filename does not match source ID: {entry.name}")
        sources[source.id] = source
    if not sources:
        raise ValueError("Source catalog is empty")
    return sources
