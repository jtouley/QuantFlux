"""Conformance to the official Open Data Contract and Open Data Product schemas.

standards/ holds the JSON schemas Bitol publishes (Apache 2.0), unchanged:
ODCS v3.1.0 for contracts/ and ODPS v1.0.0 for products/. Every contract and
product must validate against them before QuantFlux's own, stricter checks
(contracts.py, products.py) read it, so the files stay readable by any ODCS or
ODPS tool.
"""

import json
from functools import cache
from pathlib import Path
from typing import Any, Literal

SCHEMAS = {
    "odcs": "odcs-json-schema-v3.1.0.json",
    "odps": "odps-json-schema-v1.0.0.json",
}


def checkout_or_packaged(name: str) -> Path:
    """<name>/ in a checkout, else the copy packaged with the wheel."""
    from importlib.resources import files

    checkout = Path(__file__).resolve().parents[2] / name
    if checkout.is_dir():
        return checkout
    return Path(str(files("quantflux_research").joinpath(name)))


@cache
def _validator(kind: Literal["odcs", "odps"]) -> Any:
    from jsonschema import Draft201909Validator

    path = checkout_or_packaged("standards") / SCHEMAS[kind]
    schema = json.loads(path.read_text())
    Draft201909Validator.check_schema(schema)
    return Draft201909Validator(schema)


def conform(kind: Literal["odcs", "odps"], document: Any, where: str) -> None:
    """Raise ValueError naming each place the document breaks the official schema."""
    # YAML dates and the like are compared as JSON would carry them.
    as_json = json.loads(json.dumps(document, default=str))
    errors = sorted(
        _validator(kind).iter_errors(as_json), key=lambda e: list(e.absolute_path)
    )
    if errors:
        lines = [
            f"{'/'.join(map(str, e.absolute_path)) or '(top)'}: {e.message[:200]}"
            for e in errors[:5]
        ]
        raise ValueError(
            f"{where} does not conform to {SCHEMAS[kind]}: " + "; ".join(lines)
        )
