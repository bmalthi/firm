"""Guest installation contracts which cross shell and Python assets."""

import os
import re
import subprocess

import pytest

from firm_sandbox.mac_station import ASSETS, DISK_FLOOR_BYTES

INSTALL = ASSETS / "mac-station-install.sh"


def section(text, marker):
    return text.split(f"<<'{marker}'\n", 1)[1].split(f"\n{marker}\n", 1)[0]


def test_installer_gates_helpers_and_shells_by_group_with_account_paths():
    install = (ASSETS / "mac-station-install.sh").read_text()
    launcher = section(install, "LAUNCH")
    shell = section(install, "SHELL")
    for script in (launcher, shell):
        assert 'user=$(/usr/bin/id -un)' in script
        assert '-m "$user" firmstations' in script
    assert '--socket "/Users/Shared/firm-station-helper/$user/station.sock"' in launcher
    assert 'cd "$HOME/scratch" || exit 2' in shell
    assert '/var/log/firm-station/$user/commands.log' in shell
    # The lease admission floor, said only to a terminal so a command's output is its own.
    assert '[ -t 2 ] && [ "$free_kib" -lt 5242880 ]' in shell
    assert 5242880 * 1024 == DISK_FLOOR_BYTES
    assert 'Match Group firmstations\n' in install
    assert 'Remove every station lease key before installing the helper.' in install
    assert 'AuthorizedKeysFile /etc/ssh/firm-lease-keys/%u' in install
    assert 'FirmStationFirstUID' in install
    assert 'vm-session' in install
    assert not re.search(r'\bfirmstation\b(?![-/])', launcher + shell)


def test_installer_holds_machine_lock_and_installs_the_authenticated_relay():
    install = (ASSETS / "mac-station-install.sh").read_text()
    assert "os.open('/var/db/firm/lock'" in install
    assert 'fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)' in install
    assert 'process.wait(timeout=600)' in install
    assert 'os.killpg(process.pid, signal.SIGKILL)' in install
    assert '/usr/bin/install -o root -g wheel -m 644 "$relay" ' in install
    assert '/usr/local/libexec/firm-station-relay.py' in install
    assert '/usr/bin/sudo -n -u "#$(($number + 501))" /bin/test ! -e' in install


def test_command_log_files_are_private_in_root_owned_directories():
    install = (ASSETS / "mac-station-install.sh").read_text()
    assert "root = '/var/log/firm-station'" in install
    assert "directory = f'{root}/firmstation{number}'" in install
    assert 'info.st_uid != 0 or info.st_mode & 0o022' in install
    assert 'os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600' in install
    assert 'not stat.S_ISREG(info.st_mode) or info.st_nlink != 1' in install
    assert 'os.fchown(fd, 0, 0)' in install
    assert 'os.fchmod(fd, 0o600)' in install

    # Kept: sshd runs the lease shell as the station account, which appends its own log.
    assert "f'user:firmstation{number} allow append'" in install


def test_the_installer_and_its_lease_shell_parse():
    assert subprocess.run(["/bin/zsh", "-n", str(INSTALL)]).returncode == 0
    shell = section(INSTALL.read_text(), "SHELL")
    assert subprocess.run(["/bin/sh", "-n"], input=shell.encode()).returncode == 0


def test_every_python_root_runs_from_the_installer_is_isolated():
    install = INSTALL.read_text()
    runs = re.findall(r"/usr/local/firm/bin/python3(?! \])(\s+\S+)", install)
    assert len(runs) == 7 and all(flag.strip() == "-I" for flag in runs)
    prepare = (ASSETS / "mac-station-prepare.py").read_text()
    assert prepare.splitlines()[0] == "#!/usr/local/firm/bin/python3 -I"
    # The machine lock is opened as the guest controller opens it, never through a link.
    assert ('os.open("/var/db/firm/lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)'
            in prepare)
    assert 'open("/var/db/firm/lock", "a")' not in prepare


def test_shell_startup_and_sshd_configuration_are_replaced_whole():
    install = INSTALL.read_text()
    assert "path.write_text(" not in install
    sshd = install[install.index("path = Path('/etc/ssh/sshd_config')"):]
    # sshd must accept the whole new file before it replaces the one in use.
    assert sshd.index("['/usr/sbin/sshd', '-t', '-f', draft]") < sshd.index(
        "os.replace(draft, path)"
    )
    zshenv = install[install.index("path = Path('/etc/zshenv')"):]
    assert zshenv.index("os.chmod(draft, 0o644)") < zshenv.index("os.replace(draft, path)")


def logged(tmp_path, command):
    """What the lease shell writes to its log for ``command``, by its own two lines."""
    shell = section(INSTALL.read_text(), "SHELL").splitlines()
    escape = next(line for line in shell if line.startswith("logged=$("))
    record = next(line for line in shell if line.startswith("printf '%s %s\\n'"))
    log = tmp_path / "commands.log"
    script = f"now=2026-11-19T00:00:00Z\nlog={log}\n{escape}\n{record}\n"
    subprocess.run(["/bin/sh", "-c", script], check=True,
                   env={"PATH": "/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": command})
    return log.read_text()


@pytest.mark.parametrize("command,line", [
    ("xcodebuild -scheme App test", "xcodebuild -scheme App test"),
    ("echo one\nprintf '2026-11-19T00:00:00Z forged'",
     "echo one\\nprintf '2026-11-19T00:00:00Z forged'"),
    ("echo one\r\necho two\n", "echo one\\r\\necho two"),
    ("printf 'a\\\\nb'", "printf 'a\\\\nb'"),
])
def test_a_command_is_logged_on_one_line_however_it_is_split(tmp_path, command, line):
    assert logged(tmp_path, command) == f"2026-11-19T00:00:00Z {line}\n"


def test_an_interactive_login_is_logged_too():
    shell = section(INSTALL.read_text(), "SHELL")
    login = shell[shell.index('if [ -z "${SSH_ORIGINAL_COMMAND:-}" ]; then'):]
    assert login.index("[interactive]") < login.index("exec /bin/zsh -l")


@pytest.mark.parametrize("left,expected", [
    # Interrupted after staging: the staged copy goes, the installed helper stays.
    ({"app": "old", "pending": "new"}, {"app": "old"}),
    # Interrupted between moving the old helper aside and putting the new one in.
    ({"pending": "new", "backup": "old"}, {"app": "old"}),
    # Interrupted after the new helper went in, before the old one was removed.
    ({"app": "new", "backup": "old"}, {"app": "new"}),
])
def test_an_interrupted_helper_update_is_undone_before_the_next(tmp_path, left, expected):
    install = INSTALL.read_text()
    start = install.index("# An install interrupted between its renames")
    block = install[start:install.index('if [ "$mode" = update ]', start)]
    paths = {name: tmp_path / name for name in ("app", "pending", "backup")}
    for name, version in left.items():
        paths[name].mkdir()
        (paths[name] / "version").write_text(version)
    script = "set -eu\n" + "".join(f"{name}={path}\n" for name, path in paths.items()) + block
    subprocess.run(["/bin/zsh", "-c", script], check=True,
                   env={"PATH": "/usr/bin:/bin"})
    assert {path.name: (path / "version").read_text() for path in tmp_path.iterdir()} == expected
    (paths["pending"]).symlink_to(tmp_path / "elsewhere")
    assert subprocess.run(["/bin/zsh", "-c", script], env={"PATH": "/usr/bin:/bin"},
                          capture_output=True).returncode != 0
    assert os.path.lexists(paths["pending"])
