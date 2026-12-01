"""Focused no-VM checks for the Mac station's VM: clone policy, boot, guest controller install.

The MacVM under test is real; its Lima commands go to ``FakeLima`` and its guest controller
calls to ``GuestRPC``, both injected through the constructor. ``GuestRPC`` answers through
the real controller over the Mac stand-in's simulated Mac, unless a test answers itself.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import runpy
import shlex
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from firm_sandbox import (
    Config,
    Sandbox,
    guest_control,
    host_paths,
    mac_vm,
    mac_vm_guest,
    sandbox,
    strict_json,
)
from firm_sandbox.errors import RequestRefused, SandboxUnavailable
from firm_sandbox.firm_paths import FirmDirectory, config_file
from firm_sandbox.guest_control import GuestRefused, save
from firm_sandbox.host_network import policy_id
from firm_sandbox.host_paths import UnsafeDirectory
from firm_sandbox.mac_vm_guest import BUSY
from firm_sandbox.models import VMSettings
from firm_sandbox.release import image_identity
from tools.test_support.linux_stand_in import SimulatedLinuxVM, booted_guest, simulated_tunnels
from tools.test_support.mac_stand_in import booted_mac

LIMACTL = "/opt/homebrew/bin/limactl"


def settings(root, tmp_path):
    return VMSettings(root, firm_locks=tmp_path / "locks", firm_id="firm", cpus=4, memory_gib=12)


def marked_image(**fields):
    return image_identity() | fields


class FakeLima:
    """``limactl`` for a real MacVM (``commands=``), and the ``/bin/cp`` its clone runs.

    Each Lima command is recorded in ``calls`` (the argv after ``limactl``). ``status`` is
    what ``list`` reports for each instance; ``start`` and ``stop`` move the ``mac`` one,
    and ``delete`` removes ``instance`` unless ``deletes`` is false. The boot steps an
    ordering check reads go to ``events``, which a test may share with its own stubs.
    ``handler(*args, **kwargs)``, when set, answers instead of the default unless it
    returns None.
    """

    def __init__(self):
        self.env = {}
        self.status = {"mac": "Stopped", "base": "Stopped"}
        self.calls = []
        self.events = []
        self.copies = []
        self.env_overrides = []
        self.instance = None
        self.deletes = True
        self.handler = None

    @property
    def issued(self):
        """Every Lima command but the status reads."""
        return [args for args in self.calls if args[0] != "list"]

    def run(self, argv, **kwargs):
        if argv[0] == "/bin/cp":
            shutil.copyfile(argv[-2], argv[-1])
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        args = tuple(argv[1:])
        self.calls.append(args)
        if "env" in kwargs:
            self.env_overrides.append((args, kwargs["env"]))
        verb = args[0]
        if verb == "start":
            self.status["mac"] = "Running"
            self.events.append("start")
        elif verb == "stop":
            self.status["mac"] = "Stopped"
            self.events.append("stop")
        elif verb == "delete":
            self.events.append("delete")
            if self.deletes and self.instance is not None:
                shutil.rmtree(self.instance, ignore_errors=True)
        elif verb == "copy":
            self.copies.append((args[-1], Path(args[1]).read_text()))
            if args[-1].endswith("/firm-controller.py"):
                self.events.append("install-controller")
        elif verb == "shell" and "FIRM_BOOT_SCRIPT" in args[-1]:
            self.events.append("ensure-boot-script")
        if self.handler is not None:
            result = self.handler(*args, **kwargs)
            if result is not None:
                return result
        stdout = b""
        if verb == "list":
            stdout = json.dumps({"name": args[-1], "status": self.status[args[-1]]}).encode()
        return subprocess.CompletedProcess(argv, 0, stdout, b"")


def guest_shell(answer):
    """A FakeLima handler passing each guest shell command, as ``MacVM._shell`` got it, to
    ``answer(*command, **kwargs)``."""

    def handler(*args, **kwargs):
        if args[0] == "shell":
            return answer(*args[4:], **kwargs)
        return None

    return handler


class GuestRPC:
    """The guest controller call for a real MacVM (``rpc_factory=lambda vm: guest``).

    Records each call's payload in ``calls`` and its whole-second budget in ``timeouts``,
    then answers through ``handler`` when set, else through the guest-control channel to
    the real controller over ``machine``, a simulated Mac.
    """

    def __init__(self, machine):
        self.machine = machine
        self.calls = []
        self.timeouts = []
        self.handler = None

    def __call__(self, operation, *, timeout, **payload):
        from firm_sandbox.host_network import Boundary

        self.calls.append((operation, payload))
        self.timeouts.append(round(timeout))
        if self.handler is not None:
            return self.handler(operation, timeout=timeout, **payload)
        # The MacVM's own channel would check its filter, which these tests do not run.
        channel = SimpleNamespace(
            network=SimpleNamespace(boundary=lambda **_: Boundary.ENFORCED),
            commands=SimpleNamespace(env={}),
        )
        return guest_control.control_request(
            channel, ["controller"], operation, codes=mac_vm.MacVM.guest_codes,
            timeout=timeout, popen=self.machine.channel, **payload,
        )


def make_image(image, *, stations=1):
    """A stopped, owner-only macOS image with its clone assets and control keys."""
    base, keys = image / "lima" / "base", image / "lima" / "_config"
    for directory in (image, image / "lima", base, keys):
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
    for name in ("disk", "disk.patched", "vz-aux", "vz-hwmodel", "lima-version"):
        (base / name).write_bytes(b"image asset")
        (base / name).chmod(0o600)
    for name in ("user", "user.pub"):
        (keys / name).write_text("image key")
        (keys / name).chmod(0o600)
    (base / "lima.yaml").write_text(
        yaml.safe_dump(
            {
                "os": "Darwin",
                "arch": "aarch64",
                "vmType": "vz",
                "images": [],
                "disk": "64GiB",
                "user": {"name": "firmvm"},
            }
        )
    )
    metadata = marked_image(control_user=mac_vm.CONTROL_USER)
    if stations:
        metadata["enrollment"] = {"stations": stations}
    save(image / "image.json", metadata)
    return metadata


def _compliant_lima_config(**overrides):
    cfg = {
        "os": "Darwin",
        "vmType": "vz",
        "networks": [{"lima": "user-v2"}],
        "mounts": [],
        "additionalDisks": [],
        "plain": True,
        "propagateProxyEnv": False,
        "ssh": {
            "loadDotSSHPubKeys": False,
            "forwardAgent": False,
            "forwardX11": False,
            "forwardX11Trusted": False,
        },
        "cpus": 6,
        "memory": "12GiB",
    }
    cfg.update(overrides)
    return cfg


def write_instance(vm, **overrides):
    """A cloned Lima instance whose definition keeps the isolation contract."""
    vm.instance.mkdir(mode=0o700, parents=True, exist_ok=True)
    (vm.instance / "lima.yaml").write_text(yaml.safe_dump(_compliant_lima_config(**overrides)))


@pytest.fixture
def lima():
    return FakeLima()


@pytest.fixture
def guest(tmp_path, monkeypatch):
    with booted_mac(tmp_path / "mac-guest", monkeypatch) as machine:
        yield GuestRPC(machine)


@pytest.fixture
def linux_guest(tmp_path, monkeypatch):
    """The Linux VM's guest, which every suite's Linux VM stand-in reaches."""
    with booted_guest(tmp_path / "linux-guest", monkeypatch) as machine:
        yield machine


@pytest.fixture
def open_sandbox(monkeypatch, lima, guest, linux_guest):
    """Open a Sandbox over the shared Linux VM stand-in whose Mac is a real MacVM on the fakes."""
    monkeypatch.setattr(mac_vm.shutil, "which", lambda _: LIMACTL)

    def mac(settings, image):
        vm = mac_vm.MacVM(settings, image, commands=lima, rpc_factory=lambda _vm: guest)
        lima.instance = vm.instance
        return vm

    def linux(settings):
        return SimulatedLinuxVM(settings, linux_guest)

    return lambda config: Sandbox(config, linux_vm_factory=linux, mac_vm_factory=mac)


@pytest.fixture
def tunnels(monkeypatch):
    """The host's SSH forwards, simulated, so the real file server's open no ssh."""
    return simulated_tunnels(monkeypatch)


@pytest.fixture
def firm(tmp_path, open_sandbox, tunnels):
    root = Path("/tmp").resolve() / f"fv-{uuid4().hex[:10]}"
    root.mkdir()
    root.chmod(0o700)
    image = tmp_path / "image"
    metadata = make_image(image)
    box = open_sandbox(Config(root, mac_image=str(image), mac_cpus=6, mac_memory_gib=12))
    box.linux.up()  # The Linux VM is running; what was asked of it on the way is forgotten.
    box.linux.calls.clear()
    box.linux.guest.requests.clear()
    vm = box.mac
    vm.root.mkdir(mode=0o700, parents=True)
    vm.record.write_text(
        json.dumps(
            {
                "firm_id": "firm",
                "image": str(image),
                "created_with_release": metadata["created_with_release"],
                "image_id": metadata["image_id"],
                "generation": "generation-new",
                "cpus": 6,
                "memory_gib": 12,
                "ready": True,
                "stations": 1,
                "enrolled": True,
            }
        )
    )
    vm.record.chmod(0o600)
    yield box
    shutil.rmtree(root)


def test_constructor_rejects_owner_root_symlink(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(mac_vm.shutil, "which", lambda _: LIMACTL)
    # The firm's directory as the host finds it: refused as host state, never a bug.
    with pytest.raises(UnsafeDirectory, match="not a link"):
        mac_vm.MacVM(settings(link, tmp_path))


@pytest.mark.parametrize("tooling_hosts", [True, False])
def test_the_mac_proxy_follows_the_firms_tooling_hosts_choice(tmp_path, monkeypatch, tooling_hosts):
    monkeypatch.setattr(mac_vm.shutil, "which", lambda _: LIMACTL)
    chosen = VMSettings(
        tmp_path / "mac", firm_locks=tmp_path / "locks", firm_id="firm", cpus=4, memory_gib=12,
        tooling_hosts=tooling_hosts,
    )
    vm = mac_vm.MacVM(chosen)
    network = vm.network
    assert network.tooling_hosts is tooling_hosts
    assert network.policy == policy_id(
        network.gateway, network.proxy_port, chosen.egress_mode, tooling_hosts=tooling_hosts
    )


def test_mac_vm_is_the_mac_instance_under_its_own_root_sharing_the_firm_lifecycle_lock(firm):
    vm = firm.mac
    # All account records share the same Lima instance and machine directory.
    assert mac_vm.INSTANCE == "mac" and vm.instance == vm.root / "lima" / "mac"
    assert vm.root == firm.config.durable / "mac" and vm.stations == (1,)
    assert firm.root == firm.linux.root == firm.config.durable / "linux"
    assert vm.firm_locks == firm.firm_locks == firm.config.locks


@pytest.mark.parametrize("removed", [False, True])
def test_replace_clears_lease_quarantine_only_after_removing_old_guest(
    firm, lima, monkeypatch, removed
):
    from firm_sandbox.mac_station import DIRTY_MARKER

    marker = firm.mac_station(1).root / DIRTY_MARKER
    marker.parent.mkdir(parents=True, mode=0o700)
    marker.write_text("unverified launch")
    for name in ("down", "up"):
        monkeypatch.setattr(firm, name, lambda *_args: None)
    monkeypatch.setattr(firm.mac, "down", lambda: None)
    firm.mac.paths.instance.mkdir(parents=True, exist_ok=True)
    lima.deletes = removed
    if removed:
        firm.replace()
        assert not marker.exists()
        assert firm.linux.calls == ["remove"]
    else:
        with pytest.raises(RuntimeError, match="not removed"):
            firm.replace()
        assert marker.exists()
        assert firm.linux.calls == []


def test_replace_refuses_active_mac_lease(firm):
    from firm_sandbox.mac_station import station_lock

    descriptor = station_lock(firm.firm_locks, 1)
    try:
        with pytest.raises(RequestRefused, match="already leased"):
            firm.replace()
    finally:
        descriptor.release()


def test_mac_replace_refuses_active_mac_lease_and_a_running_firm(firm):
    from firm_sandbox.mac_station import station_lock

    # The Linux VM is running from the start, so mac_replace refuses at once.
    with pytest.raises(RuntimeError, match="Stop the firm"):
        firm.mac_replace()
    # Once the firm is stopped, a held station lock is its own, separate refusal.
    firm.linux.running = False
    descriptor = station_lock(firm.firm_locks, 1)
    try:
        with pytest.raises(RequestRefused, match="already leased"):
            firm.mac_replace()
    finally:
        descriptor.release()


def test_replace_uses_configured_image_across_sandbox_reopen(
    firm, open_sandbox, lima, tmp_path, monkeypatch
):
    image = tmp_path / "replacement-image"
    metadata = make_image(image)
    config_path = config_file(firm.config.root)
    config_path.write_text(f'[mac]\nimage = "{image}"\ncpus = 6\nmemory_gib = 12\n')
    original = firm.mac._state()
    # The old guest was never booted here; the fresh clone comes up already running.
    lima.status["mac"] = "Running"
    configured = open_sandbox(Config.load(FirmDirectory(firm.config.root)))
    monkeypatch.setattr(configured, "down", lambda: None)
    monkeypatch.setattr(configured.mac, "down", lambda: None)
    monkeypatch.setattr(configured.mac.network, "ready", lambda: True)
    configured.replace()
    state = configured.mac._state()
    assert (state["image"], state["image_id"]) == (str(image), metadata["image_id"])
    assert configured.mac.image == image
    assert configured.mac_status()["configured"] is True
    assert configured.mac_status()["enrolled"] is True

    reopened = open_sandbox(Config.load(FirmDirectory(firm.config.root)))
    monkeypatch.setattr(reopened.mac.network, "ready", lambda: True)
    reopened.up()
    assert reopened.mac._state()["image"] == str(image)
    assert reopened.mac._state()["generation"] != original["generation"]


def test_up_rejects_record_bound_to_different_firm(firm, guest):
    record = firm.mac._state()
    record["firm_id"] = "another-firm"
    guest_control.save(firm.mac.record, record)
    with pytest.raises(RequestRefused, match="another firm identity"):
        firm.up()
    assert guest.calls == []
    assert firm.linux.calls == ["up", "force-down"]


def test_lifecycle_allows_exclusive_to_shared_but_rejects_shared_to_exclusive(tmp_path):
    holder = SimpleNamespace(firm_locks=tmp_path / "locks")

    @guest_control.lifecycle()
    def shared(_holder):
        return "shared"

    @guest_control.lifecycle(exclusive=True)
    def exclusive(_holder):
        return shared(holder)

    assert exclusive(holder) == "shared"

    @guest_control.lifecycle(exclusive=True)
    def another_exclusive(_holder):
        return "exclusive"

    @guest_control.lifecycle()
    def outer_shared(_holder):
        return another_exclusive(holder)

    with pytest.raises(RuntimeError, match="upgrade"):
        outer_shared(holder)


def test_clone_rejects_running_source_image_before_copy(tmp_path, monkeypatch):
    image = tmp_path / "image"
    make_image(image, stations=0)
    lima = FakeLima()
    lima.status["base"] = "Running"
    root = Path("/tmp").resolve() / f"fv-{uuid4().hex[:10]}"
    monkeypatch.setattr(mac_vm.shutil, "which", lambda _: LIMACTL)
    box = mac_vm.MacVM(settings(root, tmp_path), image=image, commands=lima)
    with pytest.raises(RequestRefused, match="stopped"):
        box._clone(image)
    assert not box.instance.exists()
    # The base is listed in the image's own Lima home, through the VM's one runner.
    assert lima.env_overrides == [(("list", "--json", "base"), {"LIMA_HOME": str(image / "lima")})]
    shutil.rmtree(root, ignore_errors=True)


def test_an_image_key_directory_left_open_is_the_owners_refusal_as_it_is(tmp_path, monkeypatch):
    """One rule for an unsafe host path: the policy's own refusal, saying how to fix it."""
    image = tmp_path / "image"
    make_image(image, stations=0)
    keys = image / "lima" / "_config"
    keys.chmod(0o770)
    root = Path("/tmp").resolve() / f"fv-{uuid4().hex[:10]}"
    monkeypatch.setattr(mac_vm.shutil, "which", lambda _: LIMACTL)
    box = mac_vm.MacVM(settings(root, tmp_path), image=image, commands=FakeLima())
    try:
        with pytest.raises(UnsafeDirectory, match=f"chmod go-w {keys}"):
            box._clone(image)
        shutil.rmtree(box.instance)
        shutil.rmtree(keys)
        with pytest.raises(RequestRefused, match="no control key directory") as missing:
            box._clone(image)
        assert not isinstance(missing.value, UnsafeDirectory)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_down_uses_vz_stop_when_filter_is_unavailable(firm, lima):
    firm.mac.instance.mkdir(parents=True)
    lima.status["mac"] = "Running"
    firm.mac.network = SimpleNamespace(
        paths={"pid": firm.mac.root / "filter.pid"},
        ready=lambda: False,
        stop=lambda: lima.events.append("filter-stop"),
    )
    assert firm.down() == {"running": False}
    assert lima.issued == [("stop", "--force", "--tty=false", "mac")]
    assert lima.events == ["stop", "filter-stop"]
    assert firm.linux.guest.requests == [("runs", {})] and firm.linux.calls == ["down"]


