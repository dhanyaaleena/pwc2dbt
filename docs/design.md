# pwc2dbt design

`pwc2dbt convert <xml> --out <dir>` turns a PowerCenter export into a dbt project for DuckDB: one model per target, following the XML's wiring literally, with warnings for anything that looks suspicious. Background: [mapping-analysis.md](mapping-analysis.md).

## 1. Parse: XML → intermediate structure (`reader.py`, `ir.py`)
`ElementTree` (stdlib) loads the file into plain dataclasses:
- `Table` (source or target definition): name, owner/DBD, columns with type, precision and scale.
- `Transformation`: name, type, ports (name, port type, datatype, expression, group, sort key, group-by flag) and its attributes (join type/condition, filter, router groups, …).
- `Mapping`: its instances, connectors `(from_inst, from_port) → (to_inst, to_port)`, and parameters (`$$RUN_DATE`).

Each mapping becomes a graph of instances, with a node per instance and an edge per connector, sorted with `graphlib.TopologicalSorter`. A cycle is an error. For each target instance we take the subgraph of its ancestors. **Model resolution:** a target becomes `models/<target_name>.sql`. A source with the same name as a target in the file becomes `{{ ref() }}`. Every other source becomes `{{ source(owner, name) }}`, written out in a generated `sources.yml`. All names are lowercased.

## 2. Generate SQL: one CTE per instance (`sqlgen.py`)
Each model is a `WITH` chain in topological order. Each CTE is named after its instance and exposes that transformation's **output ports as columns, using the port names**. Every CTE starts by renaming its upstream columns via the connectors (`up.from_port AS to_port`), so expressions can use the port names unchanged. That's how cross-wired connectors come through literally. I think this is the right shape, rather than collapsing steps: the SQL reads like the mapping, each step can be debugged by selecting from its CTE, and DuckDB inlines CTEs, so performance isn't a concern. The cost is that targets sharing upstream steps (the 5 enriched targets) each repeat the shared chain. Pulling that out into ephemeral intermediate models isn't worth the time.

| Transformation | SQL |
|---|---|
| Source Qualifier | `select <ports> from {{ source/ref }}`, plus `where` for Source Filter and `distinct` for Select Distinct |
| Expression | passthroughs plus output expressions. Variable ports are inlined in declaration order (see §3) |
| Filter | `where <cond>` |
| Joiner | Normal → `detail join master`, Master Outer → `detail left join master`, Detail Outer → `master left join detail`, Full → `full join` |
| Aggregator | `group by` on group-by ports |
| Router | one CTE per *connected* output group. The condition comes from the `GROUP` element's `EXPRESSION` (whitespace stripped), not from the ports: `where <group cond>`. Each output port maps to an input port through `REF_FIELD` (`LOCATION_ID1` → `LOCATION_ID`), so the CTE selects `LOCATION_ID AS LOCATION_ID1`, and so on. A DEFAULT group gets `where not (c1) and not (c2) …`, with NULL conditions counted as false, i.e. `coalesce(c, false)`. Unconnected groups drop their rows |
| Union | `union all`, input groups mapped to output ports via `FIELDDEPENDENCY` |
| Sorter | passthrough. Its keys are kept for any later window function that needs a row order |

The final `select` lists the target's columns in definition order, each cast to its type (`varchar2`→`varchar`, `number(p,s)`→`decimal(p,s)`, `date`→`timestamp`, since Oracle dates carry a time). An unconnected column becomes `null::<type>`. Materialisation is `table`.

## 3. Expressions: a small parser (`expr.py`)
A tokenizer plus a precedence-climbing parser produce an AST: literals, port/`$$param` references, function calls, unary and binary operators (`|| * / % + - = <> != < > <= >= NOT AND OR`), and `--`/`//` comments. A visitor turns the AST into DuckDB SQL: `IIF`→`CASE WHEN`, `DECODE(x,a,r,…,d)`→`CASE x WHEN …`, `ISNULL(x)`→`(x IS NULL)`, `TRUNC(date)`→`date_trunc('day',…)`, `DATE_DIFF(a,b,'DD')`→`date_diff('day',b,a)`, `TO_CHAR/TO_DATE` with format tokens mapped to `strftime/strptime`. String functions and aggregates (`SUM/MIN/MAX/COUNT/AVG`) pass through, and `$$X` becomes `{{ var('x', '<xml default>') }}`. NULL behaviour already matches: `IIF` with a NULL condition takes the else branch, the same as `CASE`. A function or token outside the supported list raises `Unsupported`, which the caller handles as described in §5.

**Variable ports.** In PowerCenter, a reference to an *earlier* variable sees the current row's value, so we inline it (substitute its AST). That alone reproduces the `v_PREV_* = X; IIF(v_PREV = X …)` bug literally. A reference to *itself or a later* variable is state carried over from the previous row. The one pattern we recognise is a resettable counter, `v = IIF(c, v + 1, 1)`, which becomes two CTEs:
`grp = sum(case when c then 0 else 1 end) over (order by <keys> rows unbounded preceding)`, then
`v = row_number() over (partition by grp order by <keys>)`
`<keys>` are the sort keys of the nearest upstream Sorter. That's exact, including NULL resets. If the keys don't make the row order unique, we add a warning. Any other previous-row pattern becomes a `null` with a `-- TODO(pwc2dbt)` comment and a warning.

## 4. Warnings (`checks.py`)
These run on the IR. Each prints `WARN [mapping/instance] …` and is collected into `<out>/conversion_report.md`.
- **Outer join direction:** an `ISNULL()` or `'Unknown'`-style default on a port whose column traces back (through connectors and passthroughs) to the *preserved* side of an outer join, where it can never be NULL.
- **Swapped wires:** a connector `A.x → B.y` where `A` also has an output port named `y`. This catches swaps and rotations, but not legitimate renames like `ID → CUSTOMER_ID`.
- **Overwritten variable:** a variable reads an earlier variable `v = P` and also reads `P` itself, so the comparison is always true. Also any previous-row pattern (§3).
- Informational: unconnected router groups, an unused parameter file, Command tasks we skip.

## 5. What isn't supported
Lookups, Sequence Generator, Update Strategy, Normalizer, Rank, Stored Procedure, Java/Custom transformations (other than Union), mapplets, SQL overrides (SQ `Sql Query`, user-defined joins), joiners with non-equality conditions, and session-level overrides (except the target pre-SQL truncate, which maps to `table`). Workflow logic and Command tasks are ignored. Intermediate port precision is ignored; only target types are applied.

**On hitting one:** for an unsupported transformation or SQL override, the affected model is still written, but its body is `{{ exceptions.raise_compiler_error("pwc2dbt: <what> in <instance>") }}`, so it can't be built by accident. Other models are unaffected. For an unsupported function, the expression becomes `null /* TODO: <original> */` with a warning. The CLI exits **0** when everything converted (warnings are fine), **3** if any model was stubbed, and **1** on bad input. 2 is left for argparse usage errors.

**Validation (later):** load the jaffle-shop seeds as `raw.*`, `dbt build` on DuckDB, and diff staging and core against jaffle-shop. Expected differences are listed in the report.
