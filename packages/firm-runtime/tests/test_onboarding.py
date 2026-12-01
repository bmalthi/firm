import io
import json
import os
import signal
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from runtime_test_support import make_runtime

from firm_runtime import accounts, fleet, onboarding
from firm_runtime.errors import FirmError
from firm_runtime.lifecycle import validate_config
from firm_sandbox.firm_paths import config_file


def test_data_directory_and_derived_firm_names_are_stable_and_unique(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert onboarding.default_data_directory() == tmp_path / "firms"
    root = tmp_path / "firms"
    first = onboarding.choose_directory(root, "Make a weekly planner", today=date(2026, 10, 28))
    assert first.name == "2026-10-28_make-a-weekly-planner"
    first.mkdir(parents=True)
    second = onboarding.choose_directory(root, "Make a weekly planner", today=date(2026, 10, 28))
    assert second.name == "2026-10-28_make-a-weekly-planner_2"


@pytest.mark.parametrize("provider", ["codex", "claude", "agy"])
def test_generated_files_validate_and_are_owner_only_without_overwrite(tmp_path, provider):
    firm = tmp_path / "2026-10-28_my-task"
    onboarding.create_firm_files(firm, provider, "Do the user's own task.\n")
    files = {"mandate.md", "firm.toml", "sandbox.toml"}
    assert {path.name for path in firm.iterdir()} == {*files, "durable", "locks"}
    assert all((firm / name).stat().st_mode & 0o777 == 0o600 for name in files)
    assert all(path.stat().st_mode & 0o777 == 0o700
               for path in (firm, firm / "durable", firm / "locks"))
    assert (firm / "mandate.md").read_text() == "Do the user's own task.\n"
    config = validate_config(__import__("tomllib").loads((firm / "firm.toml").read_text()))
    assert config["founder_profile"] == provider
    assert config["profiles"][provider]["model"]
    assert config["staffing"]["profile"] == "staffing-chooser"
    assert set(config["staffing"]["classes"]) == {"low", "medium", "high"}
    assert "subscription quota" in (firm / "firm.toml").read_text()
    sandbox = __import__("tomllib").loads(config_file(firm).read_text())
    assert sandbox["network"] == {"egress": "observe", "allow_hosts": []}
    before = (firm / "mandate.md").read_bytes()
    with pytest.raises(FirmError, match="refusing to replace"):
        onboarding.create_firm_files(firm, provider, "Replace it")
    assert (firm / "mandate.md").read_bytes() == before


def test_create_firm_files_refuses_symlink_directory(tmp_path):
    target = tmp_path / "owner-data"
    target.mkdir()
    link = tmp_path / "firm-link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(FirmError, match="owner-only"):
        onboarding.create_firm_files(link, "codex", "Do work")
    assert not list(target.iterdir())


def test_resume_fills_only_missing_files_and_lists_initialized_or_incomplete(tmp_path):
    root = tmp_path / "firms"
    incomplete = root / "2026-10-28_resume"
    incomplete.mkdir(mode=0o700, parents=True)
    (incomplete / "firm.toml").write_text("owner edit\n")
    empty = root / "2026-10-28_interrupted"
    empty.mkdir(mode=0o700)
    database = root / "2026-10-28_ready"
    onboarding.create_firm_files(database, "codex", "Build a firm.")

    from firm_runtime.store import Store
    from firm_sandbox.firm_paths import FirmDirectory

    make_runtime(
        tmp_path,
        validate_config(__import__("tomllib").loads((database / "firm.toml").read_text())),
        name=database.name, mandate="Build a firm.\n",
        store=Store(FirmDirectory(database)),
    )

    listing = fleet.list_firms(root)
    assert [(item["directory"], item["state"]) for item in listing] == [
        ("2026-10-28_interrupted", "incomplete"),
        ("2026-10-28_ready", "initialized"),
        ("2026-10-28_resume", "incomplete"),
    ]
    onboarding.create_missing_files(incomplete, "codex", "Save me")
    assert incomplete.stat().st_mode & 0o777 == 0o700
    assert (incomplete / "firm.toml").read_text() == "owner edit\n"
    assert (incomplete / "mandate.md").read_text() == "Save me\n"


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o707])
def test_a_firm_the_owner_left_open_is_listed_for_attention_and_left_as_it_is(tmp_path, mode):
    """Firm tightens only what it creates: the owner's own directory is checked, and
    the listing says how to make it private rather than resuming it."""
    root = tmp_path / "firms"
    shared = root / "2026-10-28_shared"
    shared.mkdir(parents=True)
    (shared / "firm.toml").write_text("owner edit\n")
    shared.chmod(mode)
    notes = root / "notes"  # Not a firm: no setup files, no durable state.
    notes.mkdir()
    notes.chmod(0o755)

    (listing,) = fleet.list_firms(root)

    assert (listing["directory"], listing["state"]) == ("2026-10-28_shared", "needs attention")
    assert f"chmod 700 {shared}" in listing["needs_attention"]
    with pytest.raises(FirmError, match="owner-only"):
        onboarding.create_missing_files(shared, "codex", "Save me")
    assert shared.stat().st_mode & 0o777 == mode
    assert {path.name for path in shared.iterdir()} == {"firm.toml"}


