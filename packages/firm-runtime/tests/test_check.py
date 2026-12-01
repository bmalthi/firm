import errno
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tomllib
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest
from runtime_test_support import make_runtime

from firm_runtime.cli import main
from firm_runtime.lifecycle import validate_config
from firm_runtime.runtime import Runtime
from firm_runtime.store import Store
from firm_sandbox import RequestRefused
from firm_sandbox.firm_paths import FirmDirectory, config_file


@contextmanager
def _connect(path):
    """Commit or roll back like sqlite3's own context manager, then also close."""
    with closing(sqlite3.connect(path)) as connection, connection:
        yield connection


def _ports():
    sockets = [socket.socket(socket.AF_INET, socket.SOCK_STREAM) for _ in range(2)]
    try:
        for listener in sockets:
            listener.bind(("127.0.0.1", 0))
        return tuple(listener.getsockname()[1] for listener in sockets)
    finally:
        for listener in sockets:
            listener.close()


def _mock_supported_host(monkeypatch):
    monkeypatch.setattr(
        "firm_runtime.setup_check._check_host_platform",
        lambda: {"check": "host_platform", "status": "good", "message": "test Apple Silicon"},
    )
    monkeypatch.setattr(
        "firm_runtime.setup_check._check_lima",
        lambda: {"check": "lima", "status": "good", "message": "test Lima"},
    )
    monkeypatch.setattr("firm_runtime.setup_check._host_memory_gib", lambda: 32.0)
    monkeypatch.setattr(
        "firm_runtime.setup_check.shutil.disk_usage",
        lambda path: type("Disk", (), {"free": 128 * 1024**3})(),
    )


def _invoke(monkeypatch, capsys, directory, *, ports=None, fails=False):
    ports = ports or _ports()
    monkeypatch.setattr("firm_runtime.setup_check.shutil.which", lambda command: "/usr/bin/true")
    _mock_supported_host(monkeypatch)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "firm",
            "check",
            str(directory),
            "--mcp-port",
            str(ports[0]),
            "--console-port",
            str(ports[1]),
        ],
    )
    if fails:
        with pytest.raises(SystemExit) as error:
            main()
        assert error.value.code == 2
    else:
        main()
    return json.loads(capsys.readouterr().out)


CONTROLLED_CONFIG = (
    'max_active = 1\nstaffing = false\nfounder_profile = "controlled"\n[profiles.controlled]\n'
)


def _write_controlled_files(directory):
    directory.mkdir(mode=0o700)
    (directory / "mandate.md").write_text("Build a useful firm.\n")
    (directory / "firm.toml").write_text(CONTROLLED_CONFIG)
    config_file(directory).write_text(f'[firm]\nid = "{directory.name}"\n')


def _checks(report):
    return {item["check"]: item for item in report["checks"]}


def test_host_platform_requires_arm_macos_and_lima_vz_os_baseline():
    from firm_runtime.setup_check import _check_host_platform

    assert (
        _check_host_platform(system="Darwin", machine="arm64", mac_version="13.0")["status"]
        == "good"
    )
    assert (
        _check_host_platform(system="Darwin", machine="x86_64", mac_version="15.0")["status"]
        == "failure"
    )
    assert (
        _check_host_platform(system="Darwin", machine="arm64", mac_version="12.7")["status"]
        == "failure"
    )
    assert (
        _check_host_platform(system="Linux", machine="aarch64", mac_version="")["status"]
        == "failure"
    )


def test_lima_check_requires_tested_minimum_and_reports_version(monkeypatch):
    from types import SimpleNamespace

    from firm_runtime.setup_check import _check_lima

    monkeypatch.setattr(
        "firm_runtime.setup_check.shutil.which", lambda _: "/opt/homebrew/bin/limactl"
    )
    monkeypatch.setattr(
        "firm_runtime.setup_check.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout="limactl version 2.2.0\n", stderr=""
        ),
    )
    assert "2.2.0" in _check_lima()["message"]
    monkeypatch.setattr(
        "firm_runtime.setup_check.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout="limactl version 2.1.0\n", stderr=""
        ),
    )
    old = _check_lima()
    assert old["status"] == "failure"
    assert "brew upgrade lima" in old["action"]


