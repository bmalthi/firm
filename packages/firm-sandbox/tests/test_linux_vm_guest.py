"""The Linux guest controller in simulation: privileged argv recorded, everything else real."""

import base64
import contextlib
import errno
import io
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from firm_sandbox import Layout
from firm_sandbox import linux_vm_guest as guest
from tools.test_support.linux_stand_in import SimulatedGuest, guest_tree

ROLE = "r-e1"
ACCOUNT = guest.role_account(ROLE)
UID = guest.allocate_identity(
    ROLE, account_prefix="firmrole-", uid_start=2000, uid_count=48000, used_uids=set()
)[1]
DRIVE = {"user": "firmfile-abc", "password": "pw-secret", "port": 445, "share": "firm"}


@pytest.fixture
def sim(tmp_path, monkeypatch):
    guest_tree(tmp_path, monkeypatch)
    monkeypatch.setattr(guest, "boot", lambda: "boot-1")
    monkeypatch.setattr(guest.time, "sleep", lambda _seconds: None)
    privileged = SimulatedGuest(tmp_path)
    monkeypatch.setattr(guest, "privileged", privileged)
    privileged.replies[("/usr/bin/setpriv",)] = (0, json.dumps({
        "ContainersDeleted": [], "ImagesDeleted": [], "CachesDeleted": [], "SpaceReclaimed": 0,
    }))
    original = privileged.run

    def run(argv, **options):
        result = original(argv, **options)
        if argv[-1] == "http://localhost/containers/json" and result.returncode == 0:
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        return result

    monkeypatch.setattr(privileged, "run", run)
    return privileged


def user_systemctl(*args):
    return ["systemctl", "--user", "--machine", f"{ACCOUNT}@.host", *args]


def scope(*argv):
    # Root's supplementary groups are cleared before systemd-run drops to the account,
    # which in scope mode changes only the user and primary group.
    return ["/usr/bin/setpriv", "--clear-groups", "--",
            "systemd-run", "--quiet", "--collect", "--scope", f"--slice=user-{UID}.slice",
            f"--uid={UID}", f"--gid={UID}", "--", *argv]


def entered(cwd):
    return ["/bin/sh", "-c", 'cd -- "$1" && shift && exec "$@"', "sh", cwd]


SETTLE = [
    user_systemctl("stop", "docker.service"),
    ["systemctl", "stop", f"user-{UID}.slice"],
]
PROVISION = [
    ["groupadd", "-g", str(UID), ACCOUNT],
    ["useradd", "-K", "SUB_UID_COUNT=0", "-K", "SUB_GID_COUNT=0",
     "-M", "-d", "HOME", "-s", "/bin/bash", "-u", str(UID), "-g", str(UID), ACCOUNT],
    ["systemctl", "daemon-reload"],
    ["systemctl", "start", f"user@{UID}.service"],
    scope("dockerd-rootless-setuptool.sh", "install"),
    user_systemctl("disable", "docker.service"),
    *SETTLE,
    ["sync", "-f", "HOME"],
]


def provision_commands(sim):
    home = str(sim.tree / "home" / ACCOUNT)
    return [[home if item == "HOME" else item for item in argv] for argv in PROVISION]


def journal(run_id, request, record=None):
    directory = guest.run_path(run_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "lock").touch()
    guest.save(directory / "request.json", request)
    guest.save(directory / "record.json", record or {"role_id": ROLE, "run_id": run_id})
    return directory


# ---- identity, ranges, units -----------------------------------------------------------


def test_stateless_slot_reuses_uid_without_docker_and_wipes_home_and_credentials(sim):
    request = {"role_id": "s-slot-0", "run_id": "first", "argv": ["true"], "stateless": True}
    guest.start(request)
    info = guest.role_record("s-slot-0")
    home = Path(info["home"])
    outside = sim.tree / "outside"
    outside.write_text("keep")
    (home / "cache").mkdir()
    (home / "cache" / "old-secret").write_text("old")
    (home / "link").symlink_to(outside)
    Path(info["credentials"]).joinpath("token").write_text("old token")
    guest.supervise("first")
    assert not guest.status("first")["unresolved"]
    assert list(home.iterdir()) == []
    assert not Path(info["credentials"]).exists()
    assert outside.read_text() == "keep"
    guest.start({**request, "run_id": "second"})
    assert guest.role_record("s-slot-0")["uid"] == info["uid"]
    assert len([argv for argv in sim.commands if argv[0] == "useradd"]) == 1
    assert not any("docker" in " ".join(argv) for argv in sim.commands)
    assert not (guest.SUBID / "subuid").exists()
    assert not (home / "cache").exists()
    assert not (home / "scratch" / ".tmp").exists()
    guest.supervise("second")
    assert "TMPDIR" not in sim.spawned[-1][1]["env"]


def test_stateless_cleanup_failure_quarantines_until_retry_confirms_clean(sim, monkeypatch):
    request = {"role_id": "s-slot-0", "run_id": "first", "argv": ["true"], "stateless": True}
    guest.start(request)
    worker = guest.scratch_worker
    monkeypatch.setattr(guest, "scratch_worker", lambda *args, **kwargs:
                        {"completed": False, "skipped": {"deadline": 1}})
    guest.supervise("first")
    assert guest.status("first")["unresolved"]
    with pytest.raises(guest.Refused, match="active or unresolved"):
        guest.start({**request, "run_id": "second"})
    with pytest.raises(guest.Unsettled, match="cleanup could not be confirmed"):
        guest.stop_run("first")
    monkeypatch.setattr(guest, "scratch_worker", worker)
    assert not guest.stop_run("first")["unresolved"]
    guest.start({**request, "run_id": "second"})


def test_stateless_wipe_does_not_claim_an_empty_home_with_live_processes(sim, monkeypatch):
    info = guest.provision("s-slot-0", stateless=True)
    monkeypatch.setattr(guest, "slice_empty", lambda uid: False)
    with pytest.raises(guest.Unsettled, match="still has processes"):
        guest.clean_stateless_home(info)


@pytest.mark.parametrize("failed_cleanup", [False, True])
def test_stateless_reboot_keeps_home_quarantined_until_cleanup(sim, monkeypatch, failed_cleanup):
    request = {"role_id": "s-slot-0", "run_id": "first", "argv": ["true"], "stateless": True}
    guest.start(request)
    home = Path(guest.role_record("s-slot-0")["home"])
    (home / "old-secret").write_text("private")
    worker = guest.scratch_worker
    monkeypatch.setattr(guest, "scratch_worker", lambda *args, **kwargs:
                        {"completed": False, "skipped": {"deadline": 1}})
    if failed_cleanup:
        guest.supervise("first")
    monkeypatch.setattr(guest, "boot", lambda: "boot-2")
    assert guest.status("first")["unresolved"]
    with pytest.raises(guest.Refused, match="active or unresolved"):
        guest.start({**request, "run_id": "second"})
    with pytest.raises(guest.Unsettled, match="cleanup could not be confirmed"):
        guest.stop_run("first")
    assert guest.status("first")["unresolved"]
    monkeypatch.setattr(guest, "scratch_worker", worker)
    assert not guest.stop_run("first")["unresolved"]
    assert list(home.iterdir()) == []
    guest.start({**request, "run_id": "second"})


def test_stateless_before_launch_cleanup_failure_is_durably_quarantined(sim, monkeypatch):
    request = {"role_id": "s-slot-0", "run_id": "first", "argv": ["true"], "stateless": True,
               "secrets": {"token": base64.b64encode(b"private-test-token").decode()}}
    worker = guest.scratch_worker
    monkeypatch.setattr(guest, "scratch_worker", lambda *args, **kwargs:
                        {"completed": False, "skipped": {"deadline": 1}})
    with pytest.raises(guest.Unsettled, match="cleanup could not be confirmed"):
        guest.start(request)
    assert not sim.spawned
    assert guest.status("first")["unresolved"]
    assert not (guest.run_path("first") / "request.json").exists()
    assert guest.start(request)["unresolved"]  # Identical replay never launches a second attempt.
    with pytest.raises(guest.Refused, match="active or unresolved"):
        guest.start({**request, "run_id": "second"})
    # Simulate a controller death after publication, before its exception handler.
    guest.save(guest.run_path("first") / "request.json", request)
    (guest.run_path("first") / "stdin").write_bytes(b"private-test-input")
    with pytest.raises(guest.Unsettled, match="cleanup could not be confirmed"):
        guest.stop_run("first")
    assert not (guest.run_path("first") / "request.json").exists()
    assert not (guest.run_path("first") / "stdin").exists()
    assert guest.status("first")["unresolved"]
    monkeypatch.setattr(guest, "scratch_worker", worker)
    assert not guest.stop_run("first")["unresolved"]
    guest.start({**request, "run_id": "second"})


def test_stateless_service_hides_shared_runtime_and_does_not_put_secrets_in_argv(sim):
    info = guest.provision("s-slot-0", stateless=True)
    command = guest.stateless_command(info, {"run_id": "r1", "argv": ["true"]},
                                      {"SECRET": "private-value"}, info["home"])
    assert "--scope" not in command
    assert "--property=ProtectSystem=strict" in command
    assert "--property=ProtectHome=tmpfs" in command
    assert "--property=TemporaryFileSystem=/run:ro /dev/shm:rw,nosuid,nodev,mode=1777" in command
    assert "--property=RestrictNamespaces=yes" in command
    assert "--property=RestrictAddressFamilies=AF_INET AF_INET6" in command
    assert "--property=SystemCallArchitectures=native" in command
    assert (
        "--property=SystemCallFilter=~sendmsg sendmmsg recvmsg recvmmsg "
        "io_uring_setup io_uring_enter io_uring_register"
        " add_key request_key keyctl"
    ) in command
    assert "--property=PrivateIPC=yes" in command
    assert "--setenv=SECRET" in command
    assert "private-value" not in " ".join(command)
    with pytest.raises(guest.Refused, match="profile cannot change"):
        guest.provision("s-slot-0")


def test_file_server_identities_keep_their_names_and_ranges():
    account, uid = guest.allocate_identity(
        "firm:analyst", account_prefix="firmfile-", uid_start=50000, uid_count=10000,
        used_uids=set(),
    )
    assert (account, uid) == ("firmfile-81c7873a830f", 57146)
    _, probed = guest.allocate_identity(
        "firm:analyst", account_prefix="firmfile-", uid_start=50000, uid_count=10000,
        used_uids={None, 57146, 57147},
    )
    assert probed == 57148
    _, wrapped = guest.allocate_identity(
        "firm:analyst", account_prefix="firmfile-", uid_start=50000, uid_count=10000,
        used_uids=set(range(57146, 60000)) | {50000},
    )
    assert wrapped == 50001


def test_identity_exhaustion_fails_and_keeps_reserved_uids():
    with pytest.raises(guest.Refused, match="UID range is exhausted"):
        guest.allocate_identity(
            "summary", account_prefix="firmrole-", uid_start=2000, uid_count=3,
            used_uids={None, 1999, 2000, 2001, 2002, 2003},
        )
    # Tombstones stay reserved; the last available identity is still usable.
    _, uid = guest.allocate_identity(
        "summary", account_prefix="firmrole-", uid_start=2000, uid_count=3,
        used_uids={2000, 2002},
    )
    assert uid == 2001


@pytest.mark.parametrize("count", [0, -1])
def test_identity_range_must_be_nonempty(count):
    with pytest.raises(ValueError, match="at least one UID"):
        guest.allocate_identity(
            "summary", account_prefix="firmrole-", uid_start=2000, uid_count=count,
            used_uids=set(),
        )


def test_role_account_is_the_layout_home_and_a_valid_identifier():
    assert ACCOUNT.startswith("firmrole-") and len(ACCOUNT) == len("firmrole-") + 12
    assert Layout.for_role(ROLE).private == f"/home/{ACCOUNT}"
    assert Layout.for_role(ROLE).scratch == f"/home/{ACCOUNT}/scratch"
    with pytest.raises(ValueError):
        guest.role_account("../escape")


def test_slice_cgroup_follows_systemd_user_layout(sim):
    assert guest.slice_unit(UID) == f"user-{UID}.slice"
    assert guest.slice_cgroup(UID) == (
        sim.tree / "cgroup" / "user.slice" / f"user-{UID}.slice"
    )
    assert guest.slice_empty(UID)
    nested = guest.slice_cgroup(UID) / f"user@{UID}.service" / "docker.service"
    nested.mkdir(parents=True)
    (nested / "cgroup.procs").write_text("12\n34\n")
    (guest.slice_cgroup(UID) / "cgroup.procs").write_text("7\n")
    assert not guest.slice_empty(UID)  # PID files cannot establish recursive emptiness.
    events = guest.slice_cgroup(UID) / "cgroup.events"
    events.write_text("populated 1\nfrozen 0\n")
    assert not guest.slice_empty(UID)
    events.write_text("populated 0\nfrozen 0\n")
    assert guest.slice_empty(UID)


@pytest.mark.parametrize("events", ["", "frozen 0\n", "populated unknown\n", "populated 2\n"])
def test_slice_empty_rejects_missing_or_malformed_populated_signal(sim, events):
    root = guest.slice_cgroup(UID)
    root.mkdir(parents=True)
    (root / "cgroup.events").write_text(events)
    assert not guest.slice_empty(UID)


@pytest.mark.parametrize("missing_events", [False, True])
def test_slice_empty_rejects_inspection_failure(sim, monkeypatch, missing_events):
    def unreadable(*args, **kwargs):
        raise PermissionError("unreadable cgroup")

    if missing_events:
        monkeypatch.setattr(Path, "stat", unreadable)
    else:
        monkeypatch.setattr(Path, "read_text", unreadable)
    assert not guest.slice_empty(UID)


def test_provision_reserves_identity_range_units_and_docker(sim):
    info = guest.provision(ROLE)
    home = sim.tree / "home" / ACCOUNT
    assert sim.commands == provision_commands(sim)
    assert info == {
        "role_id": ROLE, "account": ACCOUNT, "uid": UID, "gid": UID, "index": 0,
        "home": str(home), "drive": str(home / "drive"),
        "state": str(sim.tree / "run" / ROLE / "state"),
        "credentials": str(sim.tree / "run" / ROLE / "credentials"),
        "sessions": str(sim.tree / "sessions" / ROLE),
        "subordinate": [100000, 65536], "slice": f"user-{UID}.slice",
    }
    layout = Layout.for_role(ROLE)
    assert (
        info["home"], str(home / "work"), info["state"], info["credentials"], info["sessions"]
    ) == (
        layout.private.replace("/home", str(sim.tree / "home"), 1),
        layout.private_work.replace("/home", str(sim.tree / "home"), 1),
        layout.state.replace("/run/firm", str(sim.tree / "run"), 1),
        layout.credentials.replace("/run/firm", str(sim.tree / "run"), 1),
        layout.sessions.replace("/var/lib/firm-sessions", str(sim.tree / "sessions"), 1),
    )
    for path in (home, home / "work", home / "drive"):
        assert path.stat().st_mode & 0o777 == 0o700
        assert sim.owned[path.stat().st_ino] == (UID, UID)
    for name in ("subuid", "subgid"):
        assert (sim.tree / "etc" / name).read_text() == f"{ACCOUNT}:100000:65536\n"
    unit = sim.tree / "units" / f"user-{UID}.slice"
    assert unit.read_text() == f"[Unit]\nDescription=Firm role {ROLE}\n"
    assert not (sim.tree / "units" / f"user@{UID}.service.d").exists()
    assert unit.stat().st_mode & 0o777 == 0o644
    # The setup tool runs inside the slice as the account with its own environment.
    environment = sim.environments[4]
    assert environment["HOME"] == str(home) and environment["XDG_RUNTIME_DIR"] == f"/run/user/{UID}"
    assert environment["DOCKER_HOST"] == f"unix:///run/user/{UID}/docker.sock"
    data = guest.database()
    assert data["roles"][ROLE] == info and data["next"] == 1 and "pending" not in data
    sim.commands.clear()
    assert guest.provision(ROLE) == info
    assert sim.commands == []


