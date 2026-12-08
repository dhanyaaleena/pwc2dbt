# pwc2dbt

Converts an Informatica PowerCenter mapping export (XML) into a dbt project for DuckDB: one model per target, derived from the XML's wiring.

- [docs/mapping-analysis.md](docs/mapping-analysis.md): what the sample export (`flowline-pwc-demo`) contains
- [docs/design.md](docs/design.md): how the converter works
- [docs/jaffle-comparison.md](docs/jaffle-comparison.md): our staging + core output vs jaffle-shop, and what in the XML causes each difference

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

The end-to-end test needs the sample XML and the jaffle-shop seeds. Neither is committed: they're cloned into `reference/`, which git ignores. Without them the test is skipped. To fetch them (pinned to the commits the analysis was written against):

```bash
./scripts/fetch_reference.sh
```

This clones `flowline-pwc-demo` (the XML), `jaffle-shop` (the seeds and comparison models) and `jaffle_shop_duckdb` (reference only). Re-running it is safe.

## Usage

```bash
.venv/bin/pwc2dbt convert path/to/export.xml --out out/
```

This writes the models, `sources.yml`, `dbt_project.yml`, a DuckDB profile and `conversion_report.md`. To run it on the jaffle-shop data, copy `reference/jaffle-shop/seeds/jaffle-data/raw_*.csv` into `out/seeds/`, then (dbt-duckdb comes with the `validate` extra):

```bash
cd out && ../.venv/bin/dbt seed --profiles-dir . && ../.venv/bin/dbt build --profiles-dir .
```

## Comparing with jaffle-shop

```bash
.venv/bin/pip install -e '.[dev,validate]'
.venv/bin/python scripts/compare_jaffle.py
```

Builds both projects under `out/compare/` and rewrites `docs/jaffle-comparison.md`. It exits 1 if a difference has no explanation in the script's `CAUSES`.
