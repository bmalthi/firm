"""Acceptance checks are modules of the `tools.acceptance` package, run with `python -m`."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parents[2]
ACCEPTANCE = REPOSITORY / "tools" / "acceptance"
NOT_CHECKS = {"__init__.py", "acceptance_common.py", "agy_protocol.py", "probe.py", "verdict.py"}
ENTRYPOINTS = sorted(path for path in ACCEPTANCE.rglob("*.py") if path.name not in NOT_CHECKS)
# Every document that tells an operator or a developer how to run a check.
DOCUMENTS = sorted({
    *ACCEPTANCE.rglob("*.md"), REPOSITORY / "tools/README.md", *REPOSITORY.glob("docs/*.md"),
})
# A named check, not a placeholder such as `tools.acceptance.mac.NAME`.
RUN_AS_MODULE = re.compile(r"python -m (tools\.acceptance(?:\.[a-z_]+)+)(?![.\w])")
RUN_AS_FILE = re.compile(r"(?:uv run|python)\b[^`\n]*?\btools/acceptance/\S+\.py")


def module(path):
    return ".".join(path.relative_to(REPOSITORY).with_suffix("").parts)


def test_acceptance_entrypoints_are_found():
    assert ENTRYPOINTS


def test_every_directory_of_checks_is_a_package():
    directories = {path.parent for path in ACCEPTANCE.rglob("*.py")}
    missing = sorted(directory for directory in directories
                     if not (directory / "__init__.py").is_file())
    assert not missing, missing
    assert (REPOSITORY / "tools" / "__init__.py").is_file()


@pytest.mark.parametrize("path", ENTRYPOINTS, ids=lambda path: str(path.relative_to(ACCEPTANCE)))
def test_acceptance_entrypoint_help(path):
    """Run the safe public entry point as documented, covering imports and argument setup."""
    result = subprocess.run(
        [sys.executable, "-m", module(path), "--help"],
        cwd=REPOSITORY,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("usage:")


def test_documents_run_each_check_as_a_module_of_the_package():
    documented, by_file = set(), []
    for document in DOCUMENTS:
        text = document.read_text(encoding="utf-8")
        documented |= set(RUN_AS_MODULE.findall(text))
        by_file += [(document.relative_to(REPOSITORY).as_posix(), line)
                    for line in RUN_AS_FILE.findall(text)]
    assert not by_file, f"run these checks with `python -m tools.acceptance...`: {by_file}"
    assert documented, "no document shows how to run a check"
    unknown = documented - {module(path) for path in ENTRYPOINTS}
    assert not unknown, f"documents run modules that are not checks: {sorted(unknown)}"