def test_provision_links_only_the_shared_browsers_into_the_roles_own_cache(sim, monkeypatch):
    shared = sim.tree / "opt" / "ms-playwright"
    for name in ("chromium-1200", "chromium_headless_shell-1200", "ffmpeg-1011",
                 ".links", "__dirlock"):
        (shared / name).mkdir(parents=True)
    (shared / "stray-file").write_text("")
    monkeypatch.setattr(guest, "SHARED_BROWSERS", shared)
    info = guest.provision(ROLE)
    cache = Path(info["home"]) / ".cache" / "ms-playwright"
    assert sorted(entry.name for entry in cache.iterdir()) == [
        "chromium-1200", "chromium_headless_shell-1200", "ffmpeg-1011",
    ]
    for entry in cache.iterdir():
        assert entry.is_symlink() and entry.readlink() == shared / entry.name
    for path in (cache.parent, cache):
        assert path.stat().st_mode & 0o777 == 0o700
    environment = guest.role_environment(info)
    assert environment["PLAYWRIGHT_BROWSERS_PATH"] == str(cache)
    assert environment["PLAYWRIGHT_SKIP_BROWSER_GC"] == "1"


def test_provision_without_shared_browsers_or_for_a_stateless_slot_links_nothing(
    sim, monkeypatch,
):
    monkeypatch.setattr(guest, "SHARED_BROWSERS", sim.tree / "opt" / "missing")
    info = guest.provision(ROLE)
    assert not (Path(info["home"]) / ".cache").exists()
    shared = sim.tree / "opt" / "ms-playwright"
    (shared / "chromium-1200").mkdir(parents=True)
    monkeypatch.setattr(guest, "SHARED_BROWSERS", shared)
    slot = guest.provision("s-slot-0", stateless=True)
    assert not (Path(slot["home"]) / ".cache").exists()


def test_resumed_provision_keeps_the_links_it_already_made(sim, monkeypatch):
    shared = sim.tree / "opt" / "ms-playwright"
    (shared / "chromium-1200").mkdir(parents=True)
    monkeypatch.setattr(guest, "SHARED_BROWSERS", shared)
    original = guest.subordinate_range

    def interrupted(account, index):
        raise KeyboardInterrupt("synthetic guest controller interruption")

    monkeypatch.setattr(guest, "subordinate_range", interrupted)
    with pytest.raises(KeyboardInterrupt):
        guest.provision(ROLE)
    monkeypatch.setattr(guest, "subordinate_range", original)
    info = guest.provision(ROLE)
    link = Path(info["home"]) / ".cache" / "ms-playwright" / "chromium-1200"
    assert link.readlink() == shared / "chromium-1200"


def test_provision_does_not_commit_role_before_docker_install_is_durable(sim, monkeypatch):
    run = sim.run

    def fail_sync(argv, **kwargs):
        if argv[0] == "sync":
            assert ROLE not in guest.database()["roles"]
            raise subprocess.CalledProcessError(1, argv)
        return run(argv, **kwargs)

    monkeypatch.setattr(sim, "run", fail_sync)
    with pytest.raises(subprocess.CalledProcessError):
        guest.provision(ROLE)
    assert ROLE not in guest.database()["roles"]
    assert guest.database()["pending"]["role_id"] == ROLE
    monkeypatch.setattr(sim, "run", run)
    assert guest.provision(ROLE)["role_id"] == ROLE


def test_provision_gives_the_docker_installer_an_existing_tmpdir(sim, monkeypatch):
    run = sim.run
    seen = []

    def record(argv, **kwargs):
        if "dockerd-rootless-setuptool.sh" in argv:
            tmpdir = Path(kwargs["env"]["TMPDIR"])
            seen.append(tmpdir.is_dir() and not tmpdir.is_symlink())
        return run(argv, **kwargs)

    monkeypatch.setattr(sim, "run", record)
    guest.provision(ROLE)
    assert seen == [True]


def test_second_role_gets_the_next_range_and_retired_slots_stay_reserved(sim):
    first = guest.provision(ROLE)
    second = guest.provision("r-e2")
    assert second["index"] == 1 and second["subordinate"] == [165536, 65536]
    assert second["uid"] != first["uid"] and second["account"] != first["account"]
    assert (sim.tree / "etc" / "subuid").read_text().splitlines() == [
        f"{ACCOUNT}:100000:65536", f"{second['account']}:165536:65536",
    ]
    guest.retire_role(ROLE)
    assert guest.database()["roles"][ROLE]["uid"] == UID
    third = guest.provision("r-e3")
    assert third["index"] == 2 and third["uid"] not in (first["uid"], second["uid"])
    with pytest.raises(guest.Refused, match="Retired"):
        guest.provision(ROLE)


def test_provision_is_two_phase_and_resumes_the_pending_role(sim, monkeypatch):
    original = guest.subordinate_range

    def interrupted(account, index):
        raise KeyboardInterrupt("synthetic guest controller interruption")

    monkeypatch.setattr(guest, "subordinate_range", interrupted)
    with pytest.raises(KeyboardInterrupt):
        guest.provision(ROLE)
    data = guest.database()
    assert data["pending"] == {"role_id": ROLE, "account": ACCOUNT, "uid": UID, "index": 0}
    assert ROLE not in data["roles"]
    with pytest.raises(guest.Refused, match="pending role first"):
        guest.provision("r-e2")
    monkeypatch.setattr(guest, "subordinate_range", original)
    sim.commands.clear()
    info = guest.provision(ROLE)
    assert info["uid"] == UID and info["index"] == 0
    # The account exists, so the resumed provision creates nothing twice.
    assert sim.commands == provision_commands(sim)[2:]
    assert "pending" not in guest.database()


def test_provision_rejects_foreign_reserved_uid_before_creating_account(sim):
    sim.accounts["unrelated"] = SimpleNamespace(
        pw_name="unrelated", pw_uid=UID, pw_gid=UID, pw_dir="/home/unrelated"
    )
    with pytest.raises(guest.Refused, match="unrelated account"):
        guest.provision(ROLE)
    assert sim.commands == []
    sim.accounts.clear()
    sim.accounts[ACCOUNT] = SimpleNamespace(
        pw_name=ACCOUNT, pw_uid=UID + 1, pw_gid=UID, pw_dir="/elsewhere"
    )
    with pytest.raises(guest.Refused, match="name is occupied"):
        guest.provision(ROLE)
    assert sim.commands == []


def test_subordinate_range_refuses_a_conflicting_existing_line(sim):
    (sim.tree / "etc" / "subuid").write_text(f"{ACCOUNT}:200000:65536\n")
    with pytest.raises(ValueError, match="another subordinate range"):
        guest.subordinate_range(ACCOUNT, 0)


@pytest.mark.parametrize("name", ["subuid", "subgid"])
@pytest.mark.parametrize("first,count", [(100000, 65536), (99999, 2), (165535, 2)])
@pytest.mark.parametrize("already_assigned", [False, True])
def test_subordinate_range_refuses_overlap_without_changing_either_file(
    sim, name, first, count, already_assigned
):
    own = f"{ACCOUNT}:100000:65536\n" if already_assigned else ""
    paths = [sim.tree / "etc" / item for item in ("subuid", "subgid")]
    for path in paths:
        path.write_text(own + (f"firmowner:{first}:{count}\n" if path.name == name else ""))
    before = [path.read_bytes() for path in paths]
    with pytest.raises(ValueError, match=f"overlaps firmowner in {name}"):
        guest.subordinate_range(ACCOUNT, 0)
    assert [path.read_bytes() for path in paths] == before


def test_subordinate_range_accepts_adjacent_ranges_and_resumes_partial_write(sim):
    neighbors = "before:34464:65536\nafter:165536:65536\n"
    own = f"{ACCOUNT}:100000:65536\n"
    uid = sim.tree / "etc" / "subuid"
    gid = sim.tree / "etc" / "subgid"
    uid.write_text(neighbors + own)
    gid.write_text(neighbors)
    for _ in range(2):
        assert guest.subordinate_range(ACCOUNT, 0) == [100000, 65536]
        assert uid.read_text() == gid.read_text() == neighbors + own


def test_initialize_binds_one_firm(sim):
    assert guest.dispatch({"operation": "initialize", "firm_id": "demo"})["firm_id"] == "demo"
    assert guest.dispatch({"operation": "info"})["firm_id"] == "demo"
    assert guest.LOGIND_CONF.read_text() == "[Login]\nUserStopDelaySec=infinity\n"
    assert sim.commands == [["systemctl", "reload", "systemd-logind"]]
    guest.initialize({"firm_id": "demo"})
    assert sim.commands == [["systemctl", "reload", "systemd-logind"]] * 2
    with pytest.raises(guest.Refused, match="another firm"):
        guest.initialize({"firm_id": "other"})
    with pytest.raises(ValueError):
        guest.initialize({"firm_id": "Bad Firm"})


def test_initialize_retries_logind_reload_after_failure(sim):
    reload = ("systemctl", "reload", "systemd-logind")
    sim.replies[reload] = (1, "Temporary reload failure")
    with pytest.raises(subprocess.CalledProcessError):
        guest.initialize({"firm_id": "demo"})
    assert guest.LOGIND_CONF.read_text() == "[Login]\nUserStopDelaySec=infinity\n"
    assert "firm_id" not in guest.database()
    del sim.replies[reload]
    assert guest.initialize({"firm_id": "demo"})["firm_id"] == "demo"
    assert sim.commands == [list(reload)] * 2
    assert guest.database()["firm_id"] == "demo"


# ---- launch -----------------------------------------------------------------------------


def test_start_reconciles_only_the_same_journaled_request(sim, monkeypatch):
    request = {"role_id": ROLE, "run_id": "run-1", "argv": ["/bin/echo", "ok"],
               "env": {"EXAMPLE": "1"}, "stdin": ""}
    journal("run-1", request, {"role_id": ROLE, "run_id": "run-1",
                               "fingerprint": guest.request_fingerprint(request)})
    monkeypatch.setattr(guest, "status", lambda _run_id: {"run_id": "run-1", "running": False})
    assert guest.start(request)["run_id"] == "run-1"
    request["argv"] = ["/bin/echo", "changed"]
    with pytest.raises(guest.Refused, match="run-1"):
        guest.start(request)
    assert sim.commands == []


@pytest.mark.parametrize(
    "change",
    [
        {"secrets": {"../escape": "eA=="}},
        {"secrets": {"token": "not base64"}},
        {"secret_env": {"TOKEN": "absent"}},
        {"secrets": {"token": "AA=="}, "secret_env": {"TOKEN": "token"}},
        {"secrets": {"token": "/w=="}, "secret_env": {"TOKEN": "token"}},
        {"argv": "not-an-argv-array"},
        {"stdin": "bad encoding"},
        {"drive": DRIVE},
        {"drive": {**DRIVE, "user": "a,b"}, "organization": "x"},
    ],
)
def test_invalid_execution_inputs_fail_before_provision(sim, monkeypatch, change):
    monkeypatch.setattr(guest, "provision", lambda _role: pytest.fail("provisioned invalid input"))
    with pytest.raises(ValueError):
        guest.start({"role_id": ROLE, "run_id": "run-1", "argv": ["/bin/true"], **change})


def test_secrets_and_drive_change_request_identity():
    request = {"role_id": ROLE, "argv": ["/bin/true"]}
    original = guest.request_fingerprint(request)
    for change in (
        {"organization": "ceo"},
        {"secrets": {"token": "eA=="}},
        {"secret_env": {"TOKEN": "token"}},
        {"drive": DRIVE},
    ):
        assert guest.request_fingerprint({**request, **change}) != original


def test_start_settles_the_slice_prepares_tmpfs_state_and_spawns_the_supervisor(sim):
    record = guest.start({"role_id": ROLE, "run_id": "run-1", "argv": ["/bin/true"]})
    assert sim.commands == provision_commands(sim) + SETTLE
    scratch = sim.tree / "home" / ACCOUNT / "scratch"
    assert scratch.is_dir() and scratch.stat().st_mode & 0o777 == 0o700
    assert sim.owned[scratch.stat().st_ino] == (UID, UID)
    assert record["supervisor"] == 4242 and record["phase"] == "launching"
    assert record["boot"] == "boot-1" and record["account"] == ACCOUNT
    ((argv, options),) = sim.spawned
    assert argv == ["/usr/bin/python3", "-I", "/usr/local/libexec/firm-controller.py",
                    "--supervise", "run-1"]
    assert options["start_new_session"] and options["stdin"] == subprocess.DEVNULL
    role_root = sim.tree / "run" / ROLE
    assert role_root.stat().st_mode & 0o777 == 0o711
    for name in ("state", "credentials"):
        assert (role_root / name).stat().st_mode & 0o777 == 0o700
        assert sim.owned[(role_root / name).stat().st_ino] == (UID, UID)
    assert json.loads((guest.run_path("run-1") / "request.json").read_text())["argv"] == [
        "/bin/true"
    ]
    assert not (sim.tree / "state" / "launch-staging").exists()


def test_start_refuses_a_second_run_while_one_is_active(sim, monkeypatch):
    guest.start({"role_id": ROLE, "run_id": "run-1", "argv": ["/bin/true"]})
    monkeypatch.setattr(guest, "status", lambda run_id: {"role_id": ROLE, "run_id": run_id,
                                                          "running": True})
    with pytest.raises(guest.Refused, match="active or unresolved run: run-1"):
        guest.start({"role_id": ROLE, "run_id": "run-2", "argv": ["/bin/true"]})


