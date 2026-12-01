"""Linux VM driver: the retained VM holding every role's home, Docker daemon and file server.

Lima instance ``linux``. This module owns the disk, the packet filter, the guest
controller's installation and the one-request control channel to it. No host
directory is mounted into the guest.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import yaml

from . import linux_base
from .commands import (
    CommandError,
    Commands,
    VMStateError,
    lima_status,
    parse_lima_list,
    resize_instance,
)
from .errors import HOST_FAILURES, Attempts, RequestRefused, SandboxError, SandboxUnavailable
from .export_unpack import StreamBroken, unpack
from .guest_control import (
    GuestControl,
    controller_digest,
    controller_files,
    files_intact,
    lifecycle,
    read_record,
    save,
    staged_install,
)
from .guest_results import LINUX as LINUX_RESULTS
from .host_network import HostNetwork
from .host_paths import (
    UnsafeDirectory,
    atomic_write_bytes,
    atomic_write_text,
    private_directory,
    read_private_text,
)
from .lima_paths import lima_paths
from .linux_vm_guest import UNSETTLED
from .models import VMSettings
from .packet_policy import usernet_subnet
from .release import release_identifier

INSTANCE = "linux"
IMAGE = Path(__file__).with_name("assets") / "linux-vm.yaml"
PYTHON = "/usr/bin/python3"
CONTROLLER = "/usr/local/libexec/firm-controller.py"
PROVISION_MARKER = "/run/firm-provisioned"
# The guest's first-boot output: Lima's boot script and the image's provisioning
# script write to the first, cloud-init itself to the second.
PROVISION_LOGS = ("/var/log/cloud-init-output.log", "/var/log/cloud-init.log")
# At most this much of the end of each guest log is kept on the host.
PROVISION_LOG_LIMIT = "4M"
CONTROLLER_COMMAND = (PYTHON, "-I", CONTROLLER)
# ${SUDO_USER} is the control user, known only inside the guest; _install_controller
# substitutes it for this placeholder without expanding $msg or $programname there.
CONTROL_USER_PLACEHOLDER = "@CONTROL_USER@"
# rsyslog's $msg for the control user's successful controller call, exactly: the leading
# space is the syslog separator's, the two after the colon are sudo-rs's empty TTY field.
CONTROLLER_SUDO_LINE = (
    f" {CONTROL_USER_PLACEHOLDER} :  PWD=/ ; USER=root ; COMMAND={' '.join(CONTROLLER_COMMAND)}"
)
# The guest's rsyslog rule, one line: drop sudo's line only when it equals that one, and
# the session lines around every sudo (they carry no command, so cannot be attributed).
# A denied call, extra arguments or any other command differs and is still logged.
# Equality, not re_match: RainerScript rejects a `\.` escape, which silences auth.log.
QUIET_CONTROLLER_SUDO = (
    f"if $programname == 'sudo' and ($msg == '{CONTROLLER_SUDO_LINE}' "
    "or $msg contains 'pam_unix(sudo:session)') then stop"
)


EXPORT_EXIT_TIMEOUT = 60  # After the stream ends, the guest controller only exits.
EXPORT_BOUNDARY_INTERVAL = 5.0
# The copy stops once the destination volume has less than this free. Holes in the
# guest's files arrive as real zeros, so nothing else bounds what an export writes.
EXPORT_FREE_SPACE_RESERVE = 2 * 1024**3


class _BoundaryStream:
    """The export's tar stream, read only while the VM's network boundary holds and the
    host volume it is unpacked onto keeps a reserve free.

    An export can run for minutes beside working roles; once the filter is lost the
    copy stops rather than finishing from a guest whose boundary is gone, and a guest
    tree larger than the host can hold stops it before the host volume fills.
    """

    def __init__(self, stream, network, destination):
        self.stream, self.network, self.destination = stream, network, destination
        self.checked = time.monotonic()

    def read(self, size=-1):
        if time.monotonic() - self.checked >= EXPORT_BOUNDARY_INTERVAL:
            if not self.network.ready():
                raise SandboxUnavailable("VM network boundary was lost during the export")
            if shutil.disk_usage(self.destination).free < EXPORT_FREE_SPACE_RESERVE:
                raise SandboxUnavailable(
                    f"Export stopped: less than {EXPORT_FREE_SPACE_RESERVE // 1024**3} GiB "
                    f"is free on the volume holding {self.destination}"
                )
            self.checked = time.monotonic()
        return self.stream.read(size)


def _validate_image(path: Path) -> dict:
    try:
        config = yaml.safe_load(read_private_text(path))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError("Unable to read the Linux VM image configuration") from exc
    if not isinstance(config, dict):
        raise ValueError("Linux VM image must contain a mapping")
    containerd = config.get("containerd")
    if not isinstance(containerd, dict):
        raise ValueError("Linux VM image must define containerd policy")
    if (
        config.get("os") != "Linux"
        or config.get("arch") != "aarch64"
        or config.get("vmType") != "vz"
        or config.get("networks") != [{"lima": "user-v2"}]
        or config.get("mounts")
        or config.get("propagateProxyEnv") is not False
        or containerd.get("system") is not False
        or containerd.get("user") is not False
    ):
        raise ValueError("Linux VM image violates its isolated VM policy")
    ssh = config.get("ssh", {})
    if any(
        ssh.get(key) is not False
        for key in ("loadDotSSHPubKeys", "forwardAgent", "forwardX11", "forwardX11Trusted")
    ):
        raise ValueError("Linux VM SSH forwarding must be disabled")
    return config


class LinuxVM(GuestControl):
    """One retained Linux VM per firm; roles, their daemons and the shared trees live here."""

    guest_instance = INSTANCE
    guest_controller_command = CONTROLLER_COMMAND
    guest_codes = frozenset({UNSETTLED})
    guest_results = LINUX_RESULTS

    def __init__(
        self,
        settings: VMSettings,
        *,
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
        self.home = self.paths.durable_home
        self.instance = self.paths.durable_instance
        self.ssh_config = self.paths.ssh_config
        self.socket_root = self.paths.runtime
        self.record = self.root / "vm.json"
        self.provision_log = self.root / "provision.log"
        self.lima = limactl or shutil.which("limactl")
        if not self.lima:
            raise SandboxUnavailable("Lima is not installed")
        # A stable private /24 per firm so Lima's network and the packet policy agree.
        subnet_octet = 16 + int(hashlib.sha256(str(self.root).encode()).hexdigest()[:4], 16) % 200
        self.subnet = f"192.168.{subnet_octet}.0/24"
        if self.record.exists():
            # A stopped firm can move; its retained guest keeps its original network.
            recorded = self._state()
            subnet = recorded.get("subnet") if isinstance(recorded, dict) else None
            try:
                self.subnet = usernet_subnet(subnet)
            except ValueError:
                raise SandboxUnavailable(
                    f"Linux VM record names no private IPv4 /24 subnet: {self.record}"
                ) from None
        env = {**os.environ, "LIMA_HOME": str(self.paths.home), "FIRM_REAL_LIMACTL": self.lima}
        for key in tuple(env):
            if "proxy" in key.lower():
                env.pop(key)
        self.commands = Commands(env)
        self.network = HostNetwork(
            settings,
            self.commands,
            # Lima resolves user-v2 endpoints below LIMA_HOME; the filter must use the
            # same short runtime root or Lima boots with an unfiltered endpoint.
            socket_root=self.paths.runtime,
            subnet=self.subnet,
            verify=self.paths.verify_runtime,
            tooling_hosts=settings.tooling_hosts,
        )

    def _lima(self, *args: str, **kwargs):
        # Every Lima command acts on whatever VM LIMA_HOME, the runtime, holds.
        self.paths.verify_runtime()
        return self.commands.run([self.lima, *args], **kwargs)

    def _shell(self, *args: str, **kwargs):
        return self._lima("shell", "--tty=false", "--workdir=/", INSTANCE, *args, **kwargs)

    def _running(self) -> bool:
        if not self.paths.instance.exists():
            if self.paths.has_live_processes():
                raise SandboxUnavailable("VM runtime is missing while its host process is alive")
            return False
        rows = parse_lima_list(self._lima("list", "--json", INSTANCE).stdout)
        if len(rows) != 1 or rows[0].get("name") != INSTANCE:
            raise SandboxUnavailable("Could not determine Linux VM state")
        status = lima_status(rows[0])
        if status not in ("running", "stopped"):
            raise VMStateError(status)
        return status == "running"

    def _state(self) -> dict:
        if not self.record.exists():
            return {"ready": False}
        return read_record(self.record)

    def _validate_existing(self) -> None:
        state = self._state()
        # This digest records the template the retained VM was created from.
        # New VMs may use a different template.
        if state.get("firm_id") != self.settings.firm_id:
            raise RequestRefused("VM record belongs to another firm identity")
        if state.get("subnet") != self.subnet:
            raise RequestRefused("Use the recorded Linux VM subnet")
        if (
            state.get("cpus") != self.settings.cpus
            or state.get("memory_gib") != self.settings.memory_gib
        ):
            # The roles' homes are the VM's contents, so resizing edits the stopped
            # guest's definition rather than asking for a replacement.
            if self._running():
                raise VMStateError("Running")
            resize_instance(self.instance, self.settings.cpus, self.settings.memory_gib)
            save(
                self.record,
                {
                    **state,
                    "cpus": self.settings.cpus,
                    "memory_gib": self.settings.memory_gib,
                },
            )

    def _prepare_network_definition(self) -> None:
        """Make Lima's user-v2 gateway match this VM's filtered usernet."""
        path = self.paths.home / "_config" / "networks.yaml"
        try:
            config = yaml.safe_load(read_private_text(path))
        except FileNotFoundError:
            config = {}
        except (OSError, ValueError, yaml.YAMLError) as exc:
            raise SandboxUnavailable("Invalid Lima network definition") from exc
        if not isinstance(config, dict):
            raise SandboxUnavailable("Invalid Lima network definition")
        networks = config.setdefault("networks", {})
        if not isinstance(networks, dict):
            raise SandboxUnavailable("Invalid Lima network definitions")
        usernet = networks.setdefault("user-v2", {})
        if not isinstance(usernet, dict):
            raise SandboxUnavailable("Invalid Lima user-v2 network definition")
        usernet.update(
            {
                "mode": "user-v2",
                "gateway": self.network.subnet.replace("0/24", "1"),
                "netmask": "255.255.255.0",
            }
        )
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write_text(path, yaml.safe_dump(config, sort_keys=False))

    def _prepare(self, *, checkpoint=lambda: None) -> None:
        private_directory(self.root)
        private_directory(self.network.paths["scratch"])
        _validate_image(IMAGE)
        private_directory(self.home)
        self.paths.prepare()
        if self.record.exists():
            self._validate_existing()
            if not self.instance.exists():
                raise SandboxUnavailable("Linux VM record exists but its VM is missing")
            self._prepare_network_definition()
            return
        if self.instance.exists() or self.paths.instance.exists():
            raise SandboxUnavailable("Incomplete Linux VM exists; inspect it before recovery")
        base = linux_base.base_image(self.lima, checkpoint)
        self._lima(
            "create",
            f"--name={INSTANCE}",
            f"--cpus={self.settings.cpus}",
            f"--memory={self.settings.memory_gib}",
            f"--disk={self.settings.disk_gib}",
            "--mount-none",
            "--plain",
            "--tty=false",
            f'--set=.images = {json.dumps([{"location": str(base), "arch": "aarch64"}])}',
            str(IMAGE),
            timeout=600,
        )
        if self._running():
            raise SandboxUnavailable("New Linux VM unexpectedly started during creation")
        self.paths.adopt_stopped_instance()
        self._prepare_network_definition()
        save(
            self.record,
            {
                "firm_id": self.settings.firm_id,
                "generation": uuid.uuid4().hex,
                "created_with_release": release_identifier(),
                "image_id": hashlib.sha256(IMAGE.read_bytes()).hexdigest(),
                "base_image": {
                    "key": base.stem,
                    "built": datetime.fromtimestamp(base.stat().st_mtime, UTC).isoformat(),
                },
                "cpus": self.settings.cpus,
                "memory_gib": self.settings.memory_gib,
                "disk_gib": self.settings.disk_gib,
                "subnet": self.subnet,
                "ready": False,
            },
        )

    def _controller_intact(self, files: dict[str, bytes]) -> bool:
        """Whether the guest still holds the controller files the host recorded installing.

        Power loss before the install reaches disk can leave an empty controller.
        Verify the guest files before trusting the recorded digest so the next boot
        repairs an incomplete install.
        """
        result = self._shell("/usr/bin/sha256sum", *files, check=False, timeout=30)
        return result.returncode == 0 and files_intact(result.stdout, files)

    def _install_controller(self) -> None:
        # The controller, and beside it the decoder it loads by path, both root-owned.
        files = controller_files(Path(__file__).with_name("linux_vm_guest.py"), CONTROLLER)
        digest = controller_digest(files, Path(__file__))
        recorded = self._state().get("controller_digest") == digest
        if recorded and self._controller_intact(files):
            return
        # A schema/code change requires stopped roles; setup runs on a fresh VM or before
        # the next launch after guest controller updates. A controller that did not survive
        # its install has no runs to ask about and could not answer.
        if (
            not recorded
            and self._state().get("ready")
            and any(r["running"] for r in self._rpc("runs"))
        ):
            raise RequestRefused("Stop running roles before updating the guest controller")
        # The control user's private directory prevents another role from swapping
        # the controller between checksum verification and the privileged install.
        staging = self._shell(
            "/usr/bin/mktemp", "-d", "/tmp/firm-controller.XXXXXXXXXX", timeout=30,
        ).stdout.decode().strip()
        if not re.fullmatch(r"/tmp/firm-controller\.[A-Za-z0-9]{10}", staging):
            raise SandboxUnavailable("Invalid controller staging directory")
        staged = {path: f"{staging}/{PurePosixPath(path).name}" for path in files}
        try:
            for path, content in files.items():
                with tempfile.NamedTemporaryFile(suffix=".py") as snapshot:
                    snapshot.write(content)
                    snapshot.flush()
                    self._lima("copy", snapshot.name, f"{INSTANCE}:{staged[path]}")
            installs = staged_install(
                files, staged, checksum="sha256sum", install="install", group="root"
            )
            script = f"""set -eu
