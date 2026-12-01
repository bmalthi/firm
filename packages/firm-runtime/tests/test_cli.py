import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from firm_runtime import fleet
from firm_runtime.cli import main
from firm_sandbox import Config, Sandbox, lima_paths
from firm_sandbox.firm_paths import HOST_LOCK, FirmDirectory, config_file
from firm_sandbox.locking import hold
from tools.test_support.linux_stand_in import SimulatedLinuxVM, booted_guest


@pytest.fixture
def guest(tmp_path, monkeypatch):
    """The Linux guest every firm's sandbox here is the real one over, run by its real
    controller, kept in a dotted directory no firm listing reads. ``roots`` is the firm
    directory of each sandbox a command opened."""
    stand_in = tmp_path / ".stand-in"
    monkeypatch.setattr(lima_paths, "RUNTIME_PARENT", stand_in / "runtime" / "lima")
    with booted_guest(stand_in / "guest", monkeypatch) as machine:
        machine.roots = []

        def sandbox(config):
            machine.roots.append(config.root)
            return Sandbox(config, linux_vm_factory=lambda s: SimulatedLinuxVM(s, machine))

        monkeypatch.setattr(fleet, "Sandbox", sandbox)
        machine.sandbox = sandbox
        yield machine


def _mark_sandbox(guest, directory, *, state):
    """Write a minimal sandbox.toml; a running firm has booted its Linux VM."""
    config_file(directory).write_text("")
    if state == "running":
        guest.sandbox(Config.load(FirmDirectory(directory))).linux.up()
    guest.roots.clear()


def _write_controlled_setup_files(directory):
    directory.mkdir(mode=0o700)
    (directory / "mandate.md").write_text("Build a useful firm.\n")
    (directory / "firm.toml").write_text(
        'max_active = 1\nstaffing = false\nfounder_profile = "controlled"\n[profiles.controlled]\n'
    )
    config_file(directory).write_text(f'[firm]\nid = "{directory.name}"\n')


def _invoke(monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["firm", *map(str, args)])
    main()
    return json.loads(capsys.readouterr().out)


def _init_firm(tmp_path, monkeypatch, capsys, firm_id):
    mandate = tmp_path / f"{firm_id}-mandate.md"
    mandate.write_text("Build a useful firm.")
    config = tmp_path / f"{firm_id}-firm.toml"
    config.write_text(
        'max_active = 2\nstaffing = false\nfounder_profile = "controlled"\n[profiles.controlled]\n'
    )
    directory = tmp_path / firm_id
    _invoke(
        monkeypatch,
        capsys,
        "init",
        directory,
        "--firm-id",
        firm_id,
        "--mandate",
        mandate,
        "--config",
        config,
    )
    return directory