@pytest.mark.parametrize("operation", ["down", "force_down"])
def test_broken_vm_can_be_force_stopped_without_losing_disk(firm, lima, monkeypatch, operation):
    write_instance(firm.mac)
    disk = firm.mac.instance / "diffdisk"
    disk.write_bytes(b"retained guest data")
    lima.status["mac"] = "Broken"
    monkeypatch.setattr(firm.mac.network, "stop", lambda: None)
    assert getattr(firm, operation)() == {"running": False}
    assert ("stop", "--force", "--tty=false", "mac") in lima.calls
    assert disk.read_bytes() == b"retained guest data"


@pytest.mark.parametrize(
    ("status", "expected"), [("running", True), ("Running", True), ("STOPPED", False)]
)
def test_running_check_normalizes_lima_status_case(firm, lima, status, expected):
    firm.mac.instance.mkdir(parents=True, exist_ok=True)
    lima.status["mac"] = status
    assert firm.mac._running() is expected


def test_status_reports_broken_instance_without_guest_rpc(firm, lima, guest):
    firm.mac.instance.mkdir(parents=True, exist_ok=True)
    lima.status["mac"] = "Broken"
    result = firm.infrastructure_status()
    assert result["state"] == "recovery_required" and result["running"] is None
    assert "Broken" in result["errors"]["mac"] and guest.calls == []