def test_empty_database_is_listed_as_incomplete(tmp_path):
    root = tmp_path / "firms"
    old = root / "legacy"
    onboarding.create_firm_files(old, "codex", "Legacy firm")
    (old / "durable" / "firm.sqlite3").touch()
    listing = fleet.list_firms(root)
    assert listing[0]["state"] == "incomplete"
    assert listing[0]["needs_attention"] is None


@pytest.mark.parametrize("unsafe", ["open", "link", "unsearchable"])
def test_guided_start_and_firm_list_share_one_listing_with_one_refusal_rule(
    tmp_path, monkeypatch, capsys, unsafe
):
    """A firm whose locks/ is open or a link, or whose root cannot be searched, is the
    same row needing attention in `firm list` as in guided start, and the other firms are
    still listed by both."""
    from firm_runtime.cli import main

    root = tmp_path / "firms"
    ready = root / "2026-10-28_ready"
    onboarding.create_firm_files(ready, "codex", "Build a firm.")
    broken = root / "2026-10-28_broken"
    onboarding.create_firm_files(broken, "codex", "Build a firm.")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    if unsafe == "open":
        (broken / "locks").chmod(0o755)
    elif unsafe == "link":
        (broken / "locks").rmdir()
        (broken / "locks").symlink_to(elsewhere, target_is_directory=True)
    try:
        if unsafe == "unsearchable":
            broken.chmod(0o600)
        listed = fleet.list_firms(root)
        monkeypatch.setattr(sys, "argv", ["firm", "list", str(root)])
        main()
        inventory = json.loads(capsys.readouterr().out)
    finally:
        broken.chmod(0o700)
        if unsafe == "open":
            (broken / "locks").chmod(0o700)
    assert [(row["directory"], row["state"]) for row in listed] == [
        ("2026-10-28_broken", "needs attention"), ("2026-10-28_ready", "incomplete"),
    ]
    assert [{key: row[key] for key in listed[0]} for row in inventory] == listed
    if unsafe != "unsearchable":
        assert f"chmod 700 {broken / 'locks'}" in listed[0]["needs_attention"]
    assert list(elsewhere.iterdir()) == []


