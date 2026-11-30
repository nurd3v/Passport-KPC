"""Isolate every test process from the developer's configured database."""
import os
import tempfile
from pathlib import Path

_test_root = tempfile.TemporaryDirectory(prefix="compas-tests-")
TEST_ROOT = Path(_test_root.name)
os.environ["DATABASE_URL"] = f"sqlite:///{(TEST_ROOT / 'unit.sqlite').as_posix()}"
os.environ["SECRET_KEY"] = "unit-test-secret-not-for-production"