def _insert_active_activation(database):
    conn = sqlite3.connect(str(database))
    try:
        conn.execute(
            "INSERT INTO activations(activation_id,employee_id,session_id,state,"
            "wake_snapshot,context_json,created_at) "
            "VALUES('a1','founder','s1','admitted','[]','{}',0)"
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("firm_id", ["demo", "2026-09-09_game-studio"])
def test_owner_cli_initializes_and_queues_without_execution(tmp_path, monkeypatch, capsys, firm_id):
    mandate = tmp_path / "mandate.md"
    mandate.write_text("Build a useful firm.")
    config = tmp_path / "firm.toml"
    config.write_text(
        'max_active = 2\nstaffing = false\nfounder_profile = "controlled"\n[profiles.controlled]\n'
    )
    directory = tmp_path / firm_id

    def invoke(*args):
        return _invoke(monkeypatch, capsys, *args)

    initial = invoke(
        "init", directory, "--firm-id", firm_id, "--mandate", mandate, "--config", config
    )
    assert initial["firm"]["state"] == "stopped"
    assert initial["firm"]["firm_id"] == firm_id
    assert (
        invoke("init", directory, "--firm-id", firm_id, "--mandate", mandate, "--config", config)
        == initial
    )
    assert (directory / "durable").stat().st_mode & 0o777 == 0o700
    assert directory.stat().st_mode & 0o777 == 0o700
    sent = invoke("send", directory, "founder", "--body", "Owner request", "--request-id", "mail")
    assert sent["message_id"] == "m1"
    status = invoke("status", directory)
    assert status["state"] == "stopped" and status["active"] == []
    assert "sandbox_state" not in status


def test_owner_cli_replies_in_thread_and_marks_mail_done(tmp_path, monkeypatch, capsys):
    from firm_runtime.lifecycle import FOUNDER_ID
    from firm_runtime.runtime import Runtime
    from firm_runtime.store import OWNER, Store

    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")
    mail = Runtime(Store(FirmDirectory(directory))).messaging
    question, update, other = (
        mail.send(FOUNDER_ID, [OWNER], [], body, subject=subject, request_id=body)["message_id"]
        for body, subject in (("Which client?", "Clients"), ("Status", "Clients"),
                              ("Weekly note", None))
    )

    def invoke(*args):
        return _invoke(monkeypatch, capsys, *args)

    def pending():
        with mail.store.read() as db:
            return [r[0] for r in db.execute(
                "SELECT message_id FROM message_deliveries JOIN messages USING(message_id) "
                "WHERE employee_id=? AND disposition='pending' ORDER BY sequence", (OWNER,)
            )]

    assert pending() == [question, update, other]
    reply = ("reply", directory, question, "--body", "Acme", "--request-id", "answer")
    answer = invoke(*reply)
    assert invoke(*reply) == answer
    with mail.store.read() as db:
        row = db.execute(
            "SELECT conversation_id,reply_to FROM messages WHERE message_id=?",
            (answer["message_id"],),
        ).fetchone()
        thread = db.execute(
            "SELECT conversation_id FROM messages WHERE message_id=?", (question,)
        ).fetchone()[0]
    assert (row["conversation_id"], row["reply_to"]) == (thread, question)
    assert pending() == [update, other]
    note = invoke("reply", directory, question, "--body", "No rush", "--fyi",
                  "--request-id", "note")

    def asked_to_act(message_id, employee_id=FOUNDER_ID):
        with mail.store.read() as db:
            return db.execute(
                "SELECT action_required FROM message_deliveries "
                "WHERE message_id=? AND employee_id=?", (message_id, employee_id),
            ).fetchone()[0]

    assert (asked_to_act(answer["message_id"]), asked_to_act(note["message_id"])) == (1, 0)

    done = ("done", directory, update, other, "--request-id", "done")
    assert invoke(*done) == {"status": "dismissed", "message_ids": [update, other]}
    assert invoke(*done) == {"status": "dismissed", "message_ids": [update, other]}
    assert pending() == []

    # In a group thread the default asks nobody to act; --action-to names who does.
    runtime = Runtime(Store(FirmDirectory(directory)))
    analyst = runtime.lifecycle.hire(
        FOUNDER_ID, "analyst", "Own analysis.", "controlled", request_id="hire-analyst",
    )["employee_id"]
    group = mail.send(FOUNDER_ID, [OWNER, analyst], [], "Plan", subject="Plan",
                      request_id="group")["message_id"]
    assigned = invoke("reply", directory, group, "--body", "Analyst, take it",
                      "--action-to", "founder/analyst", "--request-id", "assign")
    assert asked_to_act(assigned["message_id"]) == 0
    assert asked_to_act(assigned["message_id"], analyst) == 1

    with runtime.store.transaction() as db:
        notice = runtime.messaging.notice(db, [OWNER], "Body", subject="Title", wake=False)
    for args, error_text in (
        (("done", directory, update, "--request-id", "again"), "must be pending"),
        (("reply", directory, "m-missing", "--body", "x", "--request-id", "missing"), "firm: "),
        (("reply", directory, notice["message_id"], "--body", "x", "--request-id", "notice"),
         "mark it done"),
    ):
        monkeypatch.setattr(sys, "argv", ["firm", *map(str, args)])
        with pytest.raises(SystemExit) as error:
            main()
        assert error.value.code == 2
        assert error_text in capsys.readouterr().err


def test_status_does_not_create_an_unknown_firm(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "missing"
    monkeypatch.setattr(sys, "argv", ["firm", "status", str(directory)])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "does not exist" in capsys.readouterr().err
    assert not directory.exists()


def _patch_host_checks(monkeypatch):
    """Keep check_setup's file checks real; stub only what probes this host."""
    for name in ("host_platform", "lima"):
        monkeypatch.setattr(
            f"firm_runtime.setup_check._check_{name}",
            lambda name=name: {"check": name, "status": "good", "message": "test"},
        )
    monkeypatch.setattr(
        "firm_runtime.setup_check._check_linux_base",
        lambda directory: {"check": "linux_base", "status": "good", "message": "test"},
    )
    monkeypatch.setattr("firm_runtime.setup_check._check_vm_resources", lambda *args: [])
    monkeypatch.setattr("firm_runtime.setup_check._check_ports", lambda ports: [])
    monkeypatch.setattr("firm_runtime.setup_check._check_credentials", lambda config: [])


@pytest.mark.parametrize("name", ["2026-09-22_miniature-city", "Weekly-Planner"])
@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_starter_configuration_initializes_using_directory_defaults(
    tmp_path, monkeypatch, capsys, provider, name
):
    from firm_runtime.onboarding import generated_files
    from firm_runtime.setup_check import check_setup

    _patch_host_checks(monkeypatch)
    directory = tmp_path / name
    directory.mkdir(mode=0o700)
    mandate = "# Miniature city\n\nBuild a small, playable city simulation.\n"
    for path, content in generated_files(directory, provider, mandate).items():
        path.write_text(content)
    report = check_setup(directory)
    assert report["ok"], report["checks"]
    result = _invoke(monkeypatch, capsys, "init", directory)
    assert result["firm"]["firm_id"] == name.lower()
    assert result["firm"]["state"] == "stopped"
    assert check_setup(directory)["ok"]
    assert _invoke(monkeypatch, capsys, "init", directory) == result
    assert _invoke(monkeypatch, capsys, "status", directory)["active"] == []


def test_init_missing_inputs_does_not_leave_an_empty_database(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "new-firm"
    monkeypatch.setattr(sys, "argv", ["firm", "init", str(directory)])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "mandate.md" in capsys.readouterr().err
    assert not directory.exists()


def test_init_resumes_a_marked_database_schema_before_firm_record(tmp_path, monkeypatch, capsys):

    from firm_runtime.store import Store

    directory = tmp_path / "interrupted"
    mandate = tmp_path / "interrupted-mandate.md"
    mandate.write_text("Build a useful firm.\n")
    config = tmp_path / "interrupted-firm.toml"
    config.write_text(
        'max_active = 1\nstaffing = false\nfounder_profile = "controlled"\n[profiles.controlled]\n'
    )
    directory.mkdir(mode=0o700)
    (directory / "mandate.md").write_text(mandate.read_text())
    (directory / "firm.toml").write_text(config.read_text())
    Store(FirmDirectory(directory))

    result = _invoke(monkeypatch, capsys, "init", directory)

    assert result["firm"]["firm_id"] == directory.name
    assert result["firm"]["state"] == "stopped"






@pytest.mark.parametrize("filename", ["mandate.md", "firm.toml"])
@pytest.mark.parametrize("invalid", ["fifo", "oversized"])
def test_init_rejects_invalid_control_files_without_blocking_or_creating_state(
    tmp_path, filename, invalid
):
    directory = tmp_path / "demo"
    directory.mkdir()
    (directory / "mandate.md").write_text("Build useful things.")
    (directory / "firm.toml").write_text(
        'max_active = 1\nstaffing = false\nfounder_profile = "controlled"\n[profiles.controlled]\n'
    )
    bad_input = directory / filename
    bad_input.unlink()
    if invalid == "fifo":
        os.mkfifo(bad_input)
    else:
        bad_input.write_bytes(b"x" * (1024 * 1024 + 1))

    result = subprocess.run(
        [sys.executable, "-m", "firm_runtime.cli", "init", str(directory)],
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 2
    assert filename in result.stderr
    assert not (directory / "durable").exists()


@pytest.mark.parametrize("unsafe", ["symlink", "writable_by_others"])
def test_init_checks_directory_before_registering_github(tmp_path, monkeypatch, capsys, unsafe):
    from firm_runtime import github_app

    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    (target / "mandate.md").write_text("Build useful things.")
    (target / "firm.toml").write_text(
        'max_active = 1\nstaffing = false\nfounder_profile = "controlled"\n'
        '[profiles.controlled]\n[github]\norganization = "firmery"\n'
    )
    directory = target
    if unsafe == "symlink":
        directory = tmp_path / "firm-link"
        directory.symlink_to(target, target_is_directory=True)
    else:
        target.chmod(0o770)
    registrations = []
    monkeypatch.setattr(github_app, "ensure_app", lambda *args: registrations.append(args))
    monkeypatch.setattr(sys, "argv", ["firm", "init", str(directory)])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert registrations == []
    assert not (target / "durable").exists()


@pytest.mark.parametrize("command", ["init", "start"])
def test_valid_marker_does_not_allow_durable_symlink_redirection(
    tmp_path, monkeypatch, capsys, command
):


    directory = tmp_path / "firm"
    _write_controlled_setup_files(directory)
    external = tmp_path / "external"
    durable = external / "durable"
    durable.mkdir(parents=True)
    database = durable / "firm.sqlite3"
    database.write_bytes(b"external database sentinel")
    before = (database.read_bytes(), durable.stat().st_mode, durable.stat().st_mtime_ns)
    (directory / "durable").symlink_to(durable, target_is_directory=True)

    monkeypatch.setattr(sys, "argv", ["firm", command, str(directory)])
    with pytest.raises(SystemExit) as error:
        main()

    assert error.value.code == 2
    assert (database.read_bytes(), durable.stat().st_mode, durable.stat().st_mtime_ns) == before
    assert (directory / "durable").is_symlink()


def test_check_refuses_durable_symlink_before_opening_external_database(tmp_path, monkeypatch):

    from firm_runtime.setup_check import check_setup

    directory = tmp_path / "firm"
    _write_controlled_setup_files(directory)
    durable = tmp_path / "external" / "durable"
    durable.mkdir(parents=True)
    database = durable / "firm.sqlite3"
    database.write_bytes(b"external database sentinel")
    before = (database.read_bytes(), durable.stat().st_mode, durable.stat().st_mtime_ns)
    (directory / "durable").symlink_to(durable, target_is_directory=True)
    monkeypatch.setattr(
        "firm_runtime.setup_check._check_host_platform",
        lambda: {"check": "host_platform", "status": "good", "message": "test"},
    )
    monkeypatch.setattr(
        "firm_runtime.setup_check._check_lima",
        lambda: {"check": "lima", "status": "good", "message": "test"},
    )
    monkeypatch.setattr("firm_runtime.setup_check._check_vm_resources", lambda *args: [])
    monkeypatch.setattr(
        "firm_runtime.setup_check._check_linux_base",
        lambda directory: {"check": "linux_base", "status": "good", "message": "test"},
    )

    report = check_setup(directory, check_ports=False)
    checks = {item["check"]: item for item in report["checks"]}
    # The refusal is the directory's; the database behind the link is never opened.
    assert checks["directory"]["status"] == "failure"
    assert "durable" in checks["directory"]["message"]
    assert checks["database"]["status"] == "skipped"
    assert (database.read_bytes(), durable.stat().st_mode, durable.stat().st_mtime_ns) == before


def test_check_reports_linux_base_age_only_for_a_firm_without_a_vm(tmp_path, monkeypatch):
    from firm_runtime.setup_check import _check_linux_base
    from firm_sandbox import linux_base

    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(linux_base, "cache_directory", lambda: cache)
    firm = FirmDirectory(tmp_path / "firm", create=True)
    assert "builds one" in _check_linux_base(firm)["message"]
    image = cache / f"{linux_base.image_key()}.img"
    image.touch()
    assert _check_linux_base(firm)["status"] == "good"
    old = time.time() - (linux_base.MAX_AGE_DAYS + 1) * 86400
    os.utime(image, (old, old))
    report = _check_linux_base(firm)
    assert report["status"] == "warning" and str(cache) in report["action"]
    (firm.durable / "linux").mkdir()
    (firm.durable / "linux" / "vm.json").write_text("{}")
    assert _check_linux_base(firm)["status"] == "skipped"
    # A refused firm directory is not looked into; the base image is still reported.
    assert _check_linux_base(None)["status"] == "warning"


def test_start_uses_local_sandbox_config_and_reports_startup_failure(tmp_path, monkeypatch, capsys):
    from firm_runtime import foreground

    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")

    def unavailable(runtime, *, sandbox_config, **kwargs):
        assert sandbox_config == config_file(directory)
        raise RuntimeError("Lima is not installed")

    monkeypatch.setattr(foreground, "serve", unavailable)
    monkeypatch.setattr(sys, "argv", ["firm", "start", str(directory), "--foreground"])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "Lima is not installed" in capsys.readouterr().err


def test_start_uses_detached_local_host_by_default(tmp_path, monkeypatch, capsys):
    from firm_runtime import foreground

    directory = _init_firm(tmp_path, monkeypatch, capsys, firm_id="demo")
    received = {}

    def launch(firm_directory, **kwargs):
        received["directory"] = firm_directory
        received.update(kwargs)
        return {"url": "http://127.0.0.1:8766/", "reused": False}

    monkeypatch.setattr(foreground, "launch_local_host", launch)
    result = _invoke(monkeypatch, capsys, "start", directory, "--no-browser")
    assert result == {"url": "http://127.0.0.1:8766/", "reused": False}
    assert received["directory"] == directory
    assert received["sandbox_config"] == config_file(directory)
    assert received["open_browser"] is False


def test_guided_start_creates_starter_firm_and_starts_it(tmp_path, monkeypatch, capsys):
    import builtins

    import firm_runtime.cli as cli
    from firm_runtime import accounts, guided_start

    class FakeTTY(io.StringIO):
        def isatty(self):
            return True

    answers = iter(["1", "1"])
    monkeypatch.setattr(builtins, "input", lambda _prompt="": next(answers))
    monkeypatch.setattr(sys, "stdin", FakeTTY())
    data_dir = tmp_path / "Firm Data"
    logins = []
    monkeypatch.setattr(
        guided_start,
        "login_provider",
        lambda provider, account, **kwargs: logins.append((provider, account, kwargs))
        or data_dir / "credential.json",
    )
    monkeypatch.setattr(
        "firm_runtime.setup_check.check_setup", lambda *args, **kwargs: {"ok": True, "checks": []}
    )
    launch = {}

    def fake_launch(directory, **kwargs):
        launch["directory"] = directory
        launch.update(kwargs)
        return {
            "pid": 12345,
            "url": "http://127.0.0.1:8766/",
            "unlock_url": "http://127.0.0.1:8766/unlock/test-key",
            "reused": False,
        }

    monkeypatch.setattr("firm_runtime.foreground.launch_local_host", fake_launch)

    cli.main(["start", "--data-dir", str(data_dir)])

    output = capsys.readouterr().out


    firm = launch["directory"]
    assert firm.parent == data_dir
    # A first run has no saved login: it signs in once, without asking and without a hold.
    ((provider, account, login),) = logins
    assert (provider, account, login["force_login"]) == ("codex", "codex-personal", False)
    assert login["state_directory"] == firm / ".setup-login" / "codex-personal"
    assert login["target_credentials_path"] == accounts.credentials_path("codex-personal")
    assert (firm / "mandate.md").read_text().startswith("# Make a useful weekly planner")
    assert 'model = "gpt-6.1-terra"' in (firm / "firm.toml").read_text()
    assert (firm / "durable" / "firm.sqlite3").is_file()
    assert "Owner console: http://127.0.0.1:8766/unlock/test-key" in output
    assert "Owner console is ready; the firm is starting." in output
    assert f"Firm data directory: {firm}" in output
    assert "Use Stop to stop execution, then Close Firm to close the host." in output
    assert f"Resume later with: firm start '{firm}'" in output
    assert '"pid"' not in output and '"firm_id"' not in output


def test_guided_start_folds_a_capitalized_directory_name_into_the_firm_id(
    tmp_path, monkeypatch, capsys
):
    import builtins

    import firm_runtime.cli as cli
    from firm_runtime import guided_start
    from firm_runtime.store import Store

    class FakeTTY(io.StringIO):
        def isatty(self):
            return True

    answers = iter(["1", "1"])
    monkeypatch.setattr(builtins, "input", lambda _prompt="": next(answers))
    monkeypatch.setattr(sys, "stdin", FakeTTY())
    data_dir = tmp_path / "firms"
    monkeypatch.setattr(
        guided_start, "choose_directory", lambda root, task: root / "Weekly-Planner"
    )
    monkeypatch.setattr(
        guided_start,
        "login_provider",
        lambda provider, account, **kwargs: data_dir / "credential.json",
    )
    _patch_host_checks(monkeypatch)
    launched = []
    monkeypatch.setattr(
        "firm_runtime.foreground.launch_local_host",
        lambda directory, **kwargs: launched.append(directory) or {
            "url": "http://127.0.0.1:8766/",
            "unlock_url": "http://127.0.0.1:8766/unlock/test-key",
            "reused": False,
        },
    )
    cli.main(["start", "--data-dir", str(data_dir)])
    firm = data_dir / "Weekly-Planner"
    assert launched == [firm]
    assert 'id = "weekly-planner"' in config_file(firm).read_text()
    with Store(FirmDirectory(firm)).read() as db:
        assert db.execute("SELECT firm_id FROM firm").fetchone()[0] == "weekly-planner"


def test_guided_start_refuses_symlinked_data_root_without_chmodding_target(tmp_path, monkeypatch):
    import io
    import sys

    import firm_runtime.cli as cli

    class FakeTTY(io.StringIO):
        def isatty(self):
            return True

    target = tmp_path / "real-data"
    target.mkdir(mode=0o755)
    alias = tmp_path / "firm-data"
    alias.symlink_to(target, target_is_directory=True)
    before = target.stat().st_mode & 0o777
    monkeypatch.setattr(sys, "stdin", FakeTTY())

    with pytest.raises(SystemExit) as error:
        cli.main(["start", "--data-dir", str(alias)])

    assert error.value.code == 2
    assert target.stat().st_mode & 0o777 == before
    assert list(target.iterdir()) == []


def test_guided_resume_checks_credentials_without_rejecting_live_console_ports(
    tmp_path, monkeypatch, capsys
):
    import builtins

    import firm_runtime.cli as cli
    from firm_runtime import accounts, foreground, onboarding
    from firm_runtime.credential_store import CredentialStore

    class FakeTTY(io.StringIO):
        def isatty(self):
            return True

    root = tmp_path / "firms"
    firm = root / "2026-10-28_codex"
    onboarding.create_firm_files(firm, "codex", "Build a useful firm.")
    _invoke(monkeypatch, capsys, "init", firm)
    CredentialStore("codex", accounts.credentials_path("codex-personal")).save(
        json.dumps({"tokens": {"access_token": "test", "refresh_token": "refresh"}}).encode()
    )
    answers = iter(["2"])
    monkeypatch.setattr(builtins, "input", lambda _prompt="": next(answers))
    monkeypatch.setattr(sys, "stdin", FakeTTY())
    checked = []
    monkeypatch.setattr(
        "firm_runtime.setup_check.check_setup",
        lambda *args, **kwargs: (
            checked.append(kwargs.get("check_ports")) or {"ok": True, "checks": []}
        ),
    )
    launched = []
    monkeypatch.setattr(
        foreground,
        "launch_local_host",
        lambda directory, **kwargs: launched.append(directory)
        or {"url": "http://127.0.0.1:8766/", "unlock_url": "http://127.0.0.1:8766/unlock/key"},
    )

    cli.main(["start", "--data-dir", str(root)])

    # check_setup itself skips the port probe for an initialized firm.
    assert checked == [None, None]
    assert launched == [firm]


class _GuidedResume:
    """An initialized firm resumed through guided start, answering prompts from a script.

    The first answer is always the firm chooser; the rest answer the sign-in and resume
    questions. A prompt beyond the script ends the test.
    """

    def __init__(
        self, tmp_path, monkeypatch, capsys, answers, *, second_profile=False, llm_account=False
    ):
        import builtins

        import firm_runtime.cli as cli
        from firm_runtime import foreground, guided_start, onboarding
        from firm_runtime.runtime import Runtime
        from firm_runtime.store import Store

        class FakeTTY(io.StringIO):
            def isatty(self):
                return True

        self.cli, self.root, self.capsys = cli, tmp_path / "firms", capsys
        self.firm = self.root / "2026-10-28_codex"
        onboarding.create_firm_files(self.firm, "codex", "Build a useful firm.")
        self.auth = tmp_path / "credentials" / "chosen-auth.json"
        self.other_auth = tmp_path / "credentials" / "other-auth.json"
        self.auth.parent.mkdir()
        self.auth.write_text('{"tokens":{"access_token":"test-only"}}')
        self.auth.chmod(0o600)
        with (self.firm / "firm.toml").open("a", encoding="utf-8") as output:
            output.write(f'auth_file = "{self.auth}"\n')
            if second_profile:
                output.write(
                    '\n[accounts.codex-other]\nprovider = "codex"\nmax_active = 1\n'
                    f'auth_file = "{self.other_auth}"\n'
                    '\n[profiles.second]\nprovider = "codex"\nmodel = "gpt-6-luna"\n'
                    'effort = "medium"\naccounts = ["codex-other"]\n'
                )
            if llm_account:
                # No profile names this account; only the `llm` CLIs run on it.
                output.write(
                    '\n[accounts.codex-other]\nprovider = "codex"\nmax_active = 1\n'
                    f'auth_file = "{self.other_auth}"\n'
                )
        _invoke(monkeypatch, capsys, "init", self.firm)
        self.runtime = Runtime(Store(FirmDirectory(self.firm)))
        script = iter(["2", *answers])
        monkeypatch.setattr(builtins, "input", lambda _prompt="": next(script))
        monkeypatch.setattr(sys, "stdin", FakeTTY())
        monkeypatch.setattr(
            "firm_runtime.setup_check.check_setup",
            lambda *args, **kwargs: {"ok": True, "checks": []},
        )
        self.logins, self.launched, self.on_login = [], [], None
        monkeypatch.setattr(guided_start, "login_provider", self._login)
        monkeypatch.setattr(
            foreground,
            "launch_local_host",
            lambda directory, **kwargs: self.launched.append(directory)
            or {"url": "http://127.0.0.1:8766/", "unlock_url": "http://127.0.0.1:8766/unlock/k"},
        )

    def _login(self, provider, account, **kwargs):
        self.logins.append({"provider": provider, "account": account, **kwargs})
        if self.on_login is not None:
            self.on_login()
        return self.auth

    def hold(self, account="codex-personal", code=None):
        from firm_runtime.store import OWNER

        return self.runtime.accounts.pause(OWNER, "account", account, "auth", code=code)[
            "incident_id"
        ]

    def clear(self, incident):
        from firm_runtime.store import OWNER

        self.runtime.accounts.clear(OWNER, incident)

    def open_ids(self):
        return {item["incident_id"] for item in self.runtime.accounts.status()["incidents"]}

    def start(self):
        self.cli.main(["start", "--data-dir", str(self.root)])
        return self.capsys.readouterr().err


def test_guided_resume_signs_in_and_resumes_a_sign_in_hold_by_default(
    tmp_path, monkeypatch, capsys
):
    guided = _GuidedResume(tmp_path, monkeypatch, capsys, ["", ""])
    from firm_runtime.store import OWNER

    incident = guided.hold(code="invalid_api_key")
    profile_hold = guided.runtime.accounts.pause(OWNER, "profile", "codex", "config")["incident_id"]
    err = guided.start()
    (login,) = guided.logins
    assert login["provider"] == "codex" and login["account"] == "codex-personal"
    assert login["force_login"] is True
    assert login["target_credentials_path"] == guided.auth
    assert login["state_directory"] == guided.firm / ".setup-login" / "codex-personal"
    assert guided.open_ids() == {profile_hold}
    assert "Account codex-personal is paused (invalid_api_key)." in err
    assert "Resumed codex-personal." in err
    assert incident not in err and guided.launched == [guided.firm]


def test_guided_resume_declined_names_the_exact_incident_to_clear(tmp_path, monkeypatch, capsys):
    import shlex

    guided = _GuidedResume(tmp_path, monkeypatch, capsys, ["", "n"])
    incident = guided.hold()
    err = guided.start()
    assert len(guided.logins) == 1
    assert guided.open_ids() == {incident}
    assert "Account codex-personal stays paused." in err
    assert f"`firm clear-hold {shlex.quote(str(guided.firm))} {incident}`" in err
    assert guided.launched == [guided.firm]


@pytest.mark.parametrize("code,guidance", [
    ("oauth_org_not_allowed", "organization does not allow subscription access"),
    ("account_on_hold", "provider has put this account on hold"),
])
def test_guided_resume_does_not_sign_in_again_when_sign_in_cannot_help(
    tmp_path, monkeypatch, capsys, code, guidance
):
    guided = _GuidedResume(tmp_path, monkeypatch, capsys, ["", ""])
    incident = guided.hold(code=code)
    err = guided.start()
    assert guided.logins == []
    assert guided.open_ids() == {incident}
    assert f"Account codex-personal is paused ({code})." in err and guidance in err
    assert "Account codex-personal stays paused." in err and incident in err


def test_guided_resume_can_sign_in_with_a_different_account_after_a_provider_hold(
    tmp_path, monkeypatch, capsys
):
    guided = _GuidedResume(tmp_path, monkeypatch, capsys, ["y", "y"])
    incident = guided.hold(code="oauth_org_not_allowed")
    guided.start()
    assert len(guided.logins) == 1 and guided.logins[0]["force_login"] is True
    assert incident not in guided.open_ids()


@pytest.mark.parametrize("answer,cleared", [("", False), ("n", False), ("y", True)])
def test_guided_resume_shows_a_replaced_holds_cause_before_asking(
    tmp_path, monkeypatch, capsys, answer, cleared
):
    guided = _GuidedResume(tmp_path, monkeypatch, capsys, ["", answer])
    old = guided.hold(code="invalid_api_key")
    replaced = []

    def replace():
        guided.clear(old)
        replaced.append(guided.hold(code="account_on_hold"))

    guided.on_login = replace
    err = guided.start()
    (new,) = replaced
    # The owner signed in for the first cause. The newer one is shown, and the sign-in
    # is not taken as its answer: resuming it is no longer the default.
    assert "Account codex-personal is paused (invalid_api_key)." in err
    assert "Account codex-personal is paused (account_on_hold)." in err
    assert "provider has put this account on hold" in err
    if cleared:
        assert guided.open_ids() == set() and "Resumed codex-personal." in err
    else:
        assert guided.open_ids() == {new} and new in err and old not in err


def test_guided_resume_explains_again_when_the_same_hold_gains_a_cause(
    tmp_path, monkeypatch, capsys
):
    guided = _GuidedResume(tmp_path, monkeypatch, capsys, ["", ""])
    incident = guided.hold()
    # A run still in flight reports the provider's restriction: same incident, cause filled in.
    guided.on_login = lambda: guided.hold(code="account_on_hold")
    err = guided.start()
    assert guided.open_ids() == {incident}
    assert "Account codex-personal is paused (account_on_hold)." in err
    assert "Account codex-personal stays paused." in err and "Resumed" not in err


def test_guided_resume_asks_nothing_more_when_the_hold_was_cleared_during_sign_in(
    tmp_path, monkeypatch, capsys
):
    # Only the sign-in question is answered: a resume question would exhaust the script.
    guided = _GuidedResume(tmp_path, monkeypatch, capsys, [""])
    old = guided.hold()
    guided.on_login = lambda: guided.clear(old)
    err = guided.start()
    assert guided.open_ids() == set() and guided.launched == [guided.firm]
    assert "Resumed" not in err and "stays paused" not in err


def test_guided_resume_does_not_report_resumed_while_another_hold_remains(
    tmp_path, monkeypatch, capsys
):
    from firm_runtime.accounts import Accounts
    from firm_runtime.store import OWNER

    guided = _GuidedResume(tmp_path, monkeypatch, capsys, ["", ""])
    incident = guided.hold()
    clear, later = Accounts.clear, []

    def clear_then_another_hold(self, actor, incident_id):
        result = clear(self, actor, incident_id)
        later.append(self.pause(OWNER, "account", "codex-personal", "quota")["incident_id"])
        return result

    monkeypatch.setattr(Accounts, "clear", clear_then_another_hold)
    err = guided.start()
    assert guided.open_ids() == set(later) and incident not in guided.open_ids()
    assert "Resumed" not in err
    assert "Account codex-personal stays paused." in err and later[0] in err


def test_guided_resume_signs_in_every_routed_account_with_an_unusable_login(
    tmp_path, monkeypatch, capsys
):
    guided = _GuidedResume(tmp_path, monkeypatch, capsys, [], second_profile=True)
    err = guided.start()
    (login,) = guided.logins
    assert login["account"] == "codex-other" and login["force_login"] is False
    assert login["target_credentials_path"] == guided.other_auth
    assert login["state_directory"] == guided.firm / ".setup-login" / "codex-other"
    assert "Account codex-other needs a Codex sign-in before the firm can start." in err
    assert guided.launched == [guided.firm]


def test_guided_resume_signs_in_an_account_only_the_llm_clis_use(tmp_path, monkeypatch, capsys):
    guided = _GuidedResume(tmp_path, monkeypatch, capsys, [], llm_account=True)
    err = guided.start()
    (login,) = guided.logins
    assert login["account"] == "codex-other" and login["target_credentials_path"] == (
        guided.other_auth
    )
    assert "Account codex-other needs a Codex sign-in before the firm can start." in err


def test_provider_for_directory_follows_staffing_when_founder_profile_is_omitted(tmp_path):
    from firm_runtime.guided_start import _provider_for_directory

    (tmp_path / "firm.toml").write_text(
        'max_active = 1\n[profiles.codex]\nprovider = "codex"\nmodel = "gpt-6.1-terra"\n'
        'effort = "medium"\naccounts = ["codex-personal"]\n'
        '[accounts.codex-personal]\nprovider = "codex"\nmax_active = 1\n'
    )
    assert _provider_for_directory(tmp_path) == "codex"


def test_guided_resume_sign_in_failure_leaves_the_incident_and_does_not_start(
    tmp_path, monkeypatch, capsys
):
    guided = _GuidedResume(tmp_path, monkeypatch, capsys, [""])
    incident = guided.hold()

    def fail():
        raise guided.cli.FirmError("simulated sign-in failure")

    guided.on_login = fail
    with pytest.raises(SystemExit) as error:
        guided.start()
    assert error.value.code == 2
    assert guided.open_ids() == {incident} and guided.launched == []


def test_login_says_a_paused_firm_stays_paused_until_resumed(tmp_path, monkeypatch, capsys):
    import firm_runtime.cli as cli

    saved = tmp_path / "saved.json"
    monkeypatch.setattr(cli, "login_provider", lambda provider, account, **kwargs: saved)
    monkeypatch.setattr(sys, "argv", ["firm", "login", "codex-personal", "--provider", "codex"])
    main()
    captured = capsys.readouterr()
    assert json.loads(captured.out)["auth_file"] == str(saved)
    assert captured.err.startswith(
        "Saved. A firm that paused this account stays paused until you resume it"
    )


def test_save_credentials_installs_private_default_file(tmp_path, monkeypatch, capsys):
    from firm_runtime import accounts

    target = accounts.credentials_path("claude-personal")
    bundle = b'{"claudeAiOauth":{"accessToken":"secret","expiresAt":1}}\n'
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(bundle)))
    result = _invoke(
        monkeypatch, capsys, "save-credentials", "claude-personal", "--provider", "claude"
    )
    assert result["auth_file"] == str(target)
    assert target.read_bytes() == bundle
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert "secret" not in json.dumps(result)

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"")))
    monkeypatch.setattr(
        sys, "argv", ["firm", "save-credentials", "claude-personal", "--provider", "codex"]
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "not usable codex credentials" in capsys.readouterr().err
    assert target.read_bytes() == bundle


@pytest.mark.parametrize("terminal", [False, True])
def test_init_registers_a_github_app_only_from_a_terminal(tmp_path, monkeypatch, capsys, terminal):
    from firm_runtime import github_app

    registered = []
    monkeypatch.setattr(github_app, "register", registered.append)
    monkeypatch.setattr(
        github_app,
        "connect",
        lambda settings: {
            "app_id": 1,
            "organization": "firmery",
            "installation_id": 42,
            "bot_login": "firmery-roles[bot]",
            "bot_user_id": 777,
        },
    )
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"")))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: terminal)
    mandate = tmp_path / "mandate.md"
    mandate.write_text("Build a useful firm.")
    config = tmp_path / "firm.toml"
    config.write_text(
        'max_active = 2\nstaffing = false\nfounder_profile = "controlled"\n'
        '[profiles.controlled]\n[github]\norganization = "firmery"\n'
    )
    arguments = ["init", tmp_path / "demo", "--firm-id", "demo", "--mandate", mandate]
    if terminal:
        _invoke(monkeypatch, capsys, *arguments, "--config", config)
        assert registered == ["firmery"]
        return
    monkeypatch.setattr(sys, "argv", ["firm", *map(str, arguments), "--config", str(config)])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "run this command in a terminal" in capsys.readouterr().err
    assert registered == []


