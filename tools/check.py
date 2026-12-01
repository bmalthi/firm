#!/usr/bin/env python3
"""Run Firm's local, non-integration developer checks."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

Runner = Callable[..., subprocess.CompletedProcess[object]]
Availability = Callable[[str], str | None]


def _print(message: str) -> None:
    print(message, flush=True)


@dataclass(frozen=True)
class Check:
    name: str
    command: tuple[str, ...]
    optional_tool: str | None = None
    optional_probe: tuple[str, ...] | None = None


ROOT = Path(__file__).resolve().parents[1]
SWIFT_PROBE = ("xcrun", "--find", "swiftc")
BROWSER_RUN = ("uv", "run", "--offline", "--with", "playwright", "python")
# Resolves Playwright from the uv cache and confirms the Chromium the check would launch exists.
BROWSER_PROBE = (
    "import os\n"
    "from playwright.sync_api import sync_playwright\n"
    "with sync_playwright() as playwright:\n"
    "    path = os.environ.get('FIRM_ACCEPTANCE_CHROMIUM') or playwright.chromium.executable_path\n"
    "    raise SystemExit(0 if os.path.isfile(path) else 1)\n"
)


def _station_helper_tests(root: Path) -> tuple[list[Path], list[Path]]:
    tests = root / "station-helper" / "tests"
    scripts = sorted(tests.glob("test-*.sh"))
    if not scripts:
        raise RuntimeError(f"No station-helper tests (test-*.sh) found in {tests}")
    python_tests = sorted(
        path
        for path in tests.iterdir()
        if path.name.startswith(("test_", "test-")) and path.suffix == ".py"
    )
    return scripts, python_tests


def _commands(
    root: Path | None = None, *, build_dir: Path | None = None, browser: bool = False
) -> tuple[Check, ...]:
    root = ROOT if root is None else Path(root)
    if build_dir is None:
        build_dir = Path(tempfile.gettempdir()) / "firm-check-build"
    checks = [
        Check("Ruff", ("uv", "run", "ruff", "check", ".")),
        Check(
            "Python package tests",
            ("uv", "run", "pytest", "-q", "-m", "not integration"),
        ),
        Check(
            "Developer tools tests",
            ("uv", "run", "pytest", "-q", "tools/tests", "-m", "not integration"),
        ),
        Check("Package builds", ("uv", "build", "--all-packages", "--out-dir", str(build_dir))),
        Check(
            "Node console tests",
            ("node", "--test", "packages/firm-runtime/tests/web_console.test.mjs"),
            optional_tool="node",
        ),
    ]

    scripts, python_tests = _station_helper_tests(root)
    checks.extend(
        Check(
            f"Swift {script.name.removeprefix('test-').removesuffix('.sh')}",
            ("sh", script.relative_to(root).as_posix()),
            optional_tool="xcrun",
            optional_probe=SWIFT_PROBE,
        )
        for script in scripts
    )
    if python_tests:
        checks.append(
            Check(
                "Station-helper Python tests",
                (
                    "uv", "run", "pytest", "-q", "-m", "not integration",
                    *(path.relative_to(root).as_posix() for path in python_tests),
                ),
            )
        )
    checks.append(
        Check(
            "Swift station-helper build",
            (
                "sh",
                "-eu",
                "-c",
                "build_dir=$(mktemp -d \"${TMPDIR:-/tmp}/firm-station-helper-check.XXXXXX\"); "
                "trap 'rm -rf \"$build_dir\"' EXIT; "
                "FIRM_HELPER_SIGN_IDENTITY=- FIRM_HELPER_SIGN_KEYCHAIN= "
                "FIRM_HELPER_BUILD_VERSION=1 "
                "sh station-helper/build.sh \"$build_dir\" 501 502",
            ),
            optional_tool="xcrun",
            optional_probe=SWIFT_PROBE,
        )
    )
    if browser:
        checks.append(
            Check(
                "Console browser acceptance",
                (*BROWSER_RUN, "tools/acceptance/console_browser.py"),
                optional_probe=(*BROWSER_RUN, "-c", BROWSER_PROBE),
            )
        )
    return tuple(checks)


def _missing_requirement(
    check: Check,
    *,
    available: Availability,
    probe: Runner,
    root: Path,
) -> str | None:
    if check.optional_tool is not None and available(check.optional_tool) is None:
        return f"{check.optional_tool} is unavailable"
    if check.optional_probe is not None:
        try:
            result = probe(
                check.optional_probe,
                cwd=root,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as error:
            return f"{' '.join(check.optional_probe)} is unavailable ({error})"
        if result.returncode != 0:
            return f"{' '.join(check.optional_probe)} is unavailable"
    return None


def run_checks(
    checks: Iterable[Check],
    *,
    root: Path,
    runner: Runner = subprocess.run,
    available: Availability = shutil.which,
    output: Callable[[str], None] = _print,
    required: bool = False,
) -> int:
    """Run every check, continuing after failures, and return a process status."""

    failures = 0
    passed = 0
    skipped = 0
    for check in checks:
        reason = _missing_requirement(check, available=available, probe=runner, root=root)
        if reason:
            if required:
                output(f"FAIL  {check.name}: {reason}")
                failures += 1
            else:
                output(f"SKIP  {check.name}: {reason}")
                skipped += 1
            continue

        output(f"RUN   {check.name}: {' '.join(check.command)}")
        try:
            result = runner(check.command, cwd=root, check=False)
            returncode = result.returncode
        except OSError as error:
            output(f"FAIL  {check.name}: {error}")
            failures += 1
            continue
        if returncode == 0:
            output(f"PASS  {check.name}")
            passed += 1
        else:
            output(f"FAIL  {check.name} (exit {returncode})")
            failures += 1

    output(f"Results: {passed} passed, {skipped} skipped, {failures} failed")
    return 1 if failures else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--required", action="store_true",
        help="Fail instead of skipping checks when Node, the Swift toolchain, or (with "
        "--browser) offline Playwright and Chromium are unavailable",
    )
    parser.add_argument(
        "--browser", action="store_true",
        help="Also run the console browser acceptance check with offline Playwright",
    )
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="firm-check-build-") as build_dir:
        checks = _commands(ROOT, build_dir=Path(build_dir), browser=args.browser)
        return run_checks(checks, root=ROOT, required=args.required)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
