"""Shared test setup: isolate the DB so tests never touch the real jarvis.db."""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config

config.DB_PATH = os_path = Path(tempfile.mkdtemp(prefix="jarvis_test_")) / "test.db"
config.DB_PATH = str(os_path)
