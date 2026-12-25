"""Looks at the data taken outside this package's tools (`quantflux-looks`).

A test run in a script or a notebook spends the days it read as surely as one run
here. This records such a batch append-only under eval/outside/, with how many rules
were tried and on which features. The evaluator and the backtester count them with
their own on overlapping dates, and a sealed window that a batch has read is refused
to a strategy on the same feature. It holds what was tried, never what came out.
"""

import argparse
import hashlib
import sys
from datetime import date
from pathlib import Path

from covenant.lake.store import publish
from pydantic import BaseModel, ConfigDict, Field, model_validator

from quantflux_research.project import lake_root


class OutsideLooks(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    description: str = Field(min_length=20)
    tests: int = Field(gt=0)
    features: tuple[str, ...] = Field(min_length=1)
    start: date
    end: date
    # Who ran them and where the word for it comes from.
    source: str = Field(min_length=1)

    @model_validator(mode="after")
    def ordered(self) -> "OutsideLooks":
        if self.end < self.start:
            raise ValueError("The looks end before they start")
        return self


def record(lake: Path, looks: OutsideLooks) -> Path:
    body = looks.model_dump_json().encode()
    path = lake / "eval" / "outside" / f"{hashlib.sha256(body).hexdigest()}.json"
    publish(path, body)
    return path


def overlapping(lake: Path, start: date, end: date) -> list[OutsideLooks]:
    """The recorded batches that read any day from `start` to `end`."""
    paths = sorted((lake / "eval" / "outside").glob("*.json"))
    batches = [OutsideLooks.model_validate_json(p.read_bytes()) for p in paths]
    return [b for b in batches if b.start <= end and b.end >= start]


def counted(lake: Path, start: date, end: date) -> int:
    return sum(batch.tests for batch in overlapping(lake, start, end))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--description", required=True, help="what was tried")
    parser.add_argument("--tests", required=True, type=int, help="how many rules")
    parser.add_argument("--features", required=True, nargs="+")
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--source", required=True, help="who ran them")
    args = parser.parse_args()
    try:
        path = record(lake_root(), OutsideLooks.model_validate(vars(args)))
    except (OSError, ValueError) as exc:
        sys.exit(f"Not recorded: {exc}")
    print(f"Recorded {args.tests} looks in {path.name}")
