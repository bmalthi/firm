from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

check_path = Path(__file__).resolve().parents[1] / "check.py"
spec = importlib.util.spec_from_file_location("check", check_path)
check = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules[spec.name] = check
spec.loader.exec_module(check)
Check = check.Check
run_checks = check.run_checks


def test_run_checks_continues_after_failure_and_reports_optional_skip(tmp_path: Path):
    calls: list[tuple[str, ...]] = []
    messages: list[str] = []

    def runner(command, **kwargs):
        calls.append(tuple(command))
        return subprocess.CompletedProcess(command, 7 if command[0] == "broken" else 0)

    checks = (
        Check("first", ("first",)),
        Check("broken", ("broken",)),
        Check("optional", ("optional",), optional_tool="optional-tool"),
        Check("last", ("last",)),
    )

    status = run_checks(
        checks,
        root=tmp_path,
        runner=runner,
        available=lambda tool: None if tool == "optional-tool" else "/bin/tool",
        output=messages.append,
    )

    assert status == 1
    assert calls == [("first",), ("broken",), ("last",)]
    assert any(message.startswith("SKIP  optional: ") for message in messages)
    assert messages[-1] == "Results: 2 passed, 1 skipped, 1 failed"


def test_run_checks_skips_when_optional_probe_fails(tmp_path: Path):
    calls: list[tuple[str, ...]] = []
    messages: list[str] = []

    def runner(command, **kwargs):
        calls.append(tuple(command))
        return subprocess.CompletedProcess(command, 1 if command[0] == "probe" else 0)

    status = run_checks(
        (Check("fixture", ("fixture",), optional_probe=("probe", "compiler")),),
        root=tmp_path,
        runner=runner,
        output=messages.append,
    )

    assert status == 0
    assert calls == [("probe", "compiler")]
    assert messages == [
        "SKIP  fixture: probe compiler is unavailable",
        "Results: 0 passed, 1 skipped, 0 failed",
    ]


def test_required_checks_fail_for_missing_tool_and_failed_probe(tmp_path: Path):
    calls: list[tuple[str, ...]] = []
    messages: list[str] = []

    def runner(command, **kwargs):
        calls.append(tuple(command))
        return subprocess.CompletedProcess(command, 1 if command[0] == "probe" else 0)

    status = run_checks(
        (
            Check("node", ("node", "test"), optional_tool="node"),
            Check("swift", ("compile",), optional_probe=("probe",)),
            Check("remaining", ("remaining",)),
        ),
        root=tmp_path, runner=runner, available=lambda _: None,
        output=messages.append, required=True,
    )

    assert status == 1
    assert calls == [("probe",), ("remaining",)]
    assert messages[0] == "FAIL  node: node is unavailable"
    assert messages[1] == "FAIL  swift: probe is unavailable"
    assert messages[-1] == "Results: 1 passed, 0 skipped, 2 failed"


def _station_helper(root: Path, *names: str) -> Path:
    tests = root / "station-helper" / "tests"
    tests.mkdir(parents=True)
    for name in names:
        (tests / name).write_text("")
    return tests


def test_station_helper_tests_are_discovered(tmp_path):
    _station_helper(
        tmp_path,
        "test-ledger.sh", "test-alpha.sh", "LedgerTests.swift", "test_signing.py",
        "test-notarize.py", "helpers.py", "test_notes.txt", "suite.sh",
    )

    checks = {item.name: item for item in check._commands(tmp_path, build_dir=tmp_path / "out")}

    # The shared runner the suites source is not a suite of its own.
    assert {name for name in checks if name.startswith("Swift")} == {"Swift alpha", "Swift ledger"}
    assert checks["Swift alpha"].command == ("sh", "station-helper/tests/test-alpha.sh")
    assert checks["Swift ledger"].command == ("sh", "station-helper/tests/test-ledger.sh")
    assert checks["Swift ledger"].optional_probe == ("xcrun", "--find", "swiftc")
    assert checks["Station-helper Python tests"].command == (
        "uv", "run", "--locked", "pytest", "-q", "-m", "not integration",
        "station-helper/tests/test-notarize.py", "station-helper/tests/test_signing.py",
    )


def test_station_helper_python_check_is_omitted_without_python_tests(tmp_path):
    _station_helper(tmp_path, "test-ledger.sh")
    names = [item.name for item in check._commands(tmp_path, build_dir=tmp_path / "out")]
    assert "Station-helper Python tests" not in names


def test_missing_station_helper_shell_tests_fail_loudly(tmp_path):
    _station_helper(tmp_path, "test_signing.py")
    with pytest.raises(RuntimeError, match="No station-helper tests"):
        check._commands(tmp_path)


def test_package_builds_go_to_the_given_directory(tmp_path):
    build = next(
        item for item in check._commands(build_dir=tmp_path) if item.name == "Package builds"
    )
    assert build.command == ("uv", "build", "--all-packages", "--out-dir", str(tmp_path))


def test_main_builds_into_a_removed_temporary_directory(monkeypatch):
    seen = {}

    def record(checks, *, root, required):
        build = next(item for item in checks if item.name == "Package builds")
        seen["out"] = Path(build.command[-1])
        seen["existed"] = seen["out"].is_dir()
        seen["names"] = [item.name for item in checks]
        return 0

    monkeypatch.setattr(check, "run_checks", record)
    assert check.main([]) == 0
    assert seen["existed"]
    assert not seen["out"].exists()
    assert not seen["out"].is_relative_to(check.ROOT)
    assert "Console browser acceptance" not in seen["names"]


def test_main_gives_the_browser_check_a_new_removed_evidence_directory(monkeypatch):
    seen = {}

    def record(checks, *, root, required):
        browser = next(item for item in checks if item.name == "Console browser acceptance")
        seen["evidence"] = Path(browser.command[-1])
        seen["parent"] = seen["evidence"].parent.is_dir()
        seen["existed"] = seen["evidence"].exists()
        return 0

    monkeypatch.setattr(check, "run_checks", record)
    assert check.main(["--browser"]) == 0
    assert seen["parent"] and not seen["existed"]  # The check's Verdict refuses an old one.
    assert not seen["evidence"].parent.exists()
    assert not seen["evidence"].is_relative_to(check.ROOT)


def test_browser_check_is_opt_in_and_probes_offline_playwright(tmp_path):
    assert "Console browser acceptance" not in {item.name for item in check._commands()}
    browser = next(
        item for item in check._commands(browser=True, evidence_dir=tmp_path / "evidence")
        if item.name == "Console browser acceptance"
    )
    assert browser.command == (
        "uv", "run", "--locked", "--offline", "--with", "playwright", "python",
        "-m", "tools.acceptance.console_browser", "--evidence", str(tmp_path / "evidence"),
    )
    assert browser.optional_probe[:8] == (
        "uv", "run", "--locked", "--offline", "--with", "playwright", "python", "-c",
    )
    assert "chromium.executable_path" in browser.optional_probe[-1]
    compile(browser.optional_probe[-1], "<browser probe>", "exec")

    messages: list[str] = []

    def runner(command, **kwargs):
        return subprocess.CompletedProcess(command, 1)

    assert run_checks([browser], root=tmp_path, runner=runner, output=messages.append) == 0
    assert messages[0].startswith("SKIP  Console browser acceptance: uv run --locked --offline")

