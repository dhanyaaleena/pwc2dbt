"""Generate one dbt model (a CTE chain) per target instance (design §2).

Supported: Source Qualifier, Expression (incl. the counter pattern after a Sorter), Filter,
Joiner, Sorter, Router, Union, Aggregator, and the final select into the target.
Any other transformation on the way to the target raises Unsupported; the caller stubs
the model (design §5).

Each CTE is named after its instance and exposes that instance's output ports as columns,
under the port names. Wires are followed literally: an Expression reads its input port
`X` as `<upstream cte>.<port wired into X>`.
"""

from __future__ import annotations

import graphlib
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from pwc2dbt.checks import Finding
from pwc2dbt.expr import Binary, Call, Literal, Node, Ref, Unary, Unsupported, children, dump, parse
from pwc2dbt.ir import Column, Connector, Instance, Mapping, Parameter, Port, Repository, Table, Transformation
from pwc2dbt.sqlexpr import _AGGREGATES, _NUMERIC_TYPES, dbt_var, ident, quote, to_sql

# ---------------------------------------------------------------- public API


@dataclass
class Resolver:
    """How a model refers to what's outside it: the tables it reads, and $$parameters."""

    relation: Callable[[Table], str]
    param: Callable[[Parameter], str] = dbt_var


def source_schema(table: Table) -> str:
    """The schema a source is read from: its owner, or its DBD name when it has none (flat files)."""
    return (table.owner or table.dbd).lower()


def dbt_resolver(repo: Repository) -> Resolver:
    """A source with the same name as a target in the export is `ref()`, the rest `source(schema, name)`."""
    targets = {name.lower() for name in repo.targets}

    def relation(table: Table) -> str:
        name = table.name.lower()
        if name in targets:
            return f"{{{{ ref({quote(name)}) }}}}"
        return f"{{{{ source({quote(source_schema(table))}, {quote(name)}) }}}}"

    return Resolver(relation)


@dataclass
class Model:
    name: str  # dbt model name: the target name, lower-cased
    sql: str
    warnings: list[Finding] = field(default_factory=list)


def generate_model(repo: Repository, mapping: Mapping, target_instances: list[str], resolver: Resolver) -> Model:
    """SQL for the instances of one target table in `mapping`. With several (e.g. two router groups
    loading the same table), each instance's rows go in: their selects are joined with `union all`.
    Raises Unsupported."""
    return _ModelBuilder(repo, mapping, resolver).build(target_instances)


def duckdb_type(col: Column) -> str:
    """DuckDB type for a target column (Oracle types in this export)."""
    t, p, s = col.datatype.lower(), col.precision, col.scale
    if t in ("varchar2", "nvarchar2", "varchar", "char", "nchar", "clob", "nclob"):
        return "varchar"
    if t == "date" or t.startswith("timestamp"):  # Oracle DATE carries a time of day
        return "timestamp"
    if t in ("number", "number(p,s)", "numeric", "decimal"):
        if p == 0:  # unconstrained NUMBER
            return "double"
        if s == 0:  # ids, counts and 1/0 flags stay integers
            return "integer" if p <= 9 else "bigint" if p <= 18 else f"decimal({min(p, 38)},0)"
        return f"decimal({min(p, 38)},{s})"
    if t in ("integer", "int", "smallint"):
        return "integer"
    if t in ("float", "binary_float", "binary_double"):
        return "double"
    raise Unsupported(f"column {col.name} has unsupported type {col.datatype}")


# ---------------------------------------------------------------- builder

_INDENT = " " * 8