def test_resource_check_uses_configured_vm_memory_and_disk(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from firm_runtime.setup_check import _check_vm_resources

    monkeypatch.setattr("firm_runtime.setup_check._host_memory_gib", lambda: 11.5)
    monkeypatch.setattr(
        "firm_runtime.setup_check.shutil.disk_usage",
        lambda path: SimpleNamespace(free=50 * 1024**3),
    )
    checks = {item["check"]: item for item in _check_vm_resources(tmp_path, 8, 60)}
    assert checks["host_memory"]["status"] == "failure"
    assert checks["host_disk"]["status"] == "failure"
    monkeypatch.setattr("firm_runtime.setup_check._host_memory_gib", lambda: 32.0)
    monkeypatch.setattr(
        "firm_runtime.setup_check.shutil.disk_usage",
        lambda path: SimpleNamespace(free=80 * 1024**3),
    )
    checks = {item["check"]: item for item in _check_vm_resources(tmp_path, 8, 60)}
    assert checks["host_memory"]["status"] == "good"
    assert checks["host_disk"]["status"] == "good"


def test_database_initialization_state_distinguishes_safe_partial_and_live_data(tmp_path):

    from firm_runtime.setup_check import database_initialization_state

    firm = FirmDirectory(tmp_path)
    database_path = firm.database
    assert database_initialization_state(firm) == "missing"
    Runtime(Store(firm))
    assert database_initialization_state(firm) == "partial"
    with _connect(database_path) as connection:
        connection.execute("CREATE TABLE unrecognized (value TEXT)")
        connection.execute("INSERT INTO unrecognized VALUES ('keep')")
    assert database_initialization_state(firm) == "invalid"
    with _connect(database_path) as connection:
        connection.execute("DROP TABLE unrecognized")
    make_runtime(
        tmp_path,
        validate_config(
            tomllib.loads(
                'max_active = 1\nstaffing = false\nfounder_profile = "controlled"\n'
                "[profiles.controlled]\n"
            )
        ),
        name="demo", mandate="Build a useful firm.", store=Store(firm),
    )
    assert database_initialization_state(firm) == "initialized"


def test_a_fresh_database_is_partial_whatever_its_empty_tables(tmp_path):
    from firm_runtime.setup_check import database_initialization_state

    firm = FirmDirectory(tmp_path, create=True)
    database_path = firm.database
    Store(firm)
    with _connect(database_path) as connection:
        names = [row[0] for row in connection.execute("SELECT name FROM runtime_secrets")]
    assert names == ["file_server_identity"]
    assert database_initialization_state(firm) == "partial"
    # Store creates missing tables on open, so the table set is not a gate; only rows are.
    with _connect(database_path) as connection:
        connection.execute("CREATE TABLE unexpected_empty(value TEXT)")
        connection.execute("DROP TABLE reminders")
    assert database_initialization_state(firm) == "partial"
    with _connect(database_path) as connection:
        connection.execute("INSERT INTO runtime_secrets VALUES('unexpected','x')")
    assert database_initialization_state(firm) == "invalid"


def _snapshot(root):
    snapshot = {}
    for path in sorted((root, *root.rglob("*"))):
        details = path.lstat()
        snapshot[str(path.relative_to(root))] = (
            stat.S_IFMT(details.st_mode),
            stat.S_IMODE(details.st_mode),
            details.st_mtime_ns,
            details.st_size,
            path.read_bytes() if path.is_file() else None,
        )
    return snapshot


def test_check_before_init_is_read_only_and_controlled_execution_skips_credentials(
    tmp_path, monkeypatch, capsys
):
    directory = tmp_path / "demo"
    _write_controlled_files(directory)
    before = _snapshot(directory)

    report = _invoke(monkeypatch, capsys, directory)

    assert report["ok"] is True
    assert report["initialized"] is False
    assert _checks(report)["database"]["status"] == "skipped"
    assert _checks(report)["credentials"]["status"] == "skipped"
    assert _checks(report)["mcp_port"]["status"] == "good"
    assert _checks(report)["console_port"]["status"] == "good"
    assert _snapshot(directory) == before
    assert not (directory / "durable").exists()


@pytest.mark.parametrize("unsafe", ["symlink", "writable", "foreign_owned"])
def test_check_rejects_directory_init_would_refuse(tmp_path, monkeypatch, capsys, unsafe):
    target = tmp_path / "demo"
    _write_controlled_files(target)
    directory = target
    if unsafe == "symlink":
        directory = tmp_path / "firm-link"
        directory.symlink_to(target, target_is_directory=True)
    elif unsafe == "writable":
        target.chmod(0o777)
    else:
        owner_uid = target.stat().st_uid
        monkeypatch.setattr("firm_runtime.setup_check.os.getuid", lambda: owner_uid + 1)

    report = _invoke(monkeypatch, capsys, directory, fails=True)

    assert _checks(report)["directory"]["status"] == "failure"
    if unsafe == "symlink":
        assert directory.is_symlink()
    elif unsafe == "writable":
        assert stat.S_IMODE(target.stat().st_mode) == 0o777


@pytest.mark.parametrize("target", [".", "durable", "locks"])
def test_check_refuses_an_initialized_firm_directory_start_would_refuse(
    tmp_path, monkeypatch, capsys, target
):
    directory = tmp_path / "demo"
    _write_controlled_files(directory)
    (directory / "durable").mkdir(mode=0o700)
    make_runtime(
        tmp_path, validate_config(tomllib.loads(CONTROLLED_CONFIG)), name="demo",
        mandate="Build a useful firm.\n", store=Store(FirmDirectory(directory)),
    )
    assert _invoke(monkeypatch, capsys, directory)["ok"] is True
    path = (directory / target).absolute()
    path.chmod(0o755)
    # Its running host would hold its ports; a held port must not be reported either.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        report = _invoke(
            monkeypatch, capsys, directory, ports=(held.getsockname()[1], _ports()[1]),
            fails=True,
        )

    checks = _checks(report)
    assert checks["directory"]["status"] == "failure"
    assert f"`chmod 700 {path}`" in checks["directory"]["action"]
    # Only the directory is at fault: every check that would read it waits for it, so
    # nothing advises replacing a sound database or freeing a port its own host holds.
    assert [name for name, c in checks.items() if c["status"] == "failure"] == ["directory"]
    assert [name for name, c in checks.items() if "action" in c] == ["directory"]
    for name in ("database", "mandate", "firm_config", "sandbox_config", "credentials",
                 "mcp_port", "console_port"):
        assert checks[name]["status"] == "skipped", name
    assert "saved_configuration" not in checks
    # The validation firm start runs first refuses it too, rather than the host later.
    with pytest.raises(RequestRefused, match="owner-only"):
        FirmDirectory(directory)
    path.chmod(0o700)
    assert _invoke(monkeypatch, capsys, directory)["ok"] is True


