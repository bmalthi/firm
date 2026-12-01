"""Every station-helper Swift file is compiled by a suite that tools/check.py runs."""

from __future__ import annotations

import shlex
from pathlib import Path

HELPER = Path(__file__).resolve().parents[2] / "station-helper"
TESTS = HELPER / "tests"
ALL_HELPER_SOURCES = "$helper_source/*.swift"


def _suites() -> list[Path]:
    return sorted(TESTS.glob("test-*.sh"))


def _compiled(script: Path) -> set[Path]:
    """The Swift files a suite passes to suite_compile or suite_test."""
    text = script.read_text(encoding="utf-8").replace("\\\n", " ")
    compiled = set()
    for line in text.splitlines():
        words = shlex.split(line, comments=True)
        if not words or words[0] not in {"suite_compile", "suite_test"}:
            continue
        for word in words[2:]:
            if word == ALL_HELPER_SOURCES:
                compiled.update(HELPER.glob("*.swift"))
            elif word.endswith(".swift"):
                compiled.add(HELPER / word)
    return compiled


def test_every_suite_uses_the_shared_runner():
    assert _suites()
    loose = [
        script.name for script in _suites()
        if '. "$(dirname -- "$0")/suite.sh"' not in script.read_text(encoding="utf-8")
    ]
    assert not loose, f"suites that do not source tests/suite.sh: {loose}"


def test_every_swift_source_is_compiled_by_a_suite():
    compiled = set().union(*(_compiled(script) for script in _suites()))
    missing = sorted(compiled - set(HELPER.glob("*.swift")) - set(TESTS.glob("*.swift")))
    assert not missing, f"suites compile files that do not exist: {missing}"
    sources = sorted([*HELPER.glob("*.swift"), *TESTS.glob("*.swift")])
    assert len(sources) > 2
    uncompiled = [path.relative_to(HELPER).as_posix() for path in sources if path not in compiled]
    assert not uncompiled, f"no suite compiles: {uncompiled}"