def test_failed_supervisor_launch_cleans_request_and_state(sim, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("synthetic-secret must not enter metadata")

    monkeypatch.setattr(sim, "spawn", fail)
    with pytest.raises(RuntimeError, match="Supervisor launch failed") as error:
        guest.start({
            "role_id": ROLE, "run_id": "run-1", "argv": ["/bin/true"],
            "secrets": {"token": base64.b64encode(b"synthetic-secret").decode()},
        })
    assert "synthetic-secret" not in str(error.value)
    assert not (sim.tree / "run" / ROLE).exists()
    directory = guest.run_path("run-1")
    assert not (directory / "request.json").exists()
    assert "synthetic-secret" not in (directory / "record.json").read_text()
    assert guest.status("run-1")["status"] == "launch_failed"


def test_interrupted_journal_publication_is_retryable(sim, monkeypatch):
    request = {"role_id": ROLE, "run_id": "run-crash", "argv": ["/bin/true"]}
    original_save = guest.save

    def interrupt_record(path, value):
        if path.name == "record.json":
            raise KeyboardInterrupt("synthetic guest controller interruption")
        return original_save(path, value)

    monkeypatch.setattr(guest, "save", interrupt_record)
    with pytest.raises(KeyboardInterrupt):
        guest.start(request)
    assert not guest.run_path("run-crash").exists()
    assert not (sim.tree / "state" / "launch-staging").exists()
    assert guest.runs() == []
    monkeypatch.setattr(guest, "save", original_save)
    assert guest.start(request)["run_id"] == "run-crash"


@pytest.mark.parametrize("interrupt_at", ["record.json", "request.json"])
def test_killed_guest_controller_leaves_no_visible_partial_run(sim, monkeypatch, interrupt_at):
    script = f"""
import os, sys
from pathlib import Path
from firm_sandbox import linux_vm_guest as guest
guest.STATE = Path(sys.argv[1])
guest.RUN_ROOT = Path(sys.argv[1]) / "run"
guest.provision = lambda role, **kwargs: {{"role_id": role, "account": "test", "uid": {UID},
                                 "gid": {UID}}}
guest.settle = lambda info: None
guest.prepare_run_state = lambda info: None
guest.heal_role_directory = lambda info, name: None
guest.boot = lambda: "boot"
save = guest.save
def interrupted(path, value):
    if path.name == sys.argv[2]:
        os._exit(77)
    return save(path, value)
guest.save = interrupted
guest.start({{"role_id": "analyst", "run_id": "run-killed", "argv": ["true"]}})
"""
    result = subprocess.run([sys.executable, "-c", script, str(guest.STATE), interrupt_at])
    assert result.returncode == 77
    assert (guest.STATE / "launch-staging").is_dir()
    assert guest.runs() == []
    assert not guest.run_path("run-killed").exists()
    # A retry sweeps unpublished staging and reaches normal launch handling.
    assert guest.start({"role_id": ROLE, "run_id": "run-killed", "argv": ["true"]})["phase"] == (
        "launching"
    )
    assert not (guest.STATE / "launch-staging").exists()


# ---- status -----------------------------------------------------------------------------


def test_boot_change_interrupts_the_run_and_drops_its_request(sim, monkeypatch):
    directory = journal("run-1", {"role_id": ROLE}, {"role_id": ROLE, "run_id": "run-1",
                                                       "boot": "boot-0", "supervisor": 4242})
    state = guest.status("run-1")
    assert state["status"] == "interrupted" and state["exit_code"] == 125
    assert not (directory / "request.json").exists()
    assert sim.commands == []
    # A stop may have recorded evidence before power-off prevented exit publication.
    receipt = {"usage": {"cpu_usec": 42}, "error": None}
    guest.save(directory / "settlement.json", receipt)
    interrupted = guest.status("run-1")
    assert interrupted["usage"] == receipt["usage"]
    assert "reclaim" not in interrupted


def test_supervisor_identity_is_verified_before_a_run_counts_as_running(sim, monkeypatch):
    pid = os.getpid()
    journal("run-1", {"role_id": ROLE}, {"role_id": ROLE, "run_id": "run-1", "boot": "boot-1",
                                          "supervisor": pid})
    interpreter = sim.tree / "python3"
    interpreter.write_text("")
    monkeypatch.setattr(guest, "PYTHON", str(interpreter))
    (guest.PROC / str(pid)).mkdir()
    (guest.PROC / str(pid) / "exe").symlink_to(interpreter)
    command = f"{interpreter} -I {guest.CONTROLLER} --supervise run-1"
    sim.replies[("ps",)] = (0, f"    0 {command}\n")
    assert guest.status("run-1")["status"] == "running"
    assert sim.commands[-1] == ["ps", "-p", str(pid), "-o", "uid=,args="]
    for reply in (
        f"    0 {interpreter} -I {guest.CONTROLLER} --supervise run-2",
        f" 2000 {command}",  # A role naming its own process like the supervisor.
        f"    0 {command} --supervise run-1",
        f"    0 /bin/sh -c '{command}'",
    ):
        sim.replies[("ps",)] = (0, reply + "\n")
        state = guest.status("run-1")
        assert state["status"] == "unresolved" and "identity" in state["error"], reply
    sim.replies[("ps",)] = (0, f"    0 {command}\n")
    impostor = sim.tree / "impostor"
    impostor.write_text("")
    (guest.PROC / str(pid) / "exe").unlink()
    (guest.PROC / str(pid) / "exe").symlink_to(impostor)
    assert guest.status("run-1")["unresolved"] is True
    (guest.PROC / str(pid) / "exe").unlink()
    assert guest.status("run-1")["unresolved"] is True
    sim.replies[("ps",)] = (1, "")
    assert guest.status("run-1")["unresolved"] is True


def test_status_reports_the_log_size_in_bytes(sim, provisioned):
    directory = journal(
        "run-1", {"role_id": ROLE, "argv": ["/bin/true"]},
        {"role_id": ROLE, "run_id": "run-1", "boot": "boot-1"},
    )
    assert guest.status("run-1")["log_bytes"] == 0
    sim.processes.append(SimpleNamespace(pid=77, stdout=io.BytesIO(b"hello world"), wait=lambda: 0))
    guest.supervise("run-1")
    assert (directory / "log").read_bytes() == b"hello world"
    assert guest.status("run-1")["log_bytes"] == len(b"hello world")


def test_logs_are_empty_until_supervisor_creates_the_file(sim, monkeypatch):
    journal("run-1", {"role_id": ROLE}, {"run_id": "run-1", "role_id": ROLE, "boot": "boot-1"})
    monkeypatch.setattr(guest, "status", lambda _run_id: {"running": False})
    result = guest.dispatch({"operation": "logs", "run_id": "run-1"})
    assert base64.b64decode(result["data"]) == b""
    with pytest.raises(ValueError, match="log range"):
        guest.dispatch({"operation": "logs", "run_id": "run-1", "offset": -1})


# ---- supervise ------------------------------------------------------------------------


@pytest.fixture
def provisioned(sim):
    info = guest.provision(ROLE)
    guest.prepare_run_state(info)
    sim.commands.clear()
    sim.environments.clear()
    return info


def test_supervise_mounts_starts_services_runs_in_the_slice_settles_and_unmounts(
    sim, provisioned
):
    request = {
        "role_id": ROLE, "argv": ["/bin/sh", "-c", "work"], "env": {"EXAMPLE": "1"},
        "organization": "founder/dev", "drive": DRIVE,
        "secrets": {"token": base64.b64encode(b"synthetic-secret").decode()},
        "secret_env": {"TOKEN": "token"},
    }
    directory = journal("run-1", request)
    sim.processes.append(SimpleNamespace(pid=77, stdout=io.BytesIO(b"hello\n"), wait=lambda: 3))
    guest.supervise("run-1")
    assert sim.commands == [
        ["mount.cifs", "//127.0.0.1/firm", provisioned["drive"], "-o",
         f"uid={UID},gid={UID},{guest.CIFS_OPTIONS}"],
        ["systemctl", "start", f"user@{UID}.service"],
        user_systemctl("start", "docker.service"),
        *SETTLE,
        ["umount", "-f", provisioned["drive"]],
    ]
    mount_environment = sim.environments[0]
    assert mount_environment["PASSWD"] == "pw-secret" and mount_environment["USER"] == DRIVE["user"]
    assert "pw-secret" not in " ".join(sim.commands[0])
    ((argv, options),) = sim.spawned
    environment = options["env"]
    # The account enters the workspace after the drop; root resolves no role path.
    assert argv == scope(
        *entered(f"{provisioned['drive']}/org/founder/dev/work"),
        "/bin/sh",
        "-c",
        "work",
    )
    assert "synthetic-secret" not in " ".join(argv)
    assert options["cwd"] == "/"
    assert environment["TOKEN"] == "synthetic-secret" and environment["EXAMPLE"] == "1"
    assert environment["FIRM_CREDENTIALS_DIR"] == provisioned["credentials"]
    assert environment["FIRM_SESSIONS_DIR"] == provisioned["sessions"]
    assert environment["FIRM_STATE_DIR"] == provisioned["state"]
    assert environment["FIRM_RUN_ID"] == "run-1"
    assert environment["TMPDIR"] == f"{provisioned['home']}/scratch/.tmp"
    assert (Path(provisioned["home"]) / "scratch" / ".tmp").is_dir()
    assert environment["DOCKER_HOST"] == f"unix:///run/user/{UID}/docker.sock"
    assert environment["HOME"] == provisioned["home"] and environment["USER"] == ACCOUNT
    assert (directory / "log").read_bytes() == b"hello\n"
    exit_record = json.loads((directory / "exit.json").read_text())
    assert exit_record["status"] == "exited" and exit_record["exit_code"] == 3
    assert exit_record["unresolved"] is False
    # This simulated slice has no cgroup, so its usage is unknown rather than zero.
    assert exit_record["usage"] is None
    assert not (directory / "request.json").exists() and not (directory / "stdin").exists()
    # Settlement removed the tmpfs state; the credential never outlives the run.
    assert not (sim.tree / "run" / ROLE).exists()


def test_the_rootless_daemon_pulls_through_the_runs_proxy_without_it_in_argv(sim, provisioned):
    url = "http://r-e1@192.168.5.2:23456"
    request = {
        "role_id": ROLE, "argv": ["/bin/true"],
        "env": {
            "HTTPS_PROXY": url, "http_proxy": url,
            "NO_PROXY": "localhost,127.0.0.1,::1", "UNRELATED": "1",
        },
    }
    journal("run-1", request)
    guest.supervise("run-1")
    imported = user_systemctl("import-environment", "HTTPS_PROXY", "NO_PROXY", "http_proxy")
    commands = sim.commands
    assert commands[:3] == [
        ["systemctl", "start", f"user@{UID}.service"], imported,
        user_systemctl("start", "docker.service"),
    ]
    environment = sim.environments[sim.commands.index(imported)]
    assert environment["HTTPS_PROXY"] == environment["http_proxy"] == url
    assert environment["NO_PROXY"] == "localhost,127.0.0.1,::1"
    assert all(url not in " ".join(argv) for argv in sim.commands)
    assert sim.spawned[0][1]["env"]["HTTPS_PROXY"] == url


def test_containers_and_builds_get_the_proxy_from_the_roles_docker_settings(sim, provisioned):
    url = "http://r-e1@192.168.5.2:23456"
    home = Path(provisioned["home"])
    (home / ".docker").mkdir(mode=0o700)
    (home / ".docker" / "config.json").write_text(json.dumps({
        "auths": {"ghcr.io": {"auth": "kept"}},
        "proxies": {"registry.example": {"httpsProxy": "http://other:1"}},
    }))
    request = {
        "role_id": ROLE, "argv": ["/bin/true"],
        "env": {
            "HTTPS_PROXY": url, "HTTP_PROXY": url,
            "NO_PROXY": "localhost,127.0.0.1,::1",
        },
    }
    journal("run-1", request)
    guest.supervise("run-1")
    config_path = home / ".docker" / "config.json"
    assert json.loads(config_path.read_text()) == {
        "auths": {"ghcr.io": {"auth": "kept"}},
        "proxies": {
            "registry.example": {"httpsProxy": "http://other:1"},
            "default": {"httpProxy": url, "httpsProxy": url,
                        "noProxy": "localhost,127.0.0.1,::1"},
        },
    }
    daemon_path = home / ".config" / "docker" / "daemon.json"
    assert json.loads(daemon_path.read_text()) == {"dns": ["127.0.0.1"]}
    for path in (config_path, daemon_path):
        assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert sorted(entry.name for entry in (home / ".docker").iterdir()) == ["config.json"]
    # A task's HOME is its own; DOCKER_CONFIG still leads its docker to the role's settings.
    assert sim.spawned[0][1]["env"]["DOCKER_CONFIG"] == f"{home}/.docker"


def test_a_run_without_a_proxy_leaves_docker_settings_alone(sim, provisioned):
    journal("run-1", {"role_id": ROLE, "argv": ["/bin/true"]})
    guest.supervise("run-1")
    assert not (Path(provisioned["home"]) / ".docker").exists()


def test_a_plain_run_works_in_its_private_work_without_a_mount(sim, provisioned):
    directory = journal("run-1", {"role_id": ROLE, "argv": ["/bin/true"]})
    guest.supervise("run-1")
    assert sim.commands == [
        ["systemctl", "start", f"user@{UID}.service"],
        user_systemctl("start", "docker.service"),
        *SETTLE,
    ]
    ((argv, options),) = sim.spawned
    assert argv == scope(*entered(provisioned["home"] + "/work"), "/bin/true")
    assert options["cwd"] == "/"
    assert json.loads((directory / "exit.json").read_text())["status"] == "exited"


def test_the_supervisor_drops_the_credential_journal_as_soon_as_the_run_starts(
    sim, provisioned, monkeypatch
):
    directory = journal("run-1", {"role_id": ROLE, "argv": ["/bin/true"]})
    seen = []

    def read():
        seen.append(sorted(path.name for path in directory.iterdir()))
        return b""

    sim.processes.append(SimpleNamespace(pid=77, stdout=SimpleNamespace(
        read1=lambda _size: read(), close=lambda: None), wait=lambda: 0))
    guest.supervise("run-1")
    assert seen and "request.json" not in seen[0] and "stdin" not in seen[0]


@pytest.mark.parametrize("organization", ["../../etc", "founder/../x", "founder/work", "/abs"])
def test_an_invalid_organization_address_never_names_a_working_directory(
    sim, organization
):
    with pytest.raises(ValueError, match="organization address"):
        guest.start({"role_id": ROLE, "run_id": "run-1", "argv": ["true"],
                     "organization": organization, "drive": DRIVE})
    assert sim.commands == [] and not guest.run_path("run-1").exists()


def test_settlement_with_processes_left_in_the_slice_is_unresolved(sim, provisioned, monkeypatch):
    directory = journal("run-1", {"role_id": ROLE, "argv": ["/bin/true"]})
    cgroup = guest.slice_cgroup(UID) / "user@x.service"
    cgroup.mkdir(parents=True)
    (cgroup / "cgroup.procs").write_text("")
    (guest.slice_cgroup(UID) / "cgroup.events").write_text("populated 1\n")
    now = [0.0]
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(guest.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    guest.supervise("run-1")
    exit_record = json.loads((directory / "exit.json").read_text())
    assert exit_record["status"] == "unresolved" and exit_record["unresolved"] is True
    assert "emptiness could not be confirmed" in exit_record["cleanup_error"]
    assert guest.status("run-1")["unresolved"] is True


def test_daemon_stop_failure_does_not_skip_the_slice_stop(sim, provisioned):
    sim.replies[("systemctl", "--user")] = (1, "Failed to connect to bus")
    guest.settle(provisioned)
    assert sim.commands == SETTLE


def write_slice_usage(peak="734003200", cpu="9500000", kills="2"):
    cgroup = guest.slice_cgroup(UID)
    cgroup.mkdir(parents=True, exist_ok=True)
    (cgroup / "memory.peak").write_text(peak + "\n")
    (cgroup / "cpu.stat").write_text(f"usage_usec {cpu}\nuser_usec 1\n")
    (cgroup / "memory.events").write_text(f"low 0\noom_kill {kills}\n")
    (cgroup / "cgroup.events").write_text("populated 0\n")
    return cgroup


def test_settlement_reads_the_slice_usage_before_stopping_it(sim, provisioned, monkeypatch):
    directory = journal("run-1", {"role_id": ROLE, "argv": ["/bin/true"]})
    cgroup = write_slice_usage()
    run = sim.run

    def stopping(argv, **options):
        if argv[:2] == ["systemctl", "stop"]:
            shutil.rmtree(cgroup)  # systemd removes the slice's cgroup with its unit
        return run(argv, **options)

    monkeypatch.setattr(sim, "run", stopping)
    guest.settle_run(provisioned, directory)
    assert json.loads((directory / "settlement.json").read_text())["usage"] == {
        "memory_peak_bytes": 734003200, "cpu_usec": 9500000, "oom_kills": 2,
    }
    assert guest.slice_usage(UID) is None


def test_slice_usage_is_unknown_without_a_cgroup_or_a_readable_counter(sim, provisioned):
    assert guest.slice_usage(UID) is None
    cgroup = guest.slice_cgroup(UID)
    cgroup.mkdir(parents=True)
    (cgroup / "memory.peak").write_text("max\n")
    assert guest.slice_usage(UID) == {
        "memory_peak_bytes": None, "cpu_usec": None, "oom_kills": None
    }


def test_disposal_waits_for_stop_and_recursive_empty_before_scratch(
    sim, provisioned, monkeypatch,
):
    root = guest.slice_cgroup(UID)
    root.mkdir(parents=True)
    events = root / "cgroup.events"
    events.write_text("populated 1\n")
    now, stopped, cleaned = [0.0], [], []
    run = sim.run

    def stopping(argv, **options):
        if argv == SETTLE[-1]:
            assert "--no-block" not in argv and options["timeout"] == guest.SETTLE_TIMEOUT
            now[0] += 3  # The stop job itself is waited on inside the settlement budget.
            stopped.append(True)
        return run(argv, **options)

    def wait(seconds):
        assert stopped and not cleaned
        now[0] += seconds
        events.write_text("populated 0\n")

    def cleanup(info, deadline):
        assert stopped and guest.slice_empty(UID) and now[0] > 3
        assert deadline == now[0] + guest.DISPOSE_SCRATCH_TIMEOUT
        cleaned.append(True)
        return {**guest.reclaim_counts(), "completed": True}

    monkeypatch.setattr(sim, "run", stopping)
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(guest.time, "sleep", wait)
    monkeypatch.setattr(guest, "scratch_worker", cleanup)
    monkeypatch.setattr(guest.os, "walk", lambda *a: pytest.fail("must not walk cgroups"))
    guest.settle(provisioned, reclaim={})
    assert cleaned == [True]


@pytest.mark.parametrize("failure", ["timeout", "error", "deadline"])
def test_failed_slice_stop_never_authorizes_scratch(sim, provisioned, monkeypatch, failure):
    now = [0.0]
    run = sim.run

    def stopping(argv, **options):
        if argv == SETTLE[-1]:
            assert 0 < options["timeout"] <= guest.SETTLE_TIMEOUT - now[0]
            if failure == "timeout":
                now[0] += options["timeout"]
                raise subprocess.TimeoutExpired(argv, options["timeout"])
            if failure == "error":
                raise subprocess.CalledProcessError(1, argv)
            now[0] = guest.SETTLE_TIMEOUT
        return run(argv, **options)

    monkeypatch.setattr(sim, "run", stopping)
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(guest, "scratch_worker", lambda *a: pytest.fail("unsafe scratch cleanup"))
    assert guest.slice_empty(UID)  # Absence alone cannot make a failed stop safe.
    with pytest.raises(guest.Unsettled, match="Role slice") as raised:
        guest.settle(provisioned, reclaim={})
    assert raised.value.code == guest.UNSETTLED


def test_unreadable_events_leave_run_unresolved_until_retry(sim, provisioned, monkeypatch):
    directory = journal("run-1", {"role_id": ROLE, "argv": ["true"]})
    root = guest.slice_cgroup(UID)
    root.mkdir(parents=True)  # Missing events on an existing cgroup is an inspection failure.
    scratch_file = Path(provisioned["home"]) / "scratch" / "keep-until-empty"
    scratch_file.write_text("data")
    now = [0.0]
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(guest.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    guest.supervise("run-1")
    assert json.loads((directory / "exit.json").read_text())["unresolved"]
    assert scratch_file.exists()
    assert sim.commands[-1] == SETTLE[-1]
    (root / "cgroup.events").write_text("populated 0\n")
    assert not guest.stop_run("run-1")["unresolved"]
    assert scratch_file.read_text() == "data"


def test_stop_hands_the_usage_it_read_to_the_exit_journal(sim, provisioned, monkeypatch):
    directory = journal("run-1", {"role_id": ROLE, "argv": ["/bin/true"]},
                        {"role_id": ROLE, "run_id": "run-1", "boot": "boot-1"})
    cgroup = write_slice_usage(peak="1048576", cpu="42", kills="0")
    states = iter([{"role_id": ROLE, "running": True}] + [{"role_id": ROLE, "running": False}] * 2)
    monkeypatch.setattr(guest, "status", lambda _run_id: next(states))
    guest.stop_run("run-1")
    expected = {"memory_peak_bytes": 1048576, "cpu_usec": 42, "oom_kills": 0}
    assert json.loads((directory / "settlement.json").read_text())["usage"] == expected
    # The supervisor reaches its settlement after the stop emptied the slice, so the
    # handed-over reading is the only one the run has.
    shutil.rmtree(cgroup)
    guest.supervise("run-1")
    assert json.loads((directory / "exit.json").read_text())["usage"] == expected


def test_scratch_reclaim_keeps_home_work_tools_sessions_and_link_targets(sim, provisioned):
    home = Path(provisioned["home"])
    scratch = home / "scratch"
    (scratch / ".tmp").rmdir()
    for name in ("work/code", ".firm/claude/projects/transcript", ".cache/uv/wheel",
                 ".local/bin/tool", ".npm/package", ".local/share/docker/volumes/data"):
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("keep")
    (scratch / "build").mkdir()
    (scratch / "build/output").write_bytes(b"build bytes")
    (scratch / "link").symlink_to(home / "work", target_is_directory=True)
    os.link(home / "work/code", scratch / "hardlink")
    report = guest.reclaim_scratch(provisioned, guest.time.monotonic() + 10)
    assert report["completed"] and not report["skipped"]
    assert report["count"] == 5  # file, build directory, two links, old scratch
    assert report["bytes"] == len(b"build bytes") + len(str(home / "work"))
    assert list(scratch.iterdir()) == []
    assert scratch.stat().st_mode & 0o777 == 0o700
    assert sim.owned[scratch.stat().st_ino] == (UID, UID)
    assert all(path.read_text() == "keep" for path in home.rglob("*") if path.is_file())


def test_scratch_chain_beyond_recursion_limit_uses_bounded_descriptors(
    sim, provisioned, monkeypatch,
):
    scratch = Path(provisioned["home"]) / "scratch"
    (scratch / ".tmp").rmdir()
    depth = sys.getrecursionlimit() + guest.SCRATCH_MAX_DEPTH + 10
    fd = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for _ in range(depth):
            os.mkdir("d", dir_fd=fd)
            child = os.open("d", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
    finally:
        os.close(fd)
    opened, iterators, peaks = set(), set(), []
    real_open, real_close, real_scandir = os.open, os.close, os.scandir

    def track():
        peaks.append(len(opened) + len(iterators))
        assert peaks[-1] <= 2 * guest.SCRATCH_MAX_DEPTH + 1

    def tracked_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.add(fd)
        track()
        return fd

    def tracked_close(fd):
        real_close(fd)
        opened.remove(fd)

    class Scan:
        def __init__(self, fd):
            self.iterator = real_scandir(fd)
            iterators.add(self)
            track()

        def __next__(self):
            return next(self.iterator)

        def close(self):
            self.iterator.close()
            iterators.discard(self)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", tracked_open)
        patch.setattr(os, "close", tracked_close)
        patch.setattr(os, "scandir", Scan)
        report = guest.reclaim_scratch(provisioned, guest.time.monotonic() + 30)
    assert report["completed"] and report["count"] == depth + 1
    assert not opened and not iterators and max(peaks) == 2 * guest.SCRATCH_MAX_DEPTH + 1
    assert list(scratch.iterdir()) == []


def test_large_scratch_tree_makes_progress_across_deadlines(sim, provisioned, monkeypatch):
    scratch = Path(provisioned["home"]) / "scratch"
    (scratch / ".tmp").rmdir()
    total = 0
    for directory in range(20):
        folder = scratch / str(directory)
        folder.mkdir()
        for item in range(100):
            (folder / str(item)).write_bytes(b"x")
            total += 1
    now = [0.0]
    unlink = os.unlink

    def costly_unlink(*args, **kwargs):
        unlink(*args, **kwargs)
        now[0] += 0.01  # Deterministic filesystem latency, not a wall-clock benchmark.

    monkeypatch.setattr(os, "unlink", costly_unlink)
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])
    removed, size, attempts = 0, 0, 0
    while attempts < 30:
        report = guest.reclaim_scratch(provisioned, now[0] + 1)
        removed += report["count"]
        size += report["bytes"]
        attempts += 1
        if report["completed"]:
            break
        assert report["timed_out"] and report["count"] > 0
        assert report["skipped"] == {"deadline": 1}
    assert 1 < attempts < 30 and report["completed"]
    assert removed == total + 20 + 1 and size == total
    assert list(scratch.iterdir()) == []


def test_scratch_regular_file_is_replaced(sim, provisioned):
    scratch = Path(provisioned["home"]) / "scratch"
    shutil.rmtree(scratch)
    scratch.write_bytes(b"discard")
    report = guest.reclaim_scratch(provisioned, guest.time.monotonic() + 10)
    assert report["completed"] and report["count"] == 1 and report["bytes"] == 7
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("obstacle", ["mount", "deadline"])
def test_scratch_refuses_unsafe_or_expired_work(sim, provisioned, obstacle):
    home = Path(provisioned["home"])
    scratch = home / "scratch"
    (home / "work/precious").write_text("keep")
    if obstacle == "mount":
        (guest.PROC / "self/mountinfo").write_text(
            f"1 2 0:1 / {scratch}/bind rw - ext4 /dev/disk rw\n"
        )
    deadline = 0 if obstacle == "deadline" else guest.time.monotonic() + 10
    report = guest.reclaim_scratch(provisioned, deadline)
    assert not report["completed"] and report["skipped"] == {obstacle: 1}
    assert (home / "work/precious").read_text() == "keep"


def test_docker_prune_reports_scoped_categories(sim, provisioned, monkeypatch):
    replies = iter([
        {"ContainersDeleted": ["container"], "SpaceReclaimed": 123},
        {"ImagesDeleted": [{"Untagged": "image"}, {"Deleted": "sha256:image"},
                           {"Deleted": "sha256:layer"}], "SpaceReclaimed": 456},
        {"CachesDeleted": ["build"], "SpaceReclaimed": 789},
    ])
    calls = []

    def run(argv, **options):
        calls.append((argv, options))
        return SimpleNamespace(stdout=("[]" if argv[-1].endswith("containers/json")
                                       else json.dumps(next(replies))))

    monkeypatch.setattr(sim, "run", run)
    result = guest.reclaim_docker(provisioned, guest.time.monotonic() + 10)
    assert {name: (r["count"], r["bytes"]) for name, r in result.items()} == {
        "docker_containers": (1, 123),
        "docker_image_deletion_records": (3, 456),
        "docker_build_cache": (1, 789),
    }
    assert all(r["completed"] and not r["skipped"] for r in result.values())
    assert [unquote(argv[-1]) for argv, _ in calls] == [
        "http://localhost/containers/json",
        "http://localhost/containers/prune",
        'http://localhost/images/prune?filters={"dangling":["true"]}',
        "http://localhost/build/prune?all=false",
    ]
    for argv, options in calls:
        assert argv[:4] == ["/usr/bin/setpriv", f"--reuid={UID}", f"--regid={UID}",
                            "--clear-groups"]
        assert f"/run/user/{UID}/docker.sock" in argv
        assert options["timeout"] <= guest.DOCKER_PRUNE_BUDGET
        assert options["env"]["HOME"] == provisioned["home"]


def test_reclaim_and_daemon_timeouts_leave_time_for_slice_stop(sim, provisioned, monkeypatch):
    now = [0.0]
    calls = []

    def run(argv, **options):
        calls.append(argv)
        if argv[0] == "/usr/bin/setpriv" or "--user" in argv:
            now[0] += options["timeout"]
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(sim, "run", run)
    reclaim = {}
    guest.settle(provisioned, reclaim=reclaim)
    assert now[0] == guest.DOCKER_PRUNE_BUDGET + 2
    assert calls[-1] == SETTLE[-1]
    for name, report in reclaim["categories"].items():
        if name != "scratch":
            assert report["timed_out"] and report["count"] is None
    assert reclaim["categories"]["scratch"]["completed"]


def test_scratch_worker_is_killed_at_its_deadline(sim, provisioned, monkeypatch, tmp_path):
    worker = tmp_path / "blocked-worker.py"
    worker.write_text("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(guest, "privileged", guest.Privileged())  # A real worker process.
    monkeypatch.setattr(guest, "PYTHON", sys.executable)
    monkeypatch.setattr(guest, "CONTROLLER", str(worker))
    started = guest.time.monotonic()
    report = guest.scratch_worker(provisioned, started + guest.SCRATCH_REPORT_MARGIN + 0.2)
    assert guest.time.monotonic() - started < 2
    assert report == guest.reclaim_skipped("deadline", timed_out=True)


def test_scratch_worker_receives_remaining_budget_with_reporting_margin(
    sim, provisioned, monkeypatch,
):
    real = guest.Privileged()
    monkeypatch.setattr(guest, "privileged", real)
    monkeypatch.setattr(guest.time, "monotonic", lambda: 8.0)
    calls = []

    def run(argv, **options):
        calls.append(options)
        assert argv == [guest.PYTHON, "-I", guest.CONTROLLER, "--reclaim-scratch"]
        return SimpleNamespace(stdout=json.dumps({**guest.reclaim_counts(), "completed": True}))

    monkeypatch.setattr(real, "run", run)
    assert guest.scratch_worker(provisioned, 20)["completed"]
    assert calls[0]["timeout"] == 12 - guest.SCRATCH_REPORT_MARGIN
    assert json.loads(calls[0]["input"])["deadline"] == 20 - guest.SCRATCH_REPORT_MARGIN - 0.1


def test_scratch_symlink_is_replaced_without_touching_target(sim, provisioned):
    scratch = Path(provisioned["home"]) / "scratch"
    target = Path(provisioned["home"]) / "work"
    precious = target / "precious"
    precious.write_text("keep")
    shutil.rmtree(scratch)
    scratch.symlink_to(target, target_is_directory=True)
    result = guest.reclaim_scratch(provisioned, guest.time.monotonic() + 10)
    assert result["completed"] and not result["skipped"]
    assert list(scratch.iterdir()) == []
    assert precious.read_text() == "keep"
    assert scratch.is_dir() and not scratch.is_symlink()


# ---- resource sampling -----------------------------------------------------------------


def test_sample_reports_vm_wide_counters(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    (proc / "pressure").mkdir(parents=True)
    (proc / "sys" / "kernel" / "random").mkdir(parents=True)
    (proc / "sys" / "kernel" / "random" / "boot_id").write_text("boot-9\n")
    (proc / "meminfo").write_text(
        "MemTotal:       24000000 kB\nMemAvailable:    9000000 kB\nHugePages_Total:       0\n"
    )
    (proc / "pressure" / "memory").write_text(
        "some avg10=0.00 avg60=0.00 total=1500\nfull avg10=0.00 total=700\n"
    )
    (proc / "pressure" / "cpu").write_text("some avg10=0.00 total=99\n")
    (proc / "stat").write_text("cpu  100 0 50 900 10 0 0 0 0 0\ncpu0 1 2 3 4 5\n")
    (proc / "vmstat").write_text("nr_free_pages 100\noom_kill 2\npswpout 5\n")
    monkeypatch.setattr(guest, "PROC", proc)
    monkeypatch.setattr(guest.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(
        guest.os, "statvfs",
        lambda path: SimpleNamespace(f_blocks=1000, f_bfree=400, f_frsize=4096),
    )
    assert guest.sample() == {
        "boot": "boot-9",
        "cpus": 8,
        "memory_total_bytes": 24000000 * 1024,
        "memory_available_bytes": 9000000 * 1024,
        "memory_stall_usec": 1500,
        "memory_full_stall_usec": 700,
        "cpu_stall_usec": 99,
        "cpu_usec": 1_500_000,
        "oom_kills": 2,
        "swapouts": 5,
        "disk_used_bytes": 600 * 4096,
        "disk_total_bytes": 1000 * 4096,
    }


def test_sample_reports_unreadable_counters_as_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(guest, "PROC", tmp_path / "proc")
    monkeypatch.setattr(guest, "boot", lambda: "boot-9")
    monkeypatch.setattr(guest, "ROOT_FILESYSTEM", str(tmp_path / "gone"))
    sample = guest.sample()
    assert sample["boot"] == "boot-9"
    assert [key for key, value in sample.items() if value is None] == [
        "memory_total_bytes", "memory_available_bytes", "memory_stall_usec",
        "memory_full_stall_usec", "cpu_stall_usec", "cpu_usec", "oom_kills", "swapouts",
        "disk_used_bytes", "disk_total_bytes",
    ]


def test_failed_mount_is_a_launch_failure_with_the_reason_scrubbed(sim, provisioned):
    directory = journal("run-1", {"role_id": ROLE, "argv": ["/bin/true"],
                                  "organization": "x", "drive": DRIVE})
    sim.replies[("mount.cifs",)] = (32, "mount error(13): pw-secret rejected\n")
    guest.supervise("run-1")
    assert sim.spawned == []
    exit_record = json.loads((directory / "exit.json").read_text())
    assert exit_record["status"] == "launch_failed" and exit_record["exit_code"] == 125
    assert exit_record["error"] == "Shared drive mount failed (32): mount error(13): *** rejected"
    assert not any(argv[0] == "umount" for argv in sim.commands)
    assert not (directory / "request.json").exists()


def test_service_start_failure_is_a_launch_failure(sim, provisioned):
    directory = journal("run-1", {"role_id": ROLE, "argv": ["/bin/true"]})
    sim.replies[("systemctl", "--user", "--machine", f"{ACCOUNT}@.host", "start")] = (1, "boom")
    guest.supervise("run-1")
    exit_record = json.loads((directory / "exit.json").read_text())
    assert exit_record["status"] == "launch_failed"
    assert exit_record["error"].startswith("Role services did not start")
    assert sim.commands[-2:] == SETTLE


def test_supervisor_caps_logs_and_records_truncation(sim, provisioned, monkeypatch):
    directory = journal("run-1", {"role_id": ROLE, "argv": ["/bin/true"]})
    monkeypatch.setattr(guest, "MAX_LOG_BYTES", 5)
    sim.processes.append(SimpleNamespace(pid=1, stdout=io.BytesIO(b"abcdefghij"), wait=lambda: 0))
    guest.supervise("run-1")
    assert (directory / "log").read_bytes() == b"abcde"
    assert json.loads((directory / "exit.json").read_text())["log_truncated"] is True


def test_stop_before_launch_and_stop_of_a_running_or_unresolved_run(sim, provisioned, monkeypatch):
    directory = journal("run-1", {"role_id": ROLE, "argv": ["/bin/true"]},
                        {"role_id": ROLE, "run_id": "run-1", "boot": "boot-1"})
    (directory / "stop").touch()
    guest.supervise("run-1")
    assert sim.spawned == []
    assert json.loads((directory / "exit.json").read_text())["error"] == (
        "Stop requested before the role's launch"
    )
    states = iter([{"role_id": ROLE, "running": True}, {"role_id": ROLE, "running": False},
                   {"role_id": ROLE, "unresolved": True}, {"role_id": ROLE, "running": False}])
    monkeypatch.setattr(guest, "status", lambda _run_id: next(states))
    sim.commands.clear()
    guest.stop_run("run-1")
    assert sim.commands == []  # The successful receipt makes settlement idempotent.
    sim.commands.clear()
    (directory / "exit.json").unlink()
    guest.stop_run("run-1")
    assert sim.commands == []  # The successful receipt makes settlement idempotent.
    exit_record = json.loads((directory / "exit.json").read_text())
    assert exit_record["status"] == "stopped" and exit_record["unresolved"] is False


def test_remove_rejects_unresolved_runs(sim, monkeypatch):
    journal("run-1", {"role_id": ROLE})
    monkeypatch.setattr(guest, "status", lambda _run: {"unresolved": True})
    with pytest.raises(guest.Refused, match="resolve"):
        guest.remove_run("run-1")
    monkeypatch.setattr(guest, "status", lambda _run: {"running": False})
    assert guest.remove_run("run-1") == {"removed": "run-1"}


# ---- retire -----------------------------------------------------------------------------


def test_retire_settles_only_that_role_and_tombstones_it(sim, monkeypatch):
    first = guest.provision(ROLE)
    guest.provision("r-e2")
    guest.prepare_run_state(first)
    sim.commands.clear()
    monkeypatch.setattr(guest, "runs", lambda: [{"role_id": "r-e2", "running": True}])
    assert guest.retire_role(ROLE) == {"retired": ROLE, "private_retained": True}
    assert sim.commands == SETTLE
    assert not (sim.tree / "run" / ROLE).exists()
    assert (sim.tree / "home" / ACCOUNT / "work").is_dir()
    assert guest.database()["roles"][ROLE]["retired"] is True
    assert guest.retire_role(ROLE) == {"retired": ROLE, "private_retained": True}
    monkeypatch.setattr(guest, "runs", lambda: [{"role_id": "r-e2", "running": True}])
    with pytest.raises(guest.Refused, match="Stop and resolve"):
        guest.retire_role("r-e2")


def test_retire_before_first_run_reserves_role_without_creating_account(sim):
    expected = {"retired": "unstarted", "private_retained": False}
    assert guest.retire_role("unstarted") == expected
    assert guest.retire_role("unstarted") == expected
    assert sim.commands == []
    with pytest.raises(guest.Refused, match="Retired"):
        guest.provision("unstarted")


def test_retire_finishes_a_pending_account_before_settling(sim, monkeypatch):
    data = guest.database()
    data["pending"] = {"role_id": ROLE, "account": ACCOUNT, "uid": UID, "index": 0}
    guest.save(guest.STATE / "firm.json", data)
    assert guest.retire_role(ROLE) == {"retired": ROLE, "private_retained": True}
    assert sim.commands == provision_commands(sim) + SETTLE
    assert guest.database()["next"] == 1 and "pending" not in guest.database()


# ---- credentials ------------------------------------------------------------------------


def test_stage_secrets_private_files_and_no_follow(sim, provisioned, tmp_path):
    credentials = sim.tree / "run" / ROLE / "credentials"
    request = {"secrets": {"token": base64.b64encode(b"synthetic-secret").decode()},
               "secret_env": {"TOKEN": "token"}}
    assert guest.stage_secrets(provisioned, request) == {"TOKEN": "synthetic-secret"}
    assert (credentials / "token").read_bytes() == b"synthetic-secret"
    assert (credentials / "token").stat().st_mode & 0o777 == 0o600
    (credentials / "token").unlink()
    outside = tmp_path / "outside"
    outside.write_text("preserved")
    (credentials / "token").symlink_to(outside)
    with pytest.raises(FileExistsError):
        guest.stage_secrets(provisioned, request)
    assert outside.read_text() == "preserved"


def test_write_credential_creates_one_private_file_under_the_active_run(sim, provisioned):
    credentials = sim.tree / "run" / ROLE / "credentials"
    payload = base64.b64encode(b"PRIVATE KEY").decode()
    result = guest.dispatch({"operation": "write-credential", "role_id": ROLE,
                             "name": "mac-abc", "data": payload})
    assert result == {"path": str(credentials / "mac-abc")}
    assert (credentials / "mac-abc").read_bytes() == b"PRIVATE KEY"
    assert (credentials / "mac-abc").stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        guest.write_credential(provisioned, {"name": "mac-abc", "data": payload})
    for name in ("../escape", "Mac", ""):
        with pytest.raises(ValueError):
            guest.write_credential(provisioned, {"name": name, "data": payload})
    with pytest.raises(ValueError, match="encoding"):
        guest.write_credential(provisioned, {"name": "mac-x", "data": "***"})
    guest.clean_run_state(provisioned)
    with pytest.raises(guest.Refused, match="no active run"):
        guest.write_credential(provisioned, {"name": "mac-y", "data": payload})


# ---- the file server's steps ------------------------------------------------------------


def test_file_steps_create_service_accounts_with_passwords_on_stdin_only(sim, monkeypatch):
    inputs = []
    original = sim.run

    def run(argv, **options):
        inputs.append(options.get("input"))
        return original(argv, **options)

    monkeypatch.setattr(sim, "run", run)
    (files,) = guest.files({"root": str(sim.tree / "srv"), "steps": [
        {"action": "account", "account": "firmfile-example", "uid": 51234,
         "password": "only-on-stdin", "group": "firmfiles"},
    ]})
    assert files["commands"] == [
        ["useradd", "-K", "SUB_UID_COUNT=0", "-K", "SUB_GID_COUNT=0",
         "-M", "-s", "/usr/sbin/nologin", "-u", "51234", "-G", "firmfiles",
         "firmfile-example"],
        ["smbpasswd", "-s", "-a", "firmfile-example"],
    ]
    assert inputs == [None, "only-on-stdin\nonly-on-stdin\n"]
    sim.commands.clear()
    (again,) = guest.files({"root": str(sim.tree / "srv"), "steps": [
        {"action": "account", "account": "firmfile-example", "uid": 51234,
         "password": "only-on-stdin", "group": "firmfiles"},
    ]})
    assert again["commands"] == [["smbpasswd", "-s", "-a", "firmfile-example"]]
    with pytest.raises(guest.Refused, match="another UID"):
        guest.ensure_account("firmfile-example", 51235)


def test_file_setup_writes_the_samba_configuration_and_retire_is_idempotent(sim):
    root = sim.tree / "srv"
    (setup,) = guest.files({"root": str(root), "steps": [
        {"action": "setup", "group": "firmfiles", "owner": "firmowner",
         "owner_password": "pw", "smb_conf": "[global]\n"},
    ]})
    assert setup["configured"] is True and guest.SMB_CONF.read_text() == "[global]\n"
    assert ["systemctl", "restart", "smbd"] in setup["commands"]
    assert all((root / name).stat().st_mode & 0o777 == 0o700 for name in ("org", "shared"))
    assert not (root / "teams").exists()
    (again,) = guest.files({"root": str(root), "steps": [
        {"action": "setup", "group": "firmfiles", "owner": "firmowner",
         "owner_password": "pw", "smb_conf": "[global]\n"},
    ]})
    assert again["configured"] is False
    (absent,) = guest.files({"root": str(root), "steps": [
        {"action": "retire", "account": "firmfile-gone", "group": "firmfiles"},
    ]})
    assert absent == {"absent": True, "commands": []}
    with pytest.raises(ValueError, match="absolute"):
        guest.files({"root": "srv", "steps": []})


@pytest.mark.parametrize("path", [
    "org/founder/analyst/work/reports/drafts",
    "org/.retired/r-old/analyst/work/reports/drafts",
    "shared/reports/drafts",
])
def test_browse_nested_directories_keep_file_protections(tmp_path, path):
    root = tmp_path / "drive"
    directory = root / path
    directory.mkdir(parents=True)
    content = b"nested report"
    (directory / "report.md").write_bytes(content)
    secret = tmp_path / "secret"
    secret.write_bytes(b"private")
    (directory / "symlink").symlink_to(secret)
    (directory / "hardlink").hardlink_to(secret)
    (directory / "folder").mkdir()
    os.mkfifo(directory / "fifo")

    def read(name, limit=100):
        return guest.file_step(str(root), {
            "action": "browse-read", "path": path, "name": name, "limit": limit,
        })

    listing = guest.file_step(str(root), {"action": "browse-list", "path": path})
    assert {entry["name"]: entry["type"] for entry in listing["entries"]} == {
        "report.md": "file", "symlink": "unsupported", "hardlink": "unsupported",
        "fifo": "unsupported", "folder": "directory",
    }
    assert read("report.md") == {
        "status": "available", "data": base64.b64encode(content).decode(), "size": len(content),
    }
    assert read("missing.md") == {"status": "missing"}
    assert read("report.md", 1) == {"status": "too_large"}
    for name in ("symlink", "hardlink", "fifo", "folder"):
        assert read(name) == {"status": "unsupported"}
    for name in ("", ".", "..", "../secret", "folder/report.md", "a\\b", "a\x00b"):
        with pytest.raises(guest.Refused, match="Invalid browse file"):
            read(name)
    for limit in (0, True, 6 * 1024 * 1024 + 1):
        with pytest.raises(guest.Refused, match="Invalid browse file"):
            read("report.md", limit)
    for limit in (0, True, 201):
        with pytest.raises(ValueError, match="listing limit"):
            guest.file_step(str(root), {"action": "browse-list", "path": path, "limit": limit})


@pytest.mark.parametrize("action", ["browse-list", "browse-read"])
@pytest.mark.parametrize("path", [
    "", "/shared", ".", "..", "shared/..", "shared//reports", "shared/./reports",
    "org/founder/work/reports/../../private", "org/founder/work/a\\b", "shared/a\x00b",
    "org", "org/work", "org/founder", "org/founder/private/reports", "private/work/reports",
])
def test_browse_rejects_invalid_paths_before_opening(tmp_path, action, path):
    with pytest.raises(guest.Refused, match="browse path|outside workspaces"):
        guest.file_step(str(tmp_path), {
            "action": action, "path": path, "name": "secret", "limit": 100,
        })


@pytest.mark.parametrize("action", ["browse-list", "browse-read"])
@pytest.mark.parametrize("depth", range(6))
def test_browse_never_follows_directory_symlinks(tmp_path, action, depth):
    root = tmp_path / "drive"
    parts = ["org", "founder", "work", "reports", "drafts"]
    linked = root.joinpath(*parts[:depth])
    linked.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    target = outside.joinpath(*parts[depth:])
    target.mkdir(parents=True)
    (target / "secret").write_text("private")
    linked.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        guest.file_step(str(root), {
            "action": action, "path": "/".join(parts), "name": "secret", "limit": 100,
        })


def test_dispatch_rejects_unknown_operations(sim):
    with pytest.raises(ValueError, match="Unknown operation"):
        guest.dispatch({"operation": "transfer"})
    with contextlib.suppress(KeyError):
        guest.dispatch({})


# ---- clock -----------------------------------------------------------------------------


def test_launch_steps_a_lagging_guest_clock_to_the_host_time(monkeypatch):
    stepped = []
    monkeypatch.setattr(guest.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(guest.time, "clock_settime", lambda clock, value: stepped.append(
        (clock, value)))
    request = {"operation": "start", "host_time": 1_000.0 + 3_600}
    guest.step_clock(request)
    assert stepped == [(guest.time.CLOCK_REALTIME, 4_600.0)]
    assert "host_time" not in request  # never part of the launch fingerprint
    stepped.clear()
    guest.step_clock({"host_time": 1_000.0 + guest.CLOCK_TOLERANCE})
    guest.step_clock({})
    assert stepped == []
    for invalid in ("1000", float("nan"), -1, True):
        with pytest.raises(ValueError, match="Invalid host time"):
            guest.step_clock({"host_time": invalid})


def test_a_launch_steps_the_clock_before_it_waits_for_the_global_lock(
    monkeypatch, capsys
):
    order = []

    @contextlib.contextmanager
    def lock():
        order.append("lock")
        yield

    def step(request):
        order.append(("step", request.pop("host_time")))

    def dispatch(request):
        order.append(("dispatch", "host_time" in request))
        return {}

    monkeypatch.setattr(guest, "lock", lock)
    monkeypatch.setattr(guest, "step_clock", step)
    monkeypatch.setattr(guest, "dispatch", dispatch)
    request = json.dumps({"operation": "start", "host_time": 1234.5}).encode()
    monkeypatch.setattr(guest.sys, "argv", ["firm-controller.py"])
    monkeypatch.setattr(guest.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(request)))
    # main()'s root-in-a-VM guards, and its umask, which must not change this process's.
    monkeypatch.setattr(guest.sys, "platform", "linux")
    monkeypatch.setattr(guest.os, "getuid", lambda: 0)
    monkeypatch.setattr(guest.os, "umask", lambda mask: mask)
    monkeypatch.setattr(guest.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    guest.main()
    assert order == [("step", 1234.5), "lock", ("dispatch", False)]
    assert json.loads(capsys.readouterr().out) == {"ok": True, "result": {}}


# ---- export ----------------------------------------------------------------------------


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("homes", [False, True])
def test_export_distinguishes_a_missing_drive_from_an_empty_drive(sim, present, homes):
    import tarfile

    root = sim.tree / "srv" / "firm"
    if present:
        root.mkdir(parents=True)
    stream = io.BytesIO()
    guest.export({"operation": "export", "root": str(root), "homes": homes}, stream)
    stream.seek(0)
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        assert [member.name for member in archive] == (["drive"] if present else [])
    assert root.exists() is present


def test_export_streams_the_drive_and_only_requested_home_directories(sim):
    import tarfile

    root = sim.tree / "srv"
    (root / "org" / "founder" / "work").mkdir(parents=True)
    (root / "org" / "founder" / "work" / "notes.md").write_text("drive")
    (root / "org" / "founder" / "work" / "outside").symlink_to("/etc")
    home = sim.tree / "home" / ACCOUNT
    for name in ("work", ".firm/claude-sessions", ".cache", "drive"):
        (home / name).mkdir(parents=True)
    (home / "work" / "draft.md").write_text("private")
    (home / ".cache" / "blob").write_text("cache")
    (guest.SESSIONS / ROLE / "sessions").mkdir(parents=True)
    (guest.SESSIONS / ROLE / "sessions" / "s.jsonl").write_text("{}\n")
    guest.save(guest.STATE / "firm.json", {"roles": {
        ROLE: {"role_id": ROLE, "home": str(home)},
        "r-gone": {"role_id": "r-gone", "retired": True},
    }, "next": 1})

    def members(homes):
        stream = io.BytesIO()
        guest.export({"operation": "export", "root": str(root), "homes": homes}, stream)
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r|") as archive:
            return {member.name: member for member in archive}

    drive_only = members(False)
    assert set(drive_only) == {
        "drive", "drive/org", "drive/org/founder", "drive/org/founder/work",
        "drive/org/founder/work/notes.md", "drive/org/founder/work/outside",
    }
    assert drive_only["drive/org/founder/work/outside"].issym()
    with_homes = members(True)
    assert {name for name in with_homes if name.startswith("homes/")} == {
        f"homes/{ROLE}/work", f"homes/{ROLE}/work/draft.md",
        f"homes/{ROLE}/sessions", f"homes/{ROLE}/sessions/sessions",
        f"homes/{ROLE}/sessions/sessions/s.jsonl",
    }
    with pytest.raises(ValueError, match="absolute"):
        guest.export({"operation": "export", "root": "srv", "homes": False}, io.BytesIO())


def live_export(sim, monkeypatch, changes, *, prepare=None):
    """Export one role's home while ``changes[name]`` runs as that file's copy begins.

    Returns the members, the file contents and the raw stream; ``work/a/0-first`` is read
    before every other file under ``work/a``, as a role's running process would race it.
    ``prepare(work)`` runs once the tree is built, before the export starts.
    """
    import tarfile

    secret = guest.RUN_ROOT / "other-role" / "credentials"
    secret.mkdir(parents=True)
    (secret / "oauth-token").write_text("OTHER-ROLE-TOKEN")
    home = sim.tree / "home" / ACCOUNT
    work = home / "work"
    (work / "a" / "run").mkdir(parents=True)
    (work / "a" / "0-first").write_bytes(b"x" * 20000)
    (work / "a" / "zz-temporary").write_text("temporary")
    (work / "outside").symlink_to("/etc")
    guest.save(guest.STATE / "firm.json", {"roles": {ROLE: {"role_id": ROLE, "home": str(home)}},
                                         "next": 1})
    original = guest._BoundedStream

    class Racing(original):
        def read(self, size=-1):
            change = changes.pop(self.name.rsplit("/", 1)[-1], None)
            if change is not None:
                change(work)
            return super().read(size)

    monkeypatch.setattr(guest, "_BoundedStream", Racing)
    if prepare is not None:
        prepare(work)
    stream = io.BytesIO()
    guest.export({"operation": "export", "root": str(sim.tree / "missing"), "homes": True},
                 stream)
    assert not changes, "every change ran"
    stream.seek(0)
    members, contents = {}, {}
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            members[member.name] = member
            if member.isfile():
                contents[member.name] = archive.extractfile(member).read()
    return members, contents, stream.getvalue()


def test_export_never_follows_an_ancestor_swapped_for_a_link_during_the_copy(sim, monkeypatch):
    def swap(work):
        # While root reads a file in work/a, the role puts a link to the tree root there.
        os.rename(work / "a", work / "a.real")
        os.symlink(sim.tree, work / "a")

    members, contents, raw = live_export(sim, monkeypatch, {"0-first": swap})
    assert not any("other-role" in name for name in members)
    assert b"OTHER-ROLE-TOKEN" not in raw
    prefix = f"homes/{ROLE}/work"
    # The pinned directory is still walked: what it held is archived from where it went.
    assert {f"{prefix}/a/run", f"{prefix}/a/zz-temporary"} <= set(members)
    assert members[f"{prefix}/outside"].issym()


def test_export_leaves_out_a_file_removed_during_the_copy(sim, monkeypatch):
    members, contents, _ = live_export(
        sim, monkeypatch, {"0-first": lambda work: (work / "a" / "zz-temporary").unlink()}
    )
    assert f"homes/{ROLE}/work/a/zz-temporary" not in members
    assert contents[f"homes/{ROLE}/work/a/0-first"] == b"x" * 20000


def test_export_zero_pads_a_file_that_shrinks_during_its_copy(sim, monkeypatch, capsys):
    def shrink(work):
        with (work / "a" / "0-first").open("r+b") as stream:
            stream.truncate(5000)

    members, contents, _ = live_export(sim, monkeypatch, {"0-first": shrink})
    name = f"homes/{ROLE}/work/a/0-first"
    assert members[name].size == 20000
    assert contents[name] == b"x" * 5000 + b"\0" * 15000
    assert contents[f"homes/{ROLE}/work/a/zz-temporary"] == b"temporary"
    assert capsys.readouterr().err.count(f"shrank: {name}") == 1


def test_export_caps_a_file_that_grows_during_its_copy_at_its_opened_size(sim, monkeypatch):
    def grow(work):
        with (work / "a" / "0-first").open("ab") as stream:
            stream.write(b"y" * 50000)

    members, contents, _ = live_export(sim, monkeypatch, {"0-first": grow})
    name = f"homes/{ROLE}/work/a/0-first"
    assert members[name].size == 20000 and contents[name] == b"x" * 20000
    assert contents[f"homes/{ROLE}/work/a/zz-temporary"] == b"temporary"


def test_export_leaves_out_entries_whose_type_changes_or_that_are_not_files(
    sim, monkeypatch
):
    def directory_to_file(entry):
        entry.rmdir()
        entry.write_text("now a file")  # the directory open fails with ENOTDIR

    def file_to_fifo(entry):
        entry.unlink()
        os.mkfifo(entry)  # a nonblocking open succeeds on a FIFO without a writer

    def file_to_directory(entry):
        entry.unlink()
        entry.mkdir()  # a read-only open succeeds on a directory

    changes = {"run": directory_to_file, "zz-temporary": file_to_fifo,
               "zz-was-file": file_to_directory}
    real_stat = guest.os.stat

    def stat_then_change(name, *args, **kwargs):
        entry = real_stat(name, *args, **kwargs)
        change = changes.pop(name, None) if kwargs.get("dir_fd") is not None else None
        if change is not None:
            change(sim.tree / "home" / ACCOUNT / "work" / "a" / name)
        return entry

    def prepare(work):
        (work / "a" / "zz-was-file").write_text("file")
        os.mkfifo(work / "a" / "pipe")  # never archived, and never blocks the walk
        monkeypatch.setattr(guest.os, "stat", stat_then_change)

    members, _, _ = live_export(sim, monkeypatch, {}, prepare=prepare)
    assert not changes, "every entry changed after it was looked at"
    prefix = f"homes/{ROLE}/work/a"
    assert {name for name in members if name.startswith(prefix + "/")} == {f"{prefix}/0-first"}


def test_export_skips_a_link_swapped_for_a_file_before_it_is_read(sim, monkeypatch):
    real_readlink = guest.os.readlink

    def swapped(name, *args, **kwargs):
        if name == "outside":
            target = sim.tree / "home" / ACCOUNT / "work" / "outside"
            target.unlink()
            target.write_text("not a link any more")
        return real_readlink(name, *args, **kwargs)

    monkeypatch.setattr(guest.os, "readlink", swapped)
    members, _, _ = live_export(sim, monkeypatch, {})
    assert f"homes/{ROLE}/work/outside" not in members
    assert f"homes/{ROLE}/work/a/0-first" in members


@pytest.mark.parametrize(
    "code", [errno.EWOULDBLOCK, errno.ENXIO, errno.EACCES], ids=errno.errorcode.get
)
def test_export_leaves_out_an_entry_it_cannot_open(sim, monkeypatch, code):
    real_open = guest.os.open

    def refuse(name, *args, **kwargs):
        if name == "zz-temporary" and kwargs.get("dir_fd") is not None:
            raise OSError(code, os.strerror(code))
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr(guest.os, "open", refuse)
    members, contents, _ = live_export(sim, monkeypatch, {})
    assert f"homes/{ROLE}/work/a/zz-temporary" not in members
    assert contents[f"homes/{ROLE}/work/a/0-first"] == b"x" * 20000


@pytest.mark.parametrize("code", [errno.EMFILE, errno.ENFILE], ids=errno.errorcode.get)
def test_export_fails_when_it_runs_out_of_descriptors(sim, monkeypatch, code):
    real_open = guest.os.open

    def exhausted(name, *args, **kwargs):
        if name == "run" and kwargs.get("dir_fd") is not None:
            raise OSError(code, os.strerror(code))
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr(guest.os, "open", exhausted)
    with pytest.raises(OSError) as raised:
        live_export(sim, monkeypatch, {})
    assert raised.value.errno == code


def test_export_stops_walking_a_tree_nested_too_deep(sim):
    import tarfile

    root = sim.tree / "srv"
    root.mkdir()
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for _ in range(600):  # deeper than the stack's recursion limit
            os.mkdir("d", dir_fd=fd)
            child = os.open("d", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
    finally:
        os.close(fd)
    (root / "top.md").write_text("kept")
    stream = io.BytesIO()
    guest.export({"operation": "export", "root": str(root), "homes": False}, stream)
    stream.seek(0)
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        names = [member.name for member in archive]
    assert "drive/top.md" in names
    assert max(name.count("/") + 1 for name in names) == guest.EXPORT_MAX_DEPTH + 1

@pytest.mark.parametrize("operation", ["sample", "storage", "stop"])
def test_controller_readonly_calls_skip_global_lock(
    sim, provisioned, monkeypatch, capsys, operation
):
    monkeypatch.setattr(guest.sys, "platform", "linux")
    monkeypatch.setattr(guest.os, "getuid", lambda: 0)
    monkeypatch.setattr(guest.os, "umask", lambda _: None)
    monkeypatch.setattr(guest.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setattr(guest.sys, "argv", ["controller"])
    request = {"operation": operation, "run_id": "run-1"}
    monkeypatch.setattr(guest.sys, "stdin", SimpleNamespace(
        buffer=io.BytesIO(json.dumps(request).encode()),
    ))
    monkeypatch.setattr(guest, "sample", lambda: {"sampled": True})
    monkeypatch.setattr(guest, "storage", lambda role_id=None: {"roles": {}})

    @contextlib.contextmanager
    def occupied():
        raise RuntimeError("global lock occupied")
        yield

    monkeypatch.setattr(guest, "lock", occupied)
    if operation == "stop":
        # It took the lock, so the lock's failure ends the controller, with no reply.
        with pytest.raises(RuntimeError, match="global lock occupied"):
            guest.main()
        assert capsys.readouterr().out == ""
    else:
        guest.main()
        assert json.loads(capsys.readouterr().out)["ok"]


@pytest.mark.parametrize("completion", ["supervisor", "stop"])
def test_simulated_pause_resume_never_prunes_or_clears_and_preserves_files(
    sim, provisioned, completion, monkeypatch,
):
    home = Path(provisioned["home"])
    files = {"scratch/repo/.git/HEAD": b"ref: refs/heads/main\n",
             "scratch/repo/src/main.c": b"int main() { return 0; }\n",
             "scratch/repo/build/main.o": b"\x00object\xff",
             ".local/share/docker/containers/stopped/config.json": b"container",
             ".local/share/docker/overlay2/image/diff/built": b"image",
             ".local/share/docker/buildkit/cache": b"cache"}
    guest.start({"role_id": ROLE, "run_id": "first", "argv": ["true"]})
    for name, contents in files.items():
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
    sim.commands.clear()
    if completion == "stop":
        guest.stop_run("first")
    else:
        guest.supervise("first")
    result = guest.status("first")
    assert not result["unresolved"] and "reclaim" not in result
    assert result["usage"] is None
    assert not any(argv[0] == "du" or any("/prune" in arg for arg in argv)
                   for argv in sim.commands)
    assert all((home / name).read_bytes() == contents for name, contents in files.items())
    guest.start({"role_id": ROLE, "run_id": "second", "argv": ["true"]})
    assert all((home / name).read_bytes() == contents for name, contents in files.items())
    assert not any(argv[0] == "du" or any("/prune" in arg for arg in argv)
                   for argv in sim.commands)


@pytest.mark.parametrize("state", ["running", "unresolved"])
def test_dispose_refuses_active_or_unresolved(sim, provisioned, monkeypatch, state):
    monkeypatch.setattr(guest, "runs", lambda: [{"role_id": ROLE, state: True}])
    sim.commands.clear()
    with pytest.raises(guest.Refused, match="Stop and resolve.*disposal"):
        guest.dispose_role(ROLE)
    assert sim.commands == []


@pytest.mark.parametrize("retired", [False, True])
def test_dispose_prunes_scoped_docker_and_recreates_scratch(sim, provisioned, monkeypatch, retired):
    if retired:
        guest.retire_role(ROLE)
    before = guest.database()
    scratch = Path(provisioned["home"]) / "scratch"
    (scratch / "discard").write_text("gone")
    firm_dir = Path(provisioned["home"]) / ".firm" / "claude-sessions"
    firm_dir.mkdir(parents=True)
    (firm_dir / "session.jsonl").write_text("transcript")
    original = sim.run
    calls = []

    def reply(argv, **options):
        if argv[0] == "/usr/bin/setpriv":
            calls.append((argv, options))
            if argv[-1].endswith("containers/json"):
                return SimpleNamespace(stdout="[]")
            return SimpleNamespace(stdout=json.dumps({"ContainersDeleted": ["container"],
                "ImagesDeleted": ["image"], "CachesDeleted": ["cache"],
                "VolumesDeleted": ["volume"], "SpaceReclaimed": 100}))
        return original(argv, **options)

    monkeypatch.setattr(sim, "run", reply)
    result = guest.dispatch({"operation": "dispose", "role_id": ROLE})
    assert result["disposed"] == ROLE
    expected_calls = [
        "http://localhost/containers/json",
        "http://localhost/containers/prune",
        'http://localhost/images/prune?filters={"dangling":["true"]}',
        "http://localhost/build/prune?all=false",
    ]
    assert [unquote(argv[-1]) for argv, _ in calls] == expected_calls
    for argv, options in calls:
        assert argv[:4] == [
            "/usr/bin/setpriv", f"--reuid={UID}", f"--regid={UID}", "--clear-groups"]
        assert f"/run/user/{UID}/docker.sock" in argv
        assert options["env"]["HOME"] == provisioned["home"]
    assert all(r["completed"] for r in result["reclaim"]["categories"].values())
    assert list(scratch.iterdir()) == [] and scratch.stat().st_mode & 0o777 == 0o700
    assert sim.owned[scratch.stat().st_ino] == (UID, UID)
    assert (Path(provisioned["home"]) / "work").exists()
    assert (Path(provisioned["home"]) / ".firm").exists()
    assert guest.database() == before


def test_purge_role_wipes_retired_home_and_all_docker_assets_with_independent_budgets(
    sim, provisioned, monkeypatch
):
    with pytest.raises(guest.Refused, match="Retire a role before purging"):
        guest.purge_role(ROLE)
    with pytest.raises(guest.Refused, match="Retire a role before purging"):
        guest.purge_role("unknown")

    guest.retire_role(ROLE)
    monkeypatch.setattr(guest, "runs", lambda: [{"role_id": ROLE, "running": True}])
    with pytest.raises(guest.Refused, match="Stop and resolve.*purging"):
        guest.purge_role(ROLE)
    monkeypatch.setattr(guest, "runs", lambda: [])

    home = Path(provisioned["home"])
    scratch = home / "scratch"
    (scratch / "discard").write_text("gone")
    (home / "work" / "note.txt").write_text("private")
    firm_dir = home / ".firm" / "claude-sessions"
    firm_dir.mkdir(parents=True)
    (firm_dir / "session.jsonl").write_text("transcript")
    before = guest.database()
    original = sim.run
    calls = []

    def reply(argv, **options):
        if argv[0] == "/usr/bin/setpriv":
            calls.append((argv, options))
            if argv[-1].endswith("containers/json"):
                return SimpleNamespace(stdout="[]")
            return SimpleNamespace(stdout=json.dumps({
                "ContainersDeleted": ["c"], "ImagesDeleted": ["i"],
                "CachesDeleted": ["b"], "VolumesDeleted": ["v"], "SpaceReclaimed": 100,
            }))
        return original(argv, **options)

    monkeypatch.setattr(sim, "run", reply)
    now = [100.0]
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])
    budgets = []
    real_scratch_worker = guest.scratch_worker

    def timed_worker(info, deadline, *, target="scratch", recreate=True):
        budgets.append((target, deadline - now[0]))
        report = real_scratch_worker(info, deadline, target=target, recreate=recreate)
        now[0] += guest.DISPOSE_SCRATCH_TIMEOUT
        return report

    monkeypatch.setattr(guest, "scratch_worker", timed_worker)
    result = guest.dispatch({"operation": "purge", "role_id": ROLE})
    assert result["purged"] == ROLE
    assert [unquote(argv[-1]) for argv, _ in calls] == [
        "http://localhost/containers/json",
        "http://localhost/containers/prune",
        'http://localhost/images/prune?filters={"dangling":["false"]}',
        "http://localhost/build/prune?all=true",
        'http://localhost/volumes/prune?filters={"all":["true"]}',
    ]
    assert budgets == [
        ("scratch", guest.DISPOSE_SCRATCH_TIMEOUT),
        ("work", guest.DISPOSE_SCRATCH_TIMEOUT),
        (".firm", guest.DISPOSE_SCRATCH_TIMEOUT),
    ]
    assert all(r["completed"] for r in result["reclaim"]["categories"].values())
    assert list(scratch.iterdir()) == [] and not (home / "work").exists()
    assert not (home / ".firm").exists()
    assert guest.database() == before


def test_dispose_without_account_does_not_provision_or_change_retirement(sim):
    guest.retire_role(ROLE)
    before = guest.database()
    sim.commands.clear()
    assert guest.dispose_role(ROLE) == {"disposed": ROLE, "reclaim": {"categories": {}}}
    assert guest.database() == before and sim.commands == []


def test_dispose_without_docker_still_clears_scratch(sim, provisioned):
    scratch = Path(provisioned["home"]) / "scratch"
    (scratch / "discard").write_text("gone")
    sim.replies[tuple(user_systemctl("start", "docker.service"))] = (7, "unavailable")
    sim.replies[("/usr/bin/setpriv",)] = (7, "unavailable")
    result = guest.dispose_role(ROLE)["reclaim"]["categories"]
    assert result["scratch"]["completed"] and list(scratch.iterdir()) == []
    assert all(r["skipped"] == {"docker_unavailable": 1, **({"stop_failed": 1}
               if n == "docker_containers" else {})} for n, r in result.items() if n != "scratch")


def test_settlement_preserves_scratch_symlink_and_disposal_replaces_it(sim, provisioned):
    home = Path(provisioned["home"])
    scratch, target = home / "scratch", home / "work"
    (target / "precious").write_bytes(b"keep")
    shutil.rmtree(scratch)
    scratch.symlink_to(target, target_is_directory=True)
    directory = journal("symlink", {"role_id": ROLE, "argv": ["true"]})
    guest.supervise("symlink")
    assert not json.loads((directory / "exit.json").read_text())["unresolved"]
    assert scratch.is_symlink() and (target / "precious").read_bytes() == b"keep"
    guest.dispose_role(ROLE)
    assert not scratch.is_symlink() and list(scratch.iterdir()) == []
    assert (target / "precious").read_bytes() == b"keep"


def test_storage_includes_retired_accounts_and_omits_roles_without_accounts(sim, provisioned):
    other = guest.provision("other")
    guest.retire_role("other")
    guest.retire_role("never-started")
    before = guest.database()
    result = guest.dispatch({"operation": "storage"})["roles"]
    assert set(result) == {ROLE, "other"}
    assert result[ROLE]["retired"] is False and result["other"]["retired"] is True
    assert set(guest.storage("other")["roles"]) == {"other"}
    assert guest.storage("never-started") == guest.storage("unknown") == {"roles": {}}
    assert guest.database() == before and Path(other["home"]).exists()


def test_service_start_shares_the_supplied_budget_between_commands(sim, provisioned, monkeypatch):
    now, timeouts = [0.0], []
    original = sim.run
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])

    def start(argv, **options):
        if "start" in argv:
            timeouts.append(options["timeout"])
            now[0] += 6 if len(timeouts) == 1 else options["timeout"]
        return original(argv, **options)

    monkeypatch.setattr(sim, "run", start)
    guest.start_services(provisioned, timeout=10)
    assert timeouts == [10, 4] and now[0] == 10


def test_storage_main_dispatch_takes_no_execution_locks(sim, provisioned, monkeypatch, capsys):
    monkeypatch.setattr(guest.sys, "platform", "linux")
    monkeypatch.setattr(guest.os, "getuid", lambda: 0)
    monkeypatch.setattr(guest.os, "umask", lambda _: None)
    monkeypatch.setattr(guest.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setattr(guest.sys, "argv", ["firm-controller.py"])
    monkeypatch.setattr(guest.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(
        json.dumps({"operation": "storage", "role_id": ROLE}).encode())))
    monkeypatch.setattr(guest, "lock", lambda: pytest.fail("storage took global lock"))
    monkeypatch.setattr(sim, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout="4096 x"))
    guest.main()
    reply = json.loads(capsys.readouterr().out)
    assert reply["ok"] and reply["result"]["roles"][ROLE]["scratch"]["completed"]


@pytest.mark.parametrize("kind", ["symlink", "file", "foreign", "normal"])
def test_launch_heals_only_substituted_scratch(sim, provisioned, kind, capsys):
    home = Path(provisioned["home"])
    scratch = home / "scratch"
    target = home / "work/precious"
    target.write_bytes(b"keep target")
    if kind in {"symlink", "file"}:
        shutil.rmtree(scratch)
        if kind == "symlink":
            scratch.symlink_to(target)
        else:
            scratch.write_bytes(b"substitution")
    else:
        (scratch / "precious").write_bytes(b"retained checkout")
        if kind == "foreign":
            sim.owned[scratch.stat().st_ino] = (UID + 1, UID + 1)
            sim.owned[(scratch / "precious").stat().st_ino] = (UID + 2, UID + 2)
            (scratch / "precious").chmod(0o640)
    original_inode = scratch.lstat().st_ino
    guest.start({"role_id": ROLE, "run_id": "healed", "argv": ["true"]})
    diagnostic = capsys.readouterr().err
    assert scratch.is_dir() and not scratch.is_symlink()
    assert scratch.stat().st_mode & 0o777 == 0o700
    assert sim.owned[scratch.stat().st_ino] == (UID, UID)
    assert target.read_bytes() == b"keep target"
    if kind in {"normal", "foreign"}:
        assert scratch.stat().st_ino == original_inode
        assert (scratch / "precious").read_bytes() == b"retained checkout"
        if kind == "normal":
            assert diagnostic == ""
        else:
            assert "reowned_directory" in diagnostic
            assert sim.owned[(scratch / "precious").stat().st_ino] == (UID + 2, UID + 2)
            assert (scratch / "precious").stat().st_mode & 0o777 == 0o640
    else:
        assert list(scratch.iterdir()) == [scratch / ".tmp"]
        assert "replaced_non_directory" in diagnostic


@pytest.mark.parametrize("operation", ["dispose", "settle"])
def test_a_docker_reply_nested_too_deeply_never_skips_the_slice_stop(
    sim, provisioned, monkeypatch, operation
):
    original = sim.run

    def run(argv, **options):
        if argv[0] == "/usr/bin/setpriv":
            return SimpleNamespace(stdout="[" * 100000 + "]" * 100000)
        return original(argv, **options)

    monkeypatch.setattr(sim, "run", run)
    reports = guest.reclaim_docker(provisioned, guest.time.monotonic() + 60)
    assert all(report["skipped"] == {"docker_error": 1, **({"stop_failed": 1}
               if name == "docker_containers" else {})} for name, report in reports.items())
    sim.commands.clear()
    if operation == "dispose":
        assert guest.dispose_role(ROLE)["disposed"] == ROLE
    else:
        reclaim = {}
        guest.settle(provisioned, reclaim=reclaim)  # a launch that asks for clean-up
        assert reclaim["categories"]["docker_containers"]["skipped"]["docker_error"] == 1
    assert ["systemctl", "stop", f"user-{UID}.slice"] in sim.commands


@pytest.mark.parametrize("code,reason", [(7, "docker_unavailable"), (22, "docker_error"),
                                         (1, "docker_error"), (28, "deadline")])
def test_docker_prune_distinguishes_connection_and_daemon_errors(sim, provisioned, code, reason):
    sim.replies[("/usr/bin/setpriv",)] = (code, "synthetic error")
    reports = guest.reclaim_docker(provisioned, guest.time.monotonic() + 60)
    assert len(reports) == 3
    assert all(report["skipped"] == {reason: 1, **({"stop_failed": 1}
               if name == "docker_containers" else {})} for name, report in reports.items())
    assert all(report["timed_out"] == (code == 28) for report in reports.values())


def test_disposal_stage_budgets_reserve_shutdown_and_scratch(sim, provisioned, monkeypatch):
    now, prune_timeouts, slice_timeouts, scratch_timeouts = [0.0], [], [], []
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])

    def services(info, *, timeout):
        assert timeout == 15
        now[0] += timeout

    def run(argv, **options):
        if argv[0] == "/usr/bin/setpriv":
            prune_timeouts.append(options["timeout"])
            now[0] += options["timeout"]
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        if argv == SETTLE[-1]:
            slice_timeouts.append(options["timeout"])
        now[0] += options["timeout"]
        return SimpleNamespace(returncode=0)

    def scratch(info, deadline):
        scratch_timeouts.append(deadline - now[0])
        now[0] = deadline
        return {**guest.reclaim_counts(), "completed": True}

    # Empty verification needs a little of the slice budget after systemctl returns.
    def run_with_margin(argv, **options):
        result = run(argv, **options)
        if argv == SETTLE[-1]:
            now[0] -= 0.1
        return result

    monkeypatch.setattr(guest, "start_services", services)
    monkeypatch.setattr(sim, "run", run_with_margin)
    monkeypatch.setattr(guest, "scratch_worker", scratch)
    guest.dispose_role(ROLE)
    assert prune_timeouts == [30]
    assert slice_timeouts == [18] and scratch_timeouts == [30]
    assert now[0] == pytest.approx(94.9)




@pytest.mark.parametrize("failure", [None, "docker_error", "scratch_deadline"])
def test_next_launch_cleanup_is_best_effort_and_published_retry_does_not_repeat(
    sim, provisioned, monkeypatch, capsys, failure,
):
    scratch = Path(provisioned["home"]) / "scratch"
    (scratch / "old").write_text("finished")
    if failure == "docker_error":
        sim.replies[("/usr/bin/setpriv",)] = (22, "HTTP error")
    elif failure == "scratch_deadline":
        monkeypatch.setattr(guest, "scratch_worker", lambda *a: guest.reclaim_skipped(
            "deadline", timed_out=True))
    request = {"role_id": ROLE, "run_id": "clean-start", "argv": ["true"], "clean_up": True}
    guest.start(request)
    record = json.loads((guest.run_path("clean-start") / "record.json").read_text())
    categories = record["cleanup"]["categories"]
    assert (scratch / "old").exists() is (failure == "scratch_deadline")
    assert categories["scratch"]["completed"] is (failure != "scratch_deadline")
    if failure == "docker_error":
        assert categories["docker_containers"]["skipped"] == {"docker_error": 1, "stop_failed": 1}
    assert ("Incomplete launch cleanup" in capsys.readouterr().err) is (failure is not None)
    # Work after publication survives a retry of exactly the same immutable request.
    (scratch / "new").write_text("keep")
    sim.commands.clear()
    guest.start(request)
    assert (scratch / "new").read_text() == "keep"
    assert not any("/prune" in arg for cmd in sim.commands for arg in cmd)
    with pytest.raises(guest.Refused, match="different request"):
        guest.start({**request, "clean_up": False})


@pytest.mark.parametrize("outcome", ["ok", "timeout", "error", "partial"])
def test_storage_du_arguments_and_unknown_results(sim, provisioned, monkeypatch, outcome):
    calls = []

    def du(argv, **options):
        calls.append((argv, options))
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        return SimpleNamespace(returncode=0 if outcome == "ok" else 1,
                               stdout="" if outcome == "error" else "8192\tpath\n")

    home = Path(provisioned["home"])
    (home / ".local/share/docker").mkdir(parents=True)
    (home / ".firm").mkdir(parents=True)
    monkeypatch.setattr(sim, "run", du)
    with guest.lock():  # storage reads do not take execution locks.
        result = guest.storage(ROLE)["roles"][ROLE]
    assert len(calls) == 4
    for argv, options in calls:
        # du measures the directory root opened without following links.
        (fd,) = options["pass_fds"]
        assert argv == ["du", "-s", "-x", "-B1", f"/proc/self/fd/{fd}/."]
        assert options["check"] is False and 0 < options["timeout"] <= 60
    for category in ("scratch", "docker", "work", "firm"):
        assert result[category]["bytes"] == (8192 if outcome in {"ok", "partial"} else None)
        assert result[category]["completed"] is (outcome == "ok")
        assert result[category]["timed_out"] is (outcome == "timeout")


@pytest.mark.parametrize("failure", [None, "list", "stop"])
def test_disposal_stops_running_containers_before_pruning_with_shared_budget(
    sim, provisioned, monkeypatch, failure,
):
    now, calls = [0.0], []
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])
    original = sim.run
    ids = ["a" * 64, "b" * 64]
    scratch = Path(provisioned["home"]) / "scratch"
    (scratch / "discard").write_text("finished")

    def run(argv, **options):
        if argv[0] != "/usr/bin/setpriv":
            return original(argv, **options)
        endpoint = unquote(argv[-1]).removeprefix("http://localhost/")
        method = argv[argv.index("--request") + 1]
        calls.append((method, endpoint, options["timeout"]))
        now[0] += 1
        if endpoint == "containers/json":
            if failure == "list":
                raise subprocess.CalledProcessError(22, argv)
            return SimpleNamespace(stdout=json.dumps([{"Id": cid} for cid in ids]))
        if "/stop?" in endpoint:
            if failure == "stop" and ids[0] in endpoint:
                raise subprocess.CalledProcessError(22, argv)
            return SimpleNamespace(stdout="")
        return SimpleNamespace(stdout=json.dumps({
            "ContainersDeleted": ids, "ImagesDeleted": [], "CachesDeleted": [],
            "SpaceReclaimed": 100,
        }))

    monkeypatch.setattr(sim, "run", run)
    categories = guest.dispose_role(ROLE)["reclaim"]["categories"]
    expected = [("GET", "containers/json")]
    if failure != "list":
        expected += [("POST", f"containers/{cid}/stop?t=2") for cid in ids]
    expected += [("POST", "containers/prune"),
                 ("POST", 'images/prune?filters={"dangling":["true"]}'),
                 ("POST", "build/prune?all=false")]
    assert [(method, endpoint) for method, endpoint, _ in calls] == expected
    assert [timeout for _, _, timeout in calls] == list(range(30, 30 - len(calls), -1))
    assert categories["docker_containers"]["skipped"] == (
        {"stop_failed": 1} if failure else {})
    assert categories["docker_containers"]["completed"] is (failure is None)
    assert categories["scratch"]["completed"] and list(scratch.iterdir()) == []