@pytest.mark.parametrize("name", ["My Firm", "firm.v2", "x" * 70])
def test_check_never_advises_a_firm_id_the_loader_refuses(tmp_path, name):
    from firm_runtime.setup_check import check_setup
    from firm_sandbox import Config

    directory = tmp_path / name
    _write_controlled_files(directory)
    config_file(directory).write_text('[firm]\nid = "demo"\n')

    check = _checks(check_setup(directory, check_ports=False))["sandbox_config"]

    assert check["status"] == "failure"
    assert f"the firm directory name {name!r} cannot be used as a firm ID" in check["message"]
    assert "Set sandbox.toml [firm].id to" not in check["action"]
    # The directory name itself, lower-cased, is what the loader would refuse.
    config_file(directory).write_text(f'[firm]\nid = "{name.lower()}"\n')
    with pytest.raises(ValueError, match="Firm IDs must"):
        Config.load(FirmDirectory(directory))


def test_check_holds_mandate_md_to_the_runtime_mandate_limit(tmp_path):
    from firm_runtime.lifecycle import MAX_MANDATE_BYTES
    from firm_runtime.setup_check import check_setup

    directory = tmp_path / "demo"
    _write_controlled_files(directory)
    (directory / "mandate.md").write_text("é" * (MAX_MANDATE_BYTES // 2))
    assert _checks(check_setup(directory, check_ports=False))["mandate"]["status"] == "good"
    (directory / "mandate.md").write_text("é" * (MAX_MANDATE_BYTES // 2) + "a")
    mandate = _checks(check_setup(directory, check_ports=False))["mandate"]
    assert mandate["status"] == "failure" and "128 KiB" in mandate["message"]


@pytest.mark.parametrize(
    ("filename", "check_name"),
    [("mandate.md", "mandate"), ("firm.toml", "firm_config"), ("sandbox.toml", "sandbox_config")],
)
def test_check_rejects_control_file_fifo_without_blocking(tmp_path, filename, check_name):
    directory = tmp_path / "demo"
    _write_controlled_files(directory)
    path = directory / filename
    path.unlink()
    os.mkfifo(path)
    ports = _ports()

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "firm_runtime.cli",
            "check",
            str(directory),
            "--mcp-port",
            str(ports[0]),
            "--console-port",
            str(ports[1]),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    report = json.loads(result.stdout)

    assert result.returncode == 2
    assert _checks(report)[check_name]["status"] == "failure"
    assert "regular file" in _checks(report)[check_name]["message"]


@pytest.mark.parametrize("kind", ["directory", "fifo", "broken_symlink"])
def test_check_rejects_nonregular_database_path(tmp_path, monkeypatch, capsys, kind):
    directory = tmp_path / "demo"
    _write_controlled_files(directory)
    durable = directory / "durable"
    durable.mkdir(mode=0o700)
    database = durable / "firm.sqlite3"
    if kind == "directory":
        database.mkdir()
    elif kind == "fifo":
        os.mkfifo(database)
    else:
        database.symlink_to(durable / "missing.sqlite3")

    report = _invoke(monkeypatch, capsys, directory, fails=True)

    assert _checks(report)["database"]["status"] == "failure"
    assert report["initialized"] is False


def test_check_initialized_firm_uses_saved_config_without_mutating_database_or_credentials(
    tmp_path, monkeypatch, capsys
):
    directory = tmp_path / "demo"
    directory.mkdir(mode=0o700)
    credential = tmp_path / "codex.json"
    credential.write_text('{"tokens":{"access_token":"secret","refresh_token":"renew"}}')
    credential.chmod(0o600)
    config_text = (
        'max_active = 1\nstaffing = false\nfounder_profile = "codex"\n'
        '[profiles.codex]\nprovider = "codex"\nmodel = "gpt-5.6-sol"\n'
        'effort = "medium"\naccounts = ["personal"]\n'
        '[accounts.personal]\nprovider = "codex"\nmax_active = 1\n'
        f'auth_file = "{credential}"\n'
    )
    mandate = "Build a useful firm.\n"
    (directory / "firm.toml").write_text(config_text)
    (directory / "mandate.md").write_text(mandate)
    config_file(directory).write_text('[firm]\nid = "demo"\n')
    (directory / "durable").mkdir(mode=0o700)


    make_runtime(
        tmp_path, validate_config(tomllib.loads(config_text)), name="demo", mandate=mandate,
        store=Store(FirmDirectory(directory)),
    )
    database = directory / "durable" / "firm.sqlite3"
    database_before = database.read_bytes(), database.stat().st_mtime_ns
    directories_before = {
        path.relative_to(directory) for path in directory.rglob("*") if path.is_dir()
    }
    credential_before = credential.read_bytes(), credential.stat().st_mtime_ns

    report = _invoke(monkeypatch, capsys, directory)

    assert report["ok"] is True
    assert report["initialized"] is True
    assert _checks(report)["saved_configuration"]["status"] == "good"
    assert _checks(report)["credential:personal"]["status"] == "good"
    # Its own running host would hold the ports, so they are not probed.
    assert "mcp_port" not in _checks(report) and "console_port" not in _checks(report)
    assert (database.read_bytes(), database.stat().st_mtime_ns) == database_before
    directories_after = {
        path.relative_to(directory) for path in directory.rglob("*") if path.is_dir()
    }
    # The firm directory made locks/ with durable/; the check makes nothing and takes no lock.
    assert directories_after == directories_before
    assert list((directory / "locks").iterdir()) == []
    assert (credential.read_bytes(), credential.stat().st_mtime_ns) == credential_before
    assert not (directory / "durable" / "console-key").exists()


@pytest.mark.parametrize(
    ("contents", "warned"),
    [("sk-ant-oat01-setup-token\n", True), ('{"claudeAiOauth":{"accessToken":"a"}}', False)],
)
def test_check_and_accounts_warn_about_a_long_lived_claude_setup_token(
    tmp_path, monkeypatch, capsys, contents, warned
):
    directory = tmp_path / "demo"
    _write_controlled_files(directory)
    credential = tmp_path / "claude-auth"
    credential.write_text(contents)
    credential.chmod(0o600)
    (directory / "firm.toml").write_text(
        'max_active = 1\nstaffing = false\nfounder_profile = "claude"\n'
        '[profiles.claude]\nprovider = "claude"\nmodel = "opus"\neffort = "high"\n'
        'accounts = ["personal"]\n'
        f'[accounts.personal]\nprovider = "claude"\nmax_active = 1\nauth_file = "{credential}"\n'
    )
    monkeypatch.setattr("firm_runtime.setup_check.shutil.which", lambda command: "/usr/bin/true")
    _mock_supported_host(monkeypatch)
    ports = _ports()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "firm",
            "check",
            str(directory),
            "--mcp-port",
            str(ports[0]),
            "--console-port",
            str(ports[1]),
        ],
    )
    main()
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    check = _checks(report)["credential:personal"]
    assert report["ok"] is True
    assert check["status"] == ("warning" if warned else "good")
    assert ("setup-token" in captured.err) is warned
    assert ("firm save-credentials personal --provider claude" in check.get("action", "")) is warned

    (directory / "durable").mkdir(mode=0o700)


    make_runtime(
        tmp_path, validate_config(tomllib.loads((directory / "firm.toml").read_text())),
        name="demo", mandate="Build.", store=Store(FirmDirectory(directory)),
    )
    monkeypatch.setattr(sys, "argv", ["firm", "accounts", str(directory)])
    main()
    captured = capsys.readouterr()
    assert len(json.loads(captured.out)["warnings"]) == int(warned)
    assert ("setup-token" in captured.err) is warned


def test_check_reads_current_saved_configuration_from_wal(tmp_path, monkeypatch, capsys):


    directory = tmp_path / "demo"
    _write_controlled_files(directory)
    database = directory / "durable" / "firm.sqlite3"
    database.parent.mkdir(mode=0o700)
    initial = validate_config(tomllib.loads((directory / "firm.toml").read_text()))
    make_runtime(
        tmp_path, initial, name="demo", mandate=(directory / "mandate.md").read_text(),
        store=Store(FirmDirectory(directory)),
    )
    changed_text = (directory / "firm.toml").read_text().replace("max_active = 1", "max_active = 2")
    changed = validate_config(tomllib.loads(changed_text))
    (directory / "firm.toml").write_text(changed_text)

    writer = sqlite3.connect(database)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "UPDATE firm SET config_json=? WHERE singleton=1",
            (json.dumps(changed, sort_keys=True, separators=(",", ":")),),
        )
        writer.commit()
        assert Path(f"{database}-wal").is_file()

        report = _invoke(monkeypatch, capsys, directory)
    finally:
        writer.close()

    assert report["ok"] is True
    assert _checks(report)["firm_config_consistency"]["status"] == "good"


def test_check_reports_unapplied_config_and_malformed_credentials_without_secret_output(
    tmp_path, monkeypatch, capsys
):
    directory = tmp_path / "demo"
    directory.mkdir(mode=0o700)
    credential = tmp_path / "codex.json"
    credential.write_text("super-secret credential material")
    credential.chmod(0o600)
    original_text = (
        'max_active = 1\nstaffing = false\nfounder_profile = "codex"\n'
        '[profiles.codex]\nprovider = "codex"\nmodel = "gpt-5.6-sol"\n'
        'effort = "medium"\naccounts = ["personal"]\n'
        '[accounts.personal]\nprovider = "codex"\nmax_active = 1\n'
        f'auth_file = "{credential}"\n'
    )
    mandate = "Build.\n"
    (directory / "mandate.md").write_text(mandate)
    (directory / "firm.toml").write_text(original_text)
    config_file(directory).write_text('[firm]\nid = "demo"\n')
    (directory / "durable").mkdir(mode=0o700)
    make_runtime(
        tmp_path, validate_config(tomllib.loads(original_text)), name="demo", mandate=mandate,
        store=Store.scratch(directory / "durable" / "firm.sqlite3"),
    )
    (directory / "firm.toml").write_text(original_text.replace("max_active = 1", "max_active = 2"))

    report = _invoke(monkeypatch, capsys, directory, fails=True)
    serialized = json.dumps(report)

    assert report["ok"] is False
    assert _checks(report)["firm_config_consistency"]["status"] == "failure"
    credential_check = _checks(report)["credential:personal"]
    assert credential_check["status"] == "failure"
    assert credential_check["code"] == "credential_invalid"
    assert "super-secret" not in serialized
    assert str(credential) not in serialized


@pytest.mark.parametrize("llm_enabled", [True, False])
def test_check_validates_an_account_only_the_llm_clis_use(
    tmp_path, monkeypatch, capsys, llm_enabled
):
    directory = tmp_path / "demo"
    directory.mkdir(mode=0o700)
    good = tmp_path / "codex.json"
    good.write_text(json.dumps({"tokens": {"access_token": "a", "refresh_token": "r"}}))
    good.chmod(0o600)
    broken = tmp_path / "reviewer.json"
    broken.write_text("not a credential")
    broken.chmod(0o600)
    (directory / "mandate.md").write_text("Build.\n")
    (directory / "firm.toml").write_text(
        'max_active = 1\nstaffing = false\nfounder_profile = "codex"\n'
        '[profiles.codex]\nprovider = "codex"\nmodel = "gpt-5.6-sol"\n'
        'effort = "medium"\naccounts = ["personal"]\n'
        f'[accounts.personal]\nprovider = "codex"\nmax_active = 1\nauth_file = "{good}"\n'
        f'[accounts.reviewer]\nprovider = "codex"\nmax_active = 1\nauth_file = "{broken}"\n'
        f"[llm]\nenabled = {'true' if llm_enabled else 'false'}\n"
    )
    config_file(directory).write_text('[firm]\nid = "demo"\n')

    report = _invoke(monkeypatch, capsys, directory, fails=llm_enabled)

    checks = _checks(report)
    assert checks["credential:personal"]["status"] == "good"
    if llm_enabled:
        assert checks["credential:reviewer"]["status"] == "failure"
        assert checks["credential:reviewer"]["code"] == "credential_invalid"
    else:
        assert checks["credential:reviewer"]["status"] == "skipped"


def test_configured_account_profiles_covers_profile_and_llm_only_accounts():
    from firm_runtime.setup_check import configured_account_profiles

    profile = {"provider": "codex", "accounts": ["personal"]}
    config = {
        "profiles": {"codex": profile, "controlled": {}},
        "accounts": {"personal": {}, "reviewer": {}},
        "llm": {"enabled": True},
    }
    assert configured_account_profiles(config) == {"personal": profile, "reviewer": None}
    config["llm"]["enabled"] = False
    assert configured_account_profiles(config) == {"personal": profile}
    assert configured_account_profiles({"profiles": {"controlled": {}}}) == {}


def test_check_nul_credential_path_reports_safe_failure(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "demo"
    directory.mkdir(mode=0o700)
    (directory / "mandate.md").write_text("Build.\n")
    (directory / "firm.toml").write_text(
        'max_active = 1\nstaffing = false\nfounder_profile = "codex"\n'
        '[profiles.codex]\nprovider = "codex"\nmodel = "gpt-5.6-sol"\n'
        'effort = "medium"\naccounts = ["personal"]\n'
        '[accounts.personal]\nprovider = "codex"\nmax_active = 1\n'
        'auth_file = "/tmp/\\u0000do-not-print"\n'
    )
    config_file(directory).write_text('[firm]\nid = "demo"\n')
    ports = _ports()
    monkeypatch.setattr("firm_runtime.setup_check.shutil.which", lambda command: "/usr/bin/true")
    _mock_supported_host(monkeypatch)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "firm",
            "check",
            str(directory),
            "--mcp-port",
            str(ports[0]),
            "--console-port",
            str(ports[1]),
        ],
    )

    with pytest.raises(SystemExit) as error:
        main()

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert error.value.code == 2
    assert _checks(report)["credential:personal"]["code"] == "credential_unreadable"
    assert "do-not-print" not in captured.out
    assert "do-not-print" not in captured.err