def test_github_revoke_and_grant_move_access_for_a_repository_the_firm_created(
    tmp_path, monkeypatch, capsys
):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")
    conn = sqlite3.connect(str(directory / "durable" / "firm.sqlite3"))
    try:
        conn.execute(
            "INSERT INTO github_repositories "
            "SELECT 'firmery/demo-app',employee_id,'The app',0 FROM roles LIMIT 1"
        )
        conn.executemany(
            "INSERT INTO github_grants VALUES(?,?,'write',?,0)",
            [
                ("firmery/demo-app", "founder", "created"),
                ("firmery/demo-app", "founder/web", "requested"),
            ],
        )
        # Granting asks GitHub whether the App reaches the repository.
        conn.execute(
            "UPDATE firm SET config_json=json_set(config_json,'$.github',json(?))",
            ('{"organization":"firmery","auto_create":true,"max_repositories":20,"grants":[]}',),
        )
        conn.execute("INSERT INTO github_app VALUES(1,1,'firmery',42,'firmery-roles[bot]',7)")
        conn.commit()
    finally:
        conn.close()
    from firm_runtime import github

    probes = []
    monkeypatch.setattr(github, "_mint", lambda *args: probes.append(args) or ("probe", 0))
    monkeypatch.setattr(github, "_revoke", lambda token: None)
    one = _invoke(
        monkeypatch,
        capsys,
        "github",
        "revoke",
        directory,
        "firmery/Demo-App",
        "--address",
        "founder/web",
    )
    assert one == {
        "resource": "firmery/demo-app",
        "status": "revoked",
        "address": "founder/web",
        "revoked": ["founder/web"],
        "withdrawn": [],
    }
    rest = _invoke(monkeypatch, capsys, "github", "revoke", directory, "firmery/demo-app")
    assert rest["revoked"] == ["founder", "founder/web"]
    # Granting one address back would lift the firm-wide revocation for everyone.
    monkeypatch.setattr(
        sys,
        "argv",
        ["firm", "github", "grant", str(directory), "firmery/demo-app", "--address", "founder/web"],
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert "is revoked for every role, which covers founder/web" in capsys.readouterr().err
    restored = _invoke(monkeypatch, capsys, "github", "grant", directory, "firmery/demo-app")
    assert restored == {
        "resource": "firmery/demo-app",
        "status": "granted",
        "address": None,
        "cleared": ["every role", "founder/web"],
        "granted": None,
        "answered": [],
    }
    assert len(probes) == 2
    monkeypatch.setattr(
        sys, "argv", ["firm", "github", "revoke", str(directory), "firmery/elsewhere"]
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "not a repository this firm created" in capsys.readouterr().err


@pytest.mark.parametrize("change", ["invalid_profile", "remove_current_profile"])
def test_configure_rejects_local_errors_before_registering_github(
    tmp_path, monkeypatch, capsys, change
):
    from firm_runtime import github_app

    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")
    config = tmp_path / "replacement.toml"
    profile = "absent" if change == "invalid_profile" else "replacement"
    config.write_text(
        f'max_active = 2\nstaffing = false\nfounder_profile = "{profile}"\n'
        '[profiles.replacement]\n[github]\norganization = "firmery"\n'
    )
    registrations = []
    monkeypatch.setattr(github_app, "ensure_app", lambda *args: registrations.append(args))
    monkeypatch.setattr(sys, "argv", ["firm", "configure", str(directory), "--config", str(config)])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert registrations == []
    message = capsys.readouterr().err
    assert ("founder_profile" if change == "invalid_profile" else "retain") in message


@pytest.mark.parametrize("flags,expected", [([], 1800), (["--timeout", "90"], 90)])
def test_start_passes_idle_timeout_to_foreground(tmp_path, monkeypatch, capsys, flags, expected):
    from firm_runtime import foreground

    received = {}
    monkeypatch.setattr(foreground, "serve", lambda runtime, **kwargs: received.update(kwargs))
    directory = _init_firm(tmp_path, monkeypatch, capsys, firm_id="demo")
    sandbox = tmp_path / "custom-sandbox.toml"
    sandbox.write_text("custom")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "firm",
            "start",
            str(directory),
            "--sandbox-config",
            str(sandbox),
            "--foreground",
            *flags,
        ],
    )
    main()
    assert received["timeout"] == expected
    assert received["wait_for_resume"] is True
    assert received["sandbox_config"] == sandbox