# ---- the root path boundary -------------------------------------------------------------


def test_launch_heals_a_drive_and_work_the_roles_own_units_replaced_during_disposal(
    sim, provisioned, monkeypatch, capsys
):
    home = Path(provisioned["home"])
    outside = sim.tree / "outside"
    outside.mkdir()
    (home / "work" / "notes").write_text("keep")
    services = guest.start_services

    def role_unit_runs(info, environment=None, *, timeout=None):
        # A role's own ExecStartPre runs as the account while disposal starts Docker.
        (home / "drive").rmdir()
        (home / "drive").symlink_to(outside)
        shutil.move(home / "work", sim.tree / "moved-work")
        (home / "work").write_text("not a directory")
        services(info, environment, timeout=timeout)

    monkeypatch.setattr(guest, "start_services", role_unit_runs)
    guest.start({"role_id": ROLE, "run_id": "run-1", "argv": ["true"], "clean_up": True})
    diagnostic = capsys.readouterr().err
    for name in ("drive", "work"):
        assert (home / name).is_dir() and not (home / name).is_symlink()
        assert sim.owned[(home / name).stat().st_ino] == (UID, UID)
        assert f"{name.capitalize()} repaired for {ROLE}: replaced_non_directory" in diagnostic
    assert list(outside.iterdir()) == []
    assert (sim.tree / "moved-work" / "notes").read_text() == "keep"


