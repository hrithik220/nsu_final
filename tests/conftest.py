"""Shared pytest fixtures for NeuraFlow."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from neuraflow.db import Database  # noqa: E402
from neuraflow.history import HistoryExtender  # noqa: E402
from neuraflow.ingest import Ingestor  # noqa: E402


@pytest.fixture()
def tmp_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "test.db")
    yield db
    db.close()


@pytest.fixture()
def loaded_db(tmp_db: Database) -> Database:
    """Database with the baseline Data_Pack loaded (no generated history)."""
    ing = Ingestor(tmp_db)
    ing.load_baseline()
    return tmp_db


@pytest.fixture()
def full_db(loaded_db: Database) -> Database:
    """Database with baseline + labelled synthetic history extension."""
    HistoryExtender(loaded_db).extend(days=28)
    return loaded_db