def test_status_reports_sandbox_state_when_configured(tmp_path, monkeypatch, capsys, guest):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")
    _mark_sandbox(guest, directory, state="stopped")
    status = _invoke(monkeypatch, capsys, "status", directory)
    assert status["sandbox_state"] == "stopped"
    assert "sandbox_error" not in status


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_status_reports_host_startup_error_until_cleared(
    tmp_path, monkeypatch, capsys, flags, guest
):
    import urllib.request

    from starlette.testclient import TestClient

    from firm_runtime import foreground, loopback
    from firm_runtime.console import build_console_app
    from firm_runtime.console_context import console_scope
    from firm_runtime.runtime import Runtime
    from firm_runtime.store import Store
    from firm_sandbox.host_paths import atomic_write_json

    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")
    _mark_sandbox(guest, directory, state="stopped")
    runtime = Runtime(Store(FirmDirectory(directory)))
    control = foreground.HostControl(lambda **kwargs: None)
    app = build_console_app(runtime, allowed_host="127.0.0.1:8766", control=control)
    record = {
        "pid": os.getpid(),
        "mcp_port": 8765,
        "console_port": 8766,
        "firm_id": "demo",
        "console_scope": console_scope(runtime.store.path, "demo"),
    }
    atomic_write_json(directory / "durable" / foreground.HOST_RECORD, record)
    with TestClient(app, base_url="http://127.0.0.1:8766") as client:

        class Response(io.BytesIO):
            status = 200

        def console_read(request, timeout):
            response = client.get(request.full_url, headers=dict(request.header_items()))
            assert response.status_code == 200
            return Response(response.content)

        def opener(*handlers):
            assert any(
                isinstance(handler, urllib.request.ProxyHandler) and handler.proxies == {}
                for handler in handlers
            )
            return SimpleNamespace(open=console_read)

        monkeypatch.setattr(loopback.urllib.request, "build_opener", opener)
        assert "startup_error" not in _invoke(monkeypatch, capsys, "status", directory, *flags)
        for message in (
            "Firm startup failed: provisioning. The host is confirming VM shutdown before "
            "allowing retry.",
            "Firm startup failed: provisioning. VM shutdown is confirmed; correct the cause, "
            "then retry.",
        ):
            control.set_startup_error(message)
            status = _invoke(monkeypatch, capsys, "status", directory, *flags)
            assert status["startup_error"] == message
            assert status["state"] == status["sandbox_state"] == "stopped"
        control.clear_startup_error()
        assert "startup_error" not in _invoke(monkeypatch, capsys, "status", directory, *flags)

    def offline(request, timeout):
        raise OSError("host is unavailable")

    monkeypatch.setattr(
        loopback.urllib.request, "build_opener", lambda *handlers: SimpleNamespace(open=offline)
    )
    assert "startup_error" not in _invoke(monkeypatch, capsys, "status", directory, *flags)


