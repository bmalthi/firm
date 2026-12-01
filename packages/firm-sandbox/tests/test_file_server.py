"""File server contracts against a local tree; the guest's file steps run in simulation."""

import json
import os
import socket
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from firm_sandbox import Config, Organization, RequestRefused, SandboxUnavailable
from firm_sandbox import linux_vm_guest as guest
from firm_sandbox.errors import INVALID_PATH
from firm_sandbox.file_server import (
    OWNER,
    PORT_RANGE,
    SHARE,
    SMB_CONF,
    WORK_FILE_LIMIT,
    FileServer,
    _free_port,
)
from firm_sandbox.guest_control import GuestRefused
from firm_sandbox.locking import lifecycle_locked, locked
from tools.test_support.linux_stand_in import local_runner


class Forward:
    def __init__(self, port, log, open_ports):
        self.port, self.log, self.open_ports = port, log, open_ports

    def start(self):
        self.log.append(("start", self.port))
        self.open_ports.add(self.port)

    def close(self):
        self.log.append(("close", self.port))
        self.open_ports.discard(self.port)

    def require_ready(self):
        self.log.append(("ready", self.port))
        if self.port not in self.open_ports:
            raise SandboxUnavailable("files-owner connection is unavailable; reconnect before use")


@pytest.fixture
def server(tmp_path):
    (tmp_path / "firm").mkdir()
    config = Config(tmp_path / "firm", firm_id="demo", mac_image="/private/base")
    tree = tmp_path / "tree"
    tree.mkdir()
    runner = local_runner(tree)
    log = []
    open_ports = set()

    def recording(request):
        replies = runner(request)
        for step, reply in zip(request["steps"], replies, strict=True):
            log.append((step["action"], reply["commands"]))
        return replies

    server = FileServer(
        config, recording, forwards=lambda port: [Forward(port, log, open_ports)]
    )
    server.tree, server.log, server.open_ports = tree, log, open_ports
    return server


@pytest.mark.parametrize(
    ("step", "kind", "said"),
    [
        (lambda root, item: {"name": 5}, SandboxUnavailable, "files result is not one"),
        (lambda root, item: {}["name"], SandboxUnavailable, "connection failed: Traceback"),
        (lambda root, item: (_ for _ in ()).throw(guest.Refused("the name is taken")),
         GuestRefused, "the name is taken"),
        (lambda root, item: (_ for _ in ()).throw(guest.Refused("no", code="other")),
         SandboxUnavailable, "a code it does not define"),
    ],
    ids=["another-shape", "controller-fault", "refusal", "undefined-code"],
)
def test_the_local_runner_reads_the_guests_answer_as_a_linux_vm_does(
    tmp_path, monkeypatch, step, kind, said
):
    """A file step's reply goes the channel's way: decoded by ``control_request`` and
    checked against the ``files`` shape, so the file server meets what a guest sends."""
    runner = local_runner(tmp_path / "tree")
    monkeypatch.setattr(guest, "file_step", step)
    with pytest.raises(kind, match=said) as raised:
        runner({"root": "/srv/firm", "steps": [{"action": "write"}]})
    assert type(raised.value) is kind


def provision(server, role_id):
    server.provision(role_id, Organization(role_id))
    return server.credentials(role_id)


def test_smb_conf_binds_loopback_and_keeps_clients_from_changing_permissions():
    assert "interfaces = 127.0.0.1" in SMB_CONF and "bind interfaces only = yes" in SMB_CONF
    assert f"admin users = {OWNER}" in SMB_CONF
    assert "inherit owner = yes" in SMB_CONF and "nt acl support = no" in SMB_CONF
    assert "map readonly = no" in SMB_CONF and "unix extensions" not in SMB_CONF
    assert f"[{SHARE}]\n  path = /srv/firm" in SMB_CONF


def test_start_configures_samba_owner_and_forwards_a_stable_port(server):
    access = server.start()
    port = json.loads(server.record.read_text())["port"]
    # A host name per firm: macOS refuses a second firm's drive under the same name.
    assert access["url"] == f"smb://{OWNER}@firm-{port}.localhost:{port}/{SHARE}"
    assert access["password"] and access["path"] == "/srv/firm"
    setup = dict(server.log)["setup"]
    assert ["groupadd", "-f", "firmfiles"] in setup
    assert ["smbpasswd", "-s", "-a", OWNER] in setup
    assert ["systemctl", "enable", "--now", "smbd"] in setup
    assert not any("password" in " ".join(argv) for argv in setup)
    assert ("start", port) in server.log
    assert (server.tree / "org").is_dir() and (server.tree / "shared").is_dir()
    assert server.record.stat().st_mode & 0o777 == 0o600
    server.log.clear()
    assert server.start()["url"] == access["url"]
    assert dict(server.log)["setup"] and ("start", port) in server.log
    server.require_ready()
    assert ("ready", port) in server.log
    server.stop()
    assert ("close", port) in server.log
    with pytest.raises(RuntimeError, match="unavailable"):
        server.require_ready()


