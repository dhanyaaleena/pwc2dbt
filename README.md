# pwc2dbt

Converts an Informatica PowerCenter export (XML) into a dbt project for DuckDB: one model per target table, following the XML's wiring literally. Where the XML looks wrong, the output still does what the XML says, and the converter prints a warning.

It has only been tested against one export, the `flowline-pwc-demo` sample. Other exports will likely hit constructs it doesn't handle yet.

## Running it

Needs Python 3.12.

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev,validate]'    # validate = dbt-duckdb, only needed to run the output
./scripts/fetch_reference.sh                  # sample XML + jaffle-shop seeds into reference/ (git-ignored)
```

Convert:

```bash
.venv/bin/pwc2dbt convert reference/flowline-pwc-demo/FLOWLINE_DEMO_JAFFLESHOP.xml --out out
```

This writes `out/models/*.sql`, `sources.yml`, `dbt_project.yml`, a DuckDB `profiles.yml` and `conversion_report.md`, and prints the warnings. Exit code: 0 all converted, 3 some models stubbed, 1 bad input.

Run the output on the jaffle-shop data (seeds first: dbt doesn't order `source()` after seeds):

```bash
cp reference/jaffle-shop/seeds/jaffle-data/raw_*.csv out/seeds/
(cd out && ../.venv/bin/dbt seed --profiles-dir . && ../.venv/bin/dbt build --profiles-dir .)
```

To browse the result (the lineage graph from sources to marts, each model's SQL and its columns), run dbt's docs site. It keeps running until you stop it with Ctrl+C:

```bash
(cd out && ../.venv/bin/dbt docs generate --profiles-dir . && ../.venv/bin/dbt docs serve --profiles-dir .)
```

Tests, and the comparison with jaffle-shop:

```bash
.venv/bin/pytest                              # tests using the sample XML or seeds skip without reference/
.venv/bin/python scripts/compare_jaffle.py    # rewrites docs/jaffle-comparison.md
```

## Checking it worked

On the sample export, the three steps above should give:

| Step | Success |
|---|---|
| Convert | exit 0, 16 models written, 0 stubbed, 23 warnings (the XML's traps) |
| `dbt seed` + `dbt build` | `PASS=6`, then `PASS=22`, no errors |
| `pytest` | all tests pass |

The comparison script is a further check: every difference from jaffle-shop should have a cause in the XML, so it should report 0 unexplained.

## Assumptions

- **Literal, not intended.** The SQL does what the XML wires up, even where it is clearly a mistake (swapped cents/dollars columns, backwards outer joins, variable ports in the wrong order). These are flagged as warnings, never fixed.
- **One model per target.** Several instances of one target in a mapping are combined with `union all`; a target loaded by two mappings is an error. A source that is also a target in the export becomes `ref()`; every other source becomes `source(owner, table)`, or `source(dbd, table)` when it has no owner (flat files). The match is by table name only, so a source in another schema that happens to share a target's name would be wired to that model by mistake.
- **DuckDB types from the Oracle target definitions.** `number(p,0)` becomes integer/bigint, `date` becomes timestamp, names are lowercased, 1/0 flags stay integers. Only the target column types are applied.
- **Seeds are typed from the XML `SOURCE` definitions**, not sniffed from the CSV.
- **`$$RUN_DATE`** becomes `var('run_date')`, defaulting to the value in the XML.
- **The session sort order is Binary**, which is DuckDB's default.

## Not handled

- **Transformations:** Lookup, Sequence Generator, Update Strategy, Normalizer, Rank, Stored Procedure, Java and other Custom transformations (except Union), and mapplets.
- **SQL overrides on the Source Qualifier:** `Sql Query`, user-defined join, Source Filter.
- **Joiners:** conditions other than `port = port` ANDed together.
- **Aggregators:** a port that is neither grouped nor aggregated, and aggregators without group-by ports.
- **Expressions:**
  - functions outside the supported list
  - `DATE_DIFF` in months or years, and `TRUNC` on numbers
  - `ABORT` defaults
- **Previous-row variables:** only one pattern is recognised, a resettable counter (`v = IIF(c, v + 1, 1)`) right after a Sorter. Anything else becomes `NULL` with a TODO comment and a warning.
- **The workflow, sessions and parameter files:** ignored. Session-level overrides aren't applied.

An unsupported construct turns the whole model into a stub that fails when dbt compiles it. The other models still build.

## Where the output is most likely wrong

- **Intermediate precision.** Depending on the session's high-precision setting, PowerCenter can round values to each port's declared precision and scale along the way. We only cast at the target, so totals that go through, say, a `decimal(12,0)` port can differ.
- **Rows PowerCenter would skip.** A transformation error (bad date string, divide by zero) skips the row in PowerCenter and logs it. In the SQL, a bad date fails the whole model, and `/ 0` gives infinity instead of an error. An `ERROR()` input default drops the row silently, with a warning.
- **Two-digit years.** `TO_DATE` with `YY`/`RR` picks the century differently in DuckDB (fixed pivot at 69) and PowerCenter (relative to the year the session runs). This raises a warning.
- **Previous-row counters.** They are only exact if the Sorter keys give a unique row order. With ties, rows with equal keys can be numbered in any order, and that order can change between runs. The design called for a warning when the keys aren't unique, but it was never built.
- **Warnings don't follow the data.** A warning is only attached to the model of the mapping where the problem is, such as the swapped wires in `stg_orders`. Later models that read it through `ref()` inherit the wrong values without a warning of their own: `customers.lifetime_spend` is 100 times too big, and its model says nothing about why.
- **Data that isn't shaped like the sample.** In Oracle an empty string is NULL, but not in DuckDB. Values are compared as stored, so the XML's `'Y'`/`'1'` test on a column holding `'True'` is always false, as it is in this export.

## Docs

- [docs/mapping-analysis.md](docs/mapping-analysis.md): what the sample export contains, including its traps
- [docs/design.md](docs/design.md): how the converter works
- [docs/jaffle-comparison.md](docs/jaffle-comparison.md): our staging + core output against jaffle-shop, and the XML cause of each difference
- [docs/review-checks.md](docs/review-checks.md): the checks run against the XML and the data to verify the agent's claims, and what each one changed
