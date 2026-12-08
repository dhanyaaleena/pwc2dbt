# pwc2dbt design

`pwc2dbt convert <xml> --out <dir>` turns a PowerCenter export into a dbt project for DuckDB: one model per target, following the XML's wiring literally, with warnings for anything that looks suspicious. Background: [mapping-analysis.md](mapping-analysis.md).

## 1. Parse: XML → intermediate structure (`reader.py`, `ir.py`)
`ElementTree` (stdlib) loads the file into plain dataclasses:
- `Table` (source or target definition): name, owner/DBD, columns with type, precision and scale.
- `Transformation`: name, type, ports (name, port type, datatype, expression, group, sort key, group-by flag) and its attributes (join type/condition, filter, router groups, …).
- `Mapping`: its instances, connectors `(from_inst, from_port) → (to_inst, to_port)`, and parameters (`$$RUN_DATE`).

Each mapping becomes a graph of instances, with a node per instance and an edge per connector, sorted with `graphlib.TopologicalSorter`. A cycle is an error. For each target instance we take the subgraph of its ancestors. **Model resolution:** a target becomes `models/<target_name>.sql`. A source with the same name as a target in the file becomes `{{ ref() }}`. Every other source becomes `{{ source(owner, name) }}`, written out in a generated `sources.yml`. All names are lowercased.

