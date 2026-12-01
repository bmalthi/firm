"""Sandbox contract: one Linux VM where every role lives, plus optional leased Mac stations."""

from __future__ import annotations

import base64
import logging
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from uuid import uuid4

from . import linux_vm_guest
from .commands import VMStateError
from .egress_proxy import BASELINE_HOSTS, PROVIDER_BASELINE_HOSTS
from .errors import (
    DISCARDED_GENERATION,
    DISK_FULL,
    HOST_FAILURES,
    LEASE_NOT_HELD,
    NEEDS_RECOVERY,
    NOT_ENROLLED,
    SESSION_NOT_READY,
    STATION_BUSY,
    Attempts,
    RequestRefused,
    RunUnsettled,
    SandboxError,
    SandboxUnavailable,
    failing_as_unavailable,
)
from .events import Events
from .file_grants import TREE
from .file_server import SERVER_PORT, FileServer
from .firm_paths import FirmDirectory
from .guest_control import (
    MAX_FILE,
    GuestRefused,
    RequestNotSent,
    lifecycle,
    read_record,
    save,
)
from .host_network import (
    hosts_file,
    locations,
    read_egress,
    read_hosts,
    write_egress,
    write_hosts,
)
from .host_paths import atomic_write_bytes
from .identity import ensure_runtime_id, load_runtime_id
from .lima_paths import lima_paths
from .linux_vm import LinuxVM
from .locking import LockBusy, lifecycle_locked, locked
from .log_pagination import PAGE_BYTES, pages
from .mac_station import (
    MacStation,
    lease_identifier,
    lease_ssh_port,
    station_locks,
)
from .mac_vm import MacVM
from .models import Config, Layout, Run, RunSpec, VMSettings, host_entries, identifier
from .resources import host_sample, vm_process

STOP_TIMEOUT = 30
SAMPLE_TIMEOUT = 10
NO_MAC = "No Mac station is configured; add [mac] to sandbox.toml"
DISCARDED = "discarded.json"
LOGGER = logging.getLogger(__name__)
# set_allowed_hosts runs inside its caller's database write: these bound it to ~6 s.
HOSTS_LOCK_WAIT = 1.0
HOSTS_TIMEOUT = 3.0
HOSTS_RESTORE_TIMEOUT = 1.0
PROXY_VARIABLES = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")
NO_PROXY = "localhost,127.0.0.1,::1"
# The station refusals that move a Mac acquire on to the next station, in the order the
# caller is told one when none grants: busy may free itself; needing recovery already
# asks the owner to look; a full station already reclaimed and is the freshest evidence,
# so it is reported only once nothing else explains the refusal.
PASSED_OVER = (STATION_BUSY, NEEDS_RECOVERY, SESSION_NOT_READY, DISK_FULL)


def proxied(url: str, env: dict[str, str], secret_env: dict[str, str]):
    """``env`` and ``secret_env`` with the role's egress proxy settings added.

    ``NO_PROXY`` keeps guest loopback, where the runtime's tunnel and the shared drive
    are, off the proxy. The proxy settings replace any the caller supplied.
    """
    proxy = {**dict.fromkeys(PROXY_VARIABLES, url), "NO_PROXY": NO_PROXY, "no_proxy": NO_PROXY}
    return {**env, **proxy}, {key: name for key, name in secret_env.items() if key not in proxy}