def test_check_reports_port_collision_and_duplicate_requested_ports(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "demo"
    _write_controlled_files(directory)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    occupied = listener.getsockname()[1]
    free = _ports()[0]
    try:
        report = _invoke(monkeypatch, capsys, directory, ports=(occupied, free), fails=True)
    finally:
        listener.close()
    assert _checks(report)["mcp_port"]["status"] == "failure"
    assert _checks(report)["console_port"]["status"] == "good"

    duplicate = _ports()[0]
    report = _invoke(monkeypatch, capsys, directory, ports=(duplicate, duplicate), fails=True)
    assert _checks(report)["mcp_port"]["status"] == "good"
    assert _checks(report)["console_port"]["status"] == "failure"


@pytest.mark.parametrize("operation", ["socket", "bind", "listen"])
@pytest.mark.parametrize(
    "failure,expected_action",
    [
        (OSError(errno.EADDRINUSE, "Address already in use"), "Stop the process"),
        (OSError(errno.EACCES, "Permission denied"), "permissions or sandbox restrictions"),
        (OSError(errno.EPERM, "Operation not permitted"), "permissions or sandbox restrictions"),
        (OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address"), "reported socket error"),
        (OSError("socket setup failed"), "reported socket error"),
    ],
)
def test_check_port_failures_preserve_the_cause_and_appropriate_action(
    monkeypatch, operation, failure, expected_action
):
    from firm_runtime.setup_check import _check_ports

    listener = Mock()
    socket_factory = Mock(return_value=listener)
    if operation == "socket":
        socket_factory.side_effect = failure
    else:
        getattr(listener, operation).side_effect = failure
    monkeypatch.setattr("firm_runtime.setup_check.socket.socket", socket_factory)

    result, = _check_ports((("mcp_port", 8765),))

    assert result["status"] == "failure"
    assert "8765" in result["message"]
    assert str(failure) in result["message"]
    assert expected_action in result["action"]
    if failure.errno != errno.EADDRINUSE:
        assert "Stop the process" not in result["action"]
        assert "--mcp-port" not in result["action"]
    if operation != "socket":
        listener.close.assert_called_once_with()


def test_database_initialization_state_rejects_a_corrupt_sidecar(tmp_path):
    from firm_runtime.setup_check import database_initialization_state

    firm = FirmDirectory(tmp_path, create=True)
    database_path = firm.database
    make_runtime(
        tmp_path,
        validate_config(
            tomllib.loads(
                'max_active = 1\nstaffing = false\nfounder_profile = "controlled"\n'
                "[profiles.controlled]\n"
            )
        ),
        name="demo", mandate="Build a useful firm.", store=Store(firm),
    )
    assert database_initialization_state(firm) == "initialized"
    sequence = database_path.with_name(database_path.name + ".employee-sequence")
    sequence.write_text("broken")
    assert database_initialization_state(firm) == "invalid"
    sequence.write_text("1\n")
    assert database_initialization_state(firm) == "initialized"