**Output project.** `models/<target>.sql` (with the model's warnings as comments at the top), `models/sources.yml`, `dbt_project.yml` (models as tables; seed `column_types` from the XML `SOURCE` definitions, and `+schema: <owner>` so seeds land where `source()` looks), a `generate_schema_name` macro that uses a custom schema as is, `profiles.yml` for a local DuckDB file, and `conversion_report.md`. `source()` isn't linked to seeds in dbt's DAG, so the seeds have to be loaded with `dbt seed` before `dbt build`.

## 2. Generate SQL: one CTE per instance (`sqlgen.py`)
Each model is a `WITH` chain in topological order. Each CTE is named after its instance and exposes that transformation's **output ports as columns, using the port names**. An input port reads the upstream column it is wired to (`up.from_port`), so cross-wired connectors come through literally. Only output ports wired onward are emitted. I think this is the right shape, rather than collapsing steps: the SQL reads like the mapping, each step can be debugged by selecting from its CTE, and DuckDB inlines CTEs, so performance isn't a concern. The cost is that targets sharing upstream steps (the 5 enriched targets) each repeat the shared chain. Pulling that out into ephemeral intermediate models isn't worth the time.

| Transformation | SQL |
|---|---|
| Source Qualifier | `select <ports> from {{ source/ref }}`, plus `distinct` for Select Distinct. Like PowerCenter's generated query, it selects only the ports wired onward, which matters for `distinct` |
| Expression | passthroughs plus output expressions. Variable ports are inlined in declaration order (see §3) |
| Filter | `where <cond>` |
| Joiner | Normal → `detail join master`, Master Outer → `detail left join master`, Detail Outer → `master left join detail`, Full → `full join`. Conditions are `port = port`, ANDed. NULL keys never match, as in PowerCenter. A constant default on a key port becomes `coalesce`; `Case Sensitive String Comparison = NO` adds `lower()` to string keys |
| Aggregator | `group by` on the group-by ports. Each output is a group-by port or an expression whose port references all sit inside an aggregate (`SUM/AVG/MIN/MAX/COUNT`, incl. `COUNT(*)` and `SUM(IIF(…))`). Anything else (PowerCenter returns the last row's value), nested aggregates, and aggregators without group-by ports are unsupported. Aggregates outside an Aggregator are unsupported |
| Router | one CTE per *connected* output group. The condition comes from the `GROUP` element's `EXPRESSION` (whitespace stripped), not from the ports: `where <group cond>`. Each output port maps to an input port through `REF_FIELD` (`LOCATION_ID1` → `LOCATION_ID`), so the CTE selects `LOCATION_ID AS LOCATION_ID1`, and so on. A DEFAULT group gets `where not (c1) and not (c2) …`, with NULL conditions counted as false, i.e. `coalesce(c, false)`. Unconnected groups drop their rows, with a warning. A row matching several groups comes out once per group |
| Union (`Module Identifier = pmuniontrans`) | `union all` of the connected input groups in group order, input ports mapped to output ports via `FIELDDEPENDENCY` |
| Sorter | passthrough (`Distinct` → `select distinct` over all its ports). Its keys are kept for any later window function that needs a row order |

**Port default values.** On an input or input/output port, the default value applies only to NULL input:
- `ERROR(...)` skips the row (PowerCenter logs it as an error).
- A constant replaces the NULL.
- `ABORT(...)` stops the session.

We apply the default in that transformation's own CTE, on its input, where the upstream column is renamed: `ERROR` becomes `where up.from_port is not null` and a constant becomes `coalesce(up.from_port, <const>)`. It never goes at the end of the model: the row has to be gone before any later join, aggregate or counter sees it. `ABORT` is unsupported (§5).

On output ports the default only applies when the port hits a transformation error, so we ignore it. The export has 127 of these, all `ERROR(...)`.

The final `select` lists the target's columns in definition order, each cast to its type (`varchar2`→`varchar`, `number(p,s)`→`decimal(p,s)` (scale 0: `integer` up to 9 digits, `bigint` up to 18), `date`→`timestamp`, since Oracle dates carry a time). An unconnected column becomes `null::<type>`. Materialisation is `table`.

## 3. Expressions: a small parser (`expr.py`, `sqlexpr.py`)
A tokenizer plus a precedence-climbing parser produce an AST: literals, port/`$$param` references, function calls, unary and binary operators (`|| * / % + - = <> != < > <= >= NOT AND OR`), and `--`/`//` comments. A visitor turns the AST into DuckDB SQL: `IIF`→`CASE WHEN`, `DECODE(x,a,r,…,d)`→`CASE x WHEN …`, `ISNULL(x)`→`(x IS NULL)`, `TRUNC(date)`→`date_trunc('day',…)`, `DATE_DIFF(a,b,'DD')`→`(epoch_us(a) - epoch_us(b)) / 86400000000` (PowerCenter returns a fractional double; months and years are unsupported), `a || b` ignores one NULL side, `TO_CHAR/TO_DATE` with format tokens mapped to `strftime/strptime`. String functions and aggregates (`SUM/MIN/MAX/COUNT/AVG`) pass through, and `$$X` becomes `{{ var('x', '<xml default>') }}`. NULL behaviour already matches: `IIF` with a NULL condition takes the else branch, the same as `CASE`. A function or token outside the supported list raises `Unsupported`, which the caller handles as described in §5.

**Variable ports.** In PowerCenter, a reference to an *earlier* variable sees the current row's value, so we inline it (substitute its AST). That alone reproduces the `v_PREV_* = X; IIF(v_PREV = X …)` bug literally. A reference to *itself or a later* variable is state carried over from the previous row. The one pattern we recognise is a resettable counter, `v = IIF(c, v + 1, 1)` with `c` reading only the current row, in an Expression fed directly by a Sorter. The Sorter numbers its rows, `pwc2dbt_seq = row_number() over (order by <keys>)`, then two windows follow it:
`grp = sum(case when c then 0 else 1 end) over (order by pwc2dbt_seq rows unbounded preceding)` (in a `<exp>__groups` CTE, after the expression's input filters), then
`v = row_number() over (partition by grp order by pwc2dbt_seq)`.
Both order by the same row number, so rows with equal keys are counted in the same order in both. `<keys>` are the Sorter's sort keys, in port order with their direction. Two Sorter settings change the `ORDER BY`. **Case Sensitive = NO**: each string key becomes `lower(k), k`, where the trailing `k` only makes ties between case variants deterministic. **Null Treated Low**: YES → `NULLS FIRST` for ASC and `NULLS LAST` for DESC; NO → the reverse. We always write the null order out, rather than relying on DuckDB's default. The session sort order is `Binary`, which matches DuckDB's default byte-wise collation, so no `COLLATE` is needed. That's exact, including NULL resets (a NULL `c` is not TRUE) and the start value 0. Whether the keys make the order unique can't be known from the XML; in the sample they end in the order id. Any other previous-row pattern becomes a `null` with a `-- TODO(pwc2dbt)` comment and a warning.

## 4. Warnings (`checks.py`)
These run on the IR. Each prints `WARN [mapping/instance] …` and is collected into `<out>/conversion_report.md`.
- **Outer join direction:** an `ISNULL()` or `'Unknown'`-style default on a port whose column traces back (through connectors and passthroughs) to the *preserved* side of an outer join, where it can never be NULL.
- **Swapped wires:** a connector `A.x → B.y` where `A` also has an output port named `y`. This catches swaps and rotations, but not legitimate renames like `ID → CUSTOMER_ID`.
- **Overwritten variable:** a variable reads an earlier variable `v = P` and also reads `P` itself, so the comparison is always true. Also any previous-row pattern (§3).
- **Skipped NULLs:** an input default of `ERROR` drops rows with a NULL in that column. PowerCenter reports these as errors; the converted SQL drops them silently. In the sample this applies to `EXP_LOCATIONS.TAX_RATE` and `EXP_ORDER_ITEMS.ORDER_ID`.
- **Two-digit years:** a `TO_DATE` format with `YY` or `RR`. PowerCenter picks the century relative to the year the session runs; DuckDB's `%y` uses a fixed pivot (00–68 → 20xx).
- Informational: unconnected router groups, an unused parameter file, Command tasks we skip.

## 5. What isn't supported
Lookups, Sequence Generator, Update Strategy, Normalizer, Rank, Stored Procedure, Java/Custom transformations (other than Union), mapplets, SQL overrides (SQ `Sql Query`, user-defined joins, Source Filter: all SQL in the source database's dialect), joiners with non-equality conditions, `ABORT` input defaults, and session-level overrides (except the target pre-SQL truncate, which maps to `table`). Workflow logic and Command tasks are ignored. Intermediate port precision is ignored; only target types are applied.

**On hitting one:** for an unsupported transformation or SQL override, the affected model is still written, but its body is `{{ exceptions.raise_compiler_error("pwc2dbt: <what> in <instance>") }}`, so it can't be built by accident. Other models are unaffected. For an unsupported function, the expression becomes `null /* TODO: <original> */` with a warning. The CLI exits **0** when everything converted (warnings are fine), **3** if any model was stubbed, and **1** on bad input. 2 is left for argparse usage errors.

## 6. Testing (pytest; `duckdb` added to the `dev` extra)
- **Expressions (unit):** a table of PowerCenter expression → expected SQL, plus a handful that are actually *evaluated* in in-memory DuckDB to check semantics, not just text: `IIF` with a NULL condition, `DATE_DIFF` argument order, `DECODE` default, integer division. Malformed input or an unknown function must raise `Unsupported`.
- **Per transformation (DuckDB):** a small helper (`tests/xmlfixture.py`) builds a minimal `POWERMART` XML in code: a source, one transformation under test, a target. The test converts it, loads a few hand-written input rows into DuckDB, runs the generated SQL and compares the output rows. Running it outside dbt works because `sqlgen` takes a resolver that renders `ref`/`source`/`var` as plain table names. There's one fixture per supported type (SQ, Expression incl. inlined variables and an `ERROR` input default feeding an Aggregator, to show the row is gone before the aggregate, Filter, Aggregator, Router with `REF_FIELD` + DEFAULT, Union, Sorter + counter incl. case/null ordering), one per join type, one per warning (each must fire, and a clean fixture must produce none), and one unsupported transformation (stub model, exit code 3).
- **End to end (real XML):** convert `FLOWLINE_DEMO_JAFFLESHOP.xml`, load the jaffle-shop seeds as `raw.*`, typed from the XML `SOURCE` definitions (`column_types` in the seeds config; CSV type sniffing would turn `PERISHABLE` into a boolean and hide the `'Y'` comparison trap), `dbt build` on DuckDB. Asserts: all 16 models build; the warnings match a checked-in expected list; key facts from the analysis hold (e.g. `orders` has 61,465 rows because of the reversed join, `customers` has 935, `unique_customers` is all 0). A separate script diffs staging + core against jaffle-shop and writes the differences into the report. The input data lives in the git-ignored `reference/`, so this test is marked `e2e` and skips when it's missing. `scripts/fetch_reference.sh` fetches it, pinned to the analysed commits.