def test_status_reports_unknown_sandbox_state_on_broken_config(tmp_path, monkeypatch, capsys):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")
    config_file(directory).write_text("[firm")
    status = _invoke(monkeypatch, capsys, "status", directory)
    assert status["sandbox_state"] == "unknown"
    assert status["sandbox_error"]


def test_delete_refuses_when_database_state_is_not_stopped(tmp_path, monkeypatch, capsys):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")
    conn = sqlite3.connect(str(directory / "durable" / "firm.sqlite3"))
    conn.execute("UPDATE firm SET state='running'")
    conn.commit()
    conn.close()
    monkeypatch.setattr(sys, "argv", ["firm", "delete", str(directory), "--confirm", "demo"])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "stop the firm" in capsys.readouterr().err


def test_delete_refuses_with_active_activations(tmp_path, monkeypatch, capsys):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")
    _insert_active_activation(directory / "durable" / "firm.sqlite3")
    monkeypatch.setattr(sys, "argv", ["firm", "delete", str(directory), "--confirm", "demo"])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "admitted or running" in capsys.readouterr().err


def test_delete_refuses_while_execution_host_lock_is_held(tmp_path, monkeypatch, capsys):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")
    with hold(FirmDirectory(directory).locks, HOST_LOCK, timeout=0):
        monkeypatch.setattr(sys, "argv", ["firm", "delete", str(directory), "--confirm", "demo"])
        with pytest.raises(SystemExit) as error:
            main()
        assert error.value.code == 2
        assert "execution host owns" in capsys.readouterr().err


