"""Settings read from the environment, with local-dev defaults."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
SQL_DIR = Path(__file__).resolve().parent / "sql"

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://acct:acct@localhost:5433/acctsignal"
)
