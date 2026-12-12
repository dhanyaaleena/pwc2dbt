"""Warnings for suspicious constructs, found on the IR (design §4).

- Outer join direction: NULL handling (`ISNULL(x)`, or a constant default on an input port) on a
  value that comes from the side an outer join keeps, where the join never makes it NULL.
- Swapped wires: a connector `A.x -> B.y` where A's port y is also wired into B.
- Overwritten variable: `v = P` is set before a later variable compares v with P, so the comparison
  is always true (variables are evaluated in port order).

sqlgen adds the warnings that come up while translating (skipped NULLs, two-digit years, previous-row
variables, unconnected router groups).
"""

from __future__ import annotations

from dataclasses import dataclass

from pwc2dbt.expr import Binary, Call, Node, Ref, Unsupported, children, parse
from pwc2dbt.ir import Mapping, Port, Transformation


@dataclass(frozen=True)
class Finding:
    mapping: str
    instance: str
    message: str

    def __str__(self) -> str:
        return f"WARN [{self.mapping}/{self.instance}] {self.message}"


def run_checks(mapping: Mapping) -> list[Finding]:
    return [*_outer_join_direction(mapping), *_swapped_wires(mapping), *_overwritten_variables(mapping)]


# ---------------------------------------------------------------- outer join direction

# Join type -> the side whose rows are all kept (its ports never become NULL from the join).
_PRESERVED = {"Master Outer Join": "detail", "Detail Outer Join": "master"}


def _outer_join_direction(m: Mapping) -> list[Finding]:
    findings = []
    for name, inst in m.instances.items():
        if inst.kind != "transformation":
            continue
        t = m.transformation_of(name)
        by_joiner: dict[tuple[str, str], list[str]] = {}
        for port in _null_handled_ports(t):
            hit = _preserved_origin(m, name, port)
            if hit is None:
                continue
            joiner, side, joiner_port = hit
            if port.upper() != joiner_port.upper():
                port = f"{port} (from {joiner_port})"
            by_joiner.setdefault((joiner, side), []).append(port)
        for (joiner, side), ports in by_joiner.items():
            join_type = m.transformation_of(joiner).attributes.get("Join Type")
            other = "master" if side == "detail" else "detail"
            findings.append(
                Finding(
                    m.name,
                    name,
                    f"handles NULLs in {', '.join(sorted(ports))}, which come from the {side} side of {joiner}. "
                    f"A {join_type} keeps every {side} row, so that join doesn't make them NULL; it is the {other} "
                    "side that can be missing. The join may be the wrong way round.",
                )
            )
    return findings


def _null_handled_ports(t: Transformation) -> list[str]:
    """Input ports whose NULLs `t` handles: read by ISNULL(), or given a constant default."""
    ports = []
    for node in _expressions(t):
        for name in _isnull_refs(node):
            p = _input_port(t, name)
            if p is not None and p.name not in ports:
                ports.append(p.name)
    for p in t.ports:
        if p.is_input and _constant_default(p) and p.name not in ports:
            ports.append(p.name)
    return ports


def _constant_default(p: Port) -> bool:
    """Whether the port's default value is a constant, not NULL / ERROR() / ABORT()."""
    value = (p.default_value or "").strip().upper()
    if value in ("", "NULL"):
        return False
    return not value.startswith(("ERROR", "ABORT"))


def _preserved_origin(m: Mapping, instance: str, port: str) -> tuple[str, str, str] | None:
    """Follow input port `instance.port` upstream through pass-throughs. If it comes from the kept side
    of an outer join: (joiner, side, joiner port)."""
    wire = next((c for c in m.connectors if c.to_instance == instance and c.to_port.upper() == port.upper()), None)
    if wire is None or m.instances[wire.from_instance].kind != "transformation":
        return None
    up, q = wire.from_instance, wire.from_port
    t = m.transformation_of(up)
    p = _port(t, q)
    if p is None:
        return None
    kind = m.instances[up].transformation_type
    if kind == "Joiner":
        side = "master" if p.is_master else "detail"
        if _PRESERVED.get(t.attributes.get("Join Type", "")) == side:
            return up, side, q
        # a normal join, or the side that can be missing: the value passes through, look further up
        return _preserved_origin(m, up, q)
    if kind in ("Sorter", "Filter") or (kind == "Expression" and p.is_input):
        return _preserved_origin(m, up, q)
    if kind == "Expression" and p.expression:  # an output that just copies an input port
        try:
            node = parse(p.expression)
        except Unsupported:
            return None
        if isinstance(node, Ref) and _input_port(t, node.name):
            return _preserved_origin(m, up, node.name)
    if kind == "Router" and p.ref_field:
        return _preserved_origin(m, up, p.ref_field)
    return None


