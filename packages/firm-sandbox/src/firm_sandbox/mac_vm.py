"""The shared Mac VM: clone, boot, shutdown and guest transport.

Station accounts and lease records share this machine; lease ownership belongs to
MacStation and lifecycle coordination to Sandbox.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path, PurePosixPath

import yaml

from .commands import (
    CommandError,
    Commands,
    VMStateError,
    lima_status,
    mac_sudo_command,
    parse_lima_list,
    resize_instance,
)
from .errors import Attempts, RequestRefused, SandboxUnavailable
from .guest_control import (
    GuestControl,
    GuestRefused,
    controller_digest,
    controller_files,
    files_intact,
    lifecycle,
    read_record,
    save,
    staged_install,
)
from .guest_results import MAC as MAC_RESULTS
from .host_network import HostNetwork
from .host_paths import UnsafeDirectory, atomic_write_bytes, copy_file, private_directory
from .lima_paths import lima_paths
from .mac_vm_guest import BUSY
from .models import VMSettings

INSTANCE = "mac"
CONTROL_USER = "firmvm"
CONTROLLER = "/usr/local/libexec/firm-controller.py"
PYTHON = "/usr/local/firm/bin/python3"
CONTROLLER_COMMAND = (PYTHON, "-I", CONTROLLER)
# The exit status a root script the owner's Mac tools run (``root_script``) refuses with,
# its reason the last line it writes to stderr: one no layer between gives. Python exits
# 1 for an uncaught exception and 2 for a usage error, sudo and limactl exit 1, ssh 255,
# a shell 126 or 127, and 128 and up after a signal. ``assets/mac-station-seal.py``
# defines the same status.
ROOT_SCRIPT_REFUSED = 3
BOOT_SCRIPT = "/usr/local/sbin/lima-macos-init.sh"
BOOT_AGENT = "/Volumes/cidata/lima-guestagent"
BOOT_DONE = "/var/run/lima-boot-done"
BOOT_POLL = 2
BOOT_GRACE = 10
# The one SSH connection every station's helper relay is a channel on, in the Mac's
# runtime. It is the VM's, not a station's: only stopping the VM closes it.
RELAY_MASTER = "relay.sock"
logger = logging.getLogger(__name__)


def require_image_identity(record):
    """An image identifier protects clone identity, independently of code versions."""
    identity = record.get("image_id") if isinstance(record, dict) else None
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{32}", identity):
        raise RequestRefused("Mac image record has no valid image identity")
    return record


def copy_image_file(commands, source: Path, destination: Path):
    """Copy one image file to the new path ``destination``, its holes kept as holes.

    On one volume ``cp -c`` clones it and costs no space. Across volumes there is nothing
    to clone, and older macOS ``cp -c`` refuses rather than copy, so the copy is a sparse
    ``fcopyfile`` of its own there.
    """
    if source.lstat().st_dev == destination.parent.stat().st_dev:
        commands.run(["/bin/cp", "-c", str(source), str(destination)], timeout=600)
    else:
        copy_file(source, destination)


def copy_private_file(source: Path, destination: Path):
    """Publish ``source``'s bytes at ``destination`` as an owner-only file from the start."""
    atomic_write_bytes(destination, source.read_bytes())


def root_script(vm, *argv, timeout):
    """What ``PYTHON -I *argv``, run as root in ``vm``'s guest, wrote to stdout.

    The one way the owner's Mac tools (``mac_enrollment``, ``mac_image``) run their own
    Python as root outside the guest controller, for scripts whose exit status is wholly
    theirs. A script that exits ``ROOT_SCRIPT_REFUSED`` refused: the Mac does not let the
    request apply as it stands, and that is ``RequestRefused`` with the reason it gave.
    Any other non-zero exit is the ``CommandError`` (``SandboxUnavailable``) of a guest
    command that failed. Not for a script that passes on another program's exit status,
    such as the platform installer's xcodebuild.
    """
    result = vm._shell(
        "/bin/zsh", "-c", mac_sudo_command(PYTHON, "-I", *argv), timeout=timeout, check=False
    )
    if not result.returncode:
        return result.stdout
    said = (result.stderr or b"").decode(errors="replace").strip()
    if result.returncode == ROOT_SCRIPT_REFUSED:
        raise RequestRefused(said.splitlines()[-1] if said else "The Mac refused the request")
    raise CommandError(f"A root script in the Mac failed ({result.returncode}): {said}")


