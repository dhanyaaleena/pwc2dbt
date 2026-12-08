"""Parse a PowerCenter XML export into the IR (design §1).

Reads every FOLDER in the file. Reusable transformations defined at folder level
are resolved for the instances that use them. The reader keeps everything it
finds, supported or not; deciding what can be converted is sqlgen's job. It does
fail on structurally broken input (dangling instance or connector references).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from pwc2dbt.ir import Column, Connector, Group, Instance, Mapping, Parameter, Port, Repository, Table, Transformation


class ReaderError(ValueError):
    """The file isn't a PowerCenter export we can make sense of."""


def read_export(xml_path: Path) -> Repository:
    try:
        root = ET.parse(xml_path).getroot()
    except ET.ParseError as exc:
        raise ReaderError(f"{xml_path}: not valid XML ({exc})") from exc
    if root.tag != "POWERMART":
        raise ReaderError(f"{xml_path}: root element is <{root.tag}>, expected <POWERMART>")

    folders = root.findall("./REPOSITORY/FOLDER")
    if not folders:
        raise ReaderError(f"{xml_path}: no REPOSITORY/FOLDER found")

    sources: dict[tuple[str, str], Table] = {}
    targets: dict[str, Table] = {}
    reusable: dict[str, Transformation] = {}
    mapping_elems: list[ET.Element] = []
    for folder in folders:
        for el in folder.findall("SOURCE"):
            table = _table(el, "source")
            key = (table.dbd, table.name)
            if key in sources:
                raise ReaderError(f"duplicate source {table.name} in DBD {table.dbd!r}")
            sources[key] = table
        for el in folder.findall("TARGET"):
            _add_unique(targets, _table(el, "target"), "target")
        for el in folder.findall("TRANSFORMATION"):
            _add_unique(reusable, _transformation(el), "reusable transformation")
        mapping_elems += folder.findall("MAPPING")

    mappings = [_mapping(el, reusable) for el in mapping_elems]
    names = [m.name for m in mappings]
    if len(set(names)) != len(names):
        raise ReaderError(f"duplicate mapping names: {sorted(n for n in set(names) if names.count(n) > 1)}")

    repo = Repository(sources=sources, targets=targets, mappings=mappings)
    for m in mappings:
        _validate(repo, m)
    return repo


# ---------------------------------------------------------------- elements


def _table(el: ET.Element, kind: str) -> Table:
    field_tag = "SOURCEFIELD" if kind == "source" else "TARGETFIELD"
    return Table(
        name=el.get("NAME", ""),
        kind=kind,
        owner=el.get("OWNERNAME", ""),
        dbd=el.get("DBDNAME", ""),
        columns=[
            Column(f.get("NAME", ""), f.get("DATATYPE", ""), _int(f.get("PRECISION")), _int(f.get("SCALE")))
            for f in el.findall(field_tag)
        ],
    )


def _transformation(el: ET.Element) -> Transformation:
    ports = [
        Port(
            name=f.get("NAME", ""),
            port_type=f.get("PORTTYPE", ""),
            datatype=f.get("DATATYPE", ""),
            precision=_int(f.get("PRECISION")),
            scale=_int(f.get("SCALE")),
            expression=f.get("EXPRESSION") or None,
            default_value=f.get("DEFAULTVALUE") or None,
            group=f.get("GROUP") or None,
            ref_field=f.get("REF_FIELD") or None,
            is_group_by=f.get("EXPRESSIONTYPE") == "GROUPBY",
            is_sort_key=f.get("ISSORTKEY") == "YES",
            sort_direction=f.get("SORTDIRECTION") or "ASCENDING",
        )
        for f in el.findall("TRANSFORMFIELD")
    ]
    groups = [
        Group(g.get("NAME", ""), g.get("TYPE", ""), (g.get("EXPRESSION") or "").strip() or None)
        for g in sorted(el.findall("GROUP"), key=lambda g: _int(g.get("ORDER")))
    ]
    return Transformation(
        name=el.get("NAME", ""),
        type=el.get("TYPE", ""),
        ports=ports,
        attributes=_attributes(el),
        groups=groups,
        field_dependencies=[(d.get("INPUTFIELD", ""), d.get("OUTPUTFIELD", "")) for d in el.findall("FIELDDEPENDENCY")],
        reusable=el.get("REUSABLE") == "YES",
    )


