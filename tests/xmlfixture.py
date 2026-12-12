"""Build small PowerCenter exports in code, for tests (design §6).

    x = Export()
    x.source("CUSTOMERS", [("ID", "number(p,s)", 10, 0), ("NAME", "varchar2", 50, 0)])
    x.source_qualifier("SQ_CUSTOMERS", "CUSTOMERS")
    x.transformation("EXP", "Expression", [port("ID", "INPUT/OUTPUT", "decimal"), ...])
    x.connect("SQ_CUSTOMERS", "EXP", ["ID"])               # same port name on both sides
    x.target("DIM", [("CUSTOMER_ID", "number(p,s)", 10, 0)])
    x.connect("EXP", "DIM", {"ID": "CUSTOMER_ID"})          # from port -> to port
    repo = x.read(tmp_path)

Instance names are the transformation / table names. The XML goes through the real reader.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from pwc2dbt.ir import Repository
from pwc2dbt.reader import read_export

# Oracle column type -> the PowerCenter port type a Source Qualifier gives it
_PORT_TYPE = {"varchar2": "string", "number(p,s)": "decimal", "number": "decimal", "date": "date/time"}


def port(
    name, port_type="INPUT/OUTPUT", datatype="string", expr=None, default=None, precision=100, scale=0, group=None, ref_field=None
) -> dict:
    attrs = {
        "NAME": name,
        "PORTTYPE": port_type,
        "DATATYPE": datatype,
        "PRECISION": str(precision),
        "SCALE": str(scale),
        "DEFAULTVALUE": default or "",
    }
    if expr is not None:
        attrs["EXPRESSION"] = expr
    if group is not None:
        attrs["GROUP"] = group
    if ref_field is not None:
        attrs["REF_FIELD"] = ref_field
    return attrs


class Export:
    def __init__(self, mapping: str = "m_test", dbd: str = "DB_RAW"):
        self.dbd = dbd
        self.root = ET.Element("POWERMART")
        self.folder = ET.SubElement(ET.SubElement(self.root, "REPOSITORY", NAME="REPO"), "FOLDER", NAME="FOLDER")
        self.mapping = ET.SubElement(self.folder, "MAPPING", NAME=mapping)
        self.columns: dict[str, list[tuple]] = {}
        self._instances: dict[str, ET.Element] = {}

    # ------------------------------------------------------------ definitions

    def source(self, name: str, columns: list[tuple], owner: str = "RAW", instance: str | None = None) -> None:
        el = ET.SubElement(self.folder, "SOURCE", NAME=name, OWNERNAME=owner, DBDNAME=self.dbd)
        self._fields(el, "SOURCEFIELD", columns)
        self._instance(instance or name, "SOURCE", "Source Definition", ref_name=name, DBDNAME=self.dbd)

    def target(self, name: str, columns: list[tuple]) -> None:
        el = ET.SubElement(self.folder, "TARGET", NAME=name)
        self._fields(el, "TARGETFIELD", columns)
        self._instance(name, "TARGET", "Target Definition")

    def target_instance(self, name: str, instance: str) -> None:
        """Another instance of a target defined earlier."""
        self._instance(instance, "TARGET", "Target Definition", ref_name=name)

    def transformation(
        self,
        name: str,
        type_: str,
        ports: list[dict],
        attributes: dict | None = None,
        groups: list[tuple[str, str, str | None]] = (),  # (name, type, condition), in order
        dependencies: list[tuple[str, str]] = (),  # union FIELDDEPENDENCY (input, output)
    ) -> None:
        el = ET.SubElement(self.mapping, "TRANSFORMATION", NAME=name, TYPE=type_, REUSABLE="NO")
        for order, (group, kind, condition) in enumerate(groups, start=1):
            attrs = {"NAME": group, "TYPE": kind, "ORDER": str(order)}
            if condition is not None:
                attrs["EXPRESSION"] = condition
            ET.SubElement(el, "GROUP", attrs)
        for p in ports:
            ET.SubElement(el, "TRANSFORMFIELD", p)
        for k, v in (attributes or {}).items():
            ET.SubElement(el, "TABLEATTRIBUTE", NAME=k, VALUE=v)
        for i, o in dependencies:
            ET.SubElement(el, "FIELDDEPENDENCY", INPUTFIELD=i, OUTPUTFIELD=o)
        self._instance(name, "TRANSFORMATION", type_)

    def source_qualifier(self, name: str, source: str, attributes: dict | None = None, instance: str | None = None) -> None:
        """A Source Qualifier over `source` (source instance `instance`, default the table name),
        one input/output port per column, all wired."""
        ports = [port(c, "INPUT/OUTPUT", _PORT_TYPE.get(t, "string"), precision=p, scale=s) for c, t, p, s in self.columns[source]]
        self.transformation(name, "Source Qualifier", ports, attributes)
        ET.SubElement(self._instances[name], "ASSOCIATED_SOURCE_INSTANCE", NAME=instance or source)
        self.connect(instance or source, name, [c for c, *_ in self.columns[source]])

    def parameter(self, name: str, datatype: str, default: str) -> None:
        ET.SubElement(self.mapping, "MAPPINGVARIABLE", NAME=name, DATATYPE=datatype, DEFAULTVALUE=default, ISPARAM="YES")

    def connect(self, from_instance: str, to_instance: str, ports: list[str] | dict[str, str]) -> None:
        pairs = ports.items() if isinstance(ports, dict) else [(p, p) for p in ports]
        for from_port, to_port in pairs:
            ET.SubElement(
                self.mapping,
                "CONNECTOR",
                FROMINSTANCE=from_instance,
                FROMFIELD=from_port,
                TOINSTANCE=to_instance,
                TOFIELD=to_port,
            )

    # ------------------------------------------------------------ output

    def xml(self) -> str:
        return ET.tostring(self.root, encoding="unicode")

    def read(self, directory: Path) -> Repository:
        path = directory / "export.xml"
        path.write_text(self.xml())
        return read_export(path)

    # ------------------------------------------------------------ internals

    def _fields(self, el: ET.Element, tag: str, columns: list[tuple]) -> None:
        self.columns[el.get("NAME")] = columns
        for name, datatype, precision, scale in columns:
            ET.SubElement(el, tag, NAME=name, DATATYPE=datatype, PRECISION=str(precision), SCALE=str(scale))

    def _instance(self, name: str, kind: str, type_: str, ref_name: str | None = None, **extra) -> None:
        self._instances[name] = ET.SubElement(
            self.mapping,
            "INSTANCE",
            NAME=name,
            TYPE=kind,
            TRANSFORMATION_NAME=ref_name or name,
            TRANSFORMATION_TYPE=type_,
            **extra,
        )