def test_roles_get_logins_with_passwords_that_never_reach_argv(server):
    server.start()
    with pytest.raises(RuntimeError, match="no file server login"):
        server.credentials("r-one")
    first = provision(server, "r-one")
    assert first.user.startswith("firmfile-") and len(first.password) >= 24
    assert server.credentials("r-one") == first
    assert provision(server, "r-one") == first  # the same credential converges
    commands = [argv for action, argv in server.log if action == "account"]
    assert all(first.password not in " ".join(step) for step in commands[0])
    assert ["smbpasswd", "-s", "-a", first.user] in commands[0]
    useradd = next(argv for argv in commands[0] if argv[0] == "useradd")
    assert "-G" in useradd and "firmfiles" in useradd and "-u" in useradd
    other = provision(server, "r-two")
    assert other.user != first.user and other.password != first.password


def test_retirement_revokes_the_login_and_refuses_reuse(server):
    server.start()
    creds = provision(server, "r-one")
    server.retire_role("r-one")
    retire = dict((a, c) for a, c in server.log if a == "retire")["retire"]
    assert ["smbpasswd", "-x", creds.user] in retire
    assert ["gpasswd", "-d", creds.user, "firmfiles"] in retire
    assert any(
        argv[:4] == ["setfacl", "-R", "-x", f"u:{creds.user},d:u:{creds.user}"] for argv in retire
    )
    with pytest.raises(RuntimeError, match="retired"):
        provision(server, "r-one")
    with pytest.raises(RuntimeError, match="no file server login"):
        server.credentials("r-one")
    assert creds.password not in server.record.read_text()
    server.retire_role("r-never")  # a role that never had an account is tombstoned too
    with pytest.raises(RuntimeError, match="retired"):
        provision(server, "r-never")


def test_retirement_leaves_its_work_writable_to_ancestors(server):
    server.start()
    server.provision("r-eng", Organization("founder/eng"))
    server.provision("r-api", Organization("founder/eng/api"))
    server.provision("r-web", Organization("founder/eng/web"))
    eng, api, web = (server.credentials(role).user for role in ("r-eng", "r-api", "r-web"))
    server.log.clear()
    server.retire_role("r-api")
    steps = dict(server.log)
    (strip,) = [argv for argv in steps["retire"] if argv[0] == "setfacl"]
    assert strip[:4] == ["setfacl", "-R", "-x", f"u:{api},d:u:{api}"]
    # Every entry that let anyone write the vacated work goes before the vacated grants.
    assert steps["grants"][0] == ["setfacl", "-R", "-b", "/srv/firm/org/founder/eng/api/work"]
    assert [path.rsplit("/", 1)[1] for path in strip[4:]] == ["org", "shared"]
    ancestor_write = [
        "setfacl",
        "-R",
        "-m",
        f"u:{eng}:rwx,d:u:{eng}:rwx",
        "/srv/firm/org/founder/eng/api/work",
    ]
    assert ancestor_write in steps["grants"]
    assert not any(web in argv[-2] or api in argv[-2] for argv in steps["grants"])
    server.log.clear()
    server.start()
    grants = dict(server.log)["grants"]
    assert ancestor_write in grants
    assert not any(api in " ".join(argv) for argv in grants)


def test_provision_creates_the_trees_and_grants_in_one_round_trip(server):
    server.start()
    assert server.database_identity() is None
    server.bind_identity("a" * 64)
    assert server.database_identity() == "a" * 64
    with pytest.raises(RequestRefused, match="different runtime"):
        server.bind_identity("b" * 64)
    assert server.database_identity() == "a" * 64
    server.log.clear()
    assert server.provision("r-founder", Organization("founder")) == "org/founder/work"
    assert [action for action, _ in server.log] == ["provision", "account", "grants"]
    assert server.provision("r-api", Organization("founder/api")) == "org/founder/api/work"
    for relative in ("org/founder/work", "org/founder/api/work", "shared"):
        assert (server.tree / relative).is_dir()
    assert not (server.tree / "teams").exists()
    grants = [argv for action, argv in server.log if action == "grants"][-1]
    api = server.credentials("r-api").user
    founder = server.credentials("r-founder").user
    assert [
        "setfacl",
        "-R",
        "-m",
        f"u:{founder}:rwx,d:u:{founder}:rwx",
        "/srv/firm/org/founder/api/work",
    ] in grants
    assert [
        "setfacl",
        "-R",
        "-m",
        f"u:{api}:rx,d:u:{api}:rx",
        "/srv/firm/org/founder/work",
    ] in grants
    assert server.role_at("founder/api") == "r-api"
    assert server._members(server._load()) == {"founder": founder, "founder/api": api}
    with pytest.raises(RequestRefused, match="another role"):
        server.provision("r-other", Organization("founder/api"))
    with pytest.raises(RequestRefused, match="change organization identity"):
        server.provision("r-api", Organization("founder/web"))
    server.retire_role("r-founder")
    assert server._members(server._load()) == {"founder/api": api}