def _mapping(el: ET.Element, reusable: dict[str, Transformation]) -> Mapping:
    name = el.get("NAME", "")
    local: dict[str, Transformation] = {}
    for t in el.findall("TRANSFORMATION"):
        _add_unique(local, _transformation(t), f"transformation in {name}")

    instances: dict[str, Instance] = {}
    for i in el.findall("INSTANCE"):
        assoc = i.find("ASSOCIATED_SOURCE_INSTANCE")
        inst = Instance(
            name=i.get("NAME", ""),
            kind=i.get("TYPE", "").lower(),
            ref_name=i.get("TRANSFORMATION_NAME", ""),
            transformation_type=i.get("TRANSFORMATION_TYPE", ""),
            attributes=_attributes(i),
            associated_source=assoc.get("NAME") if assoc is not None else None,
            dbd=i.get("DBDNAME", ""),
        )
        _add_unique(instances, inst, f"instance in {name}")

    # Instances of folder-level reusable transformations: pull the definition into the mapping.
    transformations = dict(local)
    for inst in instances.values():
        if inst.kind == "transformation" and inst.ref_name not in transformations and inst.ref_name in reusable:
            transformations[inst.ref_name] = reusable[inst.ref_name]

    return Mapping(
        name=name,
        instances=instances,
        transformations=transformations,
        connectors=[
            Connector(c.get("FROMINSTANCE", ""), c.get("FROMFIELD", ""), c.get("TOINSTANCE", ""), c.get("TOFIELD", ""))
            for c in el.findall("CONNECTOR")
        ],
        parameters={
            v.get("NAME", ""): Parameter(v.get("NAME", ""), v.get("DATATYPE", ""), v.get("DEFAULTVALUE", ""))
            for v in el.findall("MAPPINGVARIABLE")
        },
    )


# ---------------------------------------------------------------- validation


def _validate(repo: Repository, m: Mapping) -> None:
    """Every instance must resolve to a definition, and every connector to existing ports."""
    ports: dict[str, set[str] | None] = {}  # None = can't check (e.g. mapplet instance)
    for inst in m.instances.values():
        if inst.kind == "source":
            table = repo.source_for(inst)
            if table is None:
                where = f"DBD {inst.dbd!r}" if inst.dbd else "any DBD (no DBDNAME on instance, and the name is missing or ambiguous)"
                raise ReaderError(f"{m.name}: source instance {inst.name} refers to unknown source {inst.ref_name} in {where}")
        elif inst.kind == "target":
            table = repo.targets.get(inst.ref_name)
        elif inst.kind == "transformation":
            t = m.transformations.get(inst.ref_name)
            if t is None:
                raise ReaderError(f"{m.name}: instance {inst.name} refers to unknown transformation {inst.ref_name}")
            ports[inst.name] = {p.name for p in t.ports}
            continue
        else:
            ports[inst.name] = None
            continue
        if table is None:
            raise ReaderError(f"{m.name}: instance {inst.name} refers to unknown {inst.kind} {inst.ref_name}")
        ports[inst.name] = {c.name for c in table.columns}

    for c in m.connectors:
        for inst, port in ((c.from_instance, c.from_port), (c.to_instance, c.to_port)):
            if inst not in ports:
                raise ReaderError(f"{m.name}: connector refers to unknown instance {inst}")
            known = ports[inst]
            if known is not None and port not in known:
                raise ReaderError(f"{m.name}: connector refers to unknown port {inst}.{port}")


# ---------------------------------------------------------------- helpers


def _attributes(el: ET.Element) -> dict[str, str]:
    return {a.get("NAME", ""): a.get("VALUE", "") for a in el.findall("TABLEATTRIBUTE")}


def _int(value: str | None) -> int:
    try:
        return int(value) if value else 0
    except ValueError:
        return 0


def _add_unique(d: dict, item, what: str) -> None:
    if item.name in d:
        raise ReaderError(f"duplicate {what} name: {item.name}")
    d[item.name] = item
