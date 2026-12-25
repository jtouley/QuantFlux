"""The source catalog (catalog/*.yaml), with the fields every QuantFlux source declares.

Catalog metadata is independent of lake state. covenant reads the entries and holds the
adapter types; this adds what the licence rules and the research tools ask of a source.
covenant.yaml names Source as its `source_model`.
"""

from functools import cache
from typing import Literal

from covenant.lake import sources
from pydantic import Field, HttpUrl

from quantflux_research.project import project


class Source(sources.Source):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]+$")
    source_url: HttpUrl
    license_url: HttpUrl
    access: Literal["public", "private"]
    max_bytes: int = Field(default=32 * 1024 * 1024, gt=0, le=512 * 1024 * 1024)
    max_seconds: int = Field(default=60, gt=0, le=1800)
    requests_per_second: int = Field(gt=0, le=10)
    # False when the licence bars handing the data itself to an AI model or
    # through an MCP server: tools may then return only derived results.
    raw_to_model: bool = True
    rate_limit_scope: str = Field(min_length=1)
    user_agent_required: bool
    # How often the source is to be loaded again; quantflux-status judges it.
    # weekdays: once each trading session has closed. daily: every day, at any hour.
    refresh: Literal["daily", "weekdays", "twice-monthly", "quarterly"]
    row_grain: str = Field(min_length=1)
    caveats: tuple[str, ...] = Field(min_length=1)


@cache
def _catalog() -> dict[str, Source]:
    held = sources.load_catalog(project())
    return {name: s for name, s in held.items() if isinstance(s, Source)}


def load_catalog() -> dict[str, Source]:
    return dict(_catalog())