def test_delete_refuses_when_vm_running(tmp_path, monkeypatch, capsys, guest):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")
    _mark_sandbox(guest, directory, state="running")
    firm_id = _invoke(monkeypatch, capsys, "status", directory)["firm_id"]

    monkeypatch.setattr(sys, "argv", ["firm", "delete", str(directory), "--confirm", firm_id])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "stopped" in capsys.readouterr().err
    assert directory.exists()


def test_delete_refuses_with_wrong_confirmation(tmp_path, monkeypatch, capsys, guest):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")
    _mark_sandbox(guest, directory, state="stopped")

    monkeypatch.setattr(sys, "argv", ["firm", "delete", str(directory), "--confirm", "wrong-id"])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "does not match" in capsys.readouterr().err
    assert directory.exists()


def test_delete_removes_a_stopped_firm(tmp_path, monkeypatch, capsys, guest):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "demo")
    _mark_sandbox(guest, directory, state="stopped")
    firm_id = _invoke(monkeypatch, capsys, "status", directory)["firm_id"]
    # What the stopped VM keeps outside the firm directory: left behind, a new firm made
    # at this path finds an instance it never created and cannot boot.
    paths = lima_paths.lima_paths(directory / "durable" / "linux", instance="linux")
    paths.prepare()
    assert paths.projected and paths.runtime.is_dir()

    result = _invoke(monkeypatch, capsys, "delete", directory, "--confirm", firm_id)
    assert result == {"directory": str(directory), "firm_id": firm_id, "status": "deleted"}
    assert not directory.exists()
    assert not paths.runtime.exists()
    assert tmp_path.exists()


def test_list_reports_directory_state_size_and_newest_event(tmp_path, monkeypatch, capsys, guest):
    alpha = _init_firm(tmp_path, monkeypatch, capsys, "alpha")
    beta = _init_firm(tmp_path, monkeypatch, capsys, "beta")

    _mark_sandbox(guest, alpha, state="stopped")
    (alpha / "durable" / "blob").write_bytes(b"x" * 4096)
    (alpha / "durable" / "events.jsonl").write_text(
        '{"time": "2020-01-01T00:00:00+00:00", "kind": "firm.stopped"}\n'
        '{"time": "2021-06-15T12:00:00+00:00", "kind": "firm.stopped"}\n'
    )

    _mark_sandbox(guest, beta, state="running")

    # An immediate subdirectory without a firm database, and a dotted one, are both skipped,
    # even when the former carries a sandbox identity file.
    not_a_firm = tmp_path / "not-a-firm"
    (not_a_firm / "durable").mkdir(mode=0o700, parents=True)
    not_a_firm.chmod(0o700)
    (not_a_firm / "durable" / "firm.json").write_text("{}")
    hidden = tmp_path / ".hidden"
    (hidden / "durable").mkdir(parents=True)
    (hidden / "durable" / "firm.sqlite3").write_bytes(b"")

    entries = _invoke(monkeypatch, capsys, "list", tmp_path)

    by_directory = {entry["directory"]: entry for entry in entries}
    assert set(by_directory) == {"alpha", "beta"}
    assert by_directory["alpha"]["firm_id"] == "alpha"
    assert by_directory["alpha"]["sandbox_state"] == "stopped"
    assert by_directory["alpha"]["newest_event_at"] == "2021-06-15T12:00:00+00:00"
    expected_size = sum(
        path.stat().st_blocks * 512
        for path in (alpha / "durable").rglob("*")
        if path.is_file() and not path.is_symlink()
    )
    assert by_directory["alpha"]["durable_bytes"] == expected_size
    assert by_directory["beta"]["firm_id"] == "beta"
    assert by_directory["beta"]["sandbox_state"] == "running"
    assert by_directory["beta"]["newest_event_at"] is None
    assert [entry["needs_attention"] for entry in entries] == [None, None]


