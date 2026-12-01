"""Process isolation for Firm's test suites, the one definition every suite imports.

A developer's shell reaches a test through the process it runs in: proxy variables
route the host's own loopback requests elsewhere, provider and Firm variables point at
real logins and paths, and a umask or working directory left by an earlier test changes
what a later one creates. So each test starts from an environment built from an
allowlist (``PATH``, ``TMPDIR``, the locale, and a fresh ``HOME``) at umask 022, and
after it the process is put back. A test that leaves the umask, the working directory or
the environment changed fails by name: change them through ``monkeypatch`` or the
``umask`` fixture here, or run the code that changes them in a child process.

Tests marked ``integration`` boot real VMs from the developer's real home and take
their settings from ``FIRM_*`` variables, so they keep the developer's environment and
umask; what they leave changed is reported and put back all the same.

This module lives in ``tools.test_support`` so that both package suites and the
repository's tools and station-helper suites share one definition that no installed
package carries; the root pytest configuration puts the repository on their path.

A suite's ``conftest.py`` imports the hooks and the fixtures::

    from tools.test_support.isolation import (  # noqa: F401
        pytest_runtest_setup,
        pytest_runtest_teardown,
        temporary_home,
        umask,
    )
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest

PASSED = frozenset({"PATH", "TMPDIR", "LANG"})
PASSED_PREFIXES = ("LC_",)
UMASK = 0o022
# pytest sets this itself for each phase of the running test.
PYTEST_OWN = "PYTEST_CURRENT_TEST"


def isolated_environment(environment: dict[str, str], home: Path) -> dict[str, str]:
    """The allowlisted part of ``environment``, with ``home`` as HOME."""
    kept = {
        name: value
        for name, value in environment.items()
        if name in PASSED or name.startswith(PASSED_PREFIXES) or name == PYTEST_OWN
    }
    return {**kept, "HOME": str(home)}


def _current_directory() -> str | None:
    try:
        return os.getcwd()
    except FileNotFoundError:  # A test removed the directory it moved into.
        return None


def _current_umask() -> int:
    mask = os.umask(UMASK)
    os.umask(mask)
    return mask


@dataclass(frozen=True)
class ProcessState:
    """The parts of the process a test can change for every later test."""

    environment: dict[str, str]
    umask: int
    directory: str | None

    @classmethod
    def current(cls) -> ProcessState:
        return cls(dict(os.environ), _current_umask(), _current_directory())

    def apply(self) -> None:
        own = os.environ.get(PYTEST_OWN)
        os.environ.clear()
        os.environ.update(self.environment)
        if own is not None:
            os.environ[PYTEST_OWN] = own
        os.umask(self.umask)
        if self.directory is not None:
            os.chdir(self.directory)

    def changes(self, later: ProcessState) -> list[str]:
        """What differs in ``later``, by name only: values may be secrets."""
        found = []
        if later.umask != self.umask:
            found.append(f"umask {self.umask:#05o} -> {later.umask:#05o}")
        if later.directory != self.directory:
            found.append(f"working directory {self.directory} -> {later.directory}")
        names = (self.environment.keys() | later.environment.keys()) - {PYTEST_OWN}
        for name in sorted(names):
            if name not in later.environment:
                found.append(f"environment variable {name} removed")
            elif name not in self.environment:
                found.append(f"environment variable {name} set")
            elif later.environment[name] != self.environment[name]:
                found.append(f"environment variable {name} changed")
        return found


_BEFORE = pytest.StashKey[ProcessState]()
_START = pytest.StashKey[ProcessState]()
_HOME = pytest.StashKey[Path]()
_HOMES = pytest.StashKey[Path]()


def _homes(config: pytest.Config) -> Path:
    """One temporary directory per run holding every test's HOME."""
    if _HOMES not in config.stash:
        directory = tempfile.TemporaryDirectory(prefix="firm-test-homes-")
        config.add_cleanup(directory.cleanup)
        config.stash[_HOMES] = Path(directory.name)
    return config.stash[_HOMES]


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item):
    before = ProcessState.current()
    item.stash[_BEFORE] = before
    if item.get_closest_marker("integration"):
        start = before
    else:
        home = Path(tempfile.mkdtemp(prefix="home-", dir=_homes(item.config)))
        item.stash[_HOME] = home
        start = ProcessState(
            isolated_environment(before.environment, home), UMASK, before.directory
        )
        start.apply()
    item.stash[_START] = start
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None):
    try:
        result = yield
    finally:
        changes = item.stash[_START].changes(ProcessState.current())
        item.stash[_BEFORE].apply()
    if changes:
        pytest.fail(
            f"{item.nodeid} left the test process changed: {'; '.join(changes)}. "
            "Change process state through the monkeypatch or umask fixture, or run the "
            "code that changes it in a child process.",
            pytrace=False,
        )
    return result


@pytest.fixture
def umask():
    """``os.umask`` for this test, the umask it started with restored after it.

    For a test of what a umask does, and for in-process code that sets its own, such as
    a guest launcher preparing its home: request it with ``usefixtures``.
    """
    start = _current_umask()
    yield os.umask
    os.umask(start)


@pytest.fixture
def temporary_home(request: pytest.FixtureRequest) -> Path:
    """The fresh HOME this test started with; a test may set HOME itself afterwards."""
    return request.node.stash[_HOME]