@pytest.mark.parametrize("obstacle", ["symlink", "foreign", "processes"])
def test_the_drive_is_mounted_only_on_the_accounts_own_directory(
    sim, provisioned, monkeypatch, obstacle
):
    drive = Path(provisioned["drive"])
    if obstacle == "symlink":
        drive.rmdir()
        drive.symlink_to(sim.tree / "etc")
    elif obstacle == "foreign":
        sim.owned[drive.stat().st_ino] = (0, 0)
    else:
        monkeypatch.setattr(guest, "slice_empty", lambda uid: False)
    with pytest.raises(guest.LaunchError, match="mount refused"):
        guest.mount_drive(provisioned, DRIVE)
    assert not any(argv[0] == "mount.cifs" for argv in sim.commands)


def test_mounts_are_read_from_the_kernels_list_not_from_the_path(sim, provisioned, tmp_path):
    drive = provisioned["drive"]
    spaced = str(tmp_path / "with space")
    (guest.PROC / "self/mountinfo").write_text(
        f"36 25 0:32 / {drive} rw - cifs //127.0.0.1/firm rw\n"
        f"37 25 0:33 / {spaced.replace(' ', chr(92) + '040')} rw - tmpfs tmpfs rw\n"
    )
    real = guest.Privileged()
    assert real.mounted(drive) and real.mounted(spaced)
    assert not real.mounted(provisioned["home"])
    # A drive replaced by a link is never handed to umount, which would resolve it as root.
    sim.mounts.add(drive)
    Path(drive).rmdir()
    Path(drive).symlink_to(sim.tree / "etc")
    with pytest.raises(guest.Unsettled, match="not a directory"):
        guest.unmount_drive(provisioned)
    assert not any(argv[0] == "umount" for argv in sim.commands)


