"""The console browser acceptance: its firm, its preflight and the checks it declares."""

import ast
import inspect
import os
import stat
import sys

import pytest

from tools.acceptance import console_browser


def test_importing_the_check_leaves_the_import_path_as_it_was():
    assert not [entry for entry in sys.path if entry.endswith("firm-sandbox/tests")]


def test_the_synthetic_firm_is_owner_only_under_an_ordinary_umask(tmp_path):
    root = tmp_path / "firm"
    previous = os.umask(0o022)
    try:
        runtime, _analyst, _app, _control = console_browser._synthetic_firm(
            root, "127.0.0.1:1", "http://127.0.0.1:2")
    finally:
        os.umask(previous)
    for directory in (root, root / "durable"):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert runtime.store.path == (root / "durable" / "firm.sqlite3").resolve()


def test_a_run_without_playwright_is_refused_before_its_evidence_exists(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    evidence = tmp_path / "evidence"
    with pytest.raises(SystemExit) as refused:
        console_browser.main(["--evidence", str(evidence)])
    assert refused.value.code == 2
    assert not evidence.exists()  # The same command can be retried.


def test_every_check_the_run_records_is_declared_and_every_declared_one_is_recorded():
    """An undeclared check would stop the run; a declared one never recorded would fail it."""
    recorded = set()
    for node in ast.walk(ast.parse(inspect.getsource(console_browser.main))):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "report"
                and node.func.attr in {"check", "skip"}):
            name = node.args[0]
            if isinstance(name, ast.Constant):
                recorded.add(name.value)
            else:  # The per-destination screenshot checks.
                recorded |= {f"{destination}_desktop_and_narrow"
                             for destination in console_browser.DESTINATIONS}
    assert len(set(console_browser.CHECKS)) == len(console_browser.CHECKS)
    assert recorded == set(console_browser.CHECKS)
    source = inspect.getsource(console_browser.main)
    assert {f'screenshot_destination("{destination}")'
            for destination in console_browser.DESTINATIONS} <= {
        line.strip() for line in source.splitlines()}