def test_replacement_archives_the_subtree_for_the_reporting_line_only(server):
    server.start()
    server.provision("r-founder", Organization("founder"))
    server.provision("r-eng", Organization("founder/eng"))
    server.provision("r-api", Organization("founder/eng/api"))
    server.provision("r-ops", Organization("founder/ops"))
    founder, ops = server.credentials("r-founder").user, server.credentials("r-ops").user
    (server.tree / "org/founder/eng/work/notes.md").write_text("old")
    server.retire_role("r-api")
    server.retire_role("r-eng")
    with pytest.raises(RequestRefused, match="another role"):
        server.provision("r-eng2", Organization("founder/eng"))
    server.log.clear()
    assert server.provision("r-eng2", Organization("founder/eng"), replace_role_id="r-eng") == (
        "org/founder/eng/work"
    )
    eng2 = server.credentials("r-eng2").user
    assert [action for action, _ in server.log] == [
        "archive",
        "provision",
        "grants",
        "provision",
        "account",
        "grants",
    ]
    archive, hire = server.log[2][1], server.log[5][1]
    assert archive[0] == ["setfacl", "-R", "-b", "/srv/firm/org/.retired/r-eng"]
    for work, eng2_rights in (
        ("org/.retired/r-eng/work", "rx"),
        ("org/.retired/r-eng/api/work", "rwx"),
    ):
        assert [
            "setfacl",
            "-R",
            "-m",
            f"u:{founder}:rwx,d:u:{founder}:rwx",
            f"/srv/firm/{work}",
        ] in archive
        assert [
            "setfacl",
            "-R",
            "-m",
            f"u:{eng2}:{eng2_rights},d:u:{eng2}:{eng2_rights}",
            f"/srv/firm/{work}",
        ] in hire
    assert ["setfacl", "-m", f"u:{founder}:x", "/srv/firm/org/.retired"] in archive
    assert not any(ops in " ".join(argv) for argv in archive + hire)
    assert server.workspace_path("r-eng") == "org/.retired/r-eng/work"
    assert server.workspace_path("r-api") == "org/.retired/r-eng/api/work"
    assert (server.tree / "org/.retired/r-eng/work/notes.md").read_text() == "old"
    assert not (server.tree / "org/founder/eng/work/notes.md").exists()
    assert server.role_at("founder/eng") == "r-eng2"
    assert server.role_at("founder/eng/api") is None
    ledger = json.loads(server.record.read_text())
    assert ledger["pending_archive"] is None and ledger["roles"]["r-api"]["archived"]
    server.log.clear()
    server.start()
    grants = dict(server.log)["grants"]
    archived = [argv for argv in grants if ".retired" in argv[-1]]
    assert archived and all(founder in argv[-2] or eng2 in argv[-2] for argv in archived)
    assert all(
        argv[-2].endswith(":x")
        or (argv[-2].startswith(f"u:{founder}:") and argv[-2].endswith("rwx"))
        or (
            argv[-2].startswith(f"u:{eng2}:")
            and argv[-1].endswith("/r-eng/work")
            and argv[-2].endswith("rx")
        )
        or (
            argv[-2].startswith(f"u:{eng2}:")
            and argv[-1].endswith("/api/work")
            and argv[-2].endswith("rwx")
        )
        for argv in archived
    )
    accounts = json.loads(server.record.read_text())["accounts"]
    for role in ("r-eng", "r-api"):
        assert not any(accounts[role]["account"] in " ".join(argv) for argv in grants)


def test_start_replays_directories_and_accounts_lost_before_the_guest(server):
    server.start()
    server.provision("r-one", Organization("one"))
    import shutil

    shutil.rmtree(server.tree / "org/one")
    server.log.clear()
    server.start()
    actions = [action for action, detail in server.log if isinstance(detail, list)]
    assert actions == ["setup", "provision", "account", "grants"]
    grants = dict(server.log)["grants"]
    assert grants[:3] == [
        ["setfacl", "-R", "-b", "/srv/firm/org"],
        ["setfacl", "-R", "-b", "/srv/firm/shared"],
        ["setfacl", "-m", "g:firmfiles:x", "/srv/firm"],
    ]
    assert (server.tree / "org/one/work").is_dir()
    account = dict(server.log)["account"]
    assert ["smbpasswd", "-s", "-a", server.credentials("r-one").user] in account


def test_ready_workspace_requires_successful_guest_replay_and_live_instance(server, monkeypatch):
    identity = "a" * 64
    grant = Organization("one")
    server.start()
    server.bind_identity(identity)
    server.provision("r-one", grant)

    def ready(files=server):
        return files.ready_workspace("r-one", grant, database_identity=identity)

    assert ready() == "org/one/work"
    fresh = FileServer(server.config, server.run)
    assert ready(fresh) is None
    original = server.run

    def failed(request):
        raise RuntimeError("guest unavailable")

    monkeypatch.setattr(server, "run", failed)
    with pytest.raises(RuntimeError, match="guest unavailable"):
        server.provision("r-one", grant)
    assert ready() is None
    monkeypatch.setattr(server, "run", original)
    server.provision("r-one", grant)
    assert ready() == "org/one/work"
    monkeypatch.setattr(server, "run", failed)
    with pytest.raises(RuntimeError, match="guest unavailable"):
        server.start()
    assert ready() is None
    monkeypatch.setattr(server, "run", original)
    server.start()
    assert ready() == "org/one/work"
    server.stop()
    assert ready() is None
    server.start()
    assert ready() == "org/one/work"
    server.discard()
    assert ready() is None


