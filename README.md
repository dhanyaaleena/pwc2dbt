# pwc2dbt

Converts an Informatica PowerCenter export (XML) into a dbt project for DuckDB: one model per target table, following the XML's wiring literally. Where the XML looks wrong, the output still does what the XML says, and the converter prints a warning.

On the sample export, all 16 targets convert and `dbt build` passes. Every difference between our staging and core models and jaffle-shop's traces back to something in the XML ([docs/jaffle-comparison.md](docs/jaffle-comparison.md)). The XML has deliberate mistakes in it. The converter copies them on purpose, and prints a warning wherever the XML shows something suspicious (23 warnings on this export).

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

## How I built it with the agent

I built this with Claude Code: one agent session wrote the code, and I used another session to help me review its work. The specific findings in my prompts (for example the 580 port count, the 9 orders that round differently and DuckDB's year pivot) came from that review session's checks, which are in [docs/review-checks.md](docs/review-checks.md). The builder conversation is in [agent-transcript.md](agent-transcript.md). My prompts in it are verbatim; tool output and the model's reasoning are left out.

### Process

1. **Understand before coding.** I'd never used PowerCenter, so the first prompt asked only for an analysis of the XML, no code ([docs/mapping-analysis.md](docs/mapping-analysis.md)). I checked its main claims against the XML and the seed data before building on it.
2. **Design first.** A one-page design ([docs/design.md](docs/design.md)). I read it against the XML and sent back the gaps before any converter code was written.
3. **Small steps.** One piece per prompt: the reader, the expression parser, expressions to SQL, then the transformations one or two at a time. Each step had its own tests and was committed before the next.
4. **Check the agent's claims.** Short scripts against the XML, the data and DuckDB, kept in [docs/review-checks.md](docs/review-checks.md). Several of them changed the code.
5. **Run it for real.** `dbt build` on the jaffle-shop seeds, then a script that compares our output with jaffle-shop. Every difference has to trace back to something in the XML ([docs/jaffle-comparison.md](docs/jaffle-comparison.md)).
6. **Fresh clone.** The review session followed the README from a fresh clone to make sure the steps work as written.
7. **Simplify.** I asked the agent to list anything over-engineered, chose which changes to make, and required the converted output to stay byte-identical.
8. **Second review.** I had the builder start a subagent that hadn't written the code to review the whole repo. Each error it found was fixed with a test.

### Where the agent got things wrong

I had another agent session review each step against the XML and the seed data before I moved on. Most of these were caught that way, by re-deriving a number independently or running an edge case in DuckDB. The queries are in [docs/review-checks.md](docs/review-checks.md).

**Wrong facts**
- **A port count.** It quoted 586 input/output ports with a blank default. I count 580 in the XML; it had added up its own numbers wrong.

**Gaps in the design**
- **Router.** The first design didn't say how router outputs map back to inputs (`REF_FIELD`), or that group conditions live on the `GROUP` element, not on the ports.
- **The counter's sort order.** It ignored the Sorter's case-insensitive and nulls-low settings, although it claimed the translation was exact.
- **Tests.** There was no test plan, and the end-to-end test would have skipped silently for anyone cloning the repo, because the reference data is git-ignored. That led to `scripts/fetch_reference.sh`.

**Semantics that were quietly wrong**
- **Sources keyed by name only.** In PowerCenter a source is unique per database definition (`DBDNAME`), so a valid export with two `CUSTOMERS` tables would have been rejected.
- **ERROR defaults.** It planned to ignore all 129 `ERROR(...)` port defaults. 127 are on output ports, where that's fine. 2 are on input/output ports, where the default means "skip rows where this input is NULL". These now become a `NOT NULL` filter at that step's input.
- **Two-digit years.** `YY` and `RR` both became DuckDB's `%y`, which reads 00–68 as 20xx. PowerCenter splits the century differently for both. It's correct for this data (2024–25), but older dates would be off by a century, so it now warns.
- **Rounding.** Casting a double to an integer in DuckDB rounds half to even (4.5 → 4). Oracle `NUMBER(p,0)` rounds half away from zero. Because of the swapped wires, dollar values land in an integer column, and 9 orders came out different from Oracle. Fixed with `round()` before the cast.
- **Seed types.** The test loaded the seeds with auto-detected types, so `perishable` became a BOOLEAN. In DuckDB `true = 'Y'` is true, so the validation would have hidden the `IS_PERISHABLE` trap instead of showing it. Seeds are now typed from the XML's `SOURCE` definitions.

**Found by running it**
- **Filter.** Neither the design nor my step plan included the Filter transformation. The first full `dbt build` showed `store_daily_kpis` as a stub, which is how it was found.
- **The README.** The draft claimed tied sort keys are numbered "in an arbitrary but fixed order". Nothing makes it fixed, and the warning for non-unique sort keys that the design promised was never built.
- **Fresh clone.** Following the README from a fresh clone showed that its `cd out` broke the commands after it, and that the comparison doc changed on every run.

**Found by a second review**
- **Seven errors that don't show on the sample export.** A subagent that hadn't written the code reviewed the finished repo. It found, for example, a joiner default applied after the outer join, unquoted names that broke `dbt parse`, a `{` in a string breaking Jinja, and old models left in `--out`. Each was fixed with a test (check 8 in [docs/review-checks.md](docs/review-checks.md)).

**Caught by the agent's own tests**
- **Select Distinct.** The Source Qualifier selected every port, not just the wired ones, so `Select Distinct` compared an unwired column. A fixture test caught it.

**What worked well**
- **The analysis.** Before any code existed, it found every trap in the XML: backwards joins, swapped wires, variable ports in the wrong order, and the `'Y'`/`'1'` test against `True`/`False` data. I checked each claim against the XML and the data, and all of them held.

### The first prompt

> so i have a take home for a product engineer interview. i need to build a tool that converts an informatica powercenter mapping (exported as xml) into an equivalent dbt model. they want the dbt model derived from the xml, not just hardcoding the jaffle shop output, since there judging the conversion logic. its meant to be around 4 hrs of work. ive never used powercenter so i want to properly understand the xml first before we write anything
>
> sample xml is here https://github.com/infinitelambda/flowline-pwc-demo
> its based on the dbt jaffle shop project, we'll compare against it later https://github.com/dbt-labs/jaffle_shop_duckdb
>
> can you clone both into a reference/ folder (gitignore it) and go through the xml. no code yet. write up what you find in docs/mapping-analysis.md
> - what the mapping actualy does, sources to targets
> - every transformation in order - type, ports, expressions and the settings that change behaviour (join type, join condition, filter, group by, lookups etc)
> - how the instances connect to eachother, a mermaid diagram would help
> - which powercenter functions show up and what they would be in sql
> - how this lines up with the jaffle shop models and where they differ
>
> if anything in the xml is unclear just say so dont guess. also check if python 3 is setup on here, thats what im planning to use

All the later prompts are in [agent-transcript.md](agent-transcript.md), in order.

## Docs

- [docs/mapping-analysis.md](docs/mapping-analysis.md): what the sample export contains, including its traps
- [docs/design.md](docs/design.md): how the converter works
- [docs/jaffle-comparison.md](docs/jaffle-comparison.md): our staging + core output against jaffle-shop, and the XML cause of each difference
- [docs/review-checks.md](docs/review-checks.md): the checks run against the XML and the data to verify the agent's claims, and what each one changed