class MacVM(GuestControl):
    """One retained macOS VM holding the firm's station accounts.

    ``commands`` runs Lima, ``network`` is the VM's host filter and proxy, and
    ``rpc_factory(vm)`` returns the guest controller call (see ``GuestControl``); each
    defaults to the real one. ``popen_factory`` starts each process that reaches into the
    guest: the real call's, and each station's helper relay. ``limactl`` names Lima's
    command instead of the one on the search path.
    """

    guest_instance = INSTANCE
    guest_controller_command = CONTROLLER_COMMAND
    guest_codes = frozenset({BUSY})
    guest_results = MAC_RESULTS

    def __init__(
        self,
        settings: VMSettings,
        image: Path | None = None,
        *,
        subnet="192.168.5.0/24",
        commands=None,
        network=None,
        rpc_factory=None,
        popen_factory=None,
        limactl: str | None = None,
    ):
        if settings.root.is_symlink():
            # The firm's directory as the host finds it, not an argument built wrongly.
            raise UnsafeDirectory(
                f"Unsafe host state directory: {settings.root} must be a real directory, "
                "not a link"
            )
        self.settings = settings
        self.root = settings.root
        self.firm_locks = settings.firm_locks
        self.paths = lima_paths(self.root, instance=INSTANCE)
        self.home = self.root / "lima"
        self.instance = self.home / INSTANCE
        self.ssh_config = self.paths.ssh_config
        self.socket_root = self.paths.runtime
        self.record = self.root / "vm.json"
        self.image = image.resolve() if image is not None else None
        self.lima = limactl or shutil.which("limactl")
        if not self.lima:
            raise SandboxUnavailable("Lima is not installed")
        if commands is None:
            env = {**os.environ, "LIMA_HOME": str(self.paths.home), "FIRM_REAL_LIMACTL": self.lima}
            for key in tuple(env):
                if "proxy" in key.lower():
                    env.pop(key)
            commands = Commands(env)
        self.commands = commands
        # Station sessions share one machine and one system proxy setting, so the proxy
        # attributes every Mac request to the Mac rather than asking for credentials.
        self.network = network if network is not None else HostNetwork(
            settings,
            self.commands,
            socket_root=self.socket_root,
            subnet=subnet,
            verify=self.paths.verify_runtime,
            proxy_role="mac",
            tooling_hosts=settings.tooling_hosts,
        )
        super().__init__(
            rpc_client=rpc_factory(self) if rpc_factory is not None else None,
            popen_factory=popen_factory,
        )

    def _lima(self, *args, **kwargs):
        # Every Lima command acts on whatever VM LIMA_HOME, the runtime, holds.
        self.paths.verify_runtime()
        return self.commands.run([self.lima, *args], **kwargs)

    def _state(self):
        # Before the first clone there is no record, and nothing is ready yet.
        if not self.record.exists():
            return {"ready": False}
        return read_record(self.record)

    def _running(self):
        if not self.instance.exists():
            return False
        if self.paths.projected and not self.paths.instance.exists():
            if self.paths.has_live_processes():
                raise SandboxUnavailable(
                    "VM runtime projection is missing while a host process is alive"
                )
            return False
        result = self._lima("list", "--json", INSTANCE)
        rows = parse_lima_list(result.stdout)
        if len(rows) != 1 or rows[0].get("name") != INSTANCE:
            raise SandboxUnavailable("Could not determine VM state")
        status = lima_status(rows[0])
        if status not in ("running", "stopped"):
            raise VMStateError(status)
        return status == "running"

    def ssh_port(self):
        """The one guest sshd endpoint targeted by every station lease tunnel."""
        return self.paths.ssh_port()

    def _apply_resources(self, state):
        """Give the existing guest the configured CPU and memory before it boots.

        The disk, its accounts and the rest of the boot policy are untouched, so a
        firm grows or shrinks its Mac by editing `[mac]` and restarting, rather than
        replacing a VM whose contents are the work itself.
        """
        if self._running():
            raise VMStateError("Running")
        resize_instance(self.instance, self.settings.cpus, self.settings.memory_gib)
        state = {
            **state,
            "cpus": self.settings.cpus,
            "memory_gib": self.settings.memory_gib,
        }
        save(self.record, state)
        return state

    @staticmethod
    def _image_stations(image):
        enrollment = read_record(image / "image.json").get("enrollment")
        if enrollment is None:
            return 0
        count = enrollment.get("stations")
        if type(count) is not int or not 1 <= count <= 8:
            raise RequestRefused("Image enrollment.stations must be between 1 and 8")
        return count

    @property
    def stations(self):
        """Account numbers recorded at clone, or the image inventory before cloning."""
        count = (
            self._recorded("stations", lambda count: type(count) is int and 0 <= count <= 8)
            if self.record.exists()
            else self._image_stations(self.image)
            if self.image is not None
            else 0
        )
        return tuple(range(1, count + 1))

    def enrolled(self):
        """Whether this VM was cloned from an image with sealed account enrollment."""
        if self.record.exists():
            return self._recorded("enrolled", lambda enrolled: type(enrolled) is bool)
        return self.image is not None and bool(self._image_stations(self.image))

    def _recorded(self, name, valid):
        """The record's ``name``, which every clone writes; a record without a ``valid``
        one, a missing one included, was not written by this release and is refused."""
        value = self._state().get(name)
        if not valid(value):
            raise RequestRefused(
                f"The Mac VM record {self.record} has no valid {name!r}: it was not written "
                "by this release of Firm"
            )
        return value

    def _rpc(self, operation, *, timeout=120, **payload):
        """Retry the guest's busy refusal within this call's one reply deadline.

        Only a refusal the guest coded ``BUSY`` is retried: its lock stayed held, so
        the same request may go through later. A busy guest at the deadline is
        ``SandboxUnavailable``, as any other reply that did not come in time.
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxUnavailable("Mac guest operation deadline exceeded")
            try:
                return super()._rpc(operation, timeout=remaining, **payload)
            except GuestRefused as exc:
                if exc.code != BUSY:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SandboxUnavailable(
                        "Mac guest operation deadline exceeded while the Mac stayed busy"
                    ) from exc
                time.sleep(min(0.25, remaining))

    def step_clock(self):
        """Give the Mac the host's time, as each Linux launch gives the Linux VM its own.

        Asked at every start and before each lease: the Mac reaches no time server and
        its clock stops with the VM, so a clone begins at the hour its image was sealed.
        """
        return self._rpc("step-clock", host_time=time.time())

    def _validate_config(self):
        """Refuse to boot an instance whose definition breaks the VM's isolation contract."""
        content = (self.instance / "lima.yaml").read_bytes()
        try:
            cfg = yaml.safe_load(content)
        except yaml.YAMLError as exc:
            raise SandboxUnavailable(f"Unreadable Mac VM configuration: {exc}") from exc
        if (
            not isinstance(cfg, dict)
            or cfg.get("os") != "Darwin"
            or cfg.get("vmType") != "vz"
            or cfg.get("networks") != [{"lima": "user-v2"}]
            or cfg.get("mounts")
            or cfg.get("additionalDisks")
            or cfg.get("plain") is not True
            or cfg.get("propagateProxyEnv") is not False
        ):
            raise RequestRefused(
                "VM configuration does not match its isolated network/storage contract"
            )
        ssh = cfg.get("ssh", {})
        if not isinstance(ssh, dict) or any(
            ssh.get(k) is not False
            for k in ("loadDotSSHPubKeys", "forwardAgent", "forwardX11", "forwardX11Trusted")
        ):
            raise RequestRefused("VM SSH forwarding or owner-key loading is not disabled")

    def _image_base(self, image):
        private_directory(image)
        metadata = require_image_identity(read_record(image / "image.json"))
        self._image_stations(image)
        if metadata.get("control_user") != CONTROL_USER:
            raise RequestRefused("Unsupported macOS VM image")
        base = image / "lima" / "base"
        private_directory(image / "lima")
        private_directory(base)
        listing = self.commands.run(
            [self.lima, "list", "--json", "base"], env={"LIMA_HOME": str(image / "lima")}
        )
        rows = parse_lima_list(listing.stdout)
        if len(rows) != 1 or lima_status(rows[0]) != "stopped":
            raise RequestRefused("Base image must be stopped before cloning")
        return base

    def _clone(self, image):
        metadata = require_image_identity(read_record(image / "image.json"))
        count = self._image_stations(image)
        base = self._image_base(image)
        private_directory(self.home)
        self.instance.mkdir(mode=0o700)
        for name in ("disk", "disk.patched", "vz-aux", "vz-hwmodel", "lima-version"):
            source = base / name
            info = source.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise RequestRefused(f"Image asset is not a regular file: {name}")
            copy_image_file(self.commands, source, self.instance / name)
        # Empty identity triggers Lima's supported fresh VZMacMachineIdentifier.
        (self.instance / "vz-identifier").touch()
        key_dir = self.home / "_config"
        private_directory(key_dir)
        source_key_dir = image / "lima" / "_config"
        # One the owner left open is refused as it is (``UnsafeDirectory``).
        if not private_directory(source_key_dir, create=False, others_may_read=True):
            raise RequestRefused(f"The Mac image has no control key directory: {source_key_dir}")
        for name in ("user", "user.pub"):
            source = image / "lima" / "_config" / name
            info = source.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o022
                or (key_dir / name).is_symlink()
            ):
                raise RequestRefused("Image control keys must be owner-controlled regular files")
            copy_private_file(source, key_dir / name)
        try:
            cfg = yaml.safe_load((base / "lima.yaml").read_text())
        except yaml.YAMLError as exc:
            raise RequestRefused(f"Unreadable Mac image configuration: {exc}") from exc
        # Construct the complete boot policy; do not inherit provisioning hooks,
        # exports, arbitrary sockets, or user-provided NICs from the template.
        cfg = {k: cfg[k] for k in ("os", "arch", "vmType", "images", "disk", "user")}
        cfg.update(
            cpus=self.settings.cpus,
            memory=f"{self.settings.memory_gib}GiB",
            mounts=[],
            plain=True,
            propagateProxyEnv=False,
            networks=[{"lima": "user-v2"}],
            hostResolver={"enabled": False},
            video={"display": "default"},
            audio={"device": "none"},
            ssh={
                "loadDotSSHPubKeys": False,
                "forwardAgent": False,
                "forwardX11": False,
                "forwardX11Trusted": False,
            },
        )
        (self.instance / "lima.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
        save(
            self.record,
            {
                "firm_id": self.settings.firm_id,
                "image": str(image),
                "created_with_release": metadata["created_with_release"],
                "image_id": metadata["image_id"],
                "stations": count,
                "enrolled": bool(count),
                "generation": uuid.uuid4().hex,
                "cpus": self.settings.cpus,
                "memory_gib": self.settings.memory_gib,
                "ready": False,
            },
        )

    def _shell(self, *args, **kwargs):
        return self._lima("shell", "--tty=false", "--workdir=/", INSTANCE, *args, **kwargs)

    def boot_script_installed(self):
        """Whether up can leave the machine's boot script untouched."""
        return self._boot_script_intact(self._boot_script_source())

    @staticmethod
    def _boot_script_source():
        return Path(__file__).with_name("assets").joinpath("lima-macos-init.sh").read_bytes()

    def _boot_script_intact(self, content):
        digest = hashlib.sha256(content).hexdigest()
        probe = self._shell(
            "/bin/sh",
            "-c",
            f'/usr/bin/stat -f "%Su:%Sg:%Lp" {BOOT_SCRIPT} && /usr/bin/shasum -a 256 {BOOT_SCRIPT}',
            check=False,
            timeout=30,
        )
        installed = probe.stdout.decode(errors="replace").split()
        return probe.returncode == 0 and installed[:2] == ["root:wheel:755", digest]

    def _ensure_boot_script(self):
        """Repair the init script's bytes and metadata on every successful up."""
        content = self._boot_script_source()
        if self._boot_script_intact(content):
            return
        # Publish complete bytes and metadata together; sync before up can fail and
        # its caller power off the guest. The control account's only passwordless sudo
        # is the controller itself, so root comes from its password file, as the
        # controller install's does.
        script = f"""set -eu
temporary=$(/usr/bin/mktemp /usr/local/sbin/.lima-macos-init.XXXXXX)
trap '/bin/rm -f "$temporary"' EXIT
/bin/cat > "$temporary" <<'FIRM_BOOT_SCRIPT'
{content.decode()}FIRM_BOOT_SCRIPT
/usr/sbin/chown root:wheel "$temporary"
/bin/chmod 755 "$temporary"
/bin/mv -f "$temporary" {BOOT_SCRIPT}
/bin/sync
"""
        self._shell("/bin/zsh", "-c", mac_sudo_command("/bin/sh", "-c", script), timeout=60)

    def _watch_boot(self, finished):
        """One best-effort rescue while Lima waits; never retry an uncertain exec."""
        ready_since = None
        condition = f"[ -x {BOOT_AGENT} ] && [ ! -e {BOOT_DONE} ]"
        while not finished.wait(BOOT_POLL):
            try:
                probe = self._shell(
                    "/bin/sh",
                    "-c",
                    condition,
                    check=False,
                    timeout=5,
                )
            except (CommandError, OSError, subprocess.TimeoutExpired):
                ready_since = None
                continue
            if finished.is_set():
                return
            if probe.returncode:
                ready_since = None
                continue
            now = time.monotonic()
            if ready_since is None:
                ready_since = now
            if now - ready_since < BOOT_GRACE:
                continue
            # Recheck in the guest immediately before exec in case normal init
            # finished during the grace period or between SSH calls.
            logger.warning("Mac boot marker is absent; attempting fake-cloud-init once")
            try:
                self._shell(
                    "/bin/zsh",
                    "-c",
                    f"{condition} && {mac_sudo_command(BOOT_AGENT, 'fake-cloud-init')}",
                    timeout=30,
                )
            except (CommandError, OSError, subprocess.TimeoutExpired) as exc:
                logger.warning("Mac boot recovery attempt failed: %s", exc)
            return

    def _start(self):
        finished = threading.Event()
        watcher = threading.Thread(target=self._watch_boot, args=(finished,), name="mac-boot")
        watcher.start()
        try:
            self._lima("start", "--tty=false", INSTANCE, timeout=180)
        finally:
            finished.set()
            # The watcher must stop issuing calls before up's failure/shutdown path.
            watcher.join()

    def _controller_intact(self, files: dict[str, bytes]) -> bool:
        """Whether the guest still holds the controller files the host recorded installing.

        A boot that fails after the install can power the VM off before the files reach
        its disk; the recorded digest must not keep a later boot from repairing that.
        """
        result = self._shell("/usr/bin/shasum", "-a", "256", *files, check=False, timeout=30)
        return result.returncode == 0 and files_intact(result.stdout, files)

    def _controller_source(self):
        """The controller files to install, by guest path, and the digest an install records.

        The controller, and beside it the decoder it loads by path, both root-owned.
        """
        files = controller_files(Path(__file__).with_name("mac_vm_guest.py"), CONTROLLER)
        return files, controller_digest(files, Path(__file__))

    def controller_installed(self):
        """Whether the guest already holds this host's controller, so ``up`` installs nothing.

        The install writes the whole machine, so a caller that may not meet a lease asks
        this before deciding how much of the Mac it has to lock.
        """
        files, digest = self._controller_source()
        return self._state().get("controller_digest") == digest and self._controller_intact(files)

    def _install_controller(self):
        files, digest = self._controller_source()
        if self.controller_installed():
            return
        staged = {path: f"/Users/firmvm/{PurePosixPath(path).name}" for path in files}
        for path, content in files.items():
            with tempfile.NamedTemporaryFile(suffix=".py") as snapshot:
                snapshot.write(content)
                snapshot.flush()
                self._lima("copy", snapshot.name, f"{INSTANCE}:{staged[path]}")
        # Only the controller is run; station workers read the decoder as their account.
        # The control account's home is its own (0700), so no station can swap a staged
        # file between the check and the install.
        installs = staged_install(
            files, staged, checksum="/usr/bin/shasum -a 256", install="/usr/bin/install",
            group="wheel",
        )
        script = f"""set -eu
trap '/bin/rm -f /Users/firmvm/install-controller.sh' EXIT
/usr/bin/install -d -m 755 -o root -g wheel /usr/local/libexec /etc/sudoers.d
{installs}
/usr/bin/install -d -m 700 -o root -g wheel /var/db/firm
printf '%s\\n' 'firmvm ALL=(root) NOPASSWD: {" ".join(CONTROLLER_COMMAND)}' > /etc/sudoers.d/firm
/bin/chmod 440 /etc/sudoers.d/firm
/usr/sbin/visudo -cf /etc/sudoers.d/firm
/bin/rm {" ".join(staged.values())}
/bin/sync
"""
        # The sync: the host records this install as done below, so it must be on the
        # guest's disk before a failed boot's power-off can follow. The install is the
        # last thing that needs the password file as it is: a fresh clone's own control
        # password is made afterwards, through the controller's passwordless sudo, so an
        # interrupted rotation is finished the same way and never blocks a reinstall.
        with tempfile.NamedTemporaryFile(mode="w", suffix=".sh") as file:
            file.write(script)
            file.flush()
            self._lima("copy", file.name, f"{INSTANCE}:/Users/firmvm/install-controller.sh")
        self._shell(
            "/bin/zsh",
            "-c",
            mac_sudo_command("/bin/zsh", "/Users/firmvm/install-controller.sh"),
            timeout=240,
        )
        state = self._state()
        state["controller_digest"] = digest
        save(self.record, state)

    @lifecycle(exclusive=True)
    def up(self, *, checkpoint=lambda: None):
        """Clone the image on first use, boot behind the host filter and initialize the guest.

        ``checkpoint`` runs before the boot and on each side of Lima's start. An
        exception from it abandons the boot; once the start was attempted, the VM and
        its filter are powered off first.
        """
        checkpoint()
        # Preserve the identity of an existing clone.
        if self.record.exists():
            state = require_image_identity(self._state())
            if self.image is not None:
                metadata = require_image_identity(read_record(self.image / "image.json"))
                if state.get("image_id") != metadata["image_id"]:
                    raise RequestRefused("Retained VM image identity changed; use mac-replace")
        private_directory(self.root)
        private_directory(self.network.paths["scratch"])
        self.paths.prepare()
        if self.record.exists():
            state = require_image_identity(self._state())
            if state.get("firm_id") != self.settings.firm_id:
                raise RequestRefused("VM record belongs to another firm identity")
            if self.image is not None and self.image != Path(state["image"]):
                raise RequestRefused("Use mac-replace, or replace, to change the VM image")
            if (state["cpus"], state["memory_gib"]) != (
                self.settings.cpus,
                self.settings.memory_gib,
            ):
                state = self._apply_resources(state)
        else:
            if self.instance.exists():
                raise SandboxUnavailable("Incomplete VM clone exists; inspect it before recovery")
            try:
                self._clone(self.image)
                self.paths.synchronize()
            except BaseException:
                # A clone has never booted before its control record is published.
                if not self.record.exists() and self.instance.is_dir():
                    shutil.rmtree(self.instance)
                raise
        self._validate_config()
        if self._running():
            if not self.network.ready():
                raise SandboxUnavailable("VM network boundary is unavailable; stop the VM")
        else:
            self.network.stop()
            self.network.write_configuration()
            self.network.start()
            # Lima must reuse our filtered user-v2 endpoint. Its marker names the
            # network process, never this runtime, and exists only at boot.
            try:
                self.network.publish_lima_pid()
                checkpoint()
                self._start()
                checkpoint()
                if not self.network.ready():
                    raise SandboxUnavailable("Filtered guest NIC did not become ready")
                self.paths.synchronize()
                self.paths.mark_running()
            except BaseException as exc:
                # Every step of the power-off is attempted, whatever an earlier one raised,
                # and the failed boot stays the failure reported.
                cleanup = Attempts("The failed boot's power-off did not finish")
                with cleanup.step():
                    self._lima("stop", "--force", "--tty=false", INSTANCE, check=False)
                with cleanup.step():
                    self.paths.preserve_logs()
                with cleanup.step():
                    self.network.stop()
                cleanup.finish(after=exc)
                raise
            finally:
                self.network.paths["pid"].unlink(missing_ok=True)
        return self._ready_guest()

    def _ready_guest(self):
        """The end of every boot, once the VM runs behind its filter: install what the
        guest runs, then bring its controller to this firm's state."""
        self._install_controller()
        self._ensure_boot_script()
        # Restated on every boot: the machine's system proxy and the SSH sessions' proxy
        # environment both name this VM's proxy, the guest's only way out.
        self._rpc(
            "initialize",
            firm_id=self.settings.firm_id,
            proxy={"host": self.network.gateway, "port": self.network.proxy_port},
        )
        # A password change an earlier call left half done is finished here, through the
        # controller's passwordless sudo, before anything asks for a recorded password.
        self._rpc("settle-credentials", timeout=400)
        if not self._state().get("ready"):
            # A fresh clone gets its own control password; SSH password login stays
            # disabled and no owner key enters the VM. Journaled: a retry finishes it.
            self._rpc("rotate-control-password", timeout=400)
        state = require_image_identity(self._state())
        state["ready"] = True
        save(self.record, state)
        return self.info()

    @lifecycle(exclusive=True)
    def down(self):
        """Stop the guest gracefully while its filter answers; power off a stopped or Broken VM."""
        self.paths.verify_runtime()
        try:
            running = self._running()
        except VMStateError:
            running = False
        if not running:
            return self.force_down()
        self.network.paths["pid"].unlink(missing_ok=True)
        if self.network.ready():
            try:
                self._lima("stop", "--tty=false", INSTANCE, timeout=30)
            except (CommandError, subprocess.TimeoutExpired):
                # Lima's graceful stop failed or did not finish: power it off.
                self._lima("stop", "--force", "--tty=false", INSTANCE, timeout=30)
        else:
            self._lima("stop", "--force", "--tty=false", INSTANCE, timeout=30)
        self._settle_stopped(Attempts("Mac VM did not stop"))
        return {"running": False}

    def force_down(self):
        """Power off first, without waiting for the ordinary lifecycle lock.

        Once nothing forbids sending the stop, every step is attempted whatever an
        earlier one raised: the power-off, its confirmation and the filter's stop.
        """
        # No stop is sent into a runtime that may hold another firm's VM.
        self.paths.verify_runtime()
        # A removal interrupted after the instance went leaves only the record; there is
        # no configuration left to check and nothing to stop, and remove() must repeat.
        if self.record.exists() and self.instance.exists():
            self._validate_config()
        attempts = Attempts("Mac VM emergency shutdown requires attention")
        if self.instance.exists() or self.paths.has_live_processes():
            with attempts.step():
                self._lima("stop", "--force", "--tty=false", INSTANCE, timeout=30)
        self._settle_stopped(attempts)
        return {"running": False}

    def _close_relay_master(self):
        """Close the SSH master the stations' helper relays share, once the guest is down.

        Stations 1 to 8 multiplex their relays on it, so a station's release never
        closes it. Left running, it keeps Lima's ssh.config in its command line and
        reads as a live VM host process to ``verify_stopped``. Never raises: nothing
        here may block a stop.
        """
        master = self.socket_root / RELAY_MASTER
        if not os.path.lexists(master):
            return
        try:
            subprocess.run(
                ["/usr/bin/ssh", "-F", "/dev/null", "-S", str(master), "-O", "exit", "lima-mac"],
                capture_output=True, check=False, timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("Mac relay master did not close: %s", type(exc).__name__)
        try:
            master.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Mac relay master socket was not removed: %s", type(exc).__name__)

    def _settle_stopped(self, attempts):
        """Confirm the guest stopped and stop its filter, each a step of ``attempts``,
        then finish it. The running record goes only once both did."""
        self._close_relay_master()
        confirmed = filtered = False
        with attempts.step():
            self.paths.verify_stopped(self._running)
            # Before the filter is stopped: a filter that refuses to stop must not cost
            # the logs of a VM that did.
            self.paths.preserve_logs()
            confirmed = True
        with attempts.step():
            self.network.paths["pid"].unlink(missing_ok=True)
            self.network.stop()
            filtered = True
        if confirmed and filtered:
            with attempts.step():
                self.paths.mark_stopped()
        attempts.finish()

    @lifecycle(exclusive=True)
    def remove(self):
        """Discard the shared disk and its VM record."""
        self.down()
        self.paths.verify_stopped(self._running)
        self.paths.prepare()
        if self.instance.exists():
            self._lima("delete", "--force", "--tty=false", INSTANCE, timeout=120)
        if self.paths.instance.exists():
            raise SandboxUnavailable("Mac VM was not removed")
        self.paths.remove_instance()
        self.record.unlink(missing_ok=True)
        return {"removed": True}
