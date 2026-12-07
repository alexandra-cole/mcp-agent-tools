import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from data.seed_db import DB_PATH, ensure_db  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def seeded_db() -> Path:
    """Make sure data/enterprise_ops.db exists before any test runs."""
    return ensure_db(DB_PATH)
