# pwc2dbt

Converts an Informatica PowerCenter mapping export (XML) into a dbt project for DuckDB: one model per target, derived from the XML's wiring.

- [docs/mapping-analysis.md](docs/mapping-analysis.md): what the sample export (`flowline-pwc-demo`) contains
- [docs/design.md](docs/design.md): how the converter works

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
