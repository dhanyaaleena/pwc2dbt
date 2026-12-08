"""Generate one dbt model (a CTE chain) per target instance (design §2)."""

from __future__ import annotations

from pwc2dbt.ir import Mapping, Repository


def model_sql(repo: Repository, mapping: Mapping, target_instance: str) -> str:
    raise NotImplementedError("sqlgen.model_sql")