@pytest.mark.parametrize("invalid", [
    "identity", "address_owner", "address", "archived", "retired", "account",
    "password", "uid", "port", "pending_archive",
])
def test_ready_workspace_revalidates_current_ledger(server, invalid):
    server.start()
    server.bind_identity("a" * 64)
    server.provision("r-one", Organization("one"))
    ledger = server._load()
    if invalid == "identity":
        ledger["database_identity"] = "b" * 64
    elif invalid == "address_owner":
        ledger["addresses"]["one"] = "r-other"
    elif invalid in {"address", "archived"}:
        ledger["roles"]["r-one"][invalid] = "other" if invalid == "address" else True
    elif invalid in {"retired", "account", "password", "uid"}:
        ledger["accounts"]["r-one"][invalid] = True if invalid == "retired" else None
    elif invalid == "port":
        ledger["port"] = None
    else:
        ledger["pending_archive"] = {"role": "r-old", "replacement": "r-new"}
    server._save(ledger)
    assert server.ready_workspace("r-one", Organization("one"), database_identity="a" * 64) is None


@pytest.mark.parametrize("operation", ["provision", "retire", "replace"])
def test_failed_guest_grants_require_replay_for_all_roles(server, monkeypatch, operation):
    server.start()
    server.bind_identity("a" * 64)
    server.provision("r-one", Organization("one"))
    server.provision("r-child", Organization("one/child"))
    server.provision("r-other", Organization("other"))

    def failed(request):
        raise RuntimeError("partial guest grants")

    monkeypatch.setattr(server, "run", failed)
    with pytest.raises(RuntimeError, match="partial guest grants"):
        if operation == "retire":
            server.retire_role("r-one")
        elif operation == "replace":
            server.provision("r-new", Organization("one"), replace_role_id="r-one")
        else:
            server.provision("r-one", Organization("one"))
    for role, address in [("r-one", "one"), ("r-child", "one/child"), ("r-other", "other")]:
        assert server.ready_workspace(
            role, Organization(address), database_identity="a" * 64
        ) is None


def test_content_read_failure_preserves_workspace_readiness(server, monkeypatch):
    server.start()
    server.bind_identity("a" * 64)
    server.provision("r-one", Organization("one"))

    def failed(request):
        raise RuntimeError("read unavailable")

    monkeypatch.setattr(server, "run", failed)
    with pytest.raises(RuntimeError, match="read unavailable"):
        server.browse_list("org/one/work")
    assert server.ready_workspace(
        "r-one", Organization("one"), database_identity="a" * 64
    ) == "org/one/work"