@pytest.mark.parametrize("live", [False, True])
def test_replace_persistent_broken_vm_only_after_host_shutdown(firm, lima, monkeypatch, live):
    from firm_sandbox import lima_paths as paths_module

    write_instance(firm.mac)
    disk = firm.mac.instance / "diffdisk"
    disk.write_bytes(b"retained guest data")

    def broken(*args, **kwargs):
        # Lima reports the instance Broken however often it is stopped.
        if args[0] == "list" and args[-1] == "mac":
            return SimpleNamespace(stdout=b'{"name":"mac","status":"Broken"}')
        return None

    lima.handler = broken
    monkeypatch.setattr(firm, "up", lambda: {"replaced": True})
    monkeypatch.setattr(firm.mac.network, "stop", lambda: None)
    processes = f"12345 limactl hostagent {firm.mac.paths.instance}" if live else "12345 /bin/other"
    monkeypatch.setattr(
        paths_module.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stdout=processes.encode(), returncode=0),
    )
    if live:
        with pytest.raises(RuntimeError, match="host process is still running"):
            firm.replace()
        assert disk.read_bytes() == b"retained guest data"
        assert not any(call[0] == "delete" for call in lima.calls)
    else:
        assert firm.replace() == {"replaced": True}
        assert not disk.exists()
        # The firm's shutdown stops the VM, and removal confirms it stopped again.
        assert [call[0] for call in lima.issued] == ["stop", "stop", "delete"]


def test_installed_sudoers_matches_actual_rpc_command(firm, lima, monkeypatch):
    commands = []
    firm.mac._install_controller()
    scripts = [text for target, text in lima.copies if target.endswith("/install-controller.sh")]
    popen = guest_control.subprocess.Popen

    def request(argv, **kwargs):
        commands.append(argv)
        return popen([sys.executable, "-c", 'print(\'{"ok":true,"result":{}}\')'], **kwargs)

    # The firm's own Mac, reached over the real guest controller channel.
    vm = mac_vm.MacVM(firm.mac.settings, popen_factory=request)
    monkeypatch.setattr(vm.network, "boundary", lambda **_: guest_control.Boundary.ENFORCED)
    vm._rpc("initialize")
    argv = commands[0]
    sudo = argv.index("/usr/bin/sudo")
    assert argv[sudo + 1] == "-n" and "mac" in argv[:sudo] and "sudo" not in argv
    command = " ".join(argv[sudo + 2 :])
    assert f"firmvm ALL=(root) NOPASSWD: {command}'" in scripts[0]
    assert "trap '/bin/rm -f /Users/firmvm/install-controller.sh' EXIT" in scripts[0]
    assert "/bin/rm /Users/firmvm/firm-controller.py" in scripts[0]
    # Root runs it: no program is found through PATH (heredoc bodies aside).
    body, ending = [], None
    for line in scripts[0].splitlines():
        if ending:
            ending = None if line.strip() == ending else ending
            continue
        ending = "PY" if line.endswith("<<'PY'") else None
        body.append(line.split(" ", 1)[0])
    assert all(
        word.startswith(("/", "{")) or "=" in word or word in ("set", "trap", "printf", "umask")
        for word in body
        if word
    ), body


