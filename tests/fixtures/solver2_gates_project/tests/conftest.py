"""Fixture project conftest: golden and data fixtures (ancestor conftest pin)."""

import json
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def golden() -> dict:
    return json.loads((PROJECT_ROOT / "golden/expected.json").read_text())


@pytest.fixture
def numbers() -> dict:
    return json.loads((PROJECT_ROOT / "data/numbers.json").read_text())
