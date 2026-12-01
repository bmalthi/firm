"""Every Python test suite runs under the one process isolation in tools.test_support.isolation.

Its contract is tested in the runtime suite (test_test_isolation.py); this checks that
no suite goes without it, or defines its own.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tools.test_support import isolation

ROOT = Path(__file__).resolve().parents[2]
SUITES = sorted(
    {path.parent for path in ROOT.glob("packages/*/tests/test_*.py")}
    | {path.parent for path in ROOT.glob("tools/tests/test_*.py")}
    | {path.parent for path in ROOT.glob("station-helper/tests/test_*.py")}
)
SHARED = {"pytest_runtest_setup", "pytest_runtest_teardown", "temporary_home", "umask"}


def test_the_suites_are_found():
    assert {suite.relative_to(ROOT).as_posix() for suite in SUITES} == {
        "packages/firm-runtime/tests", "packages/firm-sandbox/tests", "tools/tests",
        "station-helper/tests",
    }
    assert SHARED <= set(vars(isolation))


@pytest.mark.parametrize("suite", SUITES, ids=lambda suite: suite.relative_to(ROOT).as_posix())
def test_every_suite_imports_the_shared_isolation_and_defines_none_of_its_own(suite):
    tree = ast.parse((suite / "conftest.py").read_text(encoding="utf-8"))
    imported = {
        alias.name for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "tools.test_support.isolation"
        for alias in node.names
    }
    assert imported == SHARED
    defined = {
        node.name for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    assert not defined & SHARED