def test_the_install_puts_the_decoder_beside_the_controller_under_its_digest(
    firm, lima, monkeypatch, tmp_path
):
    decoder = "/usr/local/libexec/strict_json.py"
    installed = {mac_vm.CONTROLLER: Path(mac_vm_guest.__file__).read_text(),
                 decoder: Path(strict_json.__file__).read_text()}
    guest_files = dict(installed)

    def shasum(*command, **_kwargs):
        if command[0] == "/usr/bin/shasum":
            assert list(command[3:]) == list(installed)
            listing = "".join(
                f"{hashlib.sha256(content.encode()).hexdigest()}  {path}\n"
                for path, content in guest_files.items())
            return subprocess.CompletedProcess(command, 0, listing.encode(), b"")
        return None

    lima.handler = guest_shell(shasum)
    firm.mac._install_controller()
    copies = dict(lima.copies)
    assert copies["mac:/Users/firmvm/firm-controller.py"] == installed[mac_vm.CONTROLLER]
    assert copies["mac:/Users/firmvm/strict_json.py"] == Path(strict_json.__file__).read_text()
    script = copies["mac:/Users/firmvm/install-controller.sh"]
    for path, mode in ((mac_vm.CONTROLLER, 755), (decoder, 644)):
        staged = f"/Users/firmvm/{Path(path).name}"
        assert f"\n/usr/bin/install -m {mode} -o root -g wheel {staged} {path}\n" in script
        # Checked against the host's bytes before anything is installed, as on Linux.
        digest = hashlib.sha256(installed[path].encode()).hexdigest()
        assert f"'{digest}  {staged}'" in script
    check = script.index("| /usr/bin/shasum -a 256 --check --status\n")
    assert check < script.index("/usr/bin/install -m")
    assert "\n/bin/rm /Users/firmvm/firm-controller.py /Users/firmvm/strict_json.py\n" in script
    assert firm.mac.controller_installed()
    # A guest whose decoder did not survive the install is not this host's controller.
    guest_files[decoder] = ""
    assert not firm.mac.controller_installed()
    guest_files[decoder] = installed[decoder]
    # Nor is one installed with another decoder: its bytes are part of the digest.
    changed = tmp_path / "strict_json.py"
    changed.write_text(installed[decoder] + "\n# changed\n")
    monkeypatch.setattr(strict_json, "__file__", str(changed))
    installed[decoder] = guest_files[decoder] = changed.read_text()
    assert not firm.mac.controller_installed()


@pytest.mark.parametrize("fails", [False, True])
def test_vm_start_marker_identifies_filter_process_and_clears_after_start(
    firm, lima, monkeypatch, fails
):
    from firm_sandbox import host_network

    network_pid = os.getpid() + 10000

    def ask(path, command, timeout=1.0):
        if command == b"stop":
            raise FileNotFoundError(path)  # No filter process to stop: it is a stand-in.
        return {
            "policy": firm.mac.network.policy,
            "pid": network_pid,
            "attached": True,
            "failed": False,
        }

    monkeypatch.setattr(host_network, "ask", ask)
    write_instance(firm.mac)
    monkeypatch.setattr(firm.mac, "info", lambda: {"ready": True})
    firm.mac.network.paths["config"].parent.mkdir(parents=True, mode=0o700)
    marker = firm.mac.network.paths["pid"]
    seen = []

    def lima_call(*args, **_kwargs):
        if args[0] in ("start", "stop"):
            seen.append((args[0], marker.exists() and int(marker.read_text())))
            if args[0] == "start" and fails:
                raise RuntimeError("startup failed")
        return None

    lima.handler = lima_call
    if fails:
        with pytest.raises(RuntimeError, match="startup failed"):
            firm.up()
        # The boot's own power-off still sees the marker; the firm's later shutdown does not.
        assert seen[:2] == [("start", network_pid), ("stop", network_pid)]
        assert all(pid is False for _, pid in seen[2:])
    else:
        result = firm.up()
        assert result["mac"]["stations"][0]["ready"] is True
        assert seen == [("start", network_pid)]
    assert not marker.exists()


def test_mac_vm_owns_the_linux_vm_lifecycle_and_leaves_runs_to_the_sandbox():
    from firm_sandbox.linux_vm import LinuxVM

    for name in ("up", "down", "force_down", "remove"):
        assert callable(getattr(mac_vm.MacVM, name)) and callable(getattr(LinuxVM, name))
    for name in (
        "replace",
        "start",
        "stop",
        "status",
        "wait",
        "runs",
        "logs",
        "provision",
        "write_file",
        "import_tree",
    ):
        assert not hasattr(mac_vm.MacVM, name)


# ---- the Mac VM's own lifecycle ------------------------------------------------------


@pytest.fixture
def booting(firm, lima, monkeypatch):
    """A stopped, recorded Mac VM whose boot steps are recorded in order."""
    vm, calls = firm.mac, lima.events
    write_instance(vm)
    monkeypatch.setattr(vm.paths, "preserve_logs", lambda: calls.append("preserve-logs"))
    monkeypatch.setattr(vm, "info", lambda: {"ready": True})
    monkeypatch.setattr(vm.network, "ready", lambda: True)
    monkeypatch.setattr(vm.network, "stop", lambda: calls.append("filter-stop"))
    monkeypatch.setattr(vm.network, "start", lambda: calls.append("filter-start"))
    monkeypatch.setattr(vm.network, "publish_lima_pid", lambda: calls.append("publish"))
    return vm, calls


def test_up_boots_behind_the_filter_then_initializes_the_guest(booting, guest):
    vm, calls = booting
    save(vm.record, {**vm._state(), "ready": False})  # a fresh clone
    checks = []
    assert vm.up(checkpoint=lambda: checks.append(list(calls))) == {"ready": True}
    assert calls == [
        "filter-stop",
        "filter-start",
        "publish",
        "start",
        "install-controller",
        "ensure-boot-script",
    ]
    assert checks == [
        [],
        ["filter-stop", "filter-start", "publish"],
        ["filter-stop", "filter-start", "publish", "start"],
    ]
    # MacVM owns machine initialization; Sandbox owns the recorded account sessions.
    # Then any password change an earlier call left half done is finished, and a fresh
    # clone is given its own control password, both through the controller's sudo rule.
    assert guest.calls == [
        ("initialize", {"firm_id": "firm", "proxy": proxy_setting(vm)}),
        ("settle-credentials", {}),
        ("rotate-control-password", {}),
    ]
    assert guest.timeouts == [120, 400, 400]
    assert vm._state()["ready"] is True
    # A VM that was ready before keeps its password across boots.
    guest.calls.clear()
    vm.up()
    assert [op for op, _ in guest.calls] == ["initialize", "settle-credentials"]
    # The host network's reconstructible files sit in the VM's own directory.
    assert json.loads(vm.network.paths["config"].read_text())["scratch"] == str(
        vm.settings.root / "scratch"
    )


def test_a_resized_mac_keeps_its_disk_and_records_the_new_definition(booting):
    vm, _ = booting
    write_instance(vm, cpus=2, memory="4GiB", disk="120GiB")
    record = json.loads(vm.record.read_text())
    save(vm.record, {**record, "cpus": 2, "memory_gib": 4})

    assert vm.up() == {"ready": True}

    definition = yaml.safe_load((vm.instance / "lima.yaml").read_text())
    # Only the two resource keys move; the disk the station lives on is not touched.
    assert (definition["cpus"], definition["memory"]) == (6, "12GiB")
    assert (definition["disk"], definition["vmType"]) == ("120GiB", "vz")
    state = json.loads(vm.record.read_text())
    assert (state["cpus"], state["memory_gib"]) == (6, 12)


def test_up_ensures_boot_script_even_when_already_running(booting, lima):
    vm, calls = booting
    lima.status["mac"] = "Running"
    vm.up()
    assert calls == ["install-controller", "ensure-boot-script"]


