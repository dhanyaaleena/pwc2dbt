"""Load the jaffle-shop seed CSVs as the export's RAW source tables, typed from the XML.

The types come from the SOURCE definitions, not from CSV sniffing: auto-detection would make
PERISHABLE a BOOLEAN, and in DuckDB `true = 'Y'` is true, which hides the IS_PERISHABLE trap
(the XML compares a varchar2 column holding 'True'/'False' with 'Y'/'1', so it is always 0).
"""

from __future__ import annotations

from pathlib import Path

from pwc2dbt.ir import Repository
from pwc2dbt.sqlexpr import ident, quote
from pwc2dbt.sqlgen import duckdb_type

SEEDS = Path(__file__).resolve().parents[1] / "reference" / "jaffle-shop" / "seeds" / "jaffle-data"


def load_sources(con, repo: Repository, seeds: Path = SEEDS) -> list[str]:
    """Create a table per source definition with a seed file (raw_x.csv for RAW_X); returns the names."""
    loaded = []
    for table in repo.sources.values():
        csv = seeds / f"{table.name.lower()}.csv"
        if not csv.exists():
            continue
        columns = ", ".join(f"cast({ident(c.name)} as {duckdb_type(c)}) as {ident(c.name)}" for c in table.columns)
        con.execute(f"create table {ident(table.name)} as select {columns} from read_csv({quote(str(csv))}, all_varchar = true)")
        loaded.append(table.name.lower())
    return sorted(loaded)
