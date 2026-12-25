"""Conformance to the official Open Data Contract and Open Data Product schemas.

standards/ holds the JSON schemas Bitol publishes (Apache 2.0), unchanged:
ODCS v3.2.0 for contracts/ and ODPS v1.0.0 for products/. Every contract and
product must validate against them before QuantFlux's own, stricter checks
(contracts.py, products.py) read it, so the files stay readable by any ODCS or
ODPS tool.

Each schema is refused unless its SHA-256 is the one below; nothing is fetched
at run time. The hash check and the choice of which schema errors to report
come from health-data-registry's odcs_schema.py. To move to a new version,
change the file, its name and its hash together.
"""

import hashlib
import json
from functools import cache
from pathlib import Path
from typing import Any, Literal

SCHEMAS = {
    "odcs": "odcs-json-schema-v3.2.0.json",
    "odps": "odps-json-schema-v1.0.0.json",
}
SHA256 = {
    "odcs": "edb41f33ec46e84780e99872ab2bd67f074959d2bf3e9c9fc54e61f8982b0d93",
    "odps": "1724c7a1bba8cbf5da971f2b16a354a5daa79b888b4ef4aeeefd8d3cd7a6d34f",
}


def checkout_or_packaged(name: str) -> Path:
    """<name>/ in a checkout, else the copy packaged with the wheel."""
    from importlib.resources import files

    checkout = Path(__file__).resolve().parents[2] / name
    if checkout.is_dir():
        return checkout
    return Path(str(files("quantflux_research").joinpath(name)))


def load_schema(kind: Literal["odcs", "odps"], path: Path) -> dict[str, Any]:
    data = path.read_bytes() if path.is_file() else b""
    if (digest := hashlib.sha256(data).hexdigest()) != SHA256[kind]:
        raise ValueError(
            f"{path.name} is missing or is not the text Bitol published "
            f"(sha256 {digest}, expected {SHA256[kind]})"
        )
    return json.loads(data)


@cache
def _validator(kind: Literal["odcs", "odps"]) -> Any:
    from jsonschema import Draft201909Validator

    path = checkout_or_packaged("standards") / SCHEMAS[kind]
    return Draft201909Validator(load_schema(kind, path))


def _problems(kind: Literal["odcs", "odps"], document: Any) -> list[str]:
    """Each place the document breaks the schema, and what is wrong there."""
    from jsonschema.exceptions import best_match

    # YAML dates and the like are compared as JSON would carry them.
    as_json = json.loads(json.dumps(document, default=str))
    errors = list(_validator(kind).iter_errors(as_json))
    # One wrong value also makes the schema call its neighbours "unevaluated",
    # though they are fine: said only where nothing else is wrong there.
    real = [
        list(e.absolute_path) for e in errors if e.validator != "unevaluatedProperties"
    ]
    found = set()
    for error in errors:
        at = list(error.absolute_path)
        if error.validator == "unevaluatedProperties" and any(
            place[: len(at)] == at for place in real
        ):
            continue
        # The closest branch of an anyOf says what to change; the anyOf does not.
        inner = (best_match(error.context) if error.context else None) or error
        place = "/".join(map(str, inner.absolute_path)) or "(top)"
        found.add(f"{place}: {inner.message[:300]}")
    return sorted(found)


def conform(kind: Literal["odcs", "odps"], document: Any, where: str) -> None:
    """Raise ValueError naming each place the document breaks the official schema."""
    if problems := _problems(kind, document):
        raise ValueError(
            f"{where} does not conform to {SCHEMAS[kind]}: " + "; ".join(problems[:5])
        )