def test_list_never_reads_or_writes_through_a_firm_directory_it_refuses(
    tmp_path, monkeypatch, capsys, guest
):
    """A firm open to others, or whose durable/ is a link, is listed as needing attention
    and left as it is: nothing is read through the link and no lock directory is made."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    db = sqlite3.connect(elsewhere / "firm.sqlite3")
    db.execute("CREATE TABLE firm(singleton INTEGER, firm_id TEXT)")
    db.execute("INSERT INTO firm VALUES(1, 'someone-elses')")
    db.commit()
    db.close()
    (elsewhere / "events.jsonl").write_text('{"time": "2026-01-01T00:00:00+00:00"}\n')
    firms = tmp_path / "firms"
    firms.mkdir(mode=0o700)
    linked = firms / "linked"
    linked.mkdir(mode=0o700)
    (linked / "durable").symlink_to(elsewhere, target_is_directory=True)
    open_firm = firms / "open"
    (open_firm / "durable").mkdir(mode=0o755, parents=True)
    (open_firm / "durable" / "firm.sqlite3").write_bytes(b"")
    open_firm.chmod(0o755)
    # A plain shared directory that never was a firm is not listed at all.
    (firms / "notes").mkdir(mode=0o755)
    before = sorted((str(path), path.lstat().st_mode) for path in tmp_path.rglob("*"))

    entries = _invoke(monkeypatch, capsys, "list", firms)

    assert [entry["directory"] for entry in entries] == ["linked", "open"]
    for entry in entries:
        assert entry["firm_id"] is None and entry["newest_event_at"] is None
        assert "chmod 700" in entry["needs_attention"]
    assert sorted((str(path), path.lstat().st_mode) for path in tmp_path.rglob("*")) == before
    assert guest.roots == []  # No sandbox was opened for either.


@pytest.mark.parametrize("unsafe", ["open", "link"])
def test_list_shows_a_firm_whose_lock_directory_it_refuses_and_lists_the_rest(
    tmp_path, monkeypatch, capsys, unsafe, guest
):
    """One firm's locks/ open to others or a link is that firm's row needing attention,
    with the owner's action; the listing still reports every other firm."""
    alpha = _init_firm(tmp_path, monkeypatch, capsys, "alpha")
    _mark_sandbox(guest, alpha, state="stopped")
    beta = _init_firm(tmp_path, monkeypatch, capsys, "beta")
    (beta / "durable" / "events.jsonl").write_text('{"time": "2026-01-01T00:00:00+00:00"}\n')
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    shutil.rmtree(beta / "locks", ignore_errors=True)
    if unsafe == "open":
        (beta / "locks").mkdir(mode=0o755)
        (beta / "locks").chmod(0o755)
    else:
        (beta / "locks").symlink_to(elsewhere, target_is_directory=True)

    entries = {entry["directory"]: entry for entry in _invoke(monkeypatch, capsys, "list",
                                                              tmp_path)}

    assert entries["alpha"]["needs_attention"] is None
    assert entries["alpha"]["sandbox_state"] == "stopped"
    assert f"chmod 700 {beta / 'locks'}" in entries["beta"]["needs_attention"]
    assert list(elsewhere.iterdir()) == []


def test_list_opens_each_firms_sandbox_in_its_own_directory_through_a_linked_config(
    tmp_path, monkeypatch, capsys, guest
):
    """A sandbox.toml the owner links in from elsewhere names settings only: the sandbox
    `firm list` opens, and every record it writes, stay in the firm's own directory."""
    (tmp_path / "firms").mkdir(mode=0o700)
    alpha = _init_firm(tmp_path / "firms", monkeypatch, capsys, "alpha")
    kept = tmp_path / "dotfiles"
    kept.mkdir(mode=0o700)
    (kept / "sandbox.toml").write_text('[firm]\nid = "alpha"\n')
    config_file(alpha).symlink_to(kept / "sandbox.toml")
    guest.roots.clear()

    (entry,) = [e for e in _invoke(monkeypatch, capsys, "list", tmp_path / "firms")
                if e["directory"] == "alpha"]

    assert entry["sandbox_state"] == "stopped"
    assert guest.roots == [alpha.resolve()]
    assert [path.name for path in kept.iterdir()] == ["sandbox.toml"]


def test_list_durable_size_ignores_symlinks(tmp_path, monkeypatch, capsys, guest):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "alpha")
    _mark_sandbox(guest, directory, state="stopped")

    def alpha_size():
        entries = _invoke(monkeypatch, capsys, "list", tmp_path)
        return next(e for e in entries if e["directory"] == "alpha")["durable_bytes"]

    # Take a baseline after the database has settled, then confirm that a symlink to a
    # much larger file outside durable/ contributes nothing once it is added.
    before = alpha_size()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"y" * 10_000)
    (directory / "durable" / "link").symlink_to(outside)

    assert alpha_size() == before


def test_list_counts_the_space_a_sparse_vm_disk_occupies_not_its_virtual_size(
    tmp_path, monkeypatch, capsys, guest
):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "alpha")
    _mark_sandbox(guest, directory, state="stopped")

    def alpha_size():
        entries = _invoke(monkeypatch, capsys, "list", tmp_path)
        return next(e for e in entries if e["directory"] == "alpha")["durable_bytes"]

    before = alpha_size()
    disk = directory / "durable" / "linux-disk.img"
    with disk.open("wb") as stream:
        stream.truncate(1 << 30)  # A 1 GiB virtual disk holding nothing yet.
    assert disk.stat().st_size == 1 << 30
    if disk.stat().st_blocks * 512 >= 1 << 20:
        pytest.skip("this volume does not keep sparse files")
    assert alpha_size() - before < 1 << 20


@pytest.mark.parametrize("mode,enabled", [("on", True), ("off", False), ("status", None)])
def test_owner_network_command_controls_only_selected_vm(
    tmp_path, monkeypatch, capsys, guest, mode, enabled
):
    import firm_sandbox

    directory = _init_firm(tmp_path, monkeypatch, capsys, "2026-09-14_network-probe")
    config_file(directory).write_text("")
    monkeypatch.setattr(firm_sandbox, "Sandbox", guest.sandbox)
    result = _invoke(monkeypatch, capsys, "network", directory, mode)
    assert guest.roots == [directory]
    if enabled is None:
        assert result["enabled"] is True and result["mode"] == "observe"
        assert set(result) == {
            "enabled", "mode", "tooling_hosts", "allowed_hosts", "egress", "vms",
        }
    else:
        assert result == {"linux": {"egress": enabled, "live": False}}
    # The switch is the firm's own record, which the next status reads back.
    status = _invoke(monkeypatch, capsys, "network", directory, "status")
    assert status["enabled"] is (True if enabled is None else enabled)


