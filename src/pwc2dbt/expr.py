"""PowerCenter expression language: tokenizer, parser and DuckDB SQL emitter (design §3)."""

from __future__ import annotations


class Unsupported(Exception):
    """Raised for functions or syntax the translator does not handle."""


def to_sql(expression: str) -> str:
    raise NotImplementedError("expr.to_sql")
