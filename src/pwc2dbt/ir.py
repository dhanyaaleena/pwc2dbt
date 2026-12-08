"""Intermediate representation of a PowerCenter export (design §1).

Plain data, no behaviour beyond small lookups: names and values are kept exactly
as they appear in the XML (no lowercasing, no expression parsing).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Column:
    name: str
    datatype: str  # Oracle-side type as exported, e.g. "varchar2", "number(p,s)", "date"
    precision: int
    scale: int


@dataclass
class Table:
    """A SOURCE or TARGET definition."""

    name: str
    kind: str  # "source" | "target"
    owner: str  # OWNERNAME for sources ("" for targets: the export doesn't carry one)
    dbd: str  # DBDNAME for sources, "" for targets
    columns: list[Column]

    def column(self, name: str) -> Column:
        return next(c for c in self.columns if c.name == name)


@dataclass
class Port:
    name: str
    port_type: str  # e.g. INPUT, OUTPUT, INPUT/OUTPUT, LOCAL VARIABLE, INPUT/OUTPUT/MASTER
    datatype: str  # PowerCenter port type, e.g. "string", "decimal", "date/time"
    precision: int = 0
    scale: int = 0
    expression: str | None = None  # as written; for passthrough ports PowerCenter repeats the name
    default_value: str | None = None
    group: str | None = None  # router / union group this port belongs to
    ref_field: str | None = None  # router output port -> the input port it copies
    is_group_by: bool = False  # aggregator
    is_sort_key: bool = False  # sorter
    sort_direction: str = "ASCENDING"

    @property
    def _parts(self) -> list[str]:
        return self.port_type.split("/")

    @property
    def is_input(self) -> bool:
        return "INPUT" in self._parts

    @property
    def is_output(self) -> bool:
        return "OUTPUT" in self._parts

    @property
    def is_master(self) -> bool:
        return "MASTER" in self._parts

    @property
    def is_variable(self) -> bool:
        return "VARIABLE" in self.port_type


@dataclass
class Group:
    """Router / union port group. Routers put the filter condition on the group, not the ports."""

    name: str
    type: str  # "INPUT" | "OUTPUT" | "OUTPUT/DEFAULT"
    condition: str | None = None  # stripped; None for input and default groups


@dataclass
class Transformation:
    name: str
    type: str  # "Expression", "Joiner", "Router", "Custom Transformation", ...
    ports: list[Port]  # in XML order, which is also PowerCenter's evaluation order for variables
    attributes: dict[str, str] = field(default_factory=dict)  # TABLEATTRIBUTE name -> value
    groups: list[Group] = field(default_factory=list)
    field_dependencies: list[tuple[str, str]] = field(default_factory=list)  # union: (input, output)
    reusable: bool = False

    def port(self, name: str) -> Port:
        return next(p for p in self.ports if p.name == name)

    def has_port(self, name: str) -> bool:
        return any(p.name == name for p in self.ports)


@dataclass
class Instance:
    name: str
    kind: str  # "source" | "target" | "transformation" (anything else, e.g. "mapplet", is kept as-is)
    ref_name: str  # transformation / table definition this instance points at
    transformation_type: str  # TRANSFORMATION_TYPE, e.g. "Source Definition", "Joiner"
    attributes: dict[str, str] = field(default_factory=dict)  # instance-level TABLEATTRIBUTE, e.g. Pre SQL
    associated_source: str | None = None  # Source Qualifier -> source instance name
    dbd: str = ""  # DBDNAME on source instances: source names are only unique per DBD


@dataclass(frozen=True)
class Connector:
    from_instance: str
    from_port: str
    to_instance: str
    to_port: str


@dataclass(frozen=True)
class Parameter:
    """A mapping parameter or variable ($$NAME)."""

    name: str  # including the $$ prefix
    datatype: str  # PowerCenter port type, e.g. "date/time", "string", "integer"
    default: str  # as exported, e.g. "12/31/2025 00:00:00"; "" if none


@dataclass
class Mapping:
    name: str
    instances: dict[str, Instance]
    transformations: dict[str, Transformation]  # keyed by transformation name (Instance.ref_name)
    connectors: list[Connector]
    parameters: dict[str, Parameter] = field(default_factory=dict)  # keyed by $$NAME

    def transformation_of(self, instance: str) -> Transformation:
        return self.transformations[self.instances[instance].ref_name]


@dataclass
class Repository:
    sources: dict[tuple[str, str], Table]  # keyed by (DBDNAME, name): same name can exist in several DBDs
    targets: dict[str, Table]  # targets carry no DBD in the export
    mappings: list[Mapping]

    def mapping(self, name: str) -> Mapping:
        return next(m for m in self.mappings if m.name == name)

    def source_for(self, instance: Instance) -> Table | None:
        """Source definition behind a source instance.

        Uses (DBDNAME, name). If the instance has no DBDNAME, falls back to the name,
        but only when exactly one source has it.
        """
        if instance.dbd:
            return self.sources.get((instance.dbd, instance.ref_name))
        matches = [t for (_, name), t in self.sources.items() if name == instance.ref_name]
        return matches[0] if len(matches) == 1 else None