def _isnull_refs(node: Node) -> list[str]:
    found = []
    if isinstance(node, Call) and node.name == "ISNULL" and len(node.args) == 1 and isinstance(node.args[0], Ref):
        found.append(node.args[0].name)
    for c in children(node):
        found += _isnull_refs(c)
    return found


# ---------------------------------------------------------------- swapped wires


def _swapped_wires(m: Mapping) -> list[Finding]:
    """One finding per (from, to) instance pair, listing its suspicious connectors. A plain rename
    (`o_NAME -> NAME`, where A's own NAME port isn't wired into B) is fine."""
    wired: dict[tuple[str, str], set[str]] = {}  # (from, to) -> the from ports wired between them
    for c in m.connectors:
        wired.setdefault((c.from_instance, c.to_instance), set()).add(c.from_port.upper())
    pairs: dict[tuple[str, str], list[str]] = {}
    for c in m.connectors:
        if c.from_port.upper() == c.to_port.upper() or m.instances[c.from_instance].kind != "transformation":
            continue
        if c.to_port.upper() in wired[(c.from_instance, c.to_instance)]:
            pairs.setdefault((c.from_instance, c.to_instance), []).append(f"{c.from_port} -> {c.to_port}")
    return [
        Finding(
            m.name,
            to,
            f"wires from {frm} look swapped: {', '.join(wires)}. {frm} also has output ports with the target names.",
        )
        for (frm, to), wires in pairs.items()
    ]


# ---------------------------------------------------------------- overwritten variables


def _overwritten_variables(m: Mapping) -> list[Finding]:
    findings = []
    for name, inst in m.instances.items():
        if inst.kind != "transformation":
            continue
        t = m.transformation_of(name)
        variables = [p for p in t.ports if p.is_variable]
        copies: dict[str, str] = {}  # variable (upper) -> the port it copies, for `v = P`
        for v in variables:
            node = _parse(v.expression)
            if node is None:
                continue
            compared = []  # (variable, the port it copies)
            for a, b in _comparisons(node):
                if copies.get(a.upper(), "").upper() == b.upper():
                    compared.append((a, b))
                elif copies.get(b.upper(), "").upper() == a.upper():
                    compared.append((b, a))
            if compared:
                findings.append(Finding(m.name, name, _overwritten_message(v.name, compared)))
            if isinstance(node, Ref) and _input_port(t, node.name):
                copies[v.name.upper()] = node.name
    return findings


def _overwritten_message(variable: str, compared: list[tuple[str, str]]) -> str:
    pairs = ", ".join(f"{var} with {port}" for var, port in compared)
    names = ", ".join(var for var, _ in compared)
    if len(compared) == 1:
        was, comparison = "it was", "the comparison is"
    else:
        was, comparison = "each was", "the comparisons are"
    return (
        f"{variable} compares {pairs}, but {was} set to that port earlier on the same row (variables are "
        f"evaluated in port order), so {comparison} always true, or NULL for a NULL port. To compare with the "
        f"previous row, {variable} has to come before {names}."
    )


def _comparisons(node: Node) -> list[tuple[str, str]]:
    found = []
    if isinstance(node, Binary) and node.op in ("=", "<>") and isinstance(node.left, Ref) and isinstance(node.right, Ref):
        found.append((node.left.name, node.right.name))
    for c in children(node):
        found += _comparisons(c)
    return found


# ---------------------------------------------------------------- helpers


def _expressions(t: Transformation) -> list[Node]:
    texts = [p.expression for p in t.ports if p.expression and (p.is_variable or (p.is_output and not p.is_input))]
    texts.append(t.attributes.get("Filter Condition"))
    texts += [g.condition for g in t.groups]
    return [n for n in map(_parse, texts) if n is not None]


def _parse(text: str | None) -> Node | None:
    if not text or not text.strip():
        return None
    try:
        return parse(text)
    except Unsupported:
        return None


def _port(t: Transformation, name: str):
    return next((p for p in t.ports if p.name.upper() == name.upper()), None)


def _input_port(t: Transformation, name: str):
    p = _port(t, name)
    return p if p is not None and p.is_input else None