def test_owner_decides_requests_and_hosts_through_the_sandbox(
    tmp_path, monkeypatch, capsys, guest
):
    import firm_sandbox
    from firm_runtime.runtime import Runtime
    from firm_runtime.store import Store

    directory = _init_firm(tmp_path, monkeypatch, capsys, "2026-10-26_requests")
    config_file(directory).write_text("")
    monkeypatch.setattr(firm_sandbox, "Sandbox", guest.sandbox)

    def granted():
        """The hosts the firm's sandbox has granted; every sandbox opened was this firm's."""
        hosts = list(guest.sandbox(Config.load(FirmDirectory(directory))).granted_hosts())
        assert set(guest.roots) == {directory}
        return hosts

    runtime = Runtime(Store(FirmDirectory(directory)))
    runtime.start()
    founder = runtime.admit()
    runtime.mark_started(founder.activation_id)
    tools = runtime.tools(founder.token)
    tools.request_access("network_host", "pypi.org", "Install packages", "ask-pypi")
    tools.request_access("network_host", "pastebin.com", "Share a log", "ask-paste")

    listing = _invoke(monkeypatch, capsys, "requests", directory)
    assert [item["resource"] for item in listing["pending"]] == ["pypi.org", "pastebin.com"]
    assert _invoke(monkeypatch, capsys, "requests", directory, "grant", "q1")["status"] == (
        "granted"
    )
    assert granted() == ["pypi.org"]
    # A write that failed part-way left a host on the VM that the firm never granted.
    guest.sandbox(Config.load(FirmDirectory(directory))).set_allowed_hosts(
        ["pastebin.com", "pypi.org"]
    )
    denied = _invoke(
        monkeypatch, capsys, "requests", directory, "deny", "q2", "--reason", "Use the drive."
    )
    # A denial rewrites the recorded grants, removing anything a failed write left behind.
    assert denied["status"] == "denied" and granted() == ["pypi.org"]
    _invoke(monkeypatch, capsys, "network", directory, "allow", "npmjs.org")
    assert granted() == ["npmjs.org", "pypi.org"]
    _invoke(monkeypatch, capsys, "network", directory, "revoke", "pypi.org")
    assert granted() == ["npmjs.org"]
    listing = _invoke(monkeypatch, capsys, "requests", directory)
    assert listing["pending"] == []
    assert {item["request_id"]: item["status"] for item in listing["recent"]} == {
        "q1": "withdrawn",
        "q2": "denied",
    }
    monkeypatch.setattr(sys, "argv", ["firm", "network", str(directory), "allow"])
    with pytest.raises(SystemExit):
        main()
    assert "take one host" in capsys.readouterr().err


def test_llm_config_applied_by_init_and_configure(tmp_path, monkeypatch, capsys):
    from firm_runtime.accounts import LLM_DEFAULTS
    from firm_runtime.store import Store

    directory = _init_firm(tmp_path, monkeypatch, capsys, "llm-config")
    store = Store(FirmDirectory(directory))

    def stored():
        with store.read() as db:
            return json.loads(store.firm(db)["config_json"])

    assert stored()["llm"] == LLM_DEFAULTS
    config = tmp_path / "replacement.toml"
    base = 'max_active = 2\nstaffing = false\nfounder_profile = "controlled"\n'
    config.write_text(
        base + "[profiles.controlled]\n[llm]\nmax_concurrent = 1\n"
        '[llm.claude]\nmodel = "custom-opus"\neffort = "high"\n'
        '[summary.codex]\nmodel = "summary-test"\neffort = "low"\n'
    )
    result = _invoke(monkeypatch, capsys, "configure", directory, "--config", config)
    assert result["status"] == "applied"
    assert stored()["llm"] == {
        **LLM_DEFAULTS,
        "max_concurrent": 1,
        "claude": {"model": "custom-opus", "effort": "high"},
    }
    assert stored()["summary"]["codex"]["model"] == "summary-test"
    before = stored()
    config.write_text(base + "[profiles.controlled]\n[llm]\nmax_concurrent = true\n")
    monkeypatch.setattr(sys, "argv", ["firm", "configure", str(directory), "--config", str(config)])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "positive integer" in capsys.readouterr().err
    assert stored() == before


@pytest.mark.parametrize(
    "flags,expected",
    [
        (["--set"], {"scope": None, "functions": []}),
        (["--set", "--scope", "firm-leader"], {"scope": "firm-leader", "functions": []}),
        (
            [
                "--set",
                "--scope",
                "specialist-adviser",
                "--function",
                "sales",
                "--function",
                "legal",
            ],
            {"scope": "specialist-adviser", "functions": ["legal", "sales"]},
        ),
    ],
)
def test_guidance_cli_sets_exact_selection_and_replays(
    tmp_path, monkeypatch, capsys, flags, expected
):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "guidance")
    args = ("guidance", directory, "founder", *flags, "--request-id", "set")
    assert _invoke(monkeypatch, capsys, *args) == expected
    assert _invoke(monkeypatch, capsys, *args) == expected


@pytest.mark.parametrize("staffing", [False, True])
def test_guidance_cli_automatic_uses_current_revision_in_both_staffing_modes(
    tmp_path, monkeypatch, capsys, staffing
):
    from firm_runtime import guidance
    from firm_runtime.runtime import Runtime
    from firm_runtime.store import OWNER, Store

    directory = _init_firm(tmp_path, monkeypatch, capsys, "guidance")
    runtime = Runtime(Store(FirmDirectory(directory)))
    if staffing:
        with runtime.store.read() as db:
            config = runtime.store.config(db)
        config["profiles"]["controlled"] = {"provider": "codex", "model": "test", "effort": "low"}
        config["staffing"] = {"profile": "controlled", "classes": {
            "low": "controlled", "medium": "controlled", "high": "controlled"
        }}
        runtime.owner.configure(OWNER, config)
    _invoke(monkeypatch, capsys, "guidance", directory, "founder", "--set", "--request-id", "set")
    runtime.lifecycle.revise_mandate(OWNER, "founder", 0, "New mandate", request_id="rev")
    assert _invoke(monkeypatch, capsys, "guidance", directory, "founder", "--automatic",
                   "--request-id", "auto") == {"scope": "firm-leader", "functions": []}
    with runtime.store.read() as db:
        record = guidance.record(db, "founder")
        if staffing:
            assert record["state"] == "pending"
            assert record["revision"] == 1
        else:
            assert record is None


@pytest.mark.parametrize("flags", [
    ["--set", "--scope", "legal"], ["--set", "--function", "team-leader"],
    ["--set", "--function", "unknown"], ["--automatic", "--function", "legal"],
])
def test_guidance_cli_refuses_invalid_selection(tmp_path, monkeypatch, capsys, flags):
    directory = _init_firm(tmp_path, monkeypatch, capsys, "guidance")
    monkeypatch.setattr(sys, "argv", ["firm", "guidance", str(directory), "founder", *flags,
                                    "--request-id", "set"])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert capsys.readouterr().err


def test_init_rejects_a_bad_firm_id_before_creating_the_database(tmp_path, monkeypatch, capsys):
    from firm_runtime import github_app

    registrations = []
    monkeypatch.setattr(github_app, "ensure_app", lambda *args: registrations.append(args))
    mandate = tmp_path / "mandate.md"
    mandate.write_text("Build a useful firm.")
    config = tmp_path / "firm.toml"
    config.write_text(
        'max_active = 2\nstaffing = false\nfounder_profile = "controlled"\n'
        '[profiles.controlled]\n[github]\norganization = "firmery"\n'
    )
    directory = tmp_path / "bad-id"
    monkeypatch.setattr(
        sys,
        "argv",
        ["firm", "init", str(directory), "--firm-id", "Bad ID", "--mandate", str(mandate),
         "--config", str(config)],
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "invalid firm_id: 'Bad ID'" in capsys.readouterr().err
    assert not (directory / "durable" / "firm.sqlite3").exists()
    assert registrations == []


def test_commands_explain_a_missing_or_unreadable_database(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "missing"
    missing.mkdir(mode=0o700)
    monkeypatch.setattr(sys, "argv", ["firm", "status", str(missing)])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    err = capsys.readouterr().err
    assert str(missing / "durable" / "firm.sqlite3") in err
    assert f"`firm init {missing}`" in err

    corrupt = _init_firm(tmp_path, monkeypatch, capsys, "corrupt")
    database = corrupt / "durable" / "firm.sqlite3"
    for leftover in database.parent.glob("firm.sqlite3-*"):
        leftover.unlink()
    database.write_bytes(b"not a database" * 512)
    monkeypatch.setattr(sys, "argv", ["firm", "status", str(corrupt)])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert capsys.readouterr().err.startswith("firm: ")