install -d -m 755 -o root -g root /usr/local/libexec /etc/sudoers.d
{installs}
install -d -m 700 -o root -g root /var/lib/firm
printf '%s\\n' "${{SUDO_USER:?}} ALL=(root) NOPASSWD: {" ".join(CONTROLLER_COMMAND)}" \\
    > /etc/sudoers.d/firm
chmod 440 /etc/sudoers.d/firm
visudo -cf /etc/sudoers.d/firm
rm -f {" ".join(staged.values())}
# QUIET_CONTROLLER_SUDO explains what this rule drops and why sudoers cannot.
cat > /etc/rsyslog.d/10-firm.conf <<'RSYSLOG'
{QUIET_CONTROLLER_SUDO}
RSYSLOG
sed -i "s/{CONTROL_USER_PLACEHOLDER}/${{SUDO_USER:?}}/" /etc/rsyslog.d/10-firm.conf
# As visudo does for sudoers: a rule rsyslog cannot parse stops auth.log altogether.
if ! rsyslogd -N1 >/dev/null 2>&1; then
    rm -f /etc/rsyslog.d/10-firm.conf
    echo 'rsyslog refused the firm rule' >&2
    exit 1
fi
install -d -m 755 -o root -g root /etc/systemd/journald.conf.d
printf '[Journal]\\nSystemMaxUse=500M\\n' > /etc/systemd/journald.conf.d/firm.conf
systemctl restart rsyslog systemd-journald
# The host records this install as done: it must be on disk before a power-off can follow.
sync
"""
            self._shell("/usr/bin/sudo", "-n", "bash", "-c", script, timeout=60)
        finally:
            self._shell("/bin/rm", "-rf", "--", staging, check=False, timeout=30)
        state = self._state()
        state["controller_digest"] = digest
        save(self.record, state)

    def _verify_guest_ready(self, *, require_provision_marker: bool) -> None:
        """Confirm first-boot provisioning and required runtime commands.

        New or previously unready guests must produce a marker from this boot's Lima
        provisioning script. Compatible guests created by older recipes have no marker,
        so their installed commands are checked directly instead.
        """
        if require_provision_marker:
            marker = self._shell(
                "/bin/bash",
                "-c",
                f"test -f {PROVISION_MARKER}",
                check=False,
                timeout=30,
            )
            if marker.returncode:
                raise SandboxUnavailable("Linux guest provisioning did not complete")
        dependencies = self._shell(
            "/bin/bash",
            "-c",
            linux_base.GUEST_DEPENDENCY_CHECK,
            check=False,
            timeout=30,
        )
        if dependencies.returncode:
            raise SandboxUnavailable(
                "Linux VM is missing required runtime or file-server dependencies"
            )

    def _keep_provision_log(self) -> str:
        """Copy the guest's first-boot logs to the host, and say where they are.

        They live on the guest disk, which the host cannot read and a discard deletes,
        so a failed first boot copies them while the guest still runs, before it powers
        off. Best effort: a guest that cannot answer leaves only Lima's host-side logs.
        """
        try:
            result = self._shell(
                "/usr/bin/sudo", "-n", "/usr/bin/tail", "-c", PROVISION_LOG_LIMIT,
                *PROVISION_LOGS, check=False, timeout=30,
            )
            if not result.stdout:
                return "its guest logs could not be copied to the host"
            atomic_write_bytes(self.provision_log, result.stdout)
        except (SandboxError, *HOST_FAILURES):
            return "its guest logs could not be copied to the host"
        return f"its guest logs are in {self.provision_log}"

    @lifecycle(exclusive=True)
    def up(self, *, checkpoint=lambda: None) -> dict:
        self._prepare(checkpoint=checkpoint)
        checkpoint()
        state = self._state()
        provisioning_pending = state.get("ready") is not True
        running = self._running()
        if running and not self.network.ready():
            # A direct Lima restart can attach its own usernet instead of our
            # filter. Stop that NIC before rebuilding the boundary.
            self._lima("stop", "--force", "--tty=false", INSTANCE)
            if self._running():
                raise SandboxUnavailable("Linux VM shutdown was not confirmed")
            self.paths.preserve_logs()
            running = False
        if not running:
            self.network.stop()
            self.network.write_configuration()
            self.network.start()
            started = False
            try:
                # Lima may signal this marker during stop. Publish the filter's
                # PID, never the controlling runtime's PID.
                self.network.publish_lima_pid()
                started = True  # From here a guest may be running, whatever Lima returns.
                # Lima's own startup wait is ten minutes; never cut it shorter.
                self._lima("start", "--tty=false", INSTANCE, timeout=600)
                if not self._running():
                    raise SandboxUnavailable("Linux VM startup was not confirmed")
                self.paths.mark_running()
                self.paths.synchronize()
                if not self.network.ready():
                    raise SandboxUnavailable("Linux VM network filter is not attached")
                self._verify_guest_ready(require_provision_marker=provisioning_pending)
            except BaseException as exc:
                # Whatever failed a first boot, including Lima's own start timing out
                # while provisioning still ran, its guest logs are taken before power-off.
                # Every step of the power-off is attempted, whatever an earlier one raised,
                # the copy's own interruption included.
                cleanup = Attempts("The failed boot's power-off did not finish")
                kept = None
                if started and provisioning_pending and isinstance(exc, Exception):
                    with cleanup.step():
                        kept = self._keep_provision_log()
                with cleanup.step():
                    self._lima("stop", "--force", "--tty=false", INSTANCE, check=False)
                with cleanup.step():
                    self.paths.preserve_logs()
                with cleanup.step():
                    self.network.stop()
                failure = exc
                if kept is not None:
                    if isinstance(exc, (SandboxUnavailable, *HOST_FAILURES)):
                        failure = SandboxUnavailable(f"{exc}; {kept}; retry firm start")
                    else:
                        exc.add_note(f"First boot failed; {kept}")
                try:
                    # The power-off's failures are a note on the failed boot.
                    cleanup.finish(after=failure)
                except BaseException as defect:
                    # A defect in it surfaces as itself, the failed boot its context; where
                    # the first boot's logs went stays on it.
                    if kept is not None:
                        defect.add_note(f"First boot failed: {exc}; {kept}")
                    raise
                if failure is not exc:
                    raise failure from exc
                raise
            finally:
                self.network.paths["pid"].unlink(missing_ok=True)
        else:
            self.paths.mark_running()
            self._verify_guest_ready(require_provision_marker=provisioning_pending)
        self._install_controller()
        self._rpc("initialize", firm_id=self.settings.firm_id)
        state = self._state()
        state.update({"ready": True, "network_ready": self.network.ready()})
        save(self.record, state)
        return self.status()

    def status(self) -> dict:
        state = self._state()
        try:
            running = self._running()
        except VMStateError as exc:
            # A Broken Lima record does not prove that the VM is stopped. Do not
            # report a false safe state; expose the recovery requirement.
            return {
                **state,
                "running": None,
                "state": "recovery_required",
                "error": str(exc),
                "network_ready": False,
            }
        return {
            **state,
            "running": running,
            "network_ready": self.network.ready(attached=running) if running else False,
        }

    @lifecycle(exclusive=True)
    def down(self) -> dict:
        self.paths.verify_runtime()
        try:
            running = self._running()
            broken = False
        except VMStateError:
            # Lima's Broken state makes a graceful stop unreliable. Treat the VM as
            # requiring an emergency power-off and verify the result below.
            running = True
            broken = True
        try:
            if running:
                if broken:
                    self._lima("stop", "--force", "--tty=false", INSTANCE, timeout=120, check=False)
                else:
                    try:
                        self._lima("stop", "--tty=false", INSTANCE, timeout=120)
                    except (CommandError, subprocess.TimeoutExpired):
                        # Lima's graceful stop failed or did not finish: power it off.
                        self._lima("stop", "--force", "--tty=false", INSTANCE, timeout=120)
            try:
                self.paths.verify_stopped(self._running)
            except SandboxError:
                # The stop is not confirmed (Lima's Broken state among the reasons).
                if broken:
                    raise
                self._lima("stop", "--force", "--tty=false", INSTANCE, timeout=120, check=False)
                self.paths.verify_stopped(self._running)
            self.paths.mark_stopped()
        finally:
            self.network.stop()
        return self.status()

    def flush(self, *, timeout=15) -> bool:
        """Best effort: commit the guest's dirty pages before it loses power.

        A power-off that keeps the boundary's guarantee must still not truncate
        the roles' work. This never blocks an emergency beyond its timeout, and a
        guest that cannot answer is powered off unflushed.
        """
        try:
            result = self._shell("/bin/sync", check=False, timeout=timeout)
        except (SandboxError, *HOST_FAILURES):
            return False
        return result.returncode == 0

    def force_down(self) -> dict:
        """Power off first, without waiting for the ordinary lifecycle lock."""
        try:
            # Lima's stop and the filter's control socket both act on whatever the
            # runtime holds, so nothing is sent into one that may be another firm's.
            self.paths.verify_runtime()
        except SandboxError as exc:
            raise SandboxUnavailable("Linux VM emergency shutdown requires attention") from exc
        attempts = Attempts("Linux VM emergency shutdown requires attention")
        if self.paths.instance.exists() or self.paths.has_live_processes():
            with attempts.step():
                # Do not let Lima consume a stale marker left by an interrupted launch.
                self.network.paths["pid"].unlink(missing_ok=True)
                self._lima("stop", "--force", "--tty=false", INSTANCE, timeout=60, check=False)
            with attempts.step():
                self.paths.verify_stopped(self._running)
                self.paths.mark_stopped()
        with attempts.step():
            self.network.stop()
        attempts.finish()
        return self.status()

    @lifecycle()
    def export(self, destination: Path, *, root: str, homes: bool) -> list[dict]:
        """Unpack the guest controller's ``export`` tar stream under ``destination``.

        ``export_unpack`` makes every write: only ``drive/`` (and ``homes/`` with
        ``homes``) is unpacked, and each member the host volume cannot store as sent is
        refused and returned with its reason. ``destination`` should hold nothing else.
        A stream that ends before the guest controller exits successfully is an error,
        not a shorter export.
        """
        if not self.network.ready():
            raise SandboxUnavailable("VM network boundary is unavailable; stop the VM")
        # Launched directly, not through _lima, so check the runtime it acts on here.
        self.paths.verify_runtime()
        trees = ("drive", "homes") if homes else ("drive",)
        argv = [
            self.lima,
            "shell",
            "--tty=false",
            "--workdir=/",
            INSTANCE,
            "/usr/bin/sudo",
            "-n",
            *CONTROLLER_COMMAND,
        ]
        request = {"operation": "export", "root": root, "homes": homes}
        with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as diagnostics:
            stdin.write(json.dumps(request).encode())
            stdin.seek(0)
            # Started as every guest controller call is, through the driver's one seam.
            process = (self.popen_factory or subprocess.Popen)(
                argv,
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=diagnostics,
                env=self.commands.env,
                start_new_session=True,
            )
            refused, unreadable = [], None
            stream = _BoundaryStream(process.stdout, self.network, destination)
            try:
                try:
                    refused = unpack(stream, destination, trees)
                except StreamBroken as exc:
                    unreadable = exc  # the guest's exit status explains a broken stream
                try:
                    code = process.wait(timeout=EXPORT_EXIT_TIMEOUT)
                except subprocess.TimeoutExpired:
                    raise SandboxUnavailable("Guest export did not exit after its stream") from None
            finally:
                process.stdout.close()
                if process.poll() is None:
                    with contextlib.suppress(ProcessLookupError):  # It exited meanwhile.
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
            if code or unreadable:
                diagnostics.seek(0)
                detail = diagnostics.read()[-16384:].decode(errors="replace").strip()
                raise SandboxUnavailable(f"Guest export failed: {detail or unreadable}")
        return refused

    @lifecycle(exclusive=True)
    def remove(self) -> dict:
        """Discard the disk: homes, daemons, images, volumes and the shared trees."""
        self.down()
        self.paths.verify_stopped(self._running)
        self.paths.prepare()
        if self.instance.exists():
            self._lima("delete", "--force", "--tty=false", INSTANCE, timeout=120)
        if self.paths.instance.exists():
            raise SandboxUnavailable("Linux VM was not removed")
        self.paths.remove_instance()
        self.record.unlink(missing_ok=True)
        return {"removed": True}
