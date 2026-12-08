from pathlib import Path

import pytest

from pwc2dbt.ir import Repository
from pwc2dbt.reader import read_export

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_XML = ROOT / "reference" / "flowline-pwc-demo" / "FLOWLINE_DEMO_JAFFLESHOP.xml"


@pytest.fixture(scope="session")
def sample_repo() -> Repository:
    """The real flowline export. Lives in git-ignored reference/: run scripts/fetch_reference.sh."""
    if not SAMPLE_XML.is_file():
        pytest.skip("sample XML missing; run ./scripts/fetch_reference.sh")
    return read_export(SAMPLE_XML)
