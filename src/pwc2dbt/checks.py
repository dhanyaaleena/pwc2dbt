"""Warnings for suspicious constructs: join direction, swapped wires, overwritten variables (design §4)."""

from __future__ import annotations

from dataclasses import dataclass

from pwc2dbt.ir import Mapping


@dataclass
class Finding:
    mapping: str
    instance: str
    message: str

    def __str__(self) -> str:
        return f"WARN [{self.mapping}/{self.instance}] {self.message}"


def run_checks(mapping: Mapping) -> list[Finding]:
    raise NotImplementedError("checks.run_checks")
