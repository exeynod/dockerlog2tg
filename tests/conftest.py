"""Test setup for dockerlog2tg.

monitor.py reads TG_BOT_TOKEN and TG_CHAT_ID from os.environ at import
time (raises KeyError otherwise). Set placeholders so the module imports
cleanly under pytest. Real network calls are mocked in each test.
"""
import os
import sys
from pathlib import Path

# Ensure the project root is on sys.path so `import monitor` works.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("TG_BOT_TOKEN", "test:fake-token")
os.environ.setdefault("TG_CHAT_ID", "12345")

import pytest

import monitor


@pytest.fixture(autouse=True)
def _reset_dedup():
    """The Dedup instance is module-level — reset before/after each test
    so dedup state from one test doesn't leak into another."""
    monitor.dedup.seen.clear()
    yield
    monitor.dedup.seen.clear()
