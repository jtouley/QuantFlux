"""ODCS data contracts: the one place each table's shape and meaning is declared.

Two kinds live in contracts/:

- A raw contract (contracts/<id>.odcs.yaml) describes one table of a catalogued
  source as the publisher sends it. Its customProperties name the catalog
  source and the archive member; each column names its sourceField. The staging
  model stg_<id> is generated from it.
- A model contract (contracts/models/<id>.odcs.yaml) describes an intermediate
  or mart model built from one source model. Each column is passed through,
  taken from a model the source links to by a declared foreign key (`from`),
  or derived (`expression`). A declared `grain` rolls rows up; a `filter`
  keeps some. An `asofJoin` takes `from` columns of the first row of another
  model after a source date (the first trading day after a filing), or on or
  after it, leaving out a source row with none (a split and the first bar it
  shows in). The model's SQL is generated from it.
- A mart may declare `derivedOutput`: an aggregate that holds no vendor data
  and cannot be used to recalculate it (Alpaca's "Customer Output"). Every row
  pools at least `minimumRows` source rows, every value column is an
  aggregate, and the owner's reason and review date are recorded. The licence
  check (query.check_licence) does not look past such a model.

Only this subset of ODCS v3.2.0 is accepted, and unknown keys are refused, so a
typo cannot silently drop a rule.
"""

import json
import re
from collections.abc import Iterable, Mapping
from functools import cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from quantflux_research.standards import conform

NAME = r"^[a-z][a-z0-9_]{0,62}$"
LOGICAL = {
    "VARCHAR": "string",
    "BIGINT": "integer",
    "DOUBLE": "number",
    "DATE": "date",
    "BOOLEAN": "boolean",
    "TIMESTAMP WITH TIME ZONE": "timestamp",
}
# strptime's year, month and day only, with plain separators between them.
_DATE_LAYOUT = re.compile(r"(%[Ymbd]|[-/. ])+")
_DECIMAL = re.compile(r"^DECIMAL\(([0-9]{1,2}), ?([0-9]{1,2})\)$")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CustomProperty(Strict):
    property: str
    value: Any
    description: str | None = None


OPERATORS = {
    "mustBe": "=",
    "mustNotBe": "<>",
    "mustBeGreaterThan": ">",
    "mustBeGreaterOrEqualTo": ">=",
    "mustBeLessThan": "<",
    "mustBeLessOrEqualTo": "<=",
    # Both ends are left out, as the standard defines it: quality.py writes these.
    "mustBeBetween": "",
    "mustNotBeBetween": "",
}


class Quality(Strict):
    """An ODCS v3.2.0 data quality rule, generated into a dbt test.

    `library` rules use the standard metrics; `sql` rules give a query that
    returns one number, with {object} for the model, {property} for a column
    rule's column and {calendar} for the NYSE sessions (one `day` column).
    Severity error fails the build, so LATEST keeps the last good warehouse;
    warning passes and is recorded in the build manifest and in the provenance
    of every result that reads the model. A rule that cannot run, or returns no
    number, holds the build whatever its severity.
    """

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")
    description: str = Field(min_length=1)
    type: Literal["library", "sql"] = "library"
    metric: (
        Literal[
            "nullValues",
            "missingValues",
            "invalidValues",
            "duplicateValues",
            "rowCount",
        ]
        | None
    ) = None
    arguments: dict[str, Any] | None = None
    query: str | None = None
    dimension: Literal[
        "accuracy",
        "completeness",
        "conformity",
        "consistency",
        "coverage",
        "timeliness",
        "uniqueness",
    ]
    severity: Literal["error", "warning"]
    unit: Literal["rows", "percent"] = "rows"
    businessImpact: str | None = None
    mustBe: float | None = None
    mustNotBe: float | None = None
    mustBeGreaterThan: float | None = None
    mustBeGreaterOrEqualTo: float | None = None
    mustBeLessThan: float | None = None
    mustBeLessOrEqualTo: float | None = None
    mustBeBetween: tuple[float, float] | None = None
    mustNotBeBetween: tuple[float, float] | None = None

    @model_validator(mode="after")
    def consistent(self) -> "Quality":
        given = [op for op in OPERATORS if getattr(self, op) is not None]
        if len(given) != 1:
            raise ValueError(f"{self.name}: give exactly one operator such as mustBe")
        if (self.type == "library") != (self.metric is not None) or (
            (self.type == "sql") != (self.query is not None)
        ):
            raise ValueError(f"{self.name}: a library rule names a metric, sql a query")
        if self.type == "sql" and "{object}" not in (self.query or ""):
            raise ValueError(f"{self.name}: the query reads {{object}}")
        args = self.arguments or {}
        needed = {"missingValues": "missingValues"}.get(self.metric or "")
        if needed and needed not in args:
            raise ValueError(f"{self.name}: {self.metric} takes {needed}")
        if self.unit == "percent" and self.metric == "rowCount":
            raise ValueError(f"{self.name}: a row count is in rows")
        return self

    @model_validator(mode="after")
    def bounds_in_order(self) -> "Quality":
        between = self.mustBeBetween or self.mustNotBeBetween
        if between and between[0] >= between[1]:
            raise ValueError(f"{self.name}: between takes [low, high], low first")
        return self

    @property
    def operator(self) -> str:
        return next(op for op in OPERATORS if getattr(self, op) is not None)


