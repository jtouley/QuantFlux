"""Contracts changed in a test, loaded as covenant loads the ones on disk."""

import re
import shutil
import tempfile
from functools import cache
from pathlib import Path
from typing import Any

import yaml
from covenant.contracts import Column, Rule, Table, load_tables
from covenant.project import Project

from quantflux_research.project import tables

CHECKOUT = Path(__file__).resolve().parents[1]
CONTRACTS = CHECKOUT / "contracts"


def document(name: str) -> dict[str, Any]:
    """contracts/<name>.odcs.yaml, or the model contract of that name."""
    (path,) = CONTRACTS.rglob(f"{name}.odcs.yaml")
    return yaml.safe_load(path.read_text())


@cache
def _scratch() -> tempfile.TemporaryDirectory[str]:
    """A project with this one's settings, macros and calendar, and no contract yet."""
    scratch = tempfile.TemporaryDirectory(prefix="contracts-")
    root = Path(scratch.name)
    shutil.copy(CHECKOUT / "covenant.yaml", root)
    shutil.copytree(CHECKOUT / "calendars", root / "calendars")
    shutil.copytree(
        CHECKOUT / "transform",
        root / "transform",
        ignore=shutil.ignore_patterns("models", "target", "logs", "dbt_packages"),
    )
    return scratch


def _read_by_covenant(value: Any) -> Any:
    """The document without its words for people, which may name any contract."""
    if isinstance(value, dict):
        return {
            key: _read_by_covenant(inner)
            for key, inner in value.items()
            if key != "description"
        }
    if isinstance(value, list):
        return [_read_by_covenant(inner) for inner in value]
    return value


def _named(doc: dict[str, Any], known: dict[str, str]) -> set[str]:
    """The contracts a document names, by id or by model."""
    words = re.findall(r"\w+", yaml.safe_dump(_read_by_covenant(doc)))
    return {known[word] for word in words if word in known}


def _beneath(changed: dict[str, Any]) -> list[Path]:
    """The files of the contracts the document names, and of those they name. A load
    of a few is far quicker than one of all, and asks of them what it asks on disk."""
    held = tables()
    known = {t.model_name: name for name, t in held.items()} | {n: n for n in held}
    found: set[str] = set()
    ahead = _named(changed, known)
    while ahead:
        name = ahead.pop()
        found.add(name)
        ahead |= _named(document(name), known) - found
    return [held[name].path for name in found]


def table(changed: dict[str, Any]) -> Table:
    """The document's table, once the standard and covenant's own checks accept it.
    Its columns take over what the contracts below say of them, as on disk."""
    name = changed["schema"][0]["name"]
    real = tables().get(name)
    relative = Path(real.relative_path if real else f"contracts/{name}.odcs.yaml")
    root = Path(_scratch().name)
    shutil.rmtree(root / "contracts", ignore_errors=True)
    (root / "contracts" / "models").mkdir(parents=True)
    for path in _beneath(changed):
        shutil.copy(path, root / path.relative_to(CHECKOUT))
    (root / relative).write_text(yaml.safe_dump(changed, sort_keys=False))
    loaded = load_tables(Project.load(root))
    (found,) = [t for t in loaded.values() if t.relative_path == str(relative)]
    return found


def column(changed: dict[str, Any]) -> Column:
    found = Column(changed)
    found.check()
    return found


def rule(changed: dict[str, Any]) -> Rule:
    found = Rule(changed)
    found.check()
    return found
