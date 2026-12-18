import os
from pathlib import Path

import pytest

HERE = Path(__file__).parent
EXTRACT = HERE / "data" / "extract.txt"

# The Nicky Morgan transcript is not kept in the repository. Point
# JEFFERSONIC_RTF at it to run those tests.
RTF_CANDIDATES = [
    os.environ.get("JEFFERSONIC_RTF", ""),
    "/mnt/project-files/uploads/hearth/db2e1bd4-74e3-4472-8bf2-dc6de0b40fe8",
]


@pytest.fixture(scope="session")
def rtf_path():
    for p in RTF_CANDIDATES:
        if p and Path(p).exists():
            return p
    pytest.skip("Nicky Morgan RTF not available (set JEFFERSONIC_RTF)")
