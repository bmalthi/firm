"""The root and package pytest tables apply one warning policy and one set of markers.

pytest reads the nearest pyproject.toml with a pytest table, so a run by a package path
uses that package's table rather than the root's.
"""

import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TABLES = ["pyproject.toml", "packages/firm-runtime/pyproject.toml",
          "packages/firm-sandbox/pyproject.toml"]


def options(path):
    return tomllib.loads((ROOT / path).read_text())["tool"]["pytest"]["ini_options"]


@pytest.mark.parametrize("key", ["filterwarnings", "markers"])
def test_every_pytest_table_agrees(key):
    root = options(TABLES[0])[key]
    assert root
    for path in TABLES[1:]:
        assert options(path)[key] == root, path


def test_warnings_are_errors_apart_from_named_ignores():
    first, *rest = options(TABLES[0])["filterwarnings"]
    assert first == "error"
    assert all(entry.startswith("ignore:") for entry in rest)