def test_queued_repair_invalidates_success_from_preceding_provision(server, monkeypatch):
    server.start()
    server.bind_identity("a" * 64)
    server.provision("r-one", Organization("one"))
    entered, queued, release = (threading.Event() for _ in range(3))
    original_lock, original_run = server._lock, server.run
    calls = 0
    observed = []
    errors = []

    @contextmanager
    def lock():
        if entered.is_set():
            queued.set()
        with original_lock():
            yield

    def delayed(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            assert release.wait(3)
        else:
            observed.append(server.ready_workspace(
                "r-one", Organization("one"), database_identity="a" * 64
            ))
        return original_run(request)

    def repair():
        try:
            server.provision("r-one", Organization("one"))
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(server, "_lock", lock)
    monkeypatch.setattr(server, "run", delayed)
    first, second = (threading.Thread(target=repair) for _ in range(2))
    first.start()
    try:
        assert entered.wait(2)
        second.start()
        assert queued.wait(2)
    finally:
        release.set()
        first.join(timeout=2)
        if second.ident is not None:
            second.join(timeout=2)
        assert not first.is_alive() and not second.is_alive()
    assert not errors
    assert observed == [None]


def test_owner_access_needs_a_started_server(server):
    with pytest.raises(RuntimeError, match="not started"):
        server.owner_access()


def test_interrupted_archive_finishes_on_the_next_provision(server):
    server.start()
    server.provision("r-eng", Organization("founder/eng"))
    server.retire_role("r-eng")
    ledger = json.loads(server.record.read_text())
    ledger["pending_archive"] = {
        "role": "r-eng",
        "replacement": "r-eng2",
        "source": "org/founder/eng",
    }
    server._save(ledger)
    with pytest.raises(RequestRefused, match="must finish"):
        server.provision("r-other", Organization("founder/web"))
    server.provision("r-eng2", Organization("founder/eng"), replace_role_id="r-eng")
    assert (server.tree / "org/.retired/r-eng/work").is_dir()
    assert server.role_at("founder/eng") == "r-eng2"


def test_profiles_are_read_in_one_call_and_bounded(server):
    server.start()
    assert server.profiles() == {}
    server.provision("r-one", Organization("one"))
    server.provision("r-two", Organization("two"))
    (server.tree / "org/one/work/profile.md").write_text("hello")
    (server.tree / "org/two/work/profile.md").symlink_to(server.record)
    result = server.profiles()
    assert result["r-one"]["status"] == "available" and result["r-one"]["text"] == "hello"
    assert len(result["r-one"]["sha256"]) == 64
    assert result["r-two"] == {"status": "unreadable"}
    (server.tree / "org/two/work/profile.md").unlink()
    assert server.profiles()["r-two"] == {"status": "missing"}
    assert [action for action, _ in server.log].count("profiles") == 2


def test_work_files_are_created_in_the_workspace_without_replacing_or_following_links(server):
    server.start()
    server.provision("r-one", Organization("one"))
    first = server.write_work_file("r-one", "captures", "20260916T142305Z-app.png", b"one")
    assert first == "org/one/work/captures/20260916T142305Z-app.png"
    again = server.write_work_file("r-one", "captures", "20260916T142305Z-app.png", b"two")
    assert again == "org/one/work/captures/20260916T142305Z-app-2.png"
    assert (server.tree / first).read_bytes() == b"one"
    assert (server.tree / again).read_bytes() == b"two"
    # A link in the role-writable tree is never followed as root: the guest refuses it.
    elsewhere = server.tree / "elsewhere"
    elsewhere.mkdir()
    (server.tree / "org/one/work/links").symlink_to(elsewhere)
    with pytest.raises(RequestRefused, match="Not a directory"):
        server.write_work_file("r-one", "links", "a.png", b"x")
    assert list(elsewhere.iterdir()) == []
    # The directory is checked on the host; the name only by the guest, which refuses it.
    with pytest.raises(ValueError):
        server.write_work_file("r-one", "../x", "a.png", b"x")
    for name in ("../a.png", "a"):
        with pytest.raises(RequestRefused, match="Invalid file server write"):
            server.write_work_file("r-one", "captures", name, b"x")
    # The contents are what a role made: too much is refused, not a bug.
    with pytest.raises(RequestRefused, match="size limit"):
        server.write_work_file("r-one", "captures", "a.png", b"x" * (WORK_FILE_LIMIT + 1))
    with pytest.raises(RuntimeError, match="no current workspace"):
        server.write_work_file("r-two", "captures", "a.png", b"x")


def test_a_file_step_that_fails_in_the_controller_is_no_refusal(server, monkeypatch):
    """What the shared trees hold refuses a step; the controller's own fault (a bug, a
    command of root's that failed) ends its process, which reaches the server as the
    guest not answering, never as a refusal it would carry on from."""
    import subprocess

    from firm_sandbox import linux_vm_guest as guest

    server.start()
    server.provision("r-one", Organization("one"))
    for fault in (KeyError("a key a bug reads"), subprocess.CalledProcessError(1, ["setfacl"])):
        def failing(root, item, fault=fault):
            raise fault

        monkeypatch.setattr(guest, "file_step", failing)
        with pytest.raises(SandboxUnavailable) as raised:
            server.write_work_file("r-one", "captures", "a.png", b"x")
        assert not isinstance(raised.value, RequestRefused)
        # Its traceback on the controller's stderr is all the channel has of it.
        assert type(fault).__name__ in str(raised.value)


def test_the_largest_work_file_fits_one_guest_request():
    import base64
    import json

    from firm_sandbox.guest_control import MAX_FILE

    request = {
        "operation": "files",
        "root": "/srv/firm",
        "steps": [
            {
                "action": "write",
                "directory": "org/" + "/".join(["a" * 64] * 16) + "/work/captures",
                "name": "n" * 120 + ".png",
                "data": base64.b64encode(b"x" * WORK_FILE_LIMIT).decode(),
            }
        ],
    }
    assert len(json.dumps(request).encode()) <= 2 * MAX_FILE


def test_discard_forgets_everything_with_the_guest_disk(server):
    server.start()
    provision(server, "r-one")
    server.discard()
    assert not server.record.exists()
    with pytest.raises(RuntimeError, match="Start the file server"):
        provision(server, "r-one")


def test_credentials_are_a_start_request_secret_shape(server):
    server.start()
    request = provision(server, "r-one").request()
    assert set(request) == {"user", "password", "port", "share"}
    assert isinstance(request["port"], int) and request["share"] == SHARE


def test_runner_failures_surface_as_errors(tmp_path):
    (tmp_path / "firm").mkdir()
    config = Config(tmp_path / "firm", firm_id="demo", mac_image="/private/base")

    def broken(request):
        raise RuntimeError("Samba is not installed")

    server = FileServer(config, broken, forwards=lambda port: [])
    with pytest.raises(RuntimeError, match="Samba"):
        server.start()
    assert server.record.exists()  # the port survives so the retry forwards the same one
    assert not hasattr(SimpleNamespace(), "credentials")


def test_reconnect_restores_forwards_without_touching_live_accounts_or_grants(server):
    server.start()
    port = json.loads(server.record.read_text())["port"]
    before = server.record.read_bytes()
    server.log.clear()
    server.reconnect()
    assert server.log == [("start", port)]
    assert server.record.read_bytes() == before


def test_reconnect_requires_an_existing_file_server(server):
    with pytest.raises(RuntimeError, match="not started"):
        server.reconnect()
    assert server.log == []


def test_owner_browse_is_bounded_and_does_not_follow_guest_links(server, tmp_path):
    server._save(
        {
            "port": 445,
            "database_identity": None,
            "owner_password": "owner",
            "accounts": {},
            "roles": {},
            "addresses": {},
            "pending_archive": None,
        }
    )
    server.open_ports.add(445)
    provision(server, "r-one")
    root = server.workspace_path("r-one")
    (server.tree / root / "weekly-planner.html").write_bytes(b"<h1>Plan</h1>")
    (server.tree / root / "outside").symlink_to(tmp_path, target_is_directory=True)
    (server.tree / "shared" / "deliverable.txt").write_text("done")

    assert server.browse_roots() == [
        {"path": "shared", "label": "Shared deliverables", "address": None},
        {
            "path": root,
            "label": "r-one",
            "address": "r-one",
            "role_id": "r-one",
            "retired": False,
            "archived": False,
        },
    ]
    listing = server.browse_list(root)
    assert {entry["name"]: entry["type"] for entry in listing["entries"]} == {
        "outside": "unsupported",
        "weekly-planner.html": "file",
    }
    assert server.browse_read(root, "weekly-planner.html") == {
        "status": "available",
        "data": "PGgxPlBsYW48L2gxPg==",
        "size": 13,
    }
    assert server.browse_list("shared")["entries"][0]["name"] == "deliverable.txt"
    for refused in (
        lambda: server.browse_list("org/r-one/home"),
        lambda: server.browse_list(f"{root}/../shared"),
        lambda: server.browse_read(root, "../outside"),
    ):
        with pytest.raises(RequestRefused, match="outside|Invalid") as raised:
            refused()
        assert raised.value.code == INVALID_PATH


def test_owner_browse_rejects_symlinks_fifos_hardlinks_and_traversal(server, tmp_path):
    server._save(
        {
            "port": 445,
            "database_identity": None,
            "owner_password": "owner",
            "accounts": {},
            "roles": {},
            "addresses": {},
            "pending_archive": None,
        }
    )
    server.open_ports.add(445)
    provision(server, "r-one")
    root = server.workspace_path("r-one")
    workspace = server.tree / root
    secret = tmp_path / "outside-secret"
    secret.write_text("private")
    (workspace / "symlink").symlink_to(secret)
    os.mkfifo(workspace / "fifo")
    (workspace / "hardlink").hardlink_to(secret)
    assert server.browse_read(root, "symlink")["status"] == "unsupported"
    assert server.browse_read(root, "fifo")["status"] == "unsupported"
    assert server.browse_read(root, "hardlink")["status"] == "unsupported"
    assert {row["name"]: row["type"] for row in server.browse_list(root)["entries"]} == {
        "fifo": "unsupported",
        "hardlink": "unsupported",
        "symlink": "unsupported",
    }
    for path in ("../shared", "shared/../../outside"):
        with pytest.raises(RequestRefused, match="Invalid browse path"):
            server.run({"root": "/srv/firm", "steps": [{"action": "browse-list", "path": path}]})


def test_archived_reference_permissions_follow_current_reporting_line(server, monkeypatch):
    server.start()
    for role, address in [
        ("r-founder", "founder"), ("r-old", "founder/analyst"),
        ("r-sibling", "founder/analyst-two"),
    ]:
        server.provision(role, Organization(address))
    server.retire_role("r-old")
    server.provision("r-new", Organization("founder/analyst"), replace_role_id="r-old")
    server.provision("r-child", Organization("founder/analyst/reviewer"))
    path = server.workspace_path("r-old") + "/reports/not-created"
    monkeypatch.setattr(server, "run", lambda request: pytest.fail("contacted guest"))
    for role in ("r-founder", "r-new", "r-child"):
        assert server.validate_role_file(role, path, "missing.md") == (path, "missing.md")
    for role in ("r-old", "r-unknown", "r-sibling"):
        with pytest.raises(RequestRefused, match="no file access|readable workspaces"):
            server.validate_role_file(role, path, "missing.md")
    assert server.validate_browse_file(path, "missing.md") == (path, "missing.md")


def test_owner_browse_reports_large_files_without_returning_contents(server):
    server._save(
        {
            "port": 445,
            "database_identity": None,
            "owner_password": "owner",
            "accounts": {},
            "roles": {},
            "addresses": {},
            "pending_archive": None,
        }
    )
    server.open_ports.add(445)
    provision(server, "r-one")
    root = server.workspace_path("r-one")
    (server.tree / root / "large.bin").write_bytes(b"x" * (6 * 1024 * 1024 + 1))
    assert server.browse_read(root, "large.bin")["status"] == "too_large"


def test_owner_browse_listing_stops_after_its_bound(server):
    server._save(
        {
            "port": 445,
            "database_identity": None,
            "owner_password": "owner",
            "accounts": {},
            "roles": {},
            "addresses": {},
            "pending_archive": None,
        }
    )
    provision(server, "r-one")
    root = server.workspace_path("r-one")
    workspace = server.tree / root
    for number in range(250):
        (workspace / f"entry-{number:03}.txt").touch()
    result = server._remote({"action": "browse-list", "path": root, "limit": 17})[0]
    assert len(result["entries"]) == 17
    assert result["truncated"] is True


def test_retired_role_view_reads_local_account_ledger_only(server):
    assert server.retired_roles() == set()
    server.retire_role("never-provisioned")
    assert server.retired_roles() == {"never-provisioned"}
    assert server.log == []


def test_new_files_never_get_world_access_and_keep_the_acl_mask_open():
    # Under a default ACL the group bits become the new file's ACL mask; 0640 would cap
    # every named user, the reporting line included, at read.
    assert "create mask = 0770" in SMB_CONF and SMB_CONF.count("create mask") == 1


def test_the_forwarded_port_is_chosen_once_outside_ephemeral_ranges(server, monkeypatch):
    server.start()
    port = server._load()["port"]
    assert port in PORT_RANGE
    assert server.start()["url"].endswith(f":{port}/firm")
    assert server._load()["port"] == port
    server.stop()
    server.start()
    assert server._load()["port"] == port

    monkeypatch.setattr("firm_sandbox.file_server._port_free", lambda candidate: candidate == 42000)
    assert _free_port() == 42000
    monkeypatch.undo()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        taken = listener.getsockname()[1]
        monkeypatch.setattr("firm_sandbox.file_server.PORT_RANGE", range(taken, taken + 1))
        with pytest.raises(SandboxUnavailable, match="No free loopback port"):
            _free_port()

    ledger = server._load()
    ledger["port"] = "not-a-port"
    server._save(ledger)
    with pytest.raises(SandboxUnavailable, match="Invalid file server port"):
        server.start()


def test_provision_takes_the_lifecycle_lock_before_the_ledger_lock(server):
    server.start()
    held, release, done = threading.Event(), threading.Event(), threading.Event()
    errors, free = [], []

    def hold():
        with lifecycle_locked(server.config.locks, exclusive=True):
            held.set()
            release.wait(5)

    def hire():
        try:
            server.provision("r-one", Organization("r-one"))
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    def probe():
        with locked(server.config.locks, "file-server", timeout=0.2):
            free.append(True)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(2)
    worker = threading.Thread(target=hire)
    worker.start()
    try:
        assert not done.wait(0.2)
        # The waiting provision holds no ledger lock, so the exclusive holder's own
        # ledger work (a stop, a start) can still go ahead.
        prober = threading.Thread(target=probe)
        prober.start()
        prober.join(2)
        assert free == [True]
    finally:
        release.set()
        holder.join(2)
        worker.join(2)
    assert done.is_set() and errors == []
    assert server.credentials("r-one").user.startswith("firmfile-")


def fail_on(server, monkeypatch, action):
    original = server.run

    def run(request):
        if any(step["action"] == action for step in request["steps"]):
            raise RuntimeError("guest lost mid-step")
        return original(request)

    monkeypatch.setattr(server, "run", run)
    return original


@pytest.mark.parametrize("finish", ["start", "retry"])
def test_an_interrupted_retirement_is_written_ahead_and_finished_later(
    server, monkeypatch, finish
):
    server.start()
    creds = provision(server, "r-one")
    original = fail_on(server, monkeypatch, "retire")
    with pytest.raises(RuntimeError, match="mid-step"):
        server.retire_role("r-one")
    entry = server._load()["accounts"]["r-one"]
    # The password is gone before the guest step, and the step is still owed.
    assert entry["retiring"] is True and entry["password"] is None and not entry["retired"]
    assert creds.password not in server.record.read_text()
    with pytest.raises(RuntimeError, match="no file server login"):
        server.credentials("r-one")
    with pytest.raises(RuntimeError, match="retired"):
        provision(server, "r-one")
    assert server.retired_roles() == set()  # The runtime retries until the guest step lands.
    monkeypatch.setattr(server, "run", original)
    server.log.clear()
    if finish == "start":
        server.start()
    else:
        server.retire_role("r-one")
    retire = dict(server.log)["retire"]
    assert ["smbpasswd", "-x", creds.user] in retire
    assert not any(creds.user in " ".join(argv) for argv in dict(server.log)["grants"])
    entry = server._load()["accounts"]["r-one"]
    assert entry["retired"] is True and "retiring" not in entry
    assert server.retired_roles() == {"r-one"}
    server.log.clear()
    server.start()
    assert "retire" not in dict(server.log)


def test_replacement_revokes_the_logins_of_the_replaced_role_and_its_reports(
    server, monkeypatch
):
    server.start()
    server.provision("r-founder", Organization("founder"))
    eng = provision_at(server, "r-eng", "founder/eng")
    api = provision_at(server, "r-api", "founder/eng/api")
    original = fail_on(server, monkeypatch, "archive")
    with pytest.raises(RuntimeError, match="mid-step"):
        server.provision("r-eng2", Organization("founder/eng"), replace_role_id="r-eng")
    ledger = server._load()
    # Written ahead before any record moved: a retry finds the same roles again.
    assert ledger["pending_archive"]["role"] == "r-eng"
    assert not ledger["roles"]["r-api"]["archived"]
    assert all(ledger["accounts"][role]["password"] is None for role in ("r-eng", "r-api"))
    assert eng.password not in server.record.read_text()
    assert api.password not in server.record.read_text()
    monkeypatch.setattr(server, "run", original)
    server.log.clear()
    server.provision("r-eng2", Organization("founder/eng"), replace_role_id="r-eng")
    actions = [action for action, _ in server.log]
    assert actions[:3] == ["retire", "retire", "archive"]
    retired = [argv for action, commands in server.log if action == "retire" for argv in commands]
    for creds in (eng, api):
        assert ["smbpasswd", "-x", creds.user] in retired
    for role in ("r-eng", "r-api"):
        with pytest.raises(RuntimeError, match="no file server login"):
            server.credentials(role)
    # Their Linux retirement is still the runtime's to do; the file server finishes it.
    assert server.retired_roles() == set()
    server.retire_role("r-eng")
    assert server.retired_roles() == {"r-eng"}
    server.log.clear()
    server.start()
    replayed = [argv for _, commands in server.log if isinstance(commands, list)
                for argv in commands]
    assert replayed and not any(
        creds.user in " ".join(argv) for argv in replayed for creds in (eng, api))


def provision_at(server, role_id, address):
    server.provision(role_id, Organization(address))
    return server.credentials(role_id)


@pytest.mark.parametrize("operation", ["stop", "discard"])
def test_stop_and_discard_wait_for_the_ledger_lock(server, operation):
    server.start()
    held, done = threading.Event(), threading.Event()
    release = threading.Event()

    def hold():
        with server._lock():
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(2)
    worker = threading.Thread(target=lambda: (getattr(server, operation)(), done.set()))
    worker.start()
    try:
        assert not done.wait(0.2)
    finally:
        release.set()
        holder.join(2)
        worker.join(2)
    assert done.is_set()


def test_browse_roots_labels_and_sorts_retired_and_archived_workspaces(server):
    server.start()
    provision_at(server, "r-founder", "founder")
    provision_at(server, "r-eng", "founder/eng")
    provision_at(server, "r-api", "founder/eng/api")
    provision_at(server, "r-solo", "founder/solo")
    server.retire_role("r-solo")
    server.provision("r-eng2", Organization("founder/eng"), replace_role_id="r-eng")
    server.retire_role("r-eng")
    server.retire_role("r-api")

    roots = server.browse_roots()
    assert [(r["label"], r.get("role_id"), r.get("retired"), r.get("archived")) for r in roots] == [
        ("Shared deliverables", None, None, None),
        ("founder", "r-founder", False, False),
        ("founder/eng", "r-eng2", False, False),
        ("founder/eng (archived r-eng)", "r-eng", True, True),
        ("founder/eng/api (archived r-api)", "r-api", True, True),
        ("founder/solo (retired)", "r-solo", True, False),
    ]


def test_profiles_skips_retired_roles(server):
    server.start()
    provision_at(server, "r-active", "founder/active")
    provision_at(server, "r-retired", "founder/old")
    (server.tree / "org/founder/active/work/profile.md").write_text("# Active\n")
    (server.tree / "org/founder/old/work/profile.md").write_text("# Old\n")
    server.retire_role("r-retired")
    assert set(server.profiles()) == {"r-active"}


def test_purge_workspace_removes_retired_and_archived_trees_and_refuses_live_or_parents(server):
    server.start()
    provision_at(server, "r-founder", "founder")
    provision_at(server, "r-eng", "founder/eng")
    provision_at(server, "r-api", "founder/eng/api")
    provision_at(server, "r-solo", "founder/branch/solo")
    deep = server.tree / "org/founder/branch/solo/work"
    for level in range(45):
        deep = deep / f"d{level}"
    deep.mkdir(parents=True)
    (deep / "leaf.txt").write_text("deep")

    with pytest.raises(RequestRefused, match="Retire a role"):
        server.purge_workspace("r-founder")

    server.retire_role("r-solo")
    solo_uid = server._load()["accounts"]["r-solo"]["uid"]
    receipt = server.purge_workspace("r-solo")
    assert receipt == {
        "role_id": "r-solo",
        "purged": True,
        "path": "org/founder/branch/solo/work",
    }
    assert not (server.tree / "org/founder/branch/solo").exists()
    assert not (server.tree / "org/founder/branch").exists()
    assert (server.tree / "org/founder").exists()
    assert server.purge_workspace("r-solo") == {"role_id": "r-solo", "purged": False, "path": None}
    ledger = server._load()
    assert "r-solo" not in ledger["roles"]
    assert "founder/branch/solo" not in ledger["addresses"]
    assert ledger["accounts"]["r-solo"]["uid"] == solo_uid

    server.provision("r-eng2", Organization("founder/eng"), replace_role_id="r-eng")
    server.retire_role("r-eng")
    server.retire_role("r-api")
    with pytest.raises(RequestRefused, match="Purge child workspaces"):
        server.purge_workspace("r-eng")

    assert server.purge_workspace("r-api") == {
        "role_id": "r-api",
        "purged": True,
        "path": "org/.retired/r-eng/api/work",
    }
    assert server.purge_workspace("r-eng") == {
        "role_id": "r-eng",
        "purged": True,
        "path": "org/.retired/r-eng/work",
    }
    assert not (server.tree / "org/.retired/r-eng").exists()
    assert (server.tree / "org/founder/eng/work").exists()


def test_purge_workspace_refuses_non_empty_role_dir_and_preserves_ledger(server):
    server.start()
    provision_at(server, "r-founder", "founder")
    provision_at(server, "r-extra", "founder/extra")
    role_dir = server.tree / "org/founder/extra"
    (role_dir / "keep.txt").write_text("stray file outside work")
    server.retire_role("r-extra")

    with pytest.raises(RequestRefused, match="Workspace directory is not empty"):
        server.purge_workspace("r-extra")

    assert not (role_dir / "work").exists()
    assert (role_dir / "keep.txt").exists()
    ledger = server._load()
    assert "r-extra" in ledger["roles"]
    assert ledger["addresses"]["founder/extra"] == "r-extra"
