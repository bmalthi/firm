"""The developer's own process state does not reach the tests, and no test changes it
for the next one: the contract of ``tools.test_support.isolation``, which every suite uses."""

import os
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent

# What a developer shell commonly carries: a proxy that nothing listens behind, provider
# and GitHub logins, Lima's and other programs' homes, and Firm's own channels.
HOSTILE = {
    **{name: "http://127.0.0.1:9" for name in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")},
    "ANTHROPIC_API_KEY": "developer-anthropic-key",
    "OPENAI_API_KEY": "developer-openai-key",
    "CLAUDE_CODE_OAUTH_TOKEN": "developer-claude-token",
    "GH_TOKEN": "developer-gh-token",
    "GITHUB_TOKEN": "developer-github-token",
    "GIT_CONFIG_GLOBAL": "/dev/null/developer-gitconfig",
}


def hostile(elsewhere: Path) -> dict[str, str]:
    environment = {
        name: value for name, value in os.environ.items()
        if name.lower() != "no_proxy"
    }
    return {
        **environment,
        **HOSTILE,
        "CLAUDE_CONFIG_DIR": str(elsewhere / "claude"),
        "CODEX_HOME": str(elsewhere / "codex"),
        "LIMA_HOME": str(elsewhere / "lima"),
        # A shell inside a detached host, or one with its own XDG layout.
        "FIRM_OWNER_HOST_LOG": str(elsewhere / "owner-host.log"),
        "XDG_CONFIG_HOME": str(elsewhere / "config"),
        "XDG_DATA_HOME": str(elsewhere / "data"),
    }


def run_pytest(arguments, *, cwd, env, umask=-1):
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rE", *arguments],
        cwd=cwd, env=env, umask=umask, capture_output=True, text=True, timeout=600,
    )


def test_tests_pass_with_the_developer_shell_hostile(tmp_path):
    # Tests that once failed or wrote elsewhere under these variables: a detached host's
    # log and XDG paths led outside the test, and requests to the host's own loopback
    # servers went to the proxy.
    elsewhere = tmp_path / "elsewhere"
    tests = (
        "test_foreground.py",
        "test_github.py::test_connect_resolves_identity_and_probes_every_grant",
        "test_github_credential.py::test_gh_refuses_an_explicit_ungranted_repository",
        "test_llm_cli.py::test_child_is_spawned_before_any_runner_thread_starts",
    )
    result = run_pytest([str(TESTS / name) for name in tests],
                        cwd=TESTS.parent, env=hostile(elsewhere))
    assert result.returncode == 0, result.stdout[-4000:]
    assert not elsewhere.exists()


PROBE = '''
import os
from pathlib import Path

import pytest

ALLOWED = {"PATH", "TMPDIR", "LANG", "HOME", "PYTEST_CURRENT_TEST"}


def umask():
    mask = os.umask(0o077)
    os.umask(mask)
    return mask


def test_starts_from_the_allowlist_a_fresh_home_and_umask_022(temporary_home):
    assert {name for name in os.environ if not name.startswith("LC_")} <= ALLOWED
    assert Path(os.environ["HOME"]) == temporary_home == Path.home()
    assert list(temporary_home.iterdir()) == []
    assert umask() == 0o022


def test_leaves_the_umask(tmp_path):
    os.umask(0o077)


def test_leaves_the_working_directory(tmp_path):
    os.chdir(tmp_path)


def test_leaves_a_variable():
    os.environ["CODEX_HOME"] = "/elsewhere"


def test_leaves_a_variable_removed():
    del os.environ["PATH"]


def test_changes_through_monkeypatch(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", "/elsewhere")
    monkeypatch.delenv("PATH")
    monkeypatch.chdir(tmp_path)


def test_runs_after_the_leaks_in_the_state_it_started_with(request):
    assert "CODEX_HOME" not in os.environ and "PATH" in os.environ
    assert umask() == 0o022
    assert Path.cwd() == request.config.invocation_params.dir


@pytest.mark.integration
def test_an_integration_test_keeps_the_developer_environment():
    assert os.environ["CODEX_HOME"] == "/developer/codex"
    assert os.environ["HOME"] == "/developer/home"
'''


def test_the_isolation_contract(tmp_path):
    (tmp_path / "pytest.ini").write_text(
        f"[pytest]\npythonpath = {TESTS.parents[2]}\n"
        "markers =\n    integration: boots a real VM\n")
    (tmp_path / "conftest.py").write_text(
        "from tools.test_support.isolation import (  # noqa: F401\n"
        "    pytest_runtest_setup, pytest_runtest_teardown, temporary_home)\n")
    (tmp_path / "test_probe.py").write_text(PROBE)
    environment = {**hostile(tmp_path / "elsewhere"),
                   "CODEX_HOME": "/developer/codex", "HOME": "/developer/home"}
    # The developer's own umask is not the one the tests start with.
    result = run_pytest(["test_probe.py"], cwd=tmp_path, env=environment, umask=0o002)
    lines = result.stdout.splitlines()
    errors = sorted(line.removeprefix("ERROR test_probe.py::").split(" - ")[0]
                    for line in lines if line.startswith("ERROR "))
    assert errors == [
        "test_leaves_a_variable", "test_leaves_a_variable_removed",
        "test_leaves_the_umask", "test_leaves_the_working_directory",
    ], result.stdout[-4000:]
    reasons = {line.split(" ", 1)[0].removeprefix("test_probe.py::"): line
               for line in lines if " left the test process changed: " in line}
    assert "environment variable CODEX_HOME set." in reasons["test_leaves_a_variable"]
    assert "/elsewhere" not in reasons["test_leaves_a_variable"]  # Names, never values.
    assert "environment variable PATH removed." in reasons["test_leaves_a_variable_removed"]
    assert "umask 0o022 -> 0o077." in reasons["test_leaves_the_umask"]
    assert f"working directory {tmp_path} -> " in reasons["test_leaves_the_working_directory"]
    assert "8 passed, 4 errors" in result.stdout, result.stdout[-4000:]