def test_acting_as_the_account_restores_roots_supplementary_groups(monkeypatch):
    calls = []
    monkeypatch.setattr(guest.os, "getgroups", lambda: [0, 4])
    for name in ("setgroups", "setegid", "seteuid"):
        monkeypatch.setattr(guest.os, name, lambda value, name=name: calls.append((name, value)))
    with pytest.raises(RuntimeError), guest.Privileged().as_user({"uid": 2001, "gid": 2001}):
        raise RuntimeError("synthetic failure as the account")
    assert calls == [
        ("setgroups", [2001]), ("setegid", 2001), ("seteuid", 2001),
        ("seteuid", 0), ("setegid", 0), ("setgroups", [0, 4]),
    ]


def test_retirement_strips_the_run_proxy_from_the_roles_docker_settings(sim, monkeypatch):
    info = guest.provision(ROLE)
    other = guest.provision("r-e2")
    config = Path(info["home"]) / ".docker" / "config.json"
    config.parent.mkdir()
    config.write_text(json.dumps({
        "auths": {"registry.example": {}},
        "proxies": {"default": {"httpsProxy": "http://r-e1:token@192.168.5.2:1"},
                    "registry.example": {"httpsProxy": "http://other:1"}},
    }))
    guest.retire_role(ROLE)
    assert json.loads(config.read_text()) == {
        "auths": {"registry.example": {}},
        "proxies": {"registry.example": {"httpsProxy": "http://other:1"}},
    }
    guest.retire_role("r-e2")
    assert not (Path(other["home"]) / ".docker").exists()


