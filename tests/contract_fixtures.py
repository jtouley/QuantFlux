"""Contracts changed in memory, checked as covenant checks the ones on disk."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from covenant import handed_on
from covenant.contracts import Column, Rule, Table, tables_in
from covenant.standards import conform

from quantflux_research.project import project

CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"


def document(name: str) -> dict[str, Any]:
    """contracts/<name>.odcs.yaml, or the model contract of that name."""
    (path,) = CONTRACTS.rglob(f"{name}.odcs.yaml")
    return yaml.safe_load(path.read_text())


def table(changed: dict[str, Any]) -> Table:
    """The document's table, once the standard and covenant's own checks accept it.
    Its columns take over what the contracts below say of them, as on disk."""
    name = changed["schema"][0]["name"]
    folder = (
        CONTRACTS / "models"
        if (CONTRACTS / "models" / f"{name}.odcs.yaml").exists()
        else CONTRACTS
    )
    path = folder / f"{name}.odcs.yaml"
    conform("odcs", changed, path.name)
    paths = project().contract_paths()
    documents = {str(p): yaml.safe_load(p.read_text()) for p in paths}
    prefix = project().config.raw.prefix
    held = handed_on.full(documents | {str(path): changed}, prefix)
    if faults := held.faults.get(str(path)):
        raise ValueError("; ".join(faults))
    (found,) = tables_in(held.documents[str(path)], path, project())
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
