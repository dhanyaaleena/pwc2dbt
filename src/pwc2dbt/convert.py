"""Top-level pipeline: read XML -> IR -> checks -> SQL -> write dbt project."""

from __future__ import annotations

from pathlib import Path


def convert(xml_path: Path, out_dir: Path) -> int:
    """Convert `xml_path` into a dbt project under `out_dir`; returns a CLI exit code."""
    raise NotImplementedError("convert pipeline")
