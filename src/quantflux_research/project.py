"""This repository as a covenant project: its contracts, catalog and lake.

covenant (jtouley/covenant) does the ingestion, generation, checks and builds that
several repositories share; covenant.yaml says how this one uses it. The modules here
hold what only QuantFlux needs.
"""

import os
from collections.abc import Mapping
from functools import cache
from pathlib import Path

from covenant import contracts
from covenant.contracts import Tables
from covenant.lake import sources
from covenant.lake.sources import Context, Source
from covenant.project import Project


@cache
def project() -> Project:
    """The checkout this code runs in, else the copies packaged with the wheel."""
    return Project.of_package("quantflux_research", "quantflux-research")


@cache
def tables() -> Tables:
    """Every contract's table by name, raw ones first."""
    return contracts.load_tables(project())


def lake_root() -> Path:
    """$QUANTFLUX_LAKE, a full path, else lake/ in a checkout's root. Anywhere
    else there is no default: a lake would start wherever the command was run,
    and private vendor files land outside .gitignore's reach."""
    set_to = os.environ.get("QUANTFLUX_LAKE")
    if set_to:
        path = Path(set_to).expanduser()
        if not path.is_absolute():
            raise ValueError("QUANTFLUX_LAKE must be a full path")
        return path.resolve()
    here = Path.cwd()
    if not ((here / "catalog").is_dir() and (here / "contracts").is_dir()):
        raise ValueError(
            "Set QUANTFLUX_LAKE to the lake's full path, or run this from the root "
            "of the QuantFlux checkout"
        )
    return here / "lake"


def context(source: Source, lake: Path, env: Mapping[str, str] = os.environ) -> Context:
    """What covenant hands the source's adapter type."""
    given = sources.context(project(), source, tables(), lake)
    return Context(given.lake, given.source, given.tables, given.ingest, env)