def test_retirement_rewrites_docker_settings_nested_too_deeply_to_read(sim):
    info = guest.provision(ROLE)
    config = Path(info["home"]) / ".docker" / "config.json"
    config.parent.mkdir()
    config.write_text('{"a":' * 100000 + "{}" + "}" * 100000)
    guest.retire_role(ROLE)
    assert json.loads(config.read_text()) == {}
    assert guest.database()["roles"][ROLE]["retired"] is True


def test_a_fifo_in_place_of_the_docker_settings_never_blocks_and_counts_as_none(sim):
    info = guest.provision(ROLE)
    config = Path(info["home"]) / ".docker" / "config.json"
    config.parent.mkdir()
    os.mkfifo(config, 0o600)
    seen = []
    guest.update_role_json(info, (".docker",), "config.json", seen.append, create=False)
    assert seen == [] and stat.S_ISFIFO(config.lstat().st_mode)
    guest.update_role_json(
        info, (".docker",), "config.json", lambda value: value.update(written=True)
    )
    assert stat.S_ISREG(config.lstat().st_mode)
    assert json.loads(config.read_text()) == {"written": True}


def test_stateless_services_hide_other_accounts_processes(sim):
    info = guest.provision("s-slot-0", stateless=True)
    command = guest.stateless_command(info, {"run_id": "r1", "argv": ["true"]}, {}, info["home"])
    assert "--property=ProtectProc=invisible" in command
    # ProcSubset=pid would hide /proc/meminfo and /proc/cpuinfo from Python and V8.
    assert not any("ProcSubset" in argument for argument in command)