class Sandbox:
    """The firm's execution infrastructure, with one optional shared ``mac`` VM.

    ``linux_vm_factory(settings)`` and ``mac_vm_factory(settings, image)`` build the two
    VMs; they default to ``LinuxVM`` and ``MacVM``. Building one reads the firm's host
    records; a record the host cannot read is ``SandboxUnavailable``.
    """

    @failing_as_unavailable("The firm's sandbox records cannot be read")
    def __init__(self, config: Config, *, linux_vm_factory=None, mac_vm_factory=None):
        linux_vm_factory = linux_vm_factory or LinuxVM
        mac_vm_factory = mac_vm_factory or MacVM
        self.config = config
        self._events = Events(config)
        FirmDirectory(config.root, create=True)
        ensure_runtime_id(config)
        self.linux = linux_vm_factory(
            VMSettings(
                config.durable / "linux",
                firm_locks=config.locks,
                firm_id=config.firm_id,
                cpus=config.cpus,
                memory_gib=config.memory_gib,
                disk_gib=config.disk_gib,
                egress_mode=config.egress_mode,
                allow_hosts=config.allow_hosts,
                tooling_hosts=config.tooling_hosts,
            )
        )
        self.mac = (
            mac_vm_factory(
                VMSettings(
                    config.durable / "mac",
                    firm_locks=config.locks,
                    firm_id=config.firm_id,
                    cpus=config.mac_cpus,
                    memory_gib=config.mac_memory_gib,
                    egress_mode=config.egress_mode,
                    allow_hosts=config.allow_hosts,
                    tooling_hosts=config.tooling_hosts,
                ),
                Path(config.mac_image) if config.mac_image is not None else None,
            )
            if config.mac_image is not None or (config.durable / "mac" / "vm.json").exists()
            else None
        )
        self.commands = self.linux.commands
        self._file_server = None
        self._runtime_port = None
        self._runtime_tunnel = None
        self._mac_stations = {}
        self._force_stopped = threading.Event()
        self._launch_condition = threading.Condition()
        self._pending_launches = 0
        self._pending_boots = 0
        self._emergency_shutdowns = 0

    @property
    def root(self):
        return self.linux.root

    @property
    def firm_locks(self):
        return self.config.locks

    @property
    def file_server(self):
        if self._file_server is None:
            from .tunnel import Tunnel  # noqa: PLC0415 - tests patch tunnel.Tunnel

            def mac_forward(port, vm):
                return Tunnel(
                    name="files-mac",
                    host="lima-mac",
                    forward=("-R", f"127.0.0.1:{port}:127.0.0.1:{port}"),
                    ssh_config=vm.ssh_config,
                    socket_root=vm.socket_root,
                    root=vm.root,
                    locks=self.firm_locks,
                    generation=lambda: vm._state()["generation"],
                    commands=vm.commands,
                    verify=vm.paths.verify_runtime,
                )

            def forwards(port):
                # One owner forward and one reverse forward into the shared Mac.
                owner = Tunnel(
                    name="files-owner",
                    host="lima-linux",
                    forward=("-L", f"127.0.0.1:{port}:127.0.0.1:{SERVER_PORT}"),
                    ssh_config=self.linux.ssh_config,
                    socket_root=self.linux.socket_root,
                    root=self.linux.root,
                    locks=self.firm_locks,
                    generation=lambda: self.linux._state()["generation"],
                    commands=self.linux.commands,
                    verify=self.linux.paths.verify_runtime,
                )
                return (owner, mac_forward(port, self.mac)) if self.mac else (owner,)

            self._file_server = FileServer(
                self.config, lambda request: self.linux.rpc("files", **request), forwards=forwards
            )
        return self._file_server

    def _check_admission(self):
        if self._force_stopped.is_set():
            raise RequestRefused("Firm was force-stopped; start a fresh lifecycle before admission")

    def mac_station(self, station):
        """The lease surface of one station, built on first use."""
        if self.mac is None:
            raise RequestRefused(NO_MAC)
        if type(station) is not int or station not in self.mac.stations:
            raise ValueError(f"This firm has no Mac station {station}")
        if station not in self._mac_stations:
            # Two first uses racing keep one object, and with it one held lease.
            return self._mac_stations.setdefault(
                station,
                MacStation(
                    self.mac,
                    station,
                    revoke=lambda lease_id: self._close_lease_tunnel(lease_id, station),
                ),
            )
        return self._mac_stations[station]

    def _station_locks(self, *, skip_busy=False):
        """Hold all account locks before a whole-machine operation touches the Mac.

        A station another holder has leased refuses the operation (``RequestRefused``
        coded ``STATION_BUSY``, as a lease's own acquire is refused).
        """
        return station_locks(
            self.firm_locks, self.mac.stations if self.mac else (), skip_busy=skip_busy
        )

    def _restates_sessions_only(self):
        """Whether ``up`` would write nothing outside the station accounts themselves.

        Booting a VM or installing its controller or boot script writes the whole machine, so
        those keep the whole-machine lock and refuse under any lease. Restating an
        account's desktop needs only that account's lock, and a station another process
        holds is its holder's to keep.
        """
        if self.mac is None:
            return False
        try:
            return (
                self.linux._running()
                and self.mac._running()
                and self.mac.controller_installed()
                and self.mac.boot_script_installed()
            )
        except (SandboxError, *HOST_FAILURES):
            return False

    def identity(self):
        return load_runtime_id(self.config)

    def configure_runtime(self, port: int):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Runtime port must be between 1 and 65535")
        if self._runtime_port not in (None, port):
            raise RequestRefused("Stop the execution host before changing its runtime port")
        self._runtime_port = port

    # ---- VM lifecycle ------------------------------------------------------------
    #
    # ``up``, ``down`` and ``force_down`` refuse what does not apply to the firm as it
    # stands as ``RequestRefused``; any other failure of theirs is ``SandboxUnavailable``
    # naming what failed, with the step's own error as its cause.

    @failing_as_unavailable("The firm's VMs did not start")
    @lifecycle(exclusive=True)
    def up(self):
        if self.mac is not None and self._mac_stopped():
            # A force stop under a lease powers the Mac off but leaves this process
            # holding the station's lock, which would refuse this start as leased. The
            # lease's record stays and is released from it, as a new host would.
            for station in list(self._mac_stations.values()):
                station.abandon()
        with self._station_locks(skip_busy=self._restates_sessions_only()) as leased:
            self._require_retained()
            with self._launch_condition:
                if self._emergency_shutdowns:
                    raise RequestRefused("Emergency shutdown is still in progress")
                if self._pending_launches:
                    raise RequestRefused("Wait for pending launches before restarting the firm")
                self._pending_boots += 1
                self._force_stopped.clear()
            try:
                self._check_admission()
                result = self.linux.up(checkpoint=self._check_admission)
                self._check_admission()
                if self.mac is not None:
                    self._sync_mac_network_policy()
                    self.mac.up(checkpoint=self._check_admission)
                    self._check_admission()
                    result = {**result, "mac": self._ensure_mac_sessions(leased=leased)}
                # Every generation record and SSH endpoint must exist before the
                # file server opens its host and station forwards.
                self.file_server.start()
                if self._runtime_port is not None:
                    from .tunnel import runtime_tunnel  # noqa: PLC0415 - tests patch it

                    self._runtime_tunnel = runtime_tunnel(self.linux, self._runtime_port)
                    self._runtime_tunnel.start()
                self._check_admission()
                self._events.write("firm.started")
                return result
            except BaseException as exc:
                cleanup = self._power_off_resources(Attempts("Startup cleanup failed"))
                cleanup.finish(after=exc)
                raise
            finally:
                with self._launch_condition:
                    self._pending_boots -= 1
                    self._launch_condition.notify_all()

    def _sync_mac_network_policy(self):
        """Give the Mac the Linux VM's granted hosts and egress switch before it boots.

        Every change goes to both VMs, but a Mac added or replaced since keeps older files,
        or none, and would boot with other grants or with egress the owner cut off.
        """
        linux = locations(self.linux.root, self.linux.socket_root)
        mac = locations(self.mac.root, self.mac.socket_root)
        hosts = read_hosts(linux["hosts"])
        if read_hosts(mac["hosts"]) != hosts:
            write_hosts(mac["hosts"], hosts)
        egress = read_egress(linux["egress"])
        if read_egress(mac["egress"]) != egress:
            write_egress(mac["egress"], egress)

    def down(self, *, expected_runs=None, force=False):
        if force:
            return self.force_down()
        return self._down(expected_runs=expected_runs)

    def force_down(self):
        # Emergency power-off must not wait for an in-flight guest RPC lock.
        with self._launch_condition:
            self._emergency_shutdowns += 1
            self._force_stopped.set()
        try:
            with failing_as_unavailable("Firm emergency shutdown requires attention"):
                return self._force_down()
        finally:
            with self._launch_condition:
                self._emergency_shutdowns -= 1
                self._launch_condition.notify_all()

    def _force_down(self):
        with self._launch_condition:
            startup_possible = bool(self._pending_launches or self._pending_boots)
        attempts = self._power_off_resources(
            Attempts("Firm emergency shutdown requires attention")
        )
        with attempts.step(), self._launch_condition:
            if not self._launch_condition.wait_for(
                lambda: not self._pending_launches and not self._pending_boots, 10
            ):
                raise SandboxUnavailable("Pending VM startup has not settled after shutdown")
        if startup_possible:
            # A boot may have crossed its start boundary before cancellation.
            # Confirm shutdown again after every setup call settles.
            self._power_off_resources(attempts)
        attempts.finish()
        self._events.write("firm.stopped", forced=True)
        return {"running": False}

    def _power_off_resources(self, attempts):
        """Power off every VM and close the host's forwards, each a step of ``attempts``.

        Returns ``attempts``; the caller adds its own remaining steps, then finishes it.
        """
        # The Linux VM goes down before the file server stops: a wedged guest call may
        # hold the file server's lock, and powering the guest off is what releases it.
        actions = [
            *(vm.force_down for vm in ([self.mac] if self.mac else [])),
            self.linux.force_down,
            self.file_server.stop,
            self._close_runtime_tunnel,
        ]
        for action in actions:
            with attempts.step():
                action()
        return attempts

    @failing_as_unavailable("The firm's VMs did not stop")
    @lifecycle(exclusive=True)
    def _down(self, *, expected_runs=None):
        with self._station_locks():
            try:
                running = self.linux._running()
            except VMStateError:
                running = False
                self.linux.force_down()
            if running and not self.linux.network.ready():
                if expected_runs is not None:
                    raise RequestRefused(
                        "Cannot verify active execution; use force-down for shutdown"
                    )
                with self._launch_condition:
                    self._force_stopped.set()
                # Losing the boundary forfeits a graceful guest shutdown, not the roles'
                # work: commit the guest's writes before cutting power, bounded so a
                # wedged guest cannot delay it.
                flushed = self.linux.flush()
                # The exclusive lock keeps queued launches outside setup; they observe
                # cancellation when it is released. Do not wait for them here.
                self._power_off_resources(Attempts("Firm shutdown requires attention")).finish()
                self._events.write("firm.stopped", forced=True, flushed=flushed)
                return {"running": False}
            if running:
                if expected_runs is not None:
                    expected = set(expected_runs)
                    if any(
                        run not in expected and self.status(run)["running"] for run in self.runs()
                    ):
                        raise RequestRefused(
                            "Refusing VM shutdown with unrecognized active execution"
                        )
                for run in self.runs():
                    if self.status(run)["running"]:
                        self.stop(run)
            # Guest mounts are gone with their runs; close the forwards before the VM that
            # serves them powers off. Every step is attempted, whatever an earlier one
            # raised: a forward that would not close never leaves a VM running.
            stopping = Attempts("The firm's VMs did not stop")
            for label, action in (
                ("file server", self.file_server.stop),
                ("runtime tunnel", self._close_runtime_tunnel),
                *((("Mac", self.mac.down),) if self.mac is not None else ()),
                ("Linux VM", self.linux.down),
            ):
                with stopping.step(label):
                    action()
            stopping.finish()
            self._events.write("firm.stopped", forced=False)
            return {"running": False}

    def _close_runtime_tunnel(self):
        record = self.linux.root / "runtime-mcp.json"
        if self._runtime_tunnel is None:
            if not record.exists():
                return
            from .tunnel import runtime_tunnel  # noqa: PLC0415 - tests patch tunnel.runtime_tunnel

            port = int(read_record(record)["forward"][1].split(":")[1])
            self._runtime_tunnel = runtime_tunnel(self.linux, port)
        self._runtime_tunnel.close()
        self._runtime_tunnel = None
        # Closed for good: a later shutdown must not rebuild a tunnel from its old port.
        record.unlink(missing_ok=True)

    def _vms(self):
        """The firm's VMs by machine name: ``linux`` and optionally ``mac``."""
        return {"linux": self.linux, **({"mac": self.mac} if self.mac else {})}

    def _ensure_mac_sessions(self, *, leased=()):
        """Restate machine and account awake policy; report unavailable desktops.

        A leased station is left as its holder is using it: restating a desktop under a
        live lease would disturb the work the lease exists for.
        """
        self.mac.step_clock()
        self.mac.rpc("keep-awake")
        return {
            "stations": [
                self.mac_station(station).ensure_session()
                for station in self.mac.stations
                if station not in leased
            ],
            "stations_skipped": [
                {"station": station, "skipped": "leased"} for station in leased
            ],
        }

    @failing_as_unavailable("The firm's state is unavailable")
    def infrastructure_status(self):
        """The firm's VMs together: ``running``, ``state`` and each VM's failure to say.

        A VM that cannot say whether it runs (Lima did not answer, its records cannot be
        read) is that VM's entry in ``errors`` and the firm's ``recovery_required``.
        """
        errors = {}

        def observe(name, vm):
            try:
                return vm._running()
            except (SandboxError, *HOST_FAILURES) as exc:
                errors[name] = str(exc)
                return None

        observed = {name: observe(name, vm) for name, vm in self._vms().items()}
        if errors:
            running, state = None, "recovery_required"
        elif all(observed.values()):
            running, state = True, "running"
        elif any(observed.values()):
            running, state = None, "partial"
        elif (self.config.durable / DISCARDED).exists():
            running, state = False, "discarded"
        else:
            running, state = False, "stopped"
        return {
            "firm_id": self.config.firm_id,
            "running": running,
            "state": state,
            "errors": errors,
            "network_ready": self.linux.network.ready() if observed["linux"] else False,
        }

    def state(self):
        """The firm's VMs in a word: ``infrastructure_status``'s state, or ``changing``.

        ``changing`` while another caller's start, stop or replacement holds the firm's
        VMs: a VM part-way through one has no state worth reporting, and Lima may call
        it broken for a moment. The reading is taken under the lifecycle lock, so none
        begins during it.
        """
        try:
            with lifecycle_locked(self.firm_locks, timeout=0):
                return self.infrastructure_status()["state"]
        except LockBusy:
            return "changing"

    def data_status(self):
        """Where the shared trees live and how the owner mounts them."""
        return {"storage": "linux-vm", **self.file_server.owner_access()}

    def _active_network_policy(self, live: bool) -> tuple[str, tuple[str, ...], bool]:
        """The running filter's boot-time mode, configured hosts and tooling tranche when
        available, else the configuration's; fail closed if the record is corrupt."""
        path = self.linux.root / "scratch" / "network.json"
        if not live or not path.exists():
            return self.config.egress_mode, self.config.allow_hosts, self.config.tooling_hosts
        unreadable = "Live VM network policy record is unreadable"
        try:
            record = read_record(path)
        except (SandboxUnavailable, OSError) as exc:
            raise SandboxUnavailable(unreadable) from exc
        if (
            not isinstance(record, dict)
            or record.get("mode") not in {"enforce", "observe"}
            or type(record.get("tooling_hosts", True)) is not bool
        ):
            raise SandboxUnavailable(unreadable)
        hosts = record.get("allow_hosts", ())
        try:
            hosts = host_entries(hosts)
        except ValueError as exc:  # not a list of allowlist entries
            raise SandboxUnavailable(unreadable) from exc
        return record["mode"], hosts, record.get("tooling_hosts", True)

    @failing_as_unavailable("The network status is unavailable")
    def network_status(self):
        """The firm's egress: ``enabled``, the owner's cutoff (true only while every VM is
        on); ``mode``, enforce or observe; ``allowed_hosts``, the effective allowlist with
        each entry's source; ``egress``, every proxy's requests by role and host (``vm``
        names the machine; the Mac's are all role ``mac``), ``live`` only while every proxy
        answered, else from the last saved tallies. ``vms`` keeps each machine's own switch,
        proxy summary and packet-filter ``traffic``; a record neither live nor saved reads
        ``available: false``. A view that cannot be put together is ``SandboxUnavailable``.
        """
        def observe(read):
            try:
                return read()
            except SandboxUnavailable:
                return {"live": False, "available": False}

        vms = {}
        for name, vm in self._vms().items():
            traffic = observe(vm.network.traffic)
            enabled = traffic.get("egress") if traffic.get("live") else None
            vms[name] = {
                "enabled": vm.network.saved_egress() if enabled is None else enabled,
                "egress": observe(vm.network.egress_summary),
                "traffic": traffic,
            }
        live = bool(vms.get("linux", {}).get("traffic", {}).get("live"))
        mode, allow_hosts, tooling = self._active_network_policy(live)
        return {
            "enabled": all(row["enabled"] for row in vms.values()),
            "mode": mode,
            "tooling_hosts": tooling,
            "allowed_hosts": self.allowed_hosts(allow_hosts=allow_hosts, tooling_hosts=tooling),
            "egress": {
                "live": all(row["egress"]["live"] for row in vms.values()),
                "entries": [
                    {**entry, "vm": name}
                    for name, row in vms.items() for entry in row["egress"].get("entries", ())
                ],
                "overflow": sum(row["egress"].get("overflow", 0) for row in vms.values()),
            },
            "vms": vms,
        }

    def granted_hosts(self):
        """The owner's run-time grants, as the Linux VM's ``hosts.json`` holds them."""
        return list(read_hosts(hosts_file(self.linux.root)))

    def allowed_hosts(
        self, *, allow_hosts: tuple[str, ...] | None = None, tooling_hosts: bool | None = None,
    ):
        """The effective allowlist, each entry once with the first source that holds it:
        ``baseline`` (shipped; the model providers alone under ``tooling_hosts = false``),
        ``config`` (``[network] allow_hosts``) or ``granted``."""
        if allow_hosts is None or tooling_hosts is None:
            try:
                live = bool(self.linux.network.traffic().get("live"))
            except SandboxUnavailable:
                live = False
            _, active_hosts, active_tooling = self._active_network_policy(live)
            allow_hosts = active_hosts if allow_hosts is None else allow_hosts
            tooling_hosts = active_tooling if tooling_hosts is None else tooling_hosts
        rows, seen = [], set()
        for source, entries in (
            ("baseline", BASELINE_HOSTS if tooling_hosts else PROVIDER_BASELINE_HOSTS),
            ("config", allow_hosts),
            ("granted", self.granted_hosts()),
        ):
            for host in entries:
                if host not in seen:
                    seen.add(host)
                    rows.append({"host": host, "source": source})
        return rows

    @failing_as_unavailable("The granted hosts could not be changed")
    @lifecycle(timeout=HOSTS_LOCK_WAIT)
    def set_allowed_hosts(self, hosts):
        """Replace the granted hosts on every VM; a running proxy reloads them at once.

        Entries use the allowlist syntax (``name.example`` or ``*.example.com``). A stopped
        VM's proxy reads its ``hosts.json`` when it starts. The change is all or nothing:
        if any VM fails to take it, every VM's previous file is put back and its proxy
        asked to reload (best effort), the event records ``applied: false``, and the call
        is ``SandboxUnavailable``.

        Callers hold a database write while this runs, so it is bounded to a few seconds.
        It takes the shared lifecycle lock: runs and observations go on beside it, while
        ``up``, ``down``, ``replace``, ``discard`` and the cutoff, which hold the lock
        exclusively, never overlap it. Behind one of those it waits ``HOSTS_LOCK_WAIT``
        seconds and is then refused (``LockBusy``, a ``RequestRefused``) with nothing
        changed. A filter that does not confirm within ``HOSTS_TIMEOUT`` in all fails the
        call and triggers the restore.
        """
        hosts = host_entries(hosts)
        # Two callers (the runtime and the owner's CLI) share the lifecycle lock; this one
        # orders their read-write-restore of the files.
        with locked(self.firm_locks, "hosts", timeout=HOSTS_LOCK_WAIT):
            vms = self._vms()
            previous = {}
            for name, vm in vms.items():
                try:
                    previous[name] = hosts_file(vm.root).read_bytes()
                except FileNotFoundError:
                    previous[name] = None
            deadline = time.monotonic() + HOSTS_TIMEOUT
            failures = []
            for name, vm in vms.items():
                try:
                    write_hosts(hosts_file(vm.root), hosts)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("No time was left to confirm the change")
                    vm.network.reload_hosts(timeout=remaining)
                except (SandboxError, *HOST_FAILURES) as exc:
                    failures.append(f"{name}: {exc}")
                    break
            unrestored = [
                name for name, vm in vms.items()
                if failures and not self._restore_hosts(vm, previous[name])
            ]
            self._events.write(
                "network.hosts_changed", hosts=list(hosts), failures=failures, applied=not failures,
            )
            if failures:
                outcome = (
                    f"the previous hosts file could not be put back on {', '.join(unrestored)}"
                    if unrestored else "the previous hosts files were restored"
                )
                raise SandboxUnavailable(
                    "Allowed hosts change incomplete: " + "; ".join(failures) + f"; {outcome}"
                )
            return {"hosts": list(hosts)}

    @staticmethod
    def _restore_hosts(vm, content) -> bool:
        """Put a VM's previous granted hosts file back; True once the file is back.

        The file is what the proxy enforces (it re-reads it on change), so a proxy that
        does not confirm the reload in time is logged, not a failed restore.
        """
        path = hosts_file(vm.root)
        try:
            if content is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(path, content)
        except OSError as exc:
            LOGGER.warning("Granted hosts file was not restored on a VM: %s", exc)
            return False
        try:
            vm.network.reload_hosts(timeout=HOSTS_RESTORE_TIMEOUT)
        except (SandboxError, *HOST_FAILURES) as exc:
            LOGGER.warning("A restored hosts file was not confirmed by its proxy: %s", exc)
        return True

    @failing_as_unavailable("Network change incomplete")
    def set_network_enabled(self, enabled):
        """Switch every VM's egress on or off; ``SandboxUnavailable`` unless all took it."""
        if type(enabled) is not bool:
            raise ValueError("Egress control requires a boolean")
        with lifecycle_locked(self.firm_locks, exclusive=True):
            results, failures = {}, []

            def change(name, vm):
                try:
                    results[name] = (
                        vm.network.set_egress(enabled)
                        if vm._running()
                        else vm.network.prepare_egress(enabled)
                    )
                except (SandboxError, *HOST_FAILURES) as exc:
                    failures.append(f"{name}: {exc}")

            for name, vm in self._vms().items():
                change(name, vm)
            self._events.write("network.egress_changed", enabled=enabled, failures=failures)
            if failures:
                raise SandboxUnavailable("Network change incomplete: " + "; ".join(failures))
            return results

    def host_address(self):
        # Reverse SSH forwards only this selected service from guest loopback.
        return "127.0.0.1"

    def layout(self, role_id):
        return Layout.for_role(role_id)

    # ---- the Mac lease --------------------------------------------------------------

    def _lease_tunnel(self, lease_id, station=None):
        """The holder reaches the station's sshd at ``127.0.0.1:<lease port>`` on Linux.

        Without a station the forward is the one the tunnel's own record holds, which
        is all that closing it needs once the Mac it led to may be gone.
        """
        from .tunnel import Tunnel  # noqa: PLC0415 - tests patch tunnel.Tunnel

        name = f"mac-lease-{lease_identifier(lease_id)}"
        if station is None:
            forward = read_record(self.linux.root / f"{name}.json")["forward"]
        else:
            port = lease_ssh_port(station)
            forward = ("-R", f"127.0.0.1:{port}:127.0.0.1:{self.mac.ssh_port()}")
        return Tunnel(
            name=name,
            host="lima-linux",
            forward=forward,
            ssh_config=self.linux.ssh_config,
            socket_root=self.linux.socket_root,
            root=self.linux.root,
            locks=self.firm_locks,
            generation=lambda: self.linux._state()["generation"],
            commands=self.linux.commands,
            verify=self.linux.paths.verify_runtime,
        )

    def _close_lease_tunnel(self, lease_id, station):
        """Close the lease's tunnel and verify its control socket is gone."""
        return self._close_tunnel(self._lease_tunnel(lease_id, station))

    def _close_recorded_lease_tunnel(self, lease_id):
        """Close a lease's tunnel by its own record; none was started if it has none."""
        if (self.linux.root / f"mac-lease-{lease_identifier(lease_id)}.json").exists():
            self._close_tunnel(self._lease_tunnel(lease_id))

    @staticmethod
    def _close_tunnel(tunnel):
        tunnel.close()
        closed = not tunnel.socket.exists()
        if closed:
            tunnel.record.unlink(missing_ok=True)
        return {"tunnel_closed": closed}

    @lifecycle()
    def mac_acquire(self, role_id, activation_id, *, station=None, commit=None):
        """Lease one free station to an activation; the key reaches only the role's run.

        Stations are tried in order, and a busy, unrecovered or full one moves the
        caller on to the next; only when none grants does one refusal reach the
        caller. All stations share the one image and machine. With ``station``, only
        that one is tried: the owner's checks address a station by number, roles never
        do (the runtime's lease tool passes none).

        The runtime never sees key material: the private half is written through the
        Linux guest controller as the role, create-only and 0600, under the role's
        credentials directory, and the returned ``key_path`` names it.

        The tunnel, the key file and then ``commit(granted)`` (the caller's record of
        the grant) are the last steps of the station's lease, run under its lock. A
        failure in any of them unwinds the whole lease before the lock is let go, and
        the failure itself is what is raised; once ``commit`` returns, the lease is
        granted. The ``mac.acquired`` event that follows records the grant and is not
        a step of it.
        """
        from .mac_station import (  # noqa: PLC0415 - tests patch mac_station.generate_key_pair
            generate_key_pair,
        )

        identifier(role_id)
        if self.mac is None:
            return {"status": "unavailable", "reason": "no_mac"}
        if not self.mac.stations:
            raise RequestRefused(
                "The Mac has no station accounts; run mac-prepare", code=NOT_ENROLLED
            )
        if station is not None and station not in self.mac.stations:
            raise ValueError(f"This Mac has stations {self.mac.stations}, not station {station}")
        stations = self.mac.stations if station is None else [station]
        self.file_server.require_ready()
        drive = self.file_server.credentials(role_id)
        address = self.file_server.address(role_id)
        # A refused station writes no record, so one identity and key pair serve
        # whichever station grants the lease.
        lease_id = uuid4().hex
        private_key, public_key = generate_key_pair()
        # The latest refusal of each passed-over kind, by code.
        refused = {}
        # Every station found too full on the way, whatever this acquire comes to: the
        # reply or the refusal carries them, so none is lost to the one that was granted
        # or to the refusal that outranks it.
        disk_refusals = []

        def grant(lease, disk, disk_reclaimed):
            # Each of these is undone by the station's verified release: it closes the
            # tunnel, and the key file is worthless once the key is off the station.
            self._lease_tunnel(lease_id, lease.station).start()
            written = self.linux._rpc(
                "write-credential",
                role_id=role_id,
                name=f"mac-{lease_id}",
                data=base64.b64encode(private_key).decode(),
            )
            granted = {
                **asdict(lease), "key_path": written["path"], "disk": disk,
                "disk_reclaimed": disk_reclaimed, "disk_refusals": disk_refusals,
            }
            if commit is not None:
                commit(granted)
            # Announced only once the caller has recorded the grant, so a lease unwound
            # by its commit leaves no acquisition without a release in the event log;
            # past the commit nothing can unwind it.
            self._events.write(
                "mac.acquired", lease_id=lease_id, role_id=role_id, station=lease.station
            )
            return granted

        try:
            for station in stations:
                try:
                    return self.mac_station(station).acquire(
                        lease_id,
                        role_id,
                        drive,
                        public_key,
                        address=address,
                        activation_id=activation_id,
                        grant=grant,
                    )
                except RequestRefused as exc:
                    if exc.code not in PASSED_OVER:
                        raise
                    refused[exc.code] = exc
                    if exc.code == DISK_FULL:
                        disk_refusals.append(exc.evidence())
                        self._events.write("mac.refused", role_id=role_id, **exc.evidence())
            raise next(refused[code] for code in PASSED_OVER if code in refused)
        except BaseException as exc:
            # Whatever ends this acquire, a refusal or a lost connection to a later
            # station, the full stations found on the way travel with it.
            exc.disk_refusals = disk_refusals
            raise

    @lifecycle()
    def mac_release(self, lease_id):
        station = self._lease_station(lease_id)
        if station is None:
            return {"status": "ok", "lease_id": lease_id, "gone": True}
        result = self.mac_station(station).release(lease_id)
        if not result.get("gone"):
            # A clean release forgets its record, so what reclaim left and which
            # simulator step timed out are kept here for the owner.
            self._events.write(
                "mac.released", lease_id=lease_id, clean=result["clean"], station=station,
                disk=result["disk"], reclaim=result["reclaim"], simulators=result["simulators"],
            )
        return result

    def _mac_stopped(self):
        """Whether the Mac is known to be powered off; an unreadable state is not an answer."""
        try:
            return not self.mac._running()
        except (SandboxError, *HOST_FAILURES):
            return False

    def mac_status(self):
        """``configured``: a Mac is retained or configured; ``enrolled``: its image is sealed.

        ``stations`` carries one status per station, in station order. On a stopped Mac
        each station reports its ``helper`` and ``awake`` as stopped: nothing is asked of
        a helper or a guest that is not running, so silence that only means the VM is off
        is never reported as a relay or network fault. Station records the host cannot
        read are ``SandboxUnavailable``.
        """
        with failing_as_unavailable("The Mac stations' status is unavailable"):
            stations = (
                [self.mac_station(station).status() for station in self.mac.stations]
                if self.mac else []
            )
        if stations and self._mac_stopped():
            stations = [
                {**row, "helper": {"status": "stopped"}, "awake": {"status": "stopped"}}
                for row in stations
            ]
        return {
            "configured": self.mac is not None,
            "enrolled": bool(stations) and all(row["enrolled"] for row in stations),
            "stations": stations,
        }

    def mac_connect(self, lease_id):
        station = self._lease_station(lease_id)
        if station is None:
            raise RequestRefused("The Mac lease is not held", code=LEASE_NOT_HELD)
        return self.mac_station(station).connect(lease_id)

    def _lease_station(self, lease_id):
        """The station a lease belongs to, or ``None`` when no station knows it.

        The station whose lease this process holds answers, or after a crash the one
        whose lease record names it.
        """
        if self.mac is None:
            raise RequestRefused(NO_MAC)
        return next(
            (
                station
                for station in self.mac.stations
                if self.mac_station(station).holds(lease_id)
            ),
            None,
        )

    # ---- runs ----------------------------------------------------------------------
    #
    # Every run operation fails with one of the named errors in ``errors``: a run still
    # running past a stop or wait, or a cleanup the guest did not confirm, is
    # ``RunUnsettled``; a VM, control channel or forward that did not answer is
    # ``SandboxUnavailable``; and a request refused for this run or role as it stands
    # is ``RequestRefused``.

    def start(self, spec: RunSpec):
        with self._launch_condition:
            self._check_admission()
            self._pending_launches += 1
        try:
            return self._start(spec)
        finally:
            with self._launch_condition:
                self._pending_launches -= 1
                self._launch_condition.notify_all()

    @lifecycle()
    def _start(self, spec: RunSpec):
        self._check_admission()
        if self._runtime_tunnel is not None:
            self._runtime_tunnel.require_ready()
        if spec.run_id is None:
            spec = replace(spec, run_id="run-" + uuid4().hex[:16])
        drive = None
        if spec.organization is not None:
            # The role mounts the shared trees with its own credentials; a run
            # without the drive is a launch failure, not a degraded run.
            self.file_server.require_ready()
            drive = self.file_server.credentials(spec.role_id).request()
        self._check_admission()
        run = self._admit(spec, drive)
        self._events.write("run.started", run)
        return run

    @lifecycle()
    def stop(self, run: Run, timeout=STOP_TIMEOUT):
        """Stop the run and return its settled status: not running, cleanup resolved.

        ``RunUnsettled`` when the guest answers but the run is still running after
        ``timeout`` or its cleanup failed or stays unresolved; the run is then as the
        guest left it and another stop may settle it.
        """
        result = self._stop_run(run, timeout=timeout)
        self._events.write("run.stopped", run, exit_code=result.get("exit_code"))
        return result

    @lifecycle()
    def remove(self, run):
        self._check_run(run)
        state = self.linux.rpc("status", run_id=run.run_id)
        if state.get("running") or state.get("unresolved"):
            raise RequestRefused("Stop and resolve a run before removing it")
        self.linux.rpc("remove", run_id=run.run_id)

    @lifecycle()
    def storage(self, role_id=None):
        return self.linux.storage(identifier(role_id) if role_id is not None else None)

    @lifecycle()
    def dispose(self, role_id):
        role_id = identifier(role_id)
        if any(
            row["role_id"] == role_id and (row.get("running") or row.get("unresolved"))
            for row in self.states()
        ):
            raise RequestRefused("Stop and resolve a role's runs before disposal")
        return self.linux.dispose(role_id)

    @lifecycle()
    def retire(self, role_id):
        role_id = identifier(role_id)
        if any(
            row["role_id"] == role_id and (row.get("running") or row.get("unresolved"))
            for row in self.states()
        ):
            raise RequestRefused("Stop and resolve a role's runs before retirement")
        self.linux.rpc("retire", role_id=role_id)
        self.file_server.retire_role(role_id)

    @lifecycle()
    def purge(self, role_id, *, home: bool = True, workspace: bool = True):
        """Purge an already-retired role's drive workspace, Linux home/Docker state, or both."""
        role_id = identifier(role_id)
        if not home and not workspace:
            raise ValueError("Select at least one of home or workspace to purge")
        if any(
            row["role_id"] == role_id and (row.get("running") or row.get("unresolved"))
            for row in self.states()
        ):
            raise RequestRefused("Stop and resolve a role's runs before purging")
        result = {"role_id": role_id}
        if workspace:
            result["workspace"] = self.file_server.purge_workspace(role_id)
        if home:
            result["home"] = self.linux.purge(role_id)
        return result

    def _check_run(self, run):
        """Refuse a run of a discarded VM generation: its run ID may name another run.

        A run ID that is no identifier is the caller's error (``ValueError``), never sent.
        """
        identifier(run.run_id)
        if run.vm_generation != self.linux._state()["generation"]:
            raise RequestRefused(
                "Run belongs to a discarded VM generation", code=DISCARDED_GENERATION
            )

    @lifecycle()
    def status(self, run, *, timeout=120):
        self._check_run(run)
        result = self.linux.rpc("status", run_id=run.run_id, timeout=timeout)
        return {**result, "observation": "guest-controller"}

    @lifecycle()
    def runs(self):
        generation = self.linux._state()["generation"]
        return [Run(row["role_id"], row["run_id"], generation) for row in self.states()]

    @lifecycle()
    def inventory(self):
        """Every run's identity and status from the guest's one ``runs`` reply.

        ``status()`` tags a single guest status with ``"observation": "guest-controller"``;
        do the same here so a caller sees one shape regardless of which call produced it.
        """
        generation = self.linux._state()["generation"]
        return {
            row["run_id"]: (
                Run(row["role_id"], row["run_id"], generation),
                {**row, "observation": "guest-controller"},
            )
            for row in self.states()
        }

    @lifecycle()
    def states(self):
        return self.linux.rpc("runs")

    def current(self, role_id):
        identifier(role_id)
        runs = [run for run in self.runs() if run.role_id == role_id]
        if not runs:
            raise RequestRefused(f"No invocation exists for role {role_id}")
        states = [(run, self.status(run)) for run in runs]
        live = [run for run, state in states if state["running"]]
        if len(live) > 1:
            raise RequestRefused("Multiple live runs exist for one role")
        if live:
            return live[0]
        return max(
            states,
            key=lambda item: (
                item[1].get("ended") or item[1].get("started") or 0,
                item[0].run_id,
            ),
        )[0]

    def wait(self, run, timeout=None):
        """The run's status once it is not running; ``RunUnsettled`` if it still is at
        ``timeout``."""
        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            remaining = max(0, deadline - time.monotonic()) if deadline is not None else 120
            state = self.status(run, timeout=remaining)
            if not state["running"]:
                return state
            if deadline is not None and time.monotonic() >= deadline:
                raise RunUnsettled("Role is still running")
            time.sleep(
                min(0.2, max(0, deadline - time.monotonic())) if deadline is not None else 0.2
            )

    @lifecycle()
    def logs(self, run, *, offset=0, until=None):
        # The guest journal already bounds the log; read every stored chunk rather
        # than truncating structured CLI output at one MiB. A caller that already
        # knows how much it has read passes that offset to fetch only the rest, and
        # one that knows the log's size passes it to skip the empty page past the end.
        return b"".join(pages(self._log_chunk, run, offset, until))

    def follow(self, run):
        offset = 0
        while True:
            chunk = self._log_chunk(run, offset=offset)
            if chunk:
                offset += len(chunk)
                yield chunk
            elif not self.status(run)["running"]:
                # The process can write its last output and exit between the empty
                # read and the status reply (the guest publishes exit only after the
                # log is closed), so read the settled log to its end before returning.
                while chunk := self._log_chunk(run, offset=offset):
                    offset += len(chunk)
                    yield chunk
                return
            else:
                time.sleep(0.2)

    def resources(self):
        """One machine-wide sample per running VM, plus the host's own counters.

        The VM samples are read without the guest's global lock, so this never waits
        for a provisioning call; a stopped, unready or unreachable VM is reported as
        unknown instead of failing the sample. The host measures each VM process's
        footprint and CPU time, which the guest cannot see.
        """

        def observe(vm):
            try:
                if not vm._state().get("ready") or not vm._running():
                    return None
                return {**vm.rpc("sample", timeout=SAMPLE_TIMEOUT), **vm_process(vm)}
            except (SandboxError, *HOST_FAILURES) as exc:
                LOGGER.warning("Resource sample unavailable (%s)", type(exc).__name__)
                return None

        with failing_as_unavailable("The resource sample is unavailable"):
            host = host_sample()
        return {"host": host, **{name: observe(vm) for name, vm in self._vms().items()}}

    def events(self):
        return self._events.read()

    # ---- export, replacement and discarding -----------------------------------------

    @failing_as_unavailable("The export did not finish")
    def export(self, destination: Path, *, homes=False, boot=False):
        """Unpack the shared trees under ``destination/drive``, and with ``homes`` each
        role's work and provider sessions under ``destination/homes/<role>``.

        With ``boot``, a stopped Linux VM boots for the copy, without the file server or
        the Mac VM, and stops again; the caller guarantees no execution host starts
        meanwhile. Without it the Linux VM must already be running. Returns the member
        names the host's extraction filter refused. A host failure on the way (the
        destination volume, the copy's own process) is ``SandboxUnavailable``.
        """
        self._require_retained()
        if not boot:
            # Shared: runs go on beside the copy, but no stop lands between check and
            # copy.
            with lifecycle_locked(self.firm_locks):
                if not self.linux._running():
                    raise RequestRefused(
                        "The Linux VM is stopped, and this export may not boot it"
                    )
                return self.linux.export(destination, root=TREE, homes=homes)
        with lifecycle_locked(self.firm_locks, exclusive=True):
            # An unfinished first boot has no role data to export.
            if self.linux._state().get("ready") is not True:
                (destination / "drive").mkdir(parents=True, exist_ok=True)
                return []
            started = not self.linux._running()
            if started:
                self.linux.up()
            try:
                return self.linux.export(destination, root=TREE, homes=homes)
            finally:
                if started:
                    self.linux.down()

    def _configured_mac_image(self) -> Path:
        """The image a Mac replacement clones; a retained Mac outlives its ``[mac]`` table."""
        if self.config.mac_image is None:
            raise RequestRefused(
                "Name the Mac station image in [mac] image before replacing the Mac"
            )
        return Path(self.config.mac_image).resolve()

    def _require_retained(self):
        if (self.config.durable / DISCARDED).exists():
            raise RequestRefused(
                "This firm's VMs were discarded; its host records remain, but it cannot boot"
            )

    @failing_as_unavailable("The Mac did not restart")
    @lifecycle(exclusive=True)
    def mac_restart(self):
        """Restart the shared Mac and restore account sessions, keeping Linux running."""
        self._require_retained()
        if self.mac is None:
            raise RequestRefused(NO_MAC)
        with self._station_locks():
            self.mac.down()
            result = self.mac.up()
            self.file_server.reconnect()
            return {**result, **self._ensure_mac_sessions()}

    @lifecycle()
    def mac_session_reset(self, station):
        """Reset only the named account's desktop and attest retained lease cleanup."""
        self._require_retained()
        return self.mac_station(station).session_reset()

    @failing_as_unavailable("The firm's VMs were not replaced")
    @lifecycle(exclusive=True)
    def replace(self):
        """Discard both guest disks and account state, then clone the configured image."""
        self._require_retained()
        with self._station_locks():
            stations = [self.mac_station(n) for n in self.mac.stations] if self.mac else []
            if self.mac is not None:
                image = self._configured_mac_image()
                self.mac._image_base(image)
            self.down()
            if self.mac is not None:
                self.mac.remove()
                for station in stations:
                    station.discard()
                self.mac.image = image
                self._mac_stations.clear()
            self._discard_linux()
            return self.up()

    @failing_as_unavailable("The Mac was not replaced")
    @lifecycle(exclusive=True)
    def mac_replace(self):
        """Remove the stopped Mac for a fresh clone of the configured image on next up.

        Linux and its disk are untouched. Account records are discarded only after
        the shared disk is gone; interrupted removal can be repeated.
        """
        self._require_retained()
        if self.mac is None:
            raise RequestRefused(NO_MAC)
        state = self.state()
        if state != "stopped":
            raise RequestRefused(
                f"Stop the firm before adopting a new Mac image; state is {state}"
            )
        with self._station_locks():
            image = self._configured_mac_image()
            self.mac._image_base(image)
            stations = [self.mac_station(n) for n in self.mac.stations]
            for station in stations:
                for record_path in station._records():
                    self._close_recorded_lease_tunnel(read_record(record_path)["lease_id"])
            self.mac.remove()
            for station in stations:
                station.discard()
            self.mac.image = image
            self._mac_stations.clear()
            return {"replaced": True}

    @failing_as_unavailable("The firm's VMs were not discarded")
    @lifecycle(exclusive=True)
    def discard(self):
        """Discard every VM and guest disk for good, keeping the host records.

        Unlike replacement nothing boots again. The marker is written before any disk
        goes, so a repeated call finishes an interrupted discard, and from then on ``up``,
        ``replace`` and ``export`` refuse the firm. The Mac lease records stay with the
        firm's other host records.
        """
        state = self.state()
        if state not in {"stopped", "discarded"}:
            raise RequestRefused(
                f"Stop the firm's VMs before discarding them; state is {state}"
            )
        with self._station_locks():
            save(self.config.durable / DISCARDED, {"discarded_at": time.time()})
            if self.mac is not None:
                self.mac.remove()
            self._discard_linux()
        self._events.write("firm.discarded")
        return {"discarded": True}

    @failing_as_unavailable("The firm's VM runtime directories were not removed")
    def remove_runtimes(self):
        """Remove what the firm's stopped VMs keep outside the firm directory.

        For the caller about to delete that directory, which holds the lifecycle lock
        itself. A VM that is running, or a runtime that is another firm's, is refused.
        Both VMs' places are looked at whatever the configuration says now: a Mac the
        firm once had leaves its runtime behind as well.
        """
        for instance in ("linux", "mac"):
            lima_paths(self.config.durable / instance, instance=instance).remove_runtime()

    def _discard_linux(self):
        # Role identities and the shared trees must not outlive the accounts they
        # were provisioned for; a fresh VM reuses role names and UIDs.
        self.linux.remove()
        self.file_server.discard()

    def _admit(self, spec: RunSpec, drive=None):
        run_id = spec.run_id or "run-" + uuid4().hex[:16]
        if not self.linux._state()["ready"]:
            raise RequestRefused("Call up() before starting roles")
        env, secret_env = proxied(
            self.linux.network.proxy_url(spec.role_id), spec.env, spec.secret_env
        )
        payload = dict(
            role_id=spec.role_id,
            run_id=run_id,
            argv=list(spec.argv),
            clean_up=spec.clean_up,
            stateless=spec.stateless,
            env=env,
            stdin=base64.b64encode(spec.stdin).decode(),
            organization=spec.organization.address if spec.organization else None,
            drive=drive,
            secrets={key: base64.b64encode(value).decode() for key, value in spec.secrets.items()},
            secret_env=secret_env,
        )
        # The guest steps its clock to the host's before each launch; the time is read
        # at each send, so a retry never carries a stale one.
        try:
            self.linux._rpc("start", **payload, host_time=time.time())
        except SandboxUnavailable as first:
            # A lost reply is not a failed launch. The guest reconciles the same
            # immutable request by run ID, without executing it twice.
            try:
                self.linux._rpc("start", **payload, host_time=time.time())
            except SandboxUnavailable as exc:
                if isinstance(first, RequestNotSent) and isinstance(exc, RequestNotSent):
                    # Neither attempt reached the guest: nothing was launched.
                    raise SandboxUnavailable(f"{run_id} was not launched: {exc}") from exc
                raise SandboxUnavailable(
                    f"Launch outcome unknown for {run_id}; recover with ps/stop or down: {exc}"
                ) from exc
        return Run(spec.role_id, run_id, self.linux._state()["generation"])

    def _stop_run(self, run, timeout):
        """Terminate immediately; timeout bounds the guest acknowledgement and exit wait.

        The guest answers a stop only once it has settled the slice or spent its own
        settlement budget (``linux_vm_guest.SETTLE_TIMEOUT``), so a bound below that budget
        could never be answered and is the caller's error.
        """
        budget = linux_vm_guest.SETTLE_TIMEOUT
        if not isinstance(timeout, (int, float)) or not budget <= timeout < float("inf"):
            raise ValueError(
                f"Stop timeout must be finite and at least the guest's {budget} s to settle"
            )
        deadline = time.monotonic() + timeout
        self._check_run(run)
        try:
            result = self.linux.rpc("stop", run_id=run.run_id, timeout=timeout)
        except GuestRefused as exc:
            if exc.code != linux_vm_guest.UNSETTLED:
                raise
            # The guest answered: its settlement of this run failed, and the run is as
            # it was, still running or awaiting cleanup.
            raise RunUnsettled(f"The guest did not settle the run: {exc}") from exc
        while result.get("running"):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RunUnsettled("Role is still running")
            result = self.linux.rpc("status", run_id=run.run_id, timeout=remaining)
            if result.get("running"):
                time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        if result.get("unresolved"):
            raise RunUnsettled("Role cleanup remains unresolved; restart or replace the VM")
        return result

    @lifecycle()
    def _log_chunk(self, run, *, offset=0, limit=PAGE_BYTES):
        self._check_run(run)
        if offset < 0 or not 0 <= limit <= MAX_FILE:
            raise ValueError("Invalid log range")
        # Checked as base64 where it entered (guest_results).
        return base64.b64decode(self.linux.rpc("logs", run_id=run.run_id, offset=offset,
                                                limit=limit)["data"])
