"""Intermediate representation of a PowerCenter export (design §1)."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Column:
    name: str
    datatype: str
    precision: int
    scale: int


@dataclass
class Table:
    """A SOURCE or TARGET definition."""

    name: str
    kind: str  # "source" | "target"
    owner: str
    columns: list[Column]


@dataclass
class Port:
    name: str
    port_type: str  # e.g. INPUT, OUTPUT, INPUT/OUTPUT, LOCAL VARIABLE, INPUT/OUTPUT/MASTER
    datatype: str
    expression: str | None = None
    group: str | None = None  # router / union group
    ref_field: str | None = None  # router output port -> the input port it copies
    is_group_by: bool = False
    is_sort_key: bool = False
    sort_direction: str = "ASCENDING"


@dataclass
class Transformation:
    name: str
    type: str  # "Expression", "Joiner", ...
    ports: list[Port]
    attributes: dict[str, str] = field(default_factory=dict)
    groups: dict[str, str | None] = field(default_factory=dict)  # group name -> condition


@dataclass
class Instance:
    name: str
    kind: str  # "source" | "target" | "transformation"
    ref_name: str  # transformation / table definition this instance points at


@dataclass(frozen=True)
class Connector:
    from_instance: str
    from_port: str
    to_instance: str
    to_port: str


@dataclass
class Mapping:
    name: str
    instances: dict[str, Instance]
    transformations: dict[str, Transformation]
    connectors: list[Connector]
    parameters: dict[str, str] = field(default_factory=dict)  # $$NAME -> default value


@dataclass
class Repository:
    sources: dict[str, Table]
    targets: dict[str, Table]
    mappings: list[Mapping]
