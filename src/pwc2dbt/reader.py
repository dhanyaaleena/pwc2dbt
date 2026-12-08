"""Parse a PowerCenter XML export into the IR (design §1)."""

from __future__ import annotations

from pathlib import Path

from pwc2dbt.ir import Repository


def read_export(xml_path: Path) -> Repository:
    raise NotImplementedError("reader.read_export")