def test_provider_login_saves_valid_credential_and_removes_temp_state(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(onboarding, "_provider_command", lambda provider: (["codex"], "codex"))
    monkeypatch.setenv("CODEX_API_KEY", "ambient-executor-key-must-not-be-used")
    state = tmp_path / "firm" / ".setup-login" / "codex"

    def provider_login(command, *, env, cwd, check):
        assert command == ["codex", "login"]
        assert "OPENAI_API_KEY" not in env
        assert "CODEX_API_KEY" not in env
        config = Path(env["CODEX_HOME"]) / "config.toml"
        assert config.read_text() == 'cli_auth_credentials_store = "file"\n'
        assert config.stat().st_mode & 0o777 == 0o600
        credential = Path(env["CODEX_HOME"]) / "auth.json"
        credential.write_text(
            json.dumps({"tokens": {"access_token": "test", "refresh_token": "r"}})
        )
        credential.chmod(0o600)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(onboarding.subprocess, "run", provider_login)
    saved = onboarding.login_provider("codex", "codex-personal", state_directory=state)
    assert saved.is_file()
    assert json.loads(saved.read_text())["tokens"]["access_token"] == "test"
    assert not state.exists()
    assert not state.parent.exists()
    assert "test" not in capsys.readouterr().err


def test_claude_setup_token_is_captured_and_never_reads_global_keychain(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(onboarding, "_provider_command", lambda provider: (["claude"], "claude"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "ambient-token-must-not-be-used")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-api-key-must-not-be-used")
    state = tmp_path / "firm" / ".setup-login" / "claude"
    token = "sk-ant-oat01-test-only-token"
    invocations = []

    def provider_login(command, **kwargs):
        invocations.append((command, kwargs))
        return SimpleNamespace(stdout=io.BytesIO((token + "\n").encode()), wait=lambda: 0)

    monkeypatch.setattr(onboarding.subprocess, "Popen", provider_login)
    saved = onboarding.login_provider("claude", "claude-personal", state_directory=state)

    assert saved.read_bytes() == token.encode()
    assert invocations[0][0] == ["claude", "setup-token"]
    assert invocations[0][1]["stdout"] == onboarding.subprocess.PIPE
    assert invocations[0][1]["stderr"] == onboarding.subprocess.STDOUT
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in invocations[0][1]["env"]
    assert "ANTHROPIC_API_KEY" not in invocations[0][1]["env"]
    assert invocations[0][1]["env"]["CLAUDE_CONFIG_DIR"] == str(state / "provider-home")
    assert not state.exists()
    captured = capsys.readouterr()
    assert token not in captured.out + captured.err


def test_interrupted_claude_setup_stops_and_reaps_child_preserving_setup_state(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(onboarding, "_provider_command", lambda provider: (["claude"], "claude"))
    state = tmp_path / "firm" / ".setup-login" / "claude"
    stopped = []
    interrupted = KeyboardInterrupt("cancel setup")

    class InterruptedOutput:
        def readline(self):
            raise interrupted

        def close(self):
            stopped.append("stdout closed")

    class Child:
        stdout = InterruptedOutput()

        def poll(self):
            return None

        def terminate(self):
            stopped.append("terminated")

        def kill(self):
            stopped.append("killed")

        def wait(self, *, timeout=None):
            stopped.append(("wait", timeout))
            if timeout is not None and stopped.count(("wait", timeout)) == 1:
                raise onboarding.subprocess.TimeoutExpired(["claude"], timeout)
            return -9

    child = Child()
    monkeypatch.setattr(onboarding.subprocess, "Popen", lambda *args, **kwargs: child)

    with pytest.raises(KeyboardInterrupt) as error:
        onboarding.login_provider("claude", "claude-personal", state_directory=state)

    assert error.value is interrupted
    assert stopped == [
        "terminated",
        ("wait", 1),
        "killed",
        ("wait", 1),
        "stdout closed",
    ]
    assert state.is_dir()
    assert not accounts.credentials_path("claude-personal").exists()


@pytest.mark.skipif(os.name != "posix", reason="bounded signal escalation uses POSIX child signals")
def test_stop_child_kills_and_reaps_a_real_child_ignoring_termination():
    code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); time.sleep(30)"
    )
    process = onboarding.subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=onboarding.subprocess.PIPE,
        stderr=onboarding.subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline() == b"ready\n"
        onboarding._stop_child(process)
        assert process.wait(timeout=0.1) == -signal.SIGKILL
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=2)
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()


def test_failed_claude_setup_does_not_persist_or_print_a_token(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(onboarding, "_provider_command", lambda provider: (["claude"], "claude"))
    state = tmp_path / "firm" / ".setup-login" / "claude"
    token = "sk-ant-oat01-untrusted-failed-output"

    def failed_login(command, **kwargs):
        assert command == ["claude", "setup-token"]
        return SimpleNamespace(
            stdout=io.BytesIO((token + "\n").encode() + b"failed\n"), wait=lambda: 1
        )

    monkeypatch.setattr(onboarding.subprocess, "Popen", failed_login)
    with pytest.raises(FirmError, match="exited with status 1") as error:
        onboarding.login_provider("claude", "claude-personal", state_directory=state)
    output = capsys.readouterr()
    assert token not in str(error.value) + output.out + output.err
    assert not accounts.credentials_path("claude-personal").exists()
    assert not (state / "claude-setup-token").exists()
    assert state.is_dir()


def test_claude_setup_token_is_saved_private_and_resumes_after_owner_save_failure(
    tmp_path, monkeypatch
):
    from firm_runtime import credential_store
    from firm_runtime.provider_contract import ProviderSetupError

    monkeypatch.setattr(onboarding, "_provider_command", lambda provider: (["claude"], "claude"))
    state = tmp_path / "firm" / ".setup-login" / "claude"
    token = "sk-ant-oat01-resumable-token"
    runs = []

    def provider_login(command, **kwargs):
        runs.append(command)
        return SimpleNamespace(stdout=io.BytesIO(token.encode()), wait=lambda: 0)

    original_save = credential_store.CredentialStore.save
    saves = 0

    def failing_owner_save(store, raw):
        nonlocal saves
        saves += 1
        if saves == 1:
            raise ProviderSetupError(category="transient", code="credential_io", message="safe")
        return original_save(store, raw)

    monkeypatch.setattr(onboarding.subprocess, "Popen", provider_login)
    monkeypatch.setattr(credential_store.CredentialStore, "save", failing_owner_save)
    with pytest.raises(FirmError, match="temporary login state is kept") as error:
        onboarding.login_provider("claude", "claude-personal", state_directory=state)
    assert token not in str(error.value)
    staging = state / "claude-setup-token"
    assert staging.read_bytes() == token.encode()
    assert staging.stat().st_mode & 0o777 == 0o600

    saved = onboarding.login_provider("claude", "claude-personal", state_directory=state)
    assert saved.read_bytes() == token.encode()
    assert runs == [["claude", "setup-token"]]
    assert not state.exists()


def test_provider_login_failure_retains_isolated_state_and_resume_saves_it(tmp_path, monkeypatch):
    monkeypatch.setattr(onboarding, "_provider_command", lambda provider: (["codex"], "codex"))
    state = tmp_path / "firm" / ".setup-login" / "codex"

    def failed_login(command, *, env, cwd, check):
        auth = Path(env["CODEX_HOME"]) / "auth.json"
        auth.write_text(json.dumps({"tokens": {"access_token": "test", "refresh_token": "r"}}))
        auth.chmod(0o600)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(
        onboarding.subprocess,
        "run",
        failed_login,
    )
    with pytest.raises(FirmError, match="temporary state is kept"):
        onboarding.login_provider("codex", "codex-personal", state_directory=state)
    assert state.is_dir()
    saved = onboarding.login_provider("codex", "codex-personal", state_directory=state)
    assert saved.is_file()
    assert not state.exists()


def test_forced_provider_login_uses_configured_destination_and_ignores_cached_login(
    tmp_path, monkeypatch
):
    from firm_runtime.credential_store import CredentialStore

    monkeypatch.setattr(onboarding, "_provider_command", lambda provider: (["codex"], "codex"))
    target = tmp_path / "firm-auth" / "configured.json"
    target.parent.mkdir()
    CredentialStore("codex", target).save(
        json.dumps({"tokens": {"access_token": "old", "refresh_token": "old-refresh"}}).encode()
    )
    state = tmp_path / "firm" / ".setup-login" / "codex"

    def provider_login(command, *, env, cwd, check):
        credential = Path(env["CODEX_HOME"]) / "auth.json"
        assert command == ["codex", "login"]
        assert not credential.exists()
        credential.write_text(
            json.dumps({"tokens": {"access_token": "new", "refresh_token": "new-refresh"}})
        )
        credential.chmod(0o600)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(onboarding.subprocess, "run", provider_login)
    saved = onboarding.login_provider(
        "codex",
        "codex-personal",
        state_directory=state,
        target_credentials_path=target,
        force_login=True,
    )

    assert saved == target
    assert json.loads(target.read_text())["tokens"]["access_token"] == "new"
    assert not state.exists()


def test_agy_selection_discloses_experimental_subscription_limits(tmp_path, capsys):
    from firm_runtime.guided_start import _announce_first_run, _choose_provider

    assert _choose_provider(input_fn=lambda _: "3") == "agy"
    _announce_first_run("agy", directory=tmp_path)
    text = capsys.readouterr().err
    assert "experimental" in text.lower()
    assert "subscription" in text and "overages are disabled" in text
    # AGY reports context; only its subscription quota is missing.
    assert "Subscription quota is not reported" in text
    assert "context" not in text.lower()
    assert "implicit native tools are not fully isolated" in text


@pytest.mark.parametrize(
    ("choice", "provider"),
    [
        ("1", "codex"), ("Codex", "codex"), ("CODEX", "codex"), (" codex ", "codex"),
        ("2", "claude"), ("CLAUDE", "claude"), ("Claude code", "claude"),
        ("3", "agy"), ("AGY", "agy"),
    ],
)
def test_provider_choice_is_case_insensitive(choice, provider):
    from firm_runtime.guided_start import _choose_provider

    assert _choose_provider(input_fn=lambda _: choice) == provider


@pytest.mark.parametrize("name", ["My Firm", "firm.v2", "a--b", "x" * 65, "café"])
def test_a_directory_that_cannot_name_a_firm_is_refused_before_any_file(tmp_path, name):
    firm = tmp_path / name
    with pytest.raises(FirmError, match="cannot be used as a firm ID"):
        onboarding.create_firm_files(firm, "codex", "Do work")
    assert not firm.exists() or not list(firm.iterdir())


def test_an_uppercase_directory_name_folds_to_a_lowercase_firm_id(tmp_path):
    import tomllib

    firm = tmp_path / "Weekly-Planner"
    onboarding.create_firm_files(firm, "codex", "Do work")
    assert tomllib.loads(config_file(firm).read_text())["firm"]["id"] == "weekly-planner"


def test_a_repeated_setup_token_is_one_token_but_two_tokens_are_ambiguous(monkeypatch, capsys):
    first, second = "sk-ant-oat01-first-token", "sk-ant-oat01-second-token"

    def run(output):
        monkeypatch.setattr(
            onboarding.subprocess, "Popen",
            lambda command, **kwargs: SimpleNamespace(stdout=io.BytesIO(output), wait=lambda: 0),
        )
        return onboarding._run_claude_setup_token(["claude"], environment={}, cwd=Path("."))

    assert run(f"{first}\nagain: {first}\n".encode()) == (0, first)
    assert run(f"{first}\n{second}\n".encode()) == (0, None)
    assert first not in capsys.readouterr().err


def test_an_unusable_saved_agy_login_signs_in_again(tmp_path, monkeypatch):
    from firm_runtime import agy_auth, credential_store
    from firm_runtime.provider_contract import ProviderSetupError

    target = tmp_path / "agy" / "credentials.json"
    target.parent.mkdir(mode=0o700)
    target.write_text("{}")
    target.chmod(0o600)
    monkeypatch.setattr(agy_auth, "prepare_profile", lambda path: tmp_path / "agy")
    monkeypatch.setattr(agy_auth, "environment", lambda home: {})
    monkeypatch.setattr(agy_auth, "host_argv", lambda argv, executable: [executable, *argv])
    monkeypatch.setattr(onboarding, "_provider_command", lambda provider: (["agy"], "agy"))

    def unusable(provider, raw):
        raise ProviderSetupError(category="auth", code="credential_invalid", message="expired")

    monkeypatch.setattr(credential_store, "guest_credentials", unusable)
    logins = []

    def login(command, **kwargs):
        logins.append(command)
        return SimpleNamespace(wait=lambda: 0)

    monkeypatch.setattr(onboarding.subprocess, "Popen", login)
    saved = []
    monkeypatch.setattr(
        credential_store.CredentialStore, "save", lambda store, raw: saved.append(raw)
    )
    assert onboarding.login_provider("agy", "agy-personal", target_credentials_path=target) == (
        target
    )
    assert len(logins) == 1 and saved == [b"{}"]


def test_failed_owner_login_removes_its_temporary_state(tmp_path, monkeypatch):
    monkeypatch.setattr(onboarding, "_provider_command", lambda provider: (["codex"], "codex"))
    temporary = tmp_path / "firm-codex-login"

    def mkdtemp(*, prefix):
        temporary.mkdir(mode=0o700)
        return str(temporary)

    monkeypatch.setattr(onboarding.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(
        onboarding.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1)
    )
    with pytest.raises(FirmError, match="run `firm login` again") as error:
        onboarding.login_provider("codex", "codex-personal")
    assert "firm start" not in str(error.value)
    assert not temporary.exists()


@pytest.mark.parametrize("failure", [
    FirmError("Node.js and npm are required"), OSError("disk full"), KeyboardInterrupt(),
])
def test_an_owner_login_that_stops_anywhere_removes_its_temporary_state(
    tmp_path, monkeypatch, failure
):
    temporary = tmp_path / "firm-codex-login"

    def mkdtemp(*, prefix):
        temporary.mkdir(mode=0o700)
        return str(temporary)

    def stopped(provider):
        raise failure

    monkeypatch.setattr(onboarding.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(onboarding, "_provider_command", stopped)
    with pytest.raises(type(failure)):
        onboarding.login_provider("codex", "codex-personal")
    assert not temporary.exists()