@pytest.mark.parametrize("installed", ["current", "old", "missing", "owner", "group", "mode"])
def test_ensure_boot_script_checks_guest_digest_and_metadata(firm, lima, installed):
    vm, calls = firm.mac, []
    content = vm._boot_script_source()
    digest = mac_vm.hashlib.sha256(content).hexdigest()
    metadata = {
        "owner": "firmvm:wheel:755",
        "group": "root:staff:755",
        "mode": "root:wheel:700",
    }.get(installed, "root:wheel:755")

    def shell(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(
            returncode=1 if installed == "missing" else 0,
            stdout=f"{metadata}\n{'old' if installed == 'old' else digest}  path\n".encode(),
        )

    lima.handler = guest_shell(shell)
    vm._ensure_boot_script()
    assert "/usr/bin/stat" in calls[0][0][-1] and "/usr/bin/shasum" in calls[0][0][-1]
    assert len(calls) == (1 if installed == "current" else 2)
    if installed != "current":
        argv, kwargs = calls[1]
        # firmvm's only passwordless sudo is the controller: root via its password file.
        assert argv[:2] == ("/bin/zsh", "-c")
        assert argv[2].startswith("/usr/bin/sudo -k -S")
        assert argv[2].endswith("< /Users/firmvm/password")
        script = shlex.split(argv[2])[-3]
        assert content.decode() in script
        assert '/usr/sbin/chown root:wheel "$temporary"' in script
        assert '/bin/chmod 755 "$temporary"' in script
        assert f'/bin/mv -f "$temporary" {mac_vm.BOOT_SCRIPT}' in script
        assert script.endswith("/bin/sync\n") and "password" not in script


@pytest.mark.parametrize("available_after", [0, 3, 60, None])
def test_waiting_init_script_waits_for_executable_and_has_a_bound(tmp_path, available_after):
    agent = tmp_path / "agent"
    agent.write_text('#!/bin/sh\nprintf "%s" "$*"\n')
    agent.chmod(0o755 if available_after == 0 else 0o644)
    # Run the actual shell loop against a harmless local agent and a virtual sleep.
    prefix = f"""slept=0
sleep() {{
  slept=$((slept + 1))
  [ "$slept" -ne {available_after or -1} ] || /bin/chmod 755 {agent}
}}
"""
    script = (
        mac_vm.MacVM._boot_script_source()
        .decode()
        .replace(mac_vm.BOOT_AGENT, str(agent))
        .replace("/bin/sleep", "sleep")
    )
    result = subprocess.run(
        ["/bin/sh", "-s"], input=prefix + script, text=True, capture_output=True, timeout=5
    )
    assert result.returncode == (1 if available_after is None else 0)
    if available_after is None:
        assert "slept=60" in result.stderr and "slept=61" not in result.stderr
        assert "is not executable" in result.stderr
    else:
        assert result.stdout.endswith("fake-cloud-init")


@pytest.mark.parametrize("failure", [None, "command", "timeout"])
def test_boot_watcher_gives_ready_guest_grace_and_attempts_only_once(
    firm, lima, monkeypatch, failure
):
    vm, clock, calls = firm.mac, [0], []

    class Finished:
        def wait(self, seconds):
            clock[0] += seconds
            return clock[0] > 40

        def is_set(self):
            return False

    def shell(*args, **kwargs):
        calls.append((clock[0], args, kwargs))
        if "fake-cloud-init" in args[-1]:
            if failure == "command":
                raise mac_vm.CommandError("failed")
            if failure == "timeout":
                raise subprocess.TimeoutExpired("fake ssh", 30)
        # SSH initially unavailable, then the mount point exists without an agent.
        return SimpleNamespace(returncode=255 if clock[0] == 2 else int(clock[0] == 4))

    monkeypatch.setattr(mac_vm.time, "monotonic", lambda: clock[0])
    lima.handler = guest_shell(shell)
    vm._watch_boot(Finished())
    recoveries = [(at, args, kw) for at, args, kw in calls if "fake-cloud-init" in args[-1]]
    assert len(recoveries) == 1
    at, args, kwargs = recoveries[0]
    assert at == 6 + mac_vm.BOOT_GRACE
    assert args == (
        "/bin/zsh",
        "-c",
        f"[ -x {mac_vm.BOOT_AGENT} ] && [ ! -e {mac_vm.BOOT_DONE} ] && "
        + mac_vm.mac_sudo_command(mac_vm.BOOT_AGENT, "fake-cloud-init"),
    )
    assert kwargs["timeout"] == 30


@pytest.mark.parametrize("condition", ["ssh-timeout", "not-ready", "normal-boot", "finished"])
def test_boot_watcher_does_not_rescue_without_sustained_readiness(
    firm, lima, monkeypatch, condition
):
    clock, calls = [0], []

    class Finished:
        def wait(self, seconds):
            clock[0] += seconds
            return clock[0] > 30

        def is_set(self):
            return condition == "finished"

    def shell(*args, **kwargs):
        calls.append(args)
        assert "fake-cloud-init" not in args[-1]
        if condition == "ssh-timeout":
            raise subprocess.TimeoutExpired("fake ssh", 5)
        # Normal init completes before the grace period expires.
        return SimpleNamespace(returncode=int(condition == "not-ready" or clock[0] >= 10))

    monkeypatch.setattr(mac_vm.time, "monotonic", lambda: clock[0])
    lima.handler = guest_shell(shell)
    firm.mac._watch_boot(Finished())
    assert calls


def test_lost_race_is_recovered_while_lima_start_is_waiting(booting, lima, monkeypatch):
    vm, calls = booting
    recovered = threading.Event()
    monkeypatch.setattr(mac_vm, "BOOT_POLL", 0.001)
    monkeypatch.setattr(mac_vm, "BOOT_GRACE", 0.002)
    attempts = []

    def lima_call(*args, **kwargs):
        if args[0] == "shell":
            # The rescue, not the boot script install whose body names the same command.
            if "fake-cloud-init" in args[-1] and "FIRM_BOOT_SCRIPT" not in args[-1]:
                attempts.append(args)
                recovered.set()
            return SimpleNamespace(returncode=0, stdout=b"")
        if args[0] == "start":
            assert args == ("start", "--tty=false", "mac") and kwargs == {"timeout": 180}
            assert recovered.wait(2), "Lima cannot complete until the watcher recovers init"
        return None

    lima.handler = lima_call
    vm.up()
    assert len(attempts) == 1 and calls[-1] == "ensure-boot-script"
    assert not any(thread.name == "mac-boot" for thread in threading.enumerate())


@pytest.mark.parametrize("fails", [False, True])
def test_start_always_joins_watcher_before_returning(firm, lima, monkeypatch, fails):
    probed = threading.Event()
    monkeypatch.setattr(mac_vm, "BOOT_POLL", 0.001)

    def lima_call(*args, **kwargs):
        if args[0] == "shell":
            probed.set()
            return SimpleNamespace(returncode=1, stdout=b"")  # never ready: no rescue
        if args[0] == "start":
            assert probed.wait(2), "the watcher runs while Lima starts the VM"
            if fails:
                raise subprocess.TimeoutExpired("fake lima", 180)
        return None

    lima.handler = lima_call
    if fails:
        with pytest.raises(subprocess.TimeoutExpired):
            firm.mac._start()
    else:
        firm.mac._start()
    assert not any(thread.name == "mac-boot" for thread in threading.enumerate())


def test_a_running_mac_refuses_to_be_resized(booting, lima):
    vm, _ = booting
    write_instance(vm, cpus=2, memory="4GiB")
    save(vm.record, {**json.loads(vm.record.read_text()), "cpus": 2, "memory_gib": 4})
    lima.status["mac"] = "Running"
    with pytest.raises(mac_vm.VMStateError):
        vm.up()
    assert yaml.safe_load((vm.instance / "lima.yaml").read_text())["cpus"] == 2


def test_validate_config_accepts_an_edited_but_still_compliant_lima_yaml(firm):
    # Unlike the retired digest check, an edit that keeps the isolation contract
    # (here, a resize) is not a reason to refuse the VM.
    vm = firm.mac
    write_instance(vm, cpus=8, memory="16GiB")
    vm._validate_config()


def test_validate_config_refuses_a_noncompliant_lima_yaml(firm):
    vm = firm.mac
    write_instance(vm, mounts=[{"location": "/tmp"}])
    with pytest.raises(RequestRefused, match="isolated network/storage contract"):
        vm._validate_config()


def test_validate_config_refuses_ssh_forwarding_or_owner_key_loading(firm):
    vm = firm.mac
    write_instance(
        vm,
        ssh={
            "loadDotSSHPubKeys": False,
            "forwardAgent": True,
            "forwardX11": False,
            "forwardX11Trusted": False,
        },
    )
    with pytest.raises(RequestRefused, match="SSH forwarding or owner-key loading"):
        vm._validate_config()


def test_vm_boot_initializes_the_machine_without_managing_station_sessions(booting, guest):
    vm, _ = booting
    # Sandbox owns station session and awake coordination under the account locks.
    assert vm.stations == (1,) and vm.enrolled()
    assert vm.up() == {"ready": True}
    # Then any password change an earlier call left half done is finished, before
    # anything asks for a recorded password.
    assert guest.calls == [
        ("initialize", {"firm_id": "firm", "proxy": proxy_setting(vm)}),
        ("settle-credentials", {}),
    ]
    assert guest.timeouts == [120, 400]


def test_the_mac_proxy_needs_no_credentials_and_its_settings_are_not_recorded(booting):
    vm, _ = booting
    vm.up()
    # Gateway-addressed TCP reaches host loopback at the same port: the filter's exception.
    assert proxy_setting(vm) == {"host": "192.168.5.2", "port": vm.network.proxy_port}
    assert vm.network.proxy_role == "mac"
    config = json.loads(vm.network.paths["config"].read_text())
    assert (config["proxy_role"], config["proxy_port"]) == ("mac", vm.network.proxy_port)
    # Nothing about egress is cloned into the record, so no setting forces a re-clone.
    assert "allow_tcp" not in vm._state()
    with pytest.raises(RuntimeError, match="no credentials"):
        vm.network.proxy_url("analyst")


def proxy_setting(vm):
    return {"host": vm.network.gateway, "port": vm.network.proxy_port}


@pytest.mark.parametrize(
    ("phase", "expected"),
    [
        (1, []),
        (2, ["filter-stop", "filter-start", "publish", "stop", "preserve-logs", "filter-stop"]),
        (
            3,
            [
                "filter-stop",
                "filter-start",
                "publish",
                "start",
                "stop",
                "preserve-logs",
                "filter-stop",
            ],
        ),
    ],
)
def test_a_failed_checkpoint_abandons_the_boot_and_powers_off_what_started(
    booting, guest, phase, expected
):
    # Logs are archived on the way down whenever the boot is abandoned.
    vm, calls = booting
    checks = []

    def checkpoint():
        checks.append(len(checks) + 1)
        if len(checks) == phase:
            raise RuntimeError("Firm was force-stopped")

    with pytest.raises(RuntimeError, match="force-stopped"):
        vm.up(checkpoint=checkpoint)
    assert calls == expected
    assert guest.calls == [] and not vm.network.paths["pid"].exists()


def test_a_failed_boots_power_off_attempts_every_step_and_keeps_the_boots_failure(
    booting, lima, monkeypatch
):
    """A stop that times out or a filter that will not stop never replaces why the boot
    failed, and never skips the steps after it."""
    vm, calls = booting
    monkeypatch.setattr(vm.network, "ready", lambda: False)  # the NIC never attaches

    def stop_times_out(*args, **kwargs):
        if args[0] == "stop":
            raise subprocess.TimeoutExpired("limactl stop", 30)
        return None

    def filter_stop():
        calls.append("filter-stop")
        if "start" in calls:
            raise SandboxUnavailable("the filter would not stop")

    lima.handler = stop_times_out
    monkeypatch.setattr(vm.network, "stop", filter_stop)
    with pytest.raises(SandboxUnavailable, match="did not become ready") as failed:
        vm.up()
    assert calls[-3:] == ["stop", "preserve-logs", "filter-stop"]
    (note,) = failed.value.__notes__
    assert note.startswith("The failed boot's power-off did not finish: ")
    assert "timed out" in note and "the filter would not stop" in note


def test_force_down_powers_off_before_cleanup_without_lifecycle_lock(firm, lima, monkeypatch):
    def forbidden_lock(*args, **kwargs):
        raise AssertionError("emergency shutdown must not take the ordinary lifecycle lock")

    vm = firm.mac
    write_instance(vm)
    monkeypatch.setattr(guest_control, "lifecycle_locked", forbidden_lock)
    monkeypatch.setattr(vm.network, "stop", lambda: lima.events.append("filter-stop"))
    assert vm.force_down() == {"running": False}
    assert lima.issued == [("stop", "--force", "--tty=false", "mac")]
    assert lima.events == ["stop", "filter-stop"]


@pytest.mark.parametrize("operation", ["force_down", "down"])
def test_no_stop_is_sent_into_a_runtime_the_paths_refuse(firm, lima, monkeypatch, operation):
    """test_lima_paths covers what is refused; a refusal must reach Lima as nothing at all."""
    vm = firm.mac
    vm.instance.mkdir(parents=True)

    def refuse():
        raise RuntimeError("Short VM runtime is owned by another firm")

    monkeypatch.setattr(vm.paths, "verify_runtime", refuse)
    monkeypatch.setattr(vm.network, "stop", lambda: lima.events.append("filter-stop"))
    with pytest.raises(RuntimeError, match="owned by another firm"):
        getattr(vm, operation)()
    assert lima.calls == [] and lima.events == []


@pytest.mark.parametrize("operation", ["force_down", "down"])
def test_a_filter_that_will_not_stop_does_not_cost_the_stopped_vms_logs(
    firm, lima, monkeypatch, operation
):
    vm, calls = firm.mac, lima.events
    write_instance(vm)
    if operation == "down":
        lima.status["mac"] = "Running"
    monkeypatch.setattr(vm.network, "ready", lambda: True)
    monkeypatch.setattr(vm.paths, "preserve_logs", lambda: calls.append("logs"))
    monkeypatch.setattr(vm.paths, "mark_stopped", lambda: calls.append("mark-stopped"))

    def stuck():
        calls.append("filter-stop")
        raise SandboxUnavailable("Host network boundary did not stop")

    monkeypatch.setattr(vm.network, "stop", stuck)
    with pytest.raises(SandboxUnavailable, match="boundary did not stop"):
        getattr(vm, operation)()
    # The running record stays, because the filter did; the logs were kept before that.
    assert calls == ["stop", "logs", "filter-stop"]


@pytest.mark.parametrize(
    "power_off",
    [subprocess.TimeoutExpired(["limactl"], 30), TypeError("a bug in the power-off"),
     KeyboardInterrupt()],
    ids=["timeout", "bug", "interrupt"],
)
def test_a_forced_stop_attempts_every_step_whatever_the_power_off_raised(
    firm, lima, monkeypatch, power_off
):
    """A failure is named with the others as one outage; a defect, Ctrl-C included, is
    raised as itself. Neither keeps the confirmation or the filter's stop from running."""
    vm, calls = firm.mac, lima.events
    write_instance(vm)

    def power(*args, **kwargs):
        if args[0] == "stop":
            raise power_off
        return None

    lima.handler = power
    monkeypatch.setattr(
        vm.paths, "verify_stopped",
        lambda running: calls.append("verify-stopped"),
    )
    monkeypatch.setattr(vm.paths, "mark_stopped", lambda: calls.append("mark-stopped"))

    def stuck():
        calls.append("filter-stop")
        raise SandboxUnavailable("Host network boundary did not stop")

    monkeypatch.setattr(vm.network, "stop", stuck)
    expected = SandboxUnavailable if isinstance(power_off, subprocess.SubprocessError) else (
        type(power_off))
    with pytest.raises(expected) as raised:
        vm.force_down()
    assert calls == ["stop", "verify-stopped", "filter-stop"]
    if expected is SandboxUnavailable:
        message = str(raised.value)
        assert message.startswith("Mac VM emergency shutdown requires attention: ")
        assert "timed out after 30 seconds" in message and "did not stop" in message
    else:
        assert raised.value is power_off
        assert any("did not stop" in note for note in raised.value.__notes__)


@pytest.mark.parametrize("operation", ["force_down", "down"])
@pytest.mark.parametrize("answers", [True, False])
def test_stopping_the_mac_closes_the_relay_master_every_station_shares(
    firm, lima, monkeypatch, operation, answers
):
    vm, calls = firm.mac, lima.events
    write_instance(vm)
    master = vm.socket_root / "relay.sock"
    master.touch()
    if operation == "down":
        lima.status["mac"] = "Running"
    monkeypatch.setattr(vm.network, "ready", lambda: True)
    monkeypatch.setattr(vm.network, "stop", lambda: calls.append("filter-stop"))
    monkeypatch.setattr(
        vm.paths, "verify_stopped",
        lambda running: calls.append(("verify-stopped", os.path.lexists(master))),
    )

    def ssh(argv, **kwargs):
        calls.append(argv)
        if not answers:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(mac_vm.subprocess, "run", ssh)
    assert getattr(vm, operation)() == {"running": False}
    # After the guest stopped and before its host processes are checked; a master that
    # does not answer is still forgotten, and never stops the shutdown.
    assert calls[:3] == [
        "stop",
        ["/usr/bin/ssh", "-F", "/dev/null", "-S", str(master), "-O", "exit", "lima-mac"],
        ("verify-stopped", False),
    ]
    assert not master.exists()


def test_down_falls_back_to_force_stop_when_the_graceful_stop_fails(firm, lima, monkeypatch):
    vm = firm.mac
    vm.instance.mkdir(parents=True)
    lima.status["mac"] = "Running"
    monkeypatch.setattr(vm.network, "ready", lambda: True)
    monkeypatch.setattr(vm.network, "stop", lambda: lima.events.append("filter-stop"))

    def lima_call(*args, **kwargs):
        if args[0] == "stop" and "--force" not in args:
            raise mac_vm.CommandError("limactl failed (1): guest did not answer")
        return None

    lima.handler = lima_call
    assert vm.down() == {"running": False}
    assert lima.issued == [
        ("stop", "--tty=false", "mac"),
        ("stop", "--force", "--tty=false", "mac"),
    ]
    assert lima.events == ["stop", "stop", "filter-stop"]


@pytest.mark.parametrize("removed", [True, False])
def test_remove_stops_then_discards_the_disk_and_record(firm, lima, monkeypatch, removed):
    vm = firm.mac
    vm.paths.instance.mkdir(parents=True)
    monkeypatch.setattr(vm, "down", lambda: lima.events.append("down"))
    lima.deletes = removed
    if removed:
        assert vm.remove() == {"removed": True}
        assert not vm.record.exists()
    else:
        with pytest.raises(RuntimeError, match="not removed"):
            vm.remove()
        assert vm.record.exists()
    assert lima.events == ["down", "delete"]
    assert lima.issued == [("delete", "--force", "--tty=false", "mac")]


def test_remove_of_a_never_cloned_mac_vm_succeeds_without_lima(firm, lima):
    vm = firm.mac
    vm.record.unlink()
    assert vm.remove() == {"removed": True}
    assert not vm.instance.exists() and not vm.record.exists()
    assert lima.calls == []  # no Lima instance to act on


def test_a_removal_interrupted_after_the_instance_went_is_finished_by_repeating_it(firm, lima):
    """The record is unlinked last, so it can outlive the lima.yaml its check would read."""
    vm = firm.mac
    assert vm.record.exists() and not vm.instance.exists()
    assert vm.remove() == {"removed": True}
    assert not vm.record.exists()
    assert lima.calls == []  # no Lima instance to act on


def test_replace_of_a_firm_whose_mac_was_never_cloned_starts_it_fresh(firm, lima, monkeypatch):
    firm.mac.record.unlink()
    monkeypatch.setattr(firm, "up", lambda: {"replaced": True})
    assert firm.replace() == {"replaced": True}
    # Only the image's base was listed; nothing acted on a Mac instance.
    assert lima.issued == []
    assert "remove" in firm.linux.calls and not firm.mac.record.exists()


def test_default_stop_timeout_exceeds_the_guest_settlement():
    from firm_sandbox import linux_vm_guest

    assert sandbox.STOP_TIMEOUT > linux_vm_guest.SETTLE_TIMEOUT


def test_first_controller_install_changes_the_control_password_through_the_controller(
    firm, lima
):
    firm.mac._install_controller()
    state = firm.mac._state()
    state.update(ready=False, controller_digest=None)
    save(firm.mac.record, state)
    firm.mac._install_controller()
    scripts = [text for target, text in lima.copies if target.endswith("/install-controller.sh")]
    # The install script is the last thing that needs the password file as it is; it
    # never changes the password itself, so an interrupted rotation cannot lock the
    # reinstall out. The rotation is up's, through the controller's passwordless sudo.
    assert len(scripts) == 2
    for script in scripts:
        assert "rotate_control_password" not in script and "-passwd" not in script
    assert callable(runpy.run_path(mac_vm_guest.__file__)["rotate_control_password"])


def test_station_inventory_comes_from_image_then_the_clone_record(firm, tmp_path):
    vm = firm.mac
    vm.image.mkdir(exist_ok=True)
    save(vm.image / "image.json", marked_image(enrollment={"stations": 3}))
    # Once cloned, editing the configured image does not change account inventory.
    assert vm.stations == (1,)
    vm.record.unlink()
    assert vm.stations == (1, 2, 3)
    save(vm.image / "image.json", marked_image(control_user="firmvm"))
    assert vm.stations == () and not vm.enrolled()


@pytest.mark.parametrize("count", [True, "2", 0, 9])
def test_image_station_inventory_rejects_invalid_counts(firm, count):
    vm = firm.mac
    vm.record.unlink()
    vm.image.mkdir(exist_ok=True)
    save(vm.image / "image.json", marked_image(enrollment={"stations": count}))
    with pytest.raises(RequestRefused, match="between 1 and 8"):
        _ = vm.stations


def test_mac_guest_busy_retry_keeps_the_original_deadline(firm, guest, monkeypatch):
    vm = firm.mac
    clock = [0.0]
    calls = []
    monkeypatch.setattr(mac_vm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        mac_vm.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )

    def call(operation, *, timeout, **payload):
        calls.append((operation, timeout, payload))
        clock[0] += 10
        if len(calls) < 3:
            raise GuestRefused("The Mac is busy with another operation; try again", code=BUSY)
        return {"ready": True}

    guest.handler = call
    assert vm._rpc("station-session-ensure", station=2, timeout=75) == {"ready": True}
    assert [timeout for _, timeout, _ in calls] == [75, 64.75, 54.5]
    assert all(payload == {"station": 2} for _, _, payload in calls)


def test_busy_retry_stops_at_the_call_deadline(firm, guest, monkeypatch):
    vm = firm.mac
    clock = [0.0]
    calls = []
    monkeypatch.setattr(mac_vm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        mac_vm.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )

    def busy(operation, *, timeout, **payload):
        calls.append(timeout)
        clock[0] += timeout
        raise GuestRefused("The Mac is busy with another operation; try again", code=BUSY)

    guest.handler = busy
    with pytest.raises(SandboxUnavailable, match="deadline"):
        vm._rpc("station-status", station=1, timeout=12)
    assert calls == [12]


@pytest.mark.parametrize("message", [
    "wrong account",
    # Only the guest's code makes a refusal busy, never what its message says.
    "The Mac is busy with another operation; try again",
])
def test_a_guest_refusal_without_the_busy_code_is_not_retried(firm, guest, message):
    vm = firm.mac
    calls = []

    def failure(operation, **payload):
        calls.append(operation)
        raise GuestRefused(message)

    guest.handler = failure
    with pytest.raises(GuestRefused, match=message) as raised:
        vm._rpc("station-status", station=1)
    assert raised.value.code is None
    assert calls == ["station-status"]


def _mac_main(monkeypatch, dispatch):
    """What the Mac guest controller's ``serve`` writes for ``dispatch``, as its process does."""
    monkeypatch.setattr(mac_vm_guest, "dispatch", dispatch)
    replies = io.BytesIO()
    mac_vm_guest.serve(io.BytesIO(json.dumps({"operation": "station-status"}).encode()), replies)
    return replies.getvalue().decode()


def _channel(reply, *, code=0):
    """The guest control channel to a controller process that writes ``reply`` and exits
    with ``code``, and the Mac's refusal codes."""
    from firm_sandbox.host_network import Boundary

    controller = [sys.executable, "-c", f"import sys; sys.stdout.write({reply!r}); "
                  f"sys.stderr.write('Traceback: KeyError'); sys.exit({code})"]
    network = SimpleNamespace(boundary=lambda **_: Boundary.ENFORCED)
    vm = SimpleNamespace(network=network, commands=SimpleNamespace(env=dict(os.environ)))
    return guest_control.control_request(
        vm, controller, "station-status", codes=mac_vm.MacVM.guest_codes
    )


def test_the_guest_controller_codes_its_busy_refusal_on_the_channel(firm, monkeypatch):
    """The real reply path: ``main`` codes a held lock, and the channel keeps the code."""

    def dispatch(request):
        raise mac_vm_guest.Busy("The Mac is busy with another operation; try again")

    reply = _mac_main(monkeypatch, dispatch)
    with pytest.raises(GuestRefused, match="busy") as raised:
        _channel(reply)
    assert raised.value.code == BUSY


def test_a_mac_controller_fault_is_no_reply_but_its_exit(firm, monkeypatch):
    """Only the controller's own refusals are replies; its bug ends the process instead."""

    def dispatch(request):
        return {}["a key a bug reads"]

    with pytest.raises(KeyError):
        _mac_main(monkeypatch, dispatch)
    # The process Python ends that way writes no reply and exits 1 with its traceback.
    with pytest.raises(SandboxUnavailable, match="Traceback: KeyError"):
        _channel("", code=1)


@pytest.mark.parametrize("code", ["station_busy", "disk_full", "unsettled", "BUSY"])
def test_a_refusal_code_the_mac_controller_does_not_define_is_no_reply(code):
    """A guest naming one of the host's own codes (or Linux's) is not trusted as one."""
    reply = json.dumps({"ok": False, "error": "refused", "code": code})
    with pytest.raises(SandboxUnavailable, match="does not define"):
        _channel(reply)


@pytest.mark.parametrize("count", [0, 3, 8])
def test_clone_records_the_image_account_inventory_once(firm, count):
    vm = firm.mac
    vm.record.unlink()
    make_image(vm.image, stations=count)
    vm._clone(vm.image)
    assert vm._state()["stations"] == count
    assert vm._state()["enrolled"] is bool(count)
    assert vm.stations == tuple(range(1, count + 1))
    assert vm.instance == vm.root / "lima/mac"
    assert (vm.instance / "disk").read_bytes() == b"image asset"
    save(vm.image / "image.json", marked_image(enrollment={"stations": 1}))
    assert len(vm.stations) == count


def test_a_mac_never_cloned_has_a_state_that_is_not_ready(firm, lima):
    vm = firm.mac
    vm.record.unlink()
    assert vm._state() == {"ready": False}
    assert vm.controller_installed() is False
    assert lima.calls == []  # nothing asked the guest


@pytest.mark.parametrize("same_volume", [True, False])
def test_image_files_are_cloned_on_one_volume_and_sparsely_copied_across(
    tmp_path, monkeypatch, same_volume
):
    source, destination = tmp_path / "disk", tmp_path / "copy" / "disk"
    source.write_bytes(b"image disk")
    destination.parent.mkdir()
    ran, copied = [], []
    commands = SimpleNamespace(run=lambda argv, **kwargs: ran.append(argv))
    monkeypatch.setattr(mac_vm, "copy_file", lambda *paths: copied.append(paths))
    if not same_volume:
        device = destination.parent.stat().st_dev
        real_stat = Path.stat
        monkeypatch.setattr(
            Path, "stat",
            lambda self, **kwargs: SimpleNamespace(st_dev=device + 1)
            if self == destination.parent else real_stat(self, **kwargs),
        )
    mac_vm.copy_image_file(commands, source, destination)
    if same_volume:
        assert ran == [["/bin/cp", "-c", str(source), str(destination)]] and copied == []
    else:
        # clonefile cannot cross volumes; the fallback is host_paths' sparse fcopyfile.
        assert ran == [] and copied == [(source, destination)]


def test_control_keys_are_owner_only_from_the_moment_they_exist(tmp_path, monkeypatch):
    source, destination = tmp_path / "user", tmp_path / "keys" / "user"
    source.write_text("synthetic-control-key")
    source.chmod(0o644)
    destination.parent.mkdir()
    created = []
    real_mkstemp = host_paths.tempfile.mkstemp

    def mkstemp(**kwargs):
        descriptor, name = real_mkstemp(**kwargs)
        created.append(os.fstat(descriptor).st_mode & 0o777)
        return descriptor, name

    monkeypatch.setattr(host_paths.tempfile, "mkstemp", mkstemp)
    mac_vm.copy_private_file(source, destination)
    assert destination.read_text() == "synthetic-control-key"
    assert destination.stat().st_mode & 0o777 == 0o600 and created == [0o600]
    assert [path.name for path in destination.parent.iterdir()] == ["user"]


@pytest.mark.parametrize("identity", [None, "", "wrong", "g" * 32])
def test_clone_refuses_invalid_image_identity_before_creating_guest(
    tmp_path, monkeypatch, identity
):
    image = tmp_path / "image"
    image.mkdir(mode=0o700)
    save(image / "image.json", marked_image(control_user="firmvm", image_id=identity))
    root = tmp_path / "firm"
    monkeypatch.setattr(mac_vm.shutil, "which", lambda _: LIMACTL)
    box = mac_vm.MacVM(settings(root, tmp_path), image=image)
    with pytest.raises(RequestRefused, match="image identity"):
        box._clone(image)
    assert not box.instance.exists()