def test_prepare_role_tmpdir_replaces_symlink_and_reowns_subuid_dir(sim, provisioned):
    home = Path(provisioned["home"])
    target = home / "work" / "precious"
    target.write_text("keep")
    tmpdir = home / "scratch" / ".tmp"
    sim.owned[tmpdir.stat().st_ino] = (UID + 2, UID + 2)
    guest.prepare_role_tmpdir(provisioned)
    assert sim.owned[tmpdir.stat().st_ino] == (provisioned["uid"], provisioned["gid"])
    tmpdir.rmdir()
    tmpdir.symlink_to(target)
    guest.prepare_role_tmpdir(provisioned)
    assert tmpdir.is_dir() and not tmpdir.is_symlink()
    assert sim.owned[tmpdir.stat().st_ino] == (provisioned["uid"], provisioned["gid"])
    assert tmpdir.stat().st_mode & 0o777 == 0o700
    assert target.read_text() == "keep"


def test_storage_never_measures_through_a_substituted_directory(sim, provisioned, monkeypatch):
    home = Path(provisioned["home"])
    scratch = home / "scratch"
    shutil.rmtree(scratch)
    scratch.symlink_to(sim.tree / "etc")
    shutil.rmtree(home / "work")
    calls = []
    monkeypatch.setattr(sim, "run", lambda argv, **options: calls.append(argv))
    result = guest.storage(ROLE)["roles"][ROLE]
    assert result["scratch"] == guest.storage_unknown("du_error")
    assert result["work"] == {"bytes": 0, "completed": True, "timed_out": False, "skipped": {}}
    assert result["firm"] == {"bytes": 0, "completed": True, "timed_out": False, "skipped": {}}
    assert calls == []  # Neither the link nor missing directories reached du.


def sessions(*entries):
    return json.dumps({"sessions": {
        str(index): {"session_id": str(index), "username": name,
                     "server_id": {"pid": str(pid), "task_id": "0"}}
        for index, (name, pid) in enumerate(entries)
    }})


@pytest.mark.parametrize("survives", [None, "TERM", "KILL"])
def test_retirement_ends_the_accounts_smb_sessions_and_proves_it(sim, monkeypatch, survives):
    root = str(sim.tree / "srv")
    sim.accounts["firmfile-gone"] = SimpleNamespace(pw_name="firmfile-gone", pw_uid=50001)
    clock = [0.0]
    monkeypatch.setattr(guest.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        guest.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    signals = []
    original = sim.run

    def run(argv, **options):
        if argv[0] == "kill":
            signals.append(argv[2])
        if argv[0] == "smbstatus":
            ended = "KILL" in signals or ("TERM" in signals and survives is None)
            alive = [] if ended and survives != "KILL" else [("firmfile-gone", 701)]
            return subprocess.CompletedProcess(argv, 0, sessions(*alive, ("firmfile-kept", 702)))
        return original(argv, **options)

    monkeypatch.setattr(sim, "run", run)
    step = {"action": "retire", "account": "firmfile-gone", "group": "firmfiles"}
    if survives == "KILL":
        with pytest.raises(guest.Refused, match="survived retirement"):
            guest.files({"root": root, "steps": [step]})
    else:
        guest.files({"root": root, "steps": [step]})
    assert signals == {None: ["TERM"], "TERM": ["TERM", "KILL"], "KILL": ["TERM", "KILL"]}[survives]
    assert ["kill", "-s", "TERM", "701"] in sim.commands
    assert not any(argv[:1] == ["kill"] and argv[-1] == "702" for argv in sim.commands)
    assert (["setfacl", "-R", "-x", "u:firmfile-gone,d:u:firmfile-gone"] in
            [argv[:4] for argv in sim.commands]) is (survives != "KILL")


def test_retirement_fails_closed_when_smbstatus_cannot_answer(sim):
    sim.accounts["firmfile-gone"] = SimpleNamespace(pw_name="firmfile-gone", pw_uid=50001)
    sim.replies[("smbstatus",)] = (1, "")
    with pytest.raises(RuntimeError, match="smbstatus"):
        guest.files({"root": str(sim.tree / "srv"), "steps": [
            {"action": "retire", "account": "firmfile-gone", "group": "firmfiles"}]})


def test_setup_binds_shared_onto_itself_once(sim):
    root = sim.tree / "srv"
    step = {"action": "setup", "group": "firmfiles", "owner": "firmowner",
            "owner_password": "pw", "smb_conf": "[global]\n"}
    (first,) = guest.files({"root": str(root), "steps": [step]})
    shared = str(root / "shared")
    # A rename between areas then fails with EXDEV, so SMB clients copy and the copy
    # takes the destination's default ACLs.
    assert ["mount", "--bind", shared, shared] in first["commands"]
    assert first["commands"].index(["mount", "--bind", shared, shared]) < first["commands"].index(
        ["systemctl", "enable", "--now", "smbd"])
    (again,) = guest.files({"root": str(root), "steps": [step]})
    assert not any(argv[0] == "mount" for argv in again["commands"])


@pytest.mark.parametrize("relative", ["../escape", "org/a/../../escape", "/etc", "org//a", ""])
def test_provision_and_archive_refuse_paths_outside_the_tree(sim, relative):
    root = sim.tree / "srv"
    (root / "org").mkdir(parents=True)
    for step in ({"action": "provision", "directories": [relative]},
                 {"action": "archive", "source": relative, "destination": "org/.retired/x"},
                 {"action": "archive", "source": "org/a", "destination": relative}):
        with pytest.raises(ValueError, match="relative path"):
            guest.file_step(str(root), step)
    assert not (sim.tree / "escape").exists()


def test_provision_never_follows_a_linked_directory(sim):
    root = sim.tree / "srv"
    (root / "org").mkdir(parents=True)
    outside = sim.tree / "outside"
    outside.mkdir()
    (root / "org" / "founder").symlink_to(outside)
    with pytest.raises(OSError):
        guest.file_step(str(root), {"action": "provision", "directories": ["org/founder/work"]})
    assert list(outside.iterdir()) == []
    guest.file_step(str(root), {"action": "provision", "directories": ["org/eng/work"]})
    assert (root / "org/eng/work").is_dir()


def test_profiles_are_checked_before_they_are_read(sim):
    root = sim.tree / "srv"
    for name in ("plain", "fifo", "hardlink", "linked-file"):
        (root / "org" / name / "work").mkdir(parents=True)
    (root / "org/plain/work/profile.md").write_text("# Plain")
    os.mkfifo(root / "org/fifo/work/profile.md")  # Reading it would block the controller.
    secret = sim.tree / "secret"
    secret.write_text("private")
    (root / "org/hardlink/work/profile.md").hardlink_to(secret)
    (root / "org/linked-file/work/profile.md").symlink_to(secret)
    (root / "org/linked-dir").mkdir()
    (root / "org/linked-dir/work").symlink_to(root / "org/plain/work")
    paths = {name: f"org/{name}/work" for name in (
        "plain", "fifo", "hardlink", "linked-file", "linked-dir", "absent")}
    reply = guest.file_step(str(root), {"action": "profiles", "paths": paths, "limit": 100})
    assert reply["plain"]["status"] == "available" and reply["plain"]["text"] == "# Plain"
    assert {name: reply[name]["status"] for name in paths if name != "plain"} == {
        "fifo": "unreadable", "hardlink": "unreadable", "linked-file": "unreadable",
        "linked-dir": "unreadable", "absent": "missing",
    }
    with pytest.raises(ValueError, match="relative path"):
        guest.file_step(str(root), {"action": "profiles", "paths": {"x": "../org"}, "limit": 1})
