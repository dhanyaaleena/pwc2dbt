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

## Usage

```bash
.venv/bin/pwc2dbt convert path/to/export.xml --out out/
```

Reference repos (sample XML, jaffle-shop) are cloned into `reference/`, which is git-ignored.
