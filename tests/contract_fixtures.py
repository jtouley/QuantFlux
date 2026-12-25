"""Contracts changed in memory, checked as covenant checks the ones on disk."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from covenant.contracts import Column, Rule, Table, tables_in
from covenant.standards import conform

from quantflux_research.project import project

CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"


def document(name: str) -> dict[str, Any]:
    """contracts/<name>.odcs.yaml, or the model contract of that name."""
    (path,) = CONTRACTS.rglob(f"{name}.odcs.yaml")
    return yaml.safe_load(path.read_text())


def table(changed: dict[str, Any]) -> Table:
    """The document's table, once the standard and covenant's own checks accept it."""
    name = changed["schema"][0]["name"]
    folder = (
        CONTRACTS / "models"
        if (CONTRACTS / "models" / f"{name}.odcs.yaml").exists()
        else CONTRACTS
    )
    conform("odcs", changed, f"{name}.odcs.yaml")
    (found,) = tables_in(changed, folder / f"{name}.odcs.yaml", project())
    found.check()
    return found


def column(changed: dict[str, Any]) -> Column:
    found = Column(changed)
    found.check()
    return found


def rule(changed: dict[str, Any]) -> Rule:
    found = Rule(changed)
    found.check()
    return found


def edited(name: str, change: Callable[[dict[str, Any]], object]) -> Table:
    changed = document(name)
    change(changed)
    return table(changed)