class Relationship(Strict):
    type: Literal["foreignKey"]
    to: str = Field(pattern=r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")


class LogicalTypeOptions(Strict):
    minimum: float | None = None
    maximum: float | None = None


class EnumValue(Strict):
    """One value a column may take, with its meaning where the publisher gives one."""

    value: str = Field(min_length=1)
    label: str | None = Field(default=None, min_length=1)


class Property(Strict):
    name: str = Field(pattern=NAME)
    physicalType: str
    logicalType: Literal["string", "integer", "number", "date", "boolean", "timestamp"]
    required: bool = False
    primaryKey: bool = False
    primaryKeyPosition: int | None = None
    description: str = Field(min_length=1)
    examples: list[Any] | None = None
    enum: tuple[EnumValue, ...] = ()
    logicalTypeOptions: LogicalTypeOptions | None = None
    relationships: tuple[Relationship, ...] = ()
    quality: tuple[Quality, ...] = ()
    customProperties: tuple[CustomProperty, ...] = ()

    @model_validator(mode="after")
    def consistent(self) -> "Property":
        self._check_values()
        decimal = _DECIMAL.fullmatch(self.physicalType)
        logical = "number" if decimal else LOGICAL.get(self.physicalType)
        if logical is None:
            raise ValueError(f"{self.name}: unsupported physicalType")
        if logical != self.logicalType:
            raise ValueError(f"{self.name}: logicalType does not match physicalType")
        if self.primaryKey != (self.primaryKeyPosition is not None):
            raise ValueError(f"{self.name}: a key column needs its key position")
        names = [item.property for item in self.customProperties]
        if len(set(names)) != len(names):
            raise ValueError(f"{self.name}: repeated custom property")
        unknown = set(names) - {
            "sourceField",
            "dateFormat",
            "booleanValues",
            "mayBeAbsent",
            "tolerateUnreadable",
            "from",
            "expression",
        }
        if unknown:
            raise ValueError(f"{self.name}: unknown custom properties {unknown}")
        if "from" in names and "expression" in names:
            raise ValueError(f"{self.name}: a column is taken or derived, not both")
        absent = self.custom("mayBeAbsent")
        if absent is not None and (absent is not True or self.required):
            raise ValueError(
                f"{self.name}: mayBeAbsent is true, on a column that is not required"
            )
        self._check_tolerated()
        self._check_layout()
        flags = self.custom("booleanValues")
        if flags is not None:
            if self.physicalType != "BOOLEAN":
                raise ValueError(
                    f"{self.name}: booleanValues applies to BOOLEAN columns"
                )
            if set(flags) != {"true", "false"} or set(flags["true"]) & set(
                flags["false"]
            ):
                raise ValueError(
                    f"{self.name}: booleanValues needs disjoint true and false lists"
                )
        return self

    def _check_values(self) -> None:
        listed = [item.value for item in self.enum]
        if len(set(listed)) != len(listed):
            raise ValueError(f"{self.name}: enum repeats a value")
        if self.enum and self.physicalType != "VARCHAR":
            raise ValueError(f"{self.name}: enum applies to VARCHAR columns")
        for rule in self.quality:
            if rule.metric == "rowCount":
                raise ValueError(f"{self.name}: rowCount is a table rule")
            if rule.metric == "invalidValues" and not (
                {"validValues", "pattern"} & set(rule.arguments or {}) or self.enum
            ):
                raise ValueError(
                    f"{rule.name}: invalidValues takes validValues or pattern, or "
                    "reads the column's enum"
                )

    def _check_layout(self) -> None:
        layout = self.custom("dateFormat")
        if layout is None:
            return
        if self.physicalType != "DATE":
            raise ValueError(f"{self.name}: dateFormat applies to DATE columns")
        if (
            not isinstance(layout, str)
            or not _DATE_LAYOUT.fullmatch(layout)
            or "%Y" not in layout
        ):
            raise ValueError(
                f"{self.name}: dateFormat is %Y, %m or %b, and %d, with '-', '/', '.' "
                "or a space between them"
            )

    def _check_tolerated(self) -> None:
        reason = self.custom("tolerateUnreadable")
        if reason is not None and (
            self.required or not isinstance(reason, str) or not reason.strip()
        ):
            raise ValueError(
                f"{self.name}: tolerateUnreadable gives a written reason, on a column "
                "that is not required"
            )

    def custom(self, key: str) -> Any:
        return next((c.value for c in self.customProperties if c.property == key), None)

    @property
    def dbt_type(self) -> str:
        return self.physicalType.lower()


class Description(Strict):
    purpose: str = Field(min_length=1)
    usage: str = Field(min_length=1)
    limitations: str = Field(min_length=1)


class SchemaObject(Strict):
    name: str = Field(pattern=NAME)
    physicalName: str = Field(pattern=NAME)
    physicalType: Literal["table"]
    description: str = Field(min_length=1)
    dataGranularityDescription: str = Field(min_length=1)
    properties: tuple[Property, ...] = Field(min_length=1)
    quality: tuple[Quality, ...] = ()

    @model_validator(mode="after")
    def table_rules(self) -> "SchemaObject":
        names = {p.name for p in self.properties}
        for rule in self.quality:
            if rule.metric in ("nullValues", "missingValues", "invalidValues"):
                raise ValueError(f"{rule.name}: {rule.metric} is a column rule")
            if rule.metric == "duplicateValues":
                columns = (rule.arguments or {}).get("properties") or []
                if not columns or not set(columns) <= names:
                    raise ValueError(
                        f"{rule.name}: a table duplicateValues rule lists properties"
                    )
        return self


class Contract(Strict):
    apiVersion: Literal["v3.2.0"]
    kind: Literal["DataContract"]
    id: str = Field(pattern=NAME)
    name: str = Field(min_length=1)
    version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    status: Literal["draft", "active"]
    description: Description
    schema_: tuple[SchemaObject, ...] = Field(
        alias="schema", min_length=1, max_length=1
    )
    customProperties: tuple[CustomProperty, ...] = ()

    @model_validator(mode="after")
    def consistent(self) -> "Contract":
        table = self.table
        if table.name != self.id or table.physicalName != self.id:
            raise ValueError(f"{self.id}: the schema object must carry the contract id")
        names = [p.name for p in table.properties]
        if len(set(names)) != len(names):
            raise ValueError(f"{self.id}: repeated column")
        positions = sorted(p.primaryKeyPosition for p in self.key)
        if positions != list(range(1, len(positions) + 1)):
            raise ValueError(f"{self.id}: key positions must run 1, 2, ...")
        keys = {c.property for c in self.customProperties}
        self.quality_rules()
        if self.kind_ == "raw":
            self._check_raw(keys)
        elif any(
            p.custom("mayBeAbsent") or p.custom("tolerateUnreadable")
            for p in table.properties
        ):
            raise ValueError(
                f"{self.id}: only raw columns may be absent from files or unreadable"
            )
        else:
            if self.custom("layer") not in ("intermediate", "marts"):
                raise ValueError(f"{self.id}: layer must be intermediate or marts")
            prefix = {"intermediate": "int_", "marts": "fct_"}[self.custom("layer")]
            if not self.id.startswith(prefix):
                raise ValueError(
                    f"{self.id}: a {self.custom('layer')} id starts {prefix}"
                )
            grain = self.custom("grain") or []
            if not set(grain) <= set(names):
                raise ValueError(f"{self.id}: grain names unknown columns")
            self._check_asof()
            self._check_derived(grain)
        return self

    def _check_raw(self, keys: set[str]) -> None:
        if not {"catalogSource", "member"} <= keys:
            raise ValueError(f"{self.id}: a raw contract names its source and member")
        for prop in self.table.properties:
            if prop.custom("sourceField") is None:
                raise ValueError(f"{self.id}.{prop.name}: no sourceField")
            if prop.custom("from") or prop.custom("expression"):
                raise ValueError(f"{self.id}.{prop.name}: raw columns are not derived")

    def _check_asof(self) -> None:
        asof = self.custom("asofJoin")
        if asof is None:
            return
        if (
            not isinstance(asof, dict)
            or set(asof) - {"after", "on_or_after"} != {"model", "equal", "key"}
            or len(set(asof) & {"after", "on_or_after"}) != 1
            or not isinstance(asof["equal"], list)
            or not asof["equal"]
        ):
            raise ValueError(
                f"{self.id}: asofJoin names model, equal (columns), key, and one of "
                "after and on_or_after"
            )

    def _check_derived(self, grain: list[str]) -> None:
        derived = self.custom("derivedOutput")
        if derived is None:
            return
        if (
            not isinstance(derived, dict)
            or set(derived) != {"reason", "reviewed", "minimumRows"}
            or not str(derived["reason"]).strip()
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", str(derived["reviewed"]))
            or not isinstance(derived["minimumRows"], int)
            or derived["minimumRows"] < 10
        ):
            raise ValueError(
                f"{self.id}: derivedOutput gives a reason, a reviewed date "
                "(YYYY-MM-DD) and minimumRows of at least 10"
            )
        if self.custom("layer") != "marts" or not grain:
            raise ValueError(f"{self.id}: derived output is a mart with a grain")
        for prop in self.table.properties:
            if prop.custom("from") is not None:
                raise ValueError(f"{self.id}.{prop.name}: derived output takes nothing")
            if prop.name in grain:
                if prop.logicalType == "number":
                    raise ValueError(
                        f"{self.id}.{prop.name}: derived output is not grouped "
                        "by a number"
                    )
            elif prop.custom("expression") is None:
                raise ValueError(
                    f"{self.id}.{prop.name}: every value of derived output is "
                    "an aggregate"
                )

    def quality_rules(self) -> list[tuple[str | None, Quality]]:
        """(column or None for the table, rule) for every rule, names unique."""
        rules: list[tuple[str | None, Quality]] = [
            (None, rule) for rule in self.table.quality
        ]
        for prop in self.table.properties:
            rules += [(prop.name, rule) for rule in prop.quality]
        names = [rule.name for _, rule in rules]
        if len(set(names)) != len(names):
            raise ValueError(f"{self.id}: quality rule names repeat")
        return rules

    @property
    def table(self) -> SchemaObject:
        return self.schema_[0]

    @property
    def kind_(self) -> Literal["raw", "model"]:
        keys = {c.property for c in self.customProperties}
        return "model" if "source" in keys else "raw"

    @property
    def key(self) -> list[Property]:
        return sorted(
            (p for p in self.table.properties if p.primaryKey),
            key=lambda p: p.primaryKeyPosition,
        )

    @property
    def model_name(self) -> str:
        return f"stg_{self.id}" if self.kind_ == "raw" else self.id

    def custom(self, key: str) -> Any:
        return next((c.value for c in self.customProperties if c.property == key), None)

    def column(self, name: str) -> Property:
        for prop in self.table.properties:
            if prop.name == name:
                return prop
        raise ValueError(f"{self.id} has no column {name}")


def contracts_dir() -> Path:
    """contracts/ in a checkout, else the copy packaged with the wheel."""
    from importlib.resources import files

    checkout = Path(__file__).resolve().parents[2] / "contracts"
    if checkout.is_dir():
        return checkout
    return Path(str(files("quantflux_research").joinpath("contracts")))


@cache
def load_contracts(directory: Path | None = None) -> dict[str, Contract]:
    """Every contract by id, raw ones first. File names must match ids."""
    root = directory or contracts_dir()
    found: dict[str, Contract] = {}
    for path in [
        *sorted(root.glob("*.odcs.yaml")),
        *sorted(root.glob("models/*.odcs.yaml")),
    ]:
        document = yaml.safe_load(path.read_text())
        conform("odcs", document, str(path.name))
        contract = Contract.model_validate(document)
        if path.name != f"{contract.id}.odcs.yaml":
            raise ValueError(f"Contract file name does not match its id: {path}")
        if (path.parent.name == "models") != (contract.kind_ == "model"):
            raise ValueError(
                f"{contract.id}: model contracts live in contracts/models/"
            )
        if contract.id in found:
            raise ValueError(f"Duplicate contract id {contract.id}")
        found[contract.id] = contract
    return found


def raw_fields_by_member(catalog_source: str) -> dict[str, list[str]]:
    """Archive member to the publisher fields every file must carry.

    A field marked mayBeAbsent (added by the publisher later) is left out.
    """
    return {
        c.custom("member"): [
            p.custom("sourceField")
            for p in c.table.properties
            if not p.custom("mayBeAbsent")
        ]
        for c in load_contracts().values()
        if c.kind_ == "raw" and c.custom("catalogSource") == catalog_source
    }


_CSVW_TYPES = {"string": "VARCHAR", "NUMBER": "DECIMAL(38, 6)"}


def scaffold_from_csvw(
    metadata: dict[str, Any], member: str, contract_id: str, catalog_source: str
) -> dict[str, Any]:
    """A draft raw contract from a publisher's CSVW table metadata.

    The draft is a starting point: review every type, description and key, and
    write the purpose, usage and limitations, before marking it active.
    """
    table = next(t for t in metadata["tables"] if t["url"] == member)
    schema = table["tableSchema"]
    key = schema.get("primaryKey") or []
    key = [key] if isinstance(key, str) else key
    properties = []
    for column in schema["columns"]:
        base = column["datatype"]["base"]
        custom: list[dict[str, Any]] = [
            {"property": "sourceField", "value": column["name"]}
        ]
        if base.startswith("date"):
            physical = "DATE"
            custom.append({"property": "dateFormat", "value": "%d-%b-%Y"})
        else:
            physical = _CSVW_TYPES[base]
        prop: dict[str, Any] = {
            "name": column["name"].lower(),
            "physicalType": physical,
            "logicalType": "number"
            if physical.startswith("DECIMAL")
            else LOGICAL[physical],
            "required": bool(column.get("required")),
            "description": column.get("dc:description") or column["titles"],
        }
        if column["name"] in key:
            prop["primaryKey"] = True
            prop["primaryKeyPosition"] = key.index(column["name"]) + 1
        prop["customProperties"] = custom
        properties.append(prop)
    return {
        "apiVersion": "v3.2.0",
        "kind": "DataContract",
        "id": contract_id,
        "name": f"{catalog_source} {member}",
        "version": "0.1.0",
        "status": "draft",
        "description": {"purpose": "TODO", "usage": "TODO", "limitations": "TODO"},
        "customProperties": [
            {"property": "catalogSource", "value": catalog_source},
            {"property": "member", "value": member},
        ],
        "schema": [
            {
                "name": contract_id,
                "physicalName": contract_id,
                "physicalType": "table",
                "description": "TODO",
                "dataGranularityDescription": "TODO",
                "properties": properties,
            }
        ],
    }


def stale_contracts(built: Mapping[str, str], needed: Iterable[Contract]) -> list[str]:
    """Each contract a build read in a version that no longer describes its rows.

    Only metadata changes take a patch bump (contracts/_change_classes.yaml, held
    by quantflux-contract-versions), so a build made under another major or minor
    version, or before the contract existed, has to be made again.
    """
    return [
        f"{c.id} {built.get(c.id, 'none')} is now {c.version}"
        for c in needed
        if built.get(c.id, "").split(".")[:2] != c.version.split(".")[:2]
    ]


def dump_json(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True)
