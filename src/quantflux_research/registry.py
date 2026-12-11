"""Load packaged source declarations. Catalog metadata is independent of lake state."""

from importlib.resources import files
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9-]+$")
    title: str = Field(min_length=1)
    source_url: HttpUrl
    endpoint_template: str
    host: str
    adapter: Literal["https_json", "fred", "sec_dataset", "massive", "alpaca"]
    access: Literal["public", "private"]
    series_id: str | None = Field(default=None, pattern=r"^[A-Z0-9]{1,32}$")
    # sec_dataset: the index page lists the files; file_pattern picks them out.
    file_pattern: str | None = None
    max_bytes: int = Field(default=32 * 1024 * 1024, gt=0, le=512 * 1024 * 1024)
    max_seconds: int = Field(default=60, gt=0, le=1800)
    # Seconds between requests to this host from this lake, on top of
    # requests_per_second, for plans that count requests per minute.
    min_interval_seconds: float = Field(default=0, ge=0, le=120)
    # False when the licence bars handing the data itself to an AI model or
    # through an MCP server: tools may then return only derived results.
    raw_to_model: bool = True
    license_url: HttpUrl
    requests_per_second: int = Field(gt=0)
    rate_limit_scope: str = Field(min_length=1)
    user_agent_required: bool
    refresh: str = Field(min_length=1)
    row_grain: str = Field(min_length=1)
    caveats: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_endpoint(self) -> "Source":
        endpoint = HttpUrl(self.endpoint_template)
        if endpoint.scheme != "https" or endpoint.host != self.host:
            raise ValueError("Endpoint must use HTTPS and match the declared host")
        if endpoint.username or endpoint.password or endpoint.port != 443:
            raise ValueError("Endpoint must use standard HTTPS without credentials")
        if (self.adapter == "fred") != (self.series_id is not None):
            raise ValueError("FRED sources, and only FRED sources, name a series")
        if (self.adapter == "sec_dataset") != (self.file_pattern is not None):
            raise ValueError("SEC data sets, and only they, declare a file pattern")
        return self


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