class _ModelBuilder:
    def __init__(self, repo: Repository, mapping: Mapping, resolver: Resolver):
        self.repo, self.m, self.resolver = repo, mapping, resolver
        self.warnings: list[Finding] = []
        self.incoming: dict[str, list[Connector]] = defaultdict(list)
        self.outgoing: dict[str, list[Connector]] = defaultdict(list)
        for c in mapping.connectors:
            self.incoming[c.to_instance].append(c)
            self.outgoing[c.from_instance].append(c)

    def build(self, targets: list[str]) -> Model:
        insts = [self.m.instances.get(name) for name in targets]
        for name, inst in zip(targets, insts):
            if inst is None or inst.kind != "target":
                raise ValueError(f"{self.m.name}: {name} is not a target instance")
        if len({inst.ref_name for inst in insts}) != 1:
            raise ValueError(f"{self.m.name}: {targets} are instances of different targets")
        self.members = set(targets)
        for name in targets:
            self.members |= self.m.upstream(name)
        self.counter_sorter = self._counter_sorters()

        ctes: list[tuple[str, str]] = []
        for name in self._topological(self.members):
            i = self.m.instances[name]
            if i.kind in ("source", "target"):
                continue
            if i.kind != "transformation":
                raise Unsupported(f"{i.kind} {name} is not supported")
            if i.transformation_type == "Source Qualifier":
                ctes.append((name, self._source_qualifier(i)))
            elif i.transformation_type == "Expression":
                ctes.extend(self._expression(i))  # plus one for counter groups, if any
            elif i.transformation_type == "Filter":
                ctes.append((name, self._filter(i)))
            elif i.transformation_type == "Joiner":
                ctes.append((name, self._joiner(i)))
            elif i.transformation_type == "Sorter":
                ctes.append((name, self._sorter(i)))
            elif i.transformation_type == "Aggregator":
                ctes.append((name, self._aggregator(i)))
            elif i.transformation_type == "Router":
                ctes.extend(self._router(i))  # one CTE per connected output group
            elif i.transformation_type == "Custom Transformation" and _is_union(self.m.transformation_of(name)):
                ctes.append((name, self._union(i)))
            else:
                raise Unsupported(f"{i.transformation_type} transformation {name} is not supported yet")

        parts = [f"{ident(name)} as (\n{body}\n)" for name, body in ctes]
        selects = "\n\nunion all\n\n".join(self._target_select(inst) for inst in insts)
        sql = ("with\n\n" + ",\n\n".join(parts) + "\n\n" if parts else "") + selects + "\n"
        return Model(insts[0].ref_name.lower(), sql, self.warnings)

    # ------------------------------------------------------------ graph

    def _counter_sorters(self) -> dict[str, str]:
        """Expressions with a counter (design §3) that read from one Sorter: {expression: sorter}.
        That sorter numbers its rows in sort order, for the counter to count in."""
        found = {}
        for name in self.members:
            if self.m.instances[name].transformation_type != "Expression":
                continue
            if not any(_counter_condition(v) for v in self.m.transformation_of(name).ports if v.is_variable):
                continue
            ups = {c.from_instance for c in self.incoming[name]}
            if len(ups) != 1:
                continue
            up = ups.pop()
            if self.m.instances[up].transformation_type == "Sorter":
                found[name] = up
        return found

    def _topological(self, members: set[str]) -> list[str]:
        graph = {
            n: {c.from_instance for c in self.incoming[n] if c.from_instance in members}
            for n in self.m.instances  # mapping order keeps the output stable
            if n in members
        }
        try:
            return list(graphlib.TopologicalSorter(graph).static_order())
        except graphlib.CycleError as exc:
            raise ValueError(f"{self.m.name}: instances form a cycle: {exc.args[1]}") from exc

    def _cte_for(self, instance: str, port: str) -> str:
        """The CTE holding an output port: the instance's, or for a router its group's."""
        if self.m.instances[instance].transformation_type == "Router":
            return ident(_group_cte(instance, self.m.transformation_of(instance).port(port).group))
        return ident(instance)

    def _from(self, inst: Instance, connectors: list[Connector]) -> str:
        """The one CTE these connectors read from (inputs from several are unsupported)."""
        ctes = {self._cte_for(c.from_instance, c.from_port) for c in connectors}
        if not ctes:
            raise Unsupported(f"{inst.name} has no connected inputs")
        if len(ctes) > 1:
            raise Unsupported(f"{inst.name} reads from several instances: {sorted(ctes)}")
        return ctes.pop()

    def _inputs(self, inst: Instance, t: Transformation, up: str, connectors: list[Connector]) -> tuple[dict[str, str], list[str]]:
        """Input port values read from CTE `up`, with input-side defaults applied
        (design §2, "Port default values"). Returns {PORT: sql} and the where-filters."""
        wired = {c.to_port.upper(): c.from_port for c in connectors}
        inputs: dict[str, str] = {}
        filters: list[str] = []
        for p in t.ports:
            if not p.is_input:
                continue
            value = f"{up}.{ident(wired[p.name.upper()])}" if p.name.upper() in wired else "null"
            default = _parse_default(p.default_value)
            if isinstance(default, Call) and default.name == "ERROR":
                filters.append(f"{value} is not null")
                self._warn(inst, f"rows with a NULL {p.name} are skipped (input default ERROR); PowerCenter logs them as errors")
            elif isinstance(default, Call) and default.name == "ABORT":
                raise Unsupported(f"ABORT default on {inst.name}.{p.name}")
            elif default is not None:
                value = f"coalesce({value}, {self._sql(inst, default, _no_refs(inst, p.name))})"
            inputs[p.name.upper()] = value
        return inputs, filters

    def _input_ref(self, inst: Instance, inputs: dict[str, str]) -> Callable[[str], str]:
        """Renders a port reference in a condition or aggregate: it must be an input port."""

        def ref(name: str) -> str:
            if name.upper() not in inputs:
                raise Unsupported(f"{inst.name}: an expression refers to {name}, which is not an input port")
            return inputs[name.upper()]

        return ref

    def _needed_outputs(self, inst: Instance) -> set[str]:
        """Output ports wired into this model. Unwired outputs are left out of the SQL."""
        return {c.from_port.upper() for c in self.outgoing[inst.name] if c.to_instance in self.members}

    def _warn(self, inst: Instance, message: str) -> None:
        finding = Finding(self.m.name, inst.name, message)
        if finding not in self.warnings:  # counters read the inputs and variables twice
            self.warnings.append(finding)

    # ------------------------------------------------------------ source qualifier

    def _source_qualifier(self, inst: Instance) -> str:
        t = self.m.transformation_of(inst.name)
        for attr in ("Sql Query", "User Defined Join", "Source Filter"):  # SQL in the source database's dialect
            if t.attributes.get(attr, "").strip():
                raise Unsupported(f"{attr} on {inst.name}")
        for attr in ("Pre SQL", "Post SQL"):
            if t.attributes.get(attr, "").strip():
                self._warn(inst, f"{attr} is ignored")

        ups = {c.from_instance for c in self.incoming[inst.name]}
        if len(ups) != 1:
            raise Unsupported(f"{inst.name} reads from {len(ups)} instances, expected one source: {sorted(ups)}")
        up = ups.pop()
        src = self.m.instances[up]
        if src.kind != "source":
            raise Unsupported(f"{inst.name} reads from {up}, which is not a source")
        table = self.repo.source_for(src)
        wired = {c.to_port: c.from_port for c in self.incoming[inst.name]}
        # Like PowerCenter's generated query: only ports wired onward (anywhere in the mapping,
        # since it is one query per session). That matters for Select Distinct.
        used = {c.from_port for c in self.outgoing[inst.name]}
        columns = [_alias(ident(wired[p.name]), p.name) for p in t.ports if p.name in wired and p.name in used]
        if not columns:
            raise Unsupported(f"{inst.name} has no ports wired onward")

        distinct = t.attributes.get("Select Distinct") == "YES"
        return _select(columns, self.resolver.relation(table), distinct=distinct)

    # ------------------------------------------------------------ expression

    def _expression(self, inst: Instance) -> list[tuple[str, str]]:
        t = self.m.transformation_of(inst.name)
        up = self._from(inst, self.incoming[inst.name])
        inputs, filters = self._inputs(inst, t, up, self.incoming[inst.name])
        variables = [p for p in t.ports if p.is_variable]
        ctes: list[tuple[str, str]] = []

        # Counters `v = IIF(c, v + 1, 1)` right after a Sorter (design §3): a CTE in front numbers
        # the groups (a new group wherever c isn't TRUE), then v = row_number() within its group.
        counters: dict[str, str] = {}
        if inst.name in self.counter_sorter:
            groups = self._counter_groups(inst, variables, up, inputs)
            if groups:
                name = f"{inst.name}__groups"
                columns = [f"{up}.*"] + [f"{sql} as {_counter_column(v)}" for v, sql in groups.items()]
                ctes.append((name, _select(columns, up, where=filters)))
                up, filters = ident(name), []
                inputs, _ = self._inputs(inst, t, up, self.incoming[inst.name])
                for v in groups:
                    counters[v] = f"row_number() over (partition by {up}.{_counter_column(v)} order by {up}.{_SEQ})"

        resolve = _Variables(self, inst, variables, inputs, counters, strict=False)
        needed = self._needed_outputs(inst)
        columns = []
        for p in t.ports:
            if not p.is_output or p.name.upper() not in needed:
                continue
            if p.is_input:  # input/output: passes the input value through
                sql = inputs[p.name.upper()]
            elif p.expression:
                sql = self._sql(inst, parse(p.expression), resolve.bind(None))
            else:
                sql = "null"
            columns.append(_alias(sql, p.name))
        ctes.append((inst.name, _select(columns, up, where=filters)))
        return ctes

    def _counter_groups(self, inst: Instance, variables: list[Port], up: str, inputs: dict[str, str]) -> dict[str, str]:
        """{VARIABLE: group number} for each counter `v = IIF(c, v + 1, 1)`: a running count, in the
        sorter's row order, of the rows where c isn't TRUE. A c that reads the previous row is skipped."""
        groups = {}
        for j, v in enumerate(variables):
            condition = _counter_condition(v)
            if condition is None:
                continue
            current_row = _Variables(self, inst, variables, inputs, {}, strict=True)
            try:
                c = self._sql(inst, condition, current_row.bind(j))
            except _PreviousRow:
                continue
            groups[v.name.upper()] = f"sum(case when {c} then 0 else 1 end) over (order by {up}.{_SEQ} {_UPTO_HERE})"
        return groups

    # ------------------------------------------------------------ filter

    def _filter(self, inst: Instance) -> str:
        """Rows where the condition is TRUE pass. NULL counts as FALSE (as in a SQL `where`), and a
        numeric condition is TRUE when non-zero. A blank condition is TRUE."""
        t = self.m.transformation_of(inst.name)
        up = self._from(inst, self.incoming[inst.name])
        inputs, filters = self._inputs(inst, t, up, self.incoming[inst.name])
        text = t.attributes.get("Filter Condition", "").strip()
        if text:
            node = parse(text)
            condition = self._sql(inst, node, self._input_ref(inst, inputs))
            if _is_numeric(node, t):
                condition = f"{condition} <> 0"
            filters = filters + [condition]
        needed = self._needed_outputs(inst)
        columns = [_alias(inputs[p.name.upper()], p.name) for p in t.ports if p.is_output and p.name.upper() in needed]
        return _select(columns, up, where=filters)

    # ------------------------------------------------------------ joiner

    # Join type -> (left side, SQL join, right side). PowerCenter's "outer" names the side that
    # loses its unmatched rows: Master Outer keeps every detail row (detail left join master).
    _JOINS = {
        "Normal Join": ("detail", "join", "master"),
        "Master Outer Join": ("detail", "left join", "master"),
        "Detail Outer Join": ("master", "left join", "detail"),
        "Full Outer Join": ("detail", "full join", "master"),
    }

    def _joiner(self, inst: Instance) -> str:
        t = self.m.transformation_of(inst.name)
        join_type = t.attributes.get("Join Type", "Normal Join")
        if join_type not in self._JOINS:
            raise Unsupported(f"{inst.name}: join type {join_type!r}")

        upstream = self._join_sides(inst, t)
        values, relations = self._join_inputs(inst, t, upstream)
        on = self._join_condition(inst, t, values)
        left, join, right = self._JOINS[join_type]
        source = (
            f"{relations[left]} as {left}\n"
            f"    {join} {relations[right]} as {right}\n"
            f"        on " + "\n        and ".join(on)
        )
        needed = self._needed_outputs(inst)
        columns = [_alias(values[p.name.upper()], p.name) for p in t.ports if p.is_output and p.name.upper() in needed]
        return _select(columns, source)

    def _join_sides(self, inst: Instance, t: Transformation) -> dict[str, str]:
        """{"master": cte, "detail": cte}. Each side reads from one upstream instance, aliased master /
        detail in the SQL (so a self-join works too)."""
        ports = {p.name.upper(): p for p in t.ports}
        sides: dict[str, set[str]] = {"master": set(), "detail": set()}
        for c in self.incoming[inst.name]:
            sides[_side(ports[c.to_port.upper()])].add(self._cte_for(c.from_instance, c.from_port))
        upstream = {}
        for side, ups in sides.items():
            if len(ups) != 1:
                raise Unsupported(f"{inst.name}: the {side} side must come from exactly one instance, got {sorted(ups)}")
            upstream[side] = ups.pop()
        return upstream

    def _join_inputs(self, inst: Instance, t: Transformation, upstream: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
        """{PORT: sql} for the joiner's input ports, read as master.x / detail.x, and {side: what it joins}.

        A constant default on an input port (it lets NULL keys join, as the PowerCenter docs suggest)
        replaces a NULL input, so it has to be applied before the join: that side joins a subquery.
        Rows an outer join adds keep NULL on the missing side."""
        wired = {c.to_port.upper(): c for c in self.incoming[inst.name]}
        defaults: dict[str, str] = {}  # PORT -> default value
        for p in t.ports:
            default = _parse_default(p.default_value) if p.is_input else None
            if isinstance(default, Call) and default.name in ("ERROR", "ABORT"):
                raise Unsupported(f"{default.name} default on joiner port {inst.name}.{p.name}")
            if default is not None:
                defaults[p.name.upper()] = self._sql(inst, default, _no_refs(inst, p.name))

        values: dict[str, str] = {}
        relations = dict(upstream)
        for side in ("master", "detail"):
            ports = [p for p in t.ports if p.is_input and _side(p) == side]
            if not any(p.name.upper() in defaults for p in ports):
                for p in ports:
                    c = wired.get(p.name.upper())
                    values[p.name.upper()] = f"{side}.{ident(c.from_port)}" if c else "null"
                continue
            columns = []
            for p in ports:
                c = wired.get(p.name.upper())
                value = f"{upstream[side]}.{ident(c.from_port)}" if c else "null"
                if p.name.upper() in defaults:
                    value = f"coalesce({value}, {defaults[p.name.upper()]})"
                columns.append(_alias(value, p.name))
                values[p.name.upper()] = f"{side}.{ident(p.name)}"
            relations[side] = f"(select {', '.join(columns)} from {upstream[side]})"
        return values, relations

    def _join_condition(self, inst: Instance, t: Transformation, values: dict[str, str]) -> list[str]:
        """The ON clause: one or more `master_port = detail_port`, ANDed. NULL keys never match, as in SQL."""
        ports = {p.name.upper(): p for p in t.ports}
        text = t.attributes.get("Join Condition", "").strip()
        if not text:
            raise Unsupported(f"{inst.name} has no join condition")
        lower = t.attributes.get("Case Sensitive String Comparison", "YES") == "NO"
        on = []
        for a, b in _equalities(parse(text), inst.name):
            pa, pb = ports.get(a.upper()), ports.get(b.upper())
            if pa is None or pb is None:
                raise Unsupported(f"{inst.name}: join condition refers to unknown port {a if pa is None else b}")
            if _side(pa) == _side(pb):
                raise Unsupported(f"{inst.name}: join condition compares two {_side(pa)} ports ({a}, {b})")
            master, detail = (pa, pb) if pa.is_master else (pb, pa)
            lhs, rhs = values[master.name.upper()], values[detail.name.upper()]
            if lower and master.datatype == "string":
                lhs, rhs = f"lower({lhs})", f"lower({rhs})"
            on.append(f"{lhs} = {rhs}")
        return on

    # ------------------------------------------------------------ sorter

    def _sorter(self, inst: Instance) -> str:
        """A pass-through: row order only matters to a later previous-row variable, which reads the
        sort keys (ISSORTKEY / SORTDIRECTION on the ports) itself. Distinct compares all ports."""
        t = self.m.transformation_of(inst.name)
        up = self._from(inst, self.incoming[inst.name])
        inputs, filters = self._inputs(inst, t, up, self.incoming[inst.name])
        distinct = t.attributes.get("Distinct") == "YES"
        needed = self._needed_outputs(inst)
        columns = [
            _alias(inputs[p.name.upper()], p.name)
            for p in t.ports
            if p.is_output and (distinct or p.name.upper() in needed)
        ]
        if inst.name in self.counter_sorter.values():  # a counter downstream needs the row order
            if distinct:
                raise Unsupported(f"a counter after the distinct sorter {inst.name}")
            columns.append(f"row_number() over (order by {', '.join(self._sort_keys(inst, t, inputs))}) as {_SEQ}")
        return _select(columns, up, where=filters, distinct=distinct)

    def _sort_keys(self, inst: Instance, t: Transformation, inputs: dict[str, str]) -> list[str]:
        """ORDER BY items for the sorter's keys, in port order. Case Sensitive = NO sorts string keys
        by lower(k), then k so that case variants still come out in a fixed order. The NULL order
        follows Null Treated Low and is always written out. The session sort order is Binary, which
        is DuckDB's default collation."""
        nulls_low = t.attributes.get("Null Treated Low", "NO") == "YES"
        lower = t.attributes.get("Case Sensitive", "YES") == "NO"
        keys = []
        for p in t.ports:
            if not p.is_sort_key:
                continue
            asc = p.sort_direction.upper() != "DESCENDING"
            order = ("asc" if asc else "desc") + (" nulls first" if nulls_low == asc else " nulls last")
            k = inputs[p.name.upper()]
            if lower and p.datatype == "string":
                keys.append(f"lower({k}) {order}")
            keys.append(f"{k} {order}")
        if not keys:
            raise Unsupported(f"sorter {inst.name} has no sort keys")
        return keys

    # ------------------------------------------------------------ router

    def _router(self, inst: Instance) -> list[tuple[str, str]]:
        """One CTE per output group wired into this model. A row goes to every group whose
        condition is TRUE (so it can come out more than once); a NULL condition is not TRUE.
        The default group gets the rows no condition took. Unconnected groups drop their rows."""
        t = self.m.transformation_of(inst.name)
        up = self._from(inst, self.incoming[inst.name])
        inputs, filters = self._inputs(inst, t, up, self.incoming[inst.name])
        ref = self._input_ref(inst, inputs)
        conditions = {}
        for g in t.groups:
            if g.type == "OUTPUT":
                if not g.condition:
                    raise Unsupported(f"{inst.name}: group {g.name} has no condition")
                conditions[g.name] = self._sql(inst, parse(g.condition), ref)

        wired_anywhere = {c.from_port.upper() for c in self.outgoing[inst.name]}
        needed = self._needed_outputs(inst)
        ctes = []
        for g in t.groups:
            if not g.type.startswith("OUTPUT"):
                continue
            ports = [p for p in t.ports if p.group == g.name]
            if not any(p.name.upper() in wired_anywhere for p in ports):
                self._warn(inst, f"group {g.name} is not connected; its rows are dropped")
                continue
            if g.type == "OUTPUT":
                where = [conditions[g.name]]
            else:  # DEFAULT
                taken = " or ".join(f"coalesce({c}, false)" for c in conditions.values())
                where = [f"not ({taken})"] if taken else []
            columns = []
            for p in ports:
                if p.name.upper() not in needed:
                    continue
                if not p.ref_field or p.ref_field.upper() not in inputs:
                    raise Unsupported(f"{inst.name}: output port {p.name} has no input REF_FIELD")
                columns.append(_alias(inputs[p.ref_field.upper()], p.name))
            if columns:  # wired, but maybe only into other targets' models
                ctes.append((_group_cte(inst.name, g.name), _select(columns, up, where=filters + where)))
        return ctes

    # ------------------------------------------------------------ union

    def _union(self, inst: Instance) -> str:
        """`union all` of the input groups, in group order; FIELDDEPENDENCY says which input
        port feeds which output port. An input group with nothing wired adds no rows."""
        t = self.m.transformation_of(inst.name)
        if any(p.is_input and _parse_default(p.default_value) is not None for p in t.ports):
            raise Unsupported(f"default values on union {inst.name}")
        group_of = {p.name.upper(): p.group for p in t.ports}
        feeds: dict[str, dict[str, str]] = defaultdict(dict)  # OUTPUT -> {input group: INPUT}
        for i, o in t.field_dependencies:
            feeds[o.upper()][group_of.get(i.upper())] = i.upper()

        needed = self._needed_outputs(inst)
        outputs = [p for p in t.ports if p.is_output and p.name.upper() in needed]
        branches = []
        for g in t.groups:
            if g.type != "INPUT":
                continue
            connectors = [c for c in self.incoming[inst.name] if group_of.get(c.to_port.upper()) == g.name]
            if not connectors:
                continue
            up = self._from(inst, connectors)
            wired = {c.to_port.upper(): c.from_port for c in connectors}
            columns = []
            for o in outputs:
                source = feeds[o.name.upper()].get(g.name)
                value = f"{up}.{ident(wired[source])}" if source in wired else "null"
                columns.append(f"{value} as {ident(o.name)}")
            branches.append(_select(columns, up))
        if not branches:
            raise Unsupported(f"{inst.name} has no connected input groups")
        return "\n\n    union all\n\n".join(branches)

    # ------------------------------------------------------------ aggregator

    def _aggregator(self, inst: Instance) -> str:
        """`group by` the group-by ports. Every output is a group-by port or an expression whose
        port references all sit inside an aggregate function. PowerCenter would return the last
        row's value for anything else, so that is unsupported."""
        t = self.m.transformation_of(inst.name)
        if any(p.is_variable for p in t.ports):
            raise Unsupported(f"variable ports on aggregator {inst.name}")
        keys = [p.name.upper() for p in t.ports if p.is_group_by]
        if not keys:
            raise Unsupported(f"aggregator {inst.name} has no group-by ports")
        up = self._from(inst, self.incoming[inst.name])
        inputs, filters = self._inputs(inst, t, up, self.incoming[inst.name])
        ref = self._input_ref(inst, inputs)
        needed = self._needed_outputs(inst)
        columns = []
        for p in t.ports:
            if not p.is_output or p.name.upper() not in needed:
                continue
            if p.is_group_by:
                sql = inputs[p.name.upper()]
            elif p.is_input or not p.expression:
                raise Unsupported(f"{inst.name}: port {p.name} is neither grouped nor aggregated")
            else:
                node = parse(p.expression)
                _check_aggregate(node, set(keys), inst.name, p.name)
                sql = self._sql(inst, node, ref, aggregates=True)
            columns.append(_alias(sql, p.name))
        return _select(columns, up, where=filters, group_by=[inputs[k] for k in keys])

    def _sql(self, inst: Instance, node: Node, ref: Callable[[str], str], *, aggregates: bool = False) -> str:
        if not aggregates:
            name = _aggregate_call(node)
            if name:
                raise Unsupported(f"{inst.name}: aggregate function {name} outside an Aggregator")
        found: list[str] = []
        sql = to_sql(node, ref=ref, param=self._param, warnings=found)
        for message in found:
            self._warn(inst, message)
        return sql

    def _param(self, name: str) -> str:
        p = self.m.parameters.get(name)
        if p is None:
            raise Unsupported(f"{self.m.name}: unknown parameter {name}")
        return self.resolver.param(p)

    # ------------------------------------------------------------ target

    def _target_select(self, inst: Instance) -> str:
        table = self.repo.targets[inst.ref_name]
        up = self._from(inst, self.incoming[inst.name])
        wired = {c.to_port: c for c in self.incoming[inst.name]}
        columns = []
        for col in table.columns:
            type_ = duckdb_type(col)
            if col.name not in wired:
                columns.append(f"cast(null as {type_}) as {ident(col.name)}")
                continue
            c = wired[col.name]
            value = f"{up}.{ident(c.from_port)}"
            if type_ in ("integer", "bigint") and self._fractional(c.from_instance, c.from_port):
                # Oracle NUMBER(p,0) rounds half away from zero, like DuckDB's round(); a plain
                # cast from double rounds half to even (4.5 -> 4).
                value = f"round({value})"
            columns.append(f"cast({value} as {type_}) as {ident(col.name)}")
        return _select(columns, up, indent="    ")

    def _fractional(self, instance: str, port: str) -> bool:
        """Whether a wired value may have a fraction: its port is decimal or double."""
        t = self.m.transformation_of(instance)
        return t.port(port).datatype.lower() in ("decimal", "double", "real")


# ---------------------------------------------------------------- variables

_SEQ = "pwc2dbt_seq"  # a sorter's row number, in sort order
_UPTO_HERE = "rows between unbounded preceding and current row"


class _PreviousRow(Exception):
    pass


@dataclass
class _Variables:
    """Variable ports of one Expression, evaluated in port order (design §3). A reference to an
    earlier variable is the current row's value, so it is inlined; to itself or a later one, it is
    the previous row's value: NULL with a TODO and a warning, or _PreviousRow when strict.
    `rendered` starts with the variables already translated (counters) and caches the rest."""

    builder: _ModelBuilder
    inst: Instance
    variables: list[Port]
    inputs: dict[str, str]
    rendered: dict[str, str]
    strict: bool

    def bind(self, at: int | None) -> Callable[[str], str]:
        """Resolver for an expression of variable number `at` (None: an output port)."""
        return lambda name: self.resolve(name, at)

    def resolve(self, name: str, at: int | None) -> str:
        key = name.upper()
        if key in self.inputs:
            return self.inputs[key]
        position = {p.name.upper(): i for i, p in enumerate(self.variables)}
        if key in position:
            j = position[key]
            if at is not None and j >= at:
                if self.strict:
                    raise _PreviousRow(name)
                at_name, name = self.variables[at].name, self.variables[j].name
                self.builder._warn(self.inst, f"{at_name} reads {name} from the previous row; not translated, it is NULL in the SQL")
                return f"null /* TODO(pwc2dbt): previous-row value of {name} */"
            if key not in self.rendered:
                v = self.variables[j]
                if not v.expression:
                    raise Unsupported(f"variable port {self.inst.name}.{v.name} has no expression")
                self.rendered[key] = self.builder._sql(self.inst, parse(v.expression), self.bind(j))
            return self.rendered[key]
        t = self.builder.m.transformation_of(self.inst.name)
        if t.has_port(name):
            raise Unsupported(f"{self.inst.name}: an expression reads output port {name}")
        raise Unsupported(f"{self.inst.name}: expression refers to unknown port {name}")


def _counter_condition(v: Port) -> Node | None:
    """c, if variable v is `IIF(c, v + 1, 1)`."""
    if not v.expression:
        return None
    try:
        node = parse(v.expression)
    except Unsupported:
        return None
    if not (isinstance(node, Call) and node.name == "IIF" and len(node.args) == 3):
        return None
    condition, increment, reset = node.args
    adds_one = (
        isinstance(increment, Binary)
        and increment.op == "+"
        and isinstance(increment.left, Ref)
        and increment.left.name.upper() == v.name.upper()
        and _is_one(increment.right)
    )
    if adds_one and _is_one(reset):
        return condition
    return None


def _is_one(n: Node) -> bool:
    return isinstance(n, Literal) and n.kind == "number" and n.value == "1"


def _counter_column(variable: str) -> str:
    return f"pwc2dbt_grp_{variable.lower()}"


# ---------------------------------------------------------------- helpers


def _alias(sql: str, port: str) -> str:
    """`sql as port`, leaving out the alias when the column already has that name."""
    name = ident(port)
    if sql == name or sql.endswith(f".{name}"):
        return sql
    return f"{sql} as {name}"


def _select(
    columns: list[str],
    source: str,
    *,
    where: list[str] = (),
    group_by: list[str] = (),
    distinct: bool = False,
    indent: str = _INDENT,
) -> str:
    outer = indent[:-4]
    sql = f"{outer}select{' distinct' if distinct else ''}\n" + ",\n".join(indent + c for c in columns) + f"\n{outer}from {source}"
    if where:
        sql += f"\n{outer}where " + f"\n{outer}  and ".join(where)
    if group_by:
        sql += f"\n{outer}group by " + ", ".join(group_by)
    return sql


def _parse_default(text: str | None) -> Node | None:
    """Parsed input-side default, or None when it is NULL / blank (PowerCenter's own default)."""
    if not text or not text.strip():
        return None
    node = parse(text)
    return None if isinstance(node, Literal) and node.kind == "null" else node


def _is_union(t: Transformation) -> bool:
    return t.attributes.get("Module Identifier") == "pmuniontrans"


def _group_cte(instance: str, group: str | None) -> str:
    return f"{instance}__{group}"


def _side(p: Port) -> str:
    return "master" if p.is_master else "detail"


def _equalities(node: Node, where: str) -> list[tuple[str, str]]:
    """`a = b AND c = d ...` as port-name pairs; anything else is unsupported."""
    match node:
        case Binary(op="AND", left=lhs, right=rhs):
            return _equalities(lhs, where) + _equalities(rhs, where)
        case Binary(op="=", left=Ref(name=a), right=Ref(name=b)):
            return [(a, b)]
    raise Unsupported(f"{where}: join condition must be port = port, ANDed; got {dump(node)}")


def _aggregate_call(node: Node) -> str | None:
    """Name of the first aggregate function in the expression, if any."""
    if isinstance(node, Call) and node.name in _AGGREGATES:
        return node.name
    for c in children(node):
        name = _aggregate_call(c)
        if name:
            return name
    return None


def _check_aggregate(node: Node, keys: set[str], inst: str, port: str, inside: bool = False) -> None:
    """Port references must be group-by ports or sit inside an aggregate; no nested aggregates."""
    if isinstance(node, Call) and node.name in _AGGREGATES:
        if inside:
            raise Unsupported(f"{inst}: nested aggregate in {port}")
        inside = True
    if isinstance(node, Ref) and not inside and node.name.upper() not in keys:
        raise Unsupported(f"{inst}: port {port} is neither grouped nor aggregated ({node.name})")
    for c in children(node):
        _check_aggregate(c, keys, inst, port, inside)


def _is_numeric(node: Node, t: Transformation) -> bool:
    """Whether a condition is a number rather than TRUE/FALSE: a numeric port, a number, arithmetic."""
    match node:
        case Literal(kind="number"):
            return True
        case Ref(name=name):
            port = next((p for p in t.ports if p.name.upper() == name.upper()), None)
            return port is not None and port.datatype.lower() in _NUMERIC_TYPES
        case Binary(op="+" | "-" | "*" | "/" | "%"):
            return True
        case Unary(op="-" | "+"):
            return True
    return False


def _no_refs(inst: Instance, port: str) -> Callable[[str], str]:
    def ref(name: str) -> str:
        raise Unsupported(f"default value of {inst.name}.{port} refers to port {name}")

    return ref
