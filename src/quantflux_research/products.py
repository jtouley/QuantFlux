"""Data products (ODPS v1.0.0) over the contracts (ODCS v3.1.0).

products/<id>.odps.yaml groups contracts into a data product: its input ports
name the contracts it reads, its output ports the marts it serves. Each file
must validate against the official ODPS schema (standards.py), and then:

- every port's contractId names a contract, and its version is that contract's
  version, so a contract change shows up as a product change;
- an output contract names this product in its ODCS dataProduct, and every
  contract that names a product is one of its outputs;
- each output is built only from the product's inputs (following each model's
  source and from columns until an input is reached), and every input is used.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from quantflux_research.contracts import Contract
from quantflux_research.standards import checkout_or_packaged, conform


@dataclass(frozen=True)
class Product:
    id: str
    version: str
    inputs: dict[str, str]
    outputs: dict[str, str]
    document: dict[str, Any]


def _parents(contract: Contract) -> list[str]:
    if contract.kind_ == "raw":
        return []
    names = [contract.custom("source")]
    names += [
        str(p.custom("from")).split(".", 1)[0]
        for p in contract.table.properties
        if p.custom("from")
    ]
    return names


def _lineage(output: Contract, inputs: set[str], by_model: dict[str, Contract]):
    """The inputs an output reads, or ValueError naming a source outside them."""
    reached: set[str] = set()
    pending = [output]
    seen: set[str] = set()
    while pending:
        contract = pending.pop()
        if contract.id in seen:
            continue
        seen.add(contract.id)
        if contract.id in inputs and contract is not output:
            reached.add(contract.id)
            continue
        if contract.kind_ == "raw":
            raise ValueError(f"{output.id} reads {contract.id}, which is not an input")
        pending += [by_model[name] for name in _parents(contract)]
    return reached


def load_products(
    contracts: dict[str, Contract], directory: Path | None = None
) -> dict[str, Product]:
    root = directory or checkout_or_packaged("products")
    by_model = {c.model_name: c for c in contracts.values()}
    found: dict[str, Product] = {}
    for path in sorted(root.glob("*.odps.yaml")):
        document = yaml.safe_load(path.read_text())
        conform("odps", document, path.name)
        if document["kind"] != "DataProduct" or path.name != (
            f"{document['id']}.odps.yaml"
        ):
            raise ValueError(f"{path.name}: file name must be <id>.odps.yaml")
        ports: dict[str, dict[str, str]] = {"inputPorts": {}, "outputPorts": {}}
        for kind, named in ports.items():
            for port in document.get(kind) or []:
                contract = contracts.get(port["contractId"])
                if contract is None:
                    raise ValueError(f"{path.name}: no contract {port['contractId']}")
                if port["version"] != contract.version:
                    raise ValueError(
                        f"{path.name}: {contract.id} is version {contract.version}, "
                        f"not {port['version']}"
                    )
                named[contract.id] = contract.version
        inputs, outputs = ports["inputPorts"], ports["outputPorts"]
        if not outputs:
            raise ValueError(f"{path.name}: a product serves at least one output")
        used: set[str] = set()
        for output_id in outputs:
            output = contracts[output_id]
            if output.dataProduct != document["id"]:
                raise ValueError(
                    f"{output_id}: its contract must name dataProduct {document['id']}"
                )
            used |= _lineage(output, set(inputs), by_model)
        if set(inputs) - used:
            raise ValueError(
                f"{path.name}: inputs no output reads: "
                + ", ".join(sorted(set(inputs) - used))
            )
        found[document["id"]] = Product(
            document["id"], document.get("version", ""), inputs, outputs, document
        )
    for contract in contracts.values():
        product = found.get(contract.dataProduct or "")
        if contract.dataProduct and (
            product is None or contract.id not in product.outputs
        ):
            raise ValueError(
                f"{contract.id}: dataProduct {contract.dataProduct} does not list it "
                "as an output"
            )
    return found
