"""One Mac station's lease, release, recovery and relay, over the Mac stand-in.

Every guest call reaches the real guest controller over a simulated Mac
(``tools.test_support.mac_stand_in``); what a lease leaves on a station is put there as a
lease would leave it, and the controller finds and cleans it.
"""

import fcntl
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from firm_sandbox import lima_paths, mac_station
from firm_sandbox import mac_vm_guest as controller
from firm_sandbox.errors import (
    LEASE_NOT_HELD,
    NEEDS_RECOVERY,
    NOT_ENROLLED,
    SESSION_NOT_READY,
    STATION_BUSY,
    RequestRefused,
    SandboxUnavailable,
)
from firm_sandbox.file_server import Credentials
from firm_sandbox.mac_station import (
    DIRTY_MARKER,
    DIRTY_MARKER_CONTENT,
    SAID_CHARACTERS,
    HelperNotReady,
    Lease,
    MacStation,
    RelayNotConnected,
    StationConnection,
    station_locks,
)
from firm_sandbox.models import VMSettings
from tools.test_support.mac_stand_in import LOST, SimulatedMacVM, booted_mac, mac_image

LEASE = "0" * 31 + "1"
OTHER = "0" * 31 + "2"
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleKeyMaterial firm-mac-lease"
GIB = 1 << 30
# A clean station's baseline: its desktop's own launchd services and nothing else.
BASELINE = {
    "processes": [],
    "services": ["gui/502/com.apple.Finder", "gui/502/dev.firm.station-helper"],
    "launch_agents": [],
    "crontab": "",
}
# What a station reads back once its desktop will neither lock nor sleep.
AWAKE = {
    "screen_lock": "screenLock is off",
    "screen_saver_idle": 0,
    "relock_at_login": False,
    "power": {"displaysleep": 0, "sleep": 0, "disksleep": 0},
}
# A guest call whose connection dropped before the controller served it.
UNREACHABLE = f"Guest control connection failed: {LOST.decode()}"
ACQUIRE = [
    "station-account", "step-clock", "station-session-ensure", "station-keep-awake",
    "station-reclaim", "station-baseline", "sample", "station-mount", "station-key-install",
]
RELEASE = [
    "station-key-remove", "station-kill-sessions", "station-sweep", "station-unmount",
    "station-reclaim", "station-verify", "station-command-log", "sample",
]


@pytest.fixture
def vm(tmp_path, monkeypatch):
    """A booted Mac of two enrolled stations, run by its real guest controller."""
    monkeypatch.setattr(lima_paths, "RUNTIME_PARENT", tmp_path / "runtime" / "lima")
    with booted_mac(tmp_path / "mac-guest", monkeypatch, stations=2) as machine:
        root = tmp_path / "vm"
        root.mkdir(mode=0o700)
        settings = VMSettings(root, firm_locks=tmp_path / "locks", firm_id="test-firm",
                              cpus=4, memory_gib=8)
        vm = SimulatedMacVM(settings, mac_image(tmp_path / "image", 2), machine)
        vm.up()
        machine.requests.clear()
        yield vm


def tunnel_closed(lease_id):
    return {"tunnel_closed": True}


@pytest.fixture
def station(vm):
    return MacStation(vm, 1, revoke=tunnel_closed)


@pytest.fixture
def mac(vm):
    """The simulated Mac itself."""
    return vm.guest


@pytest.fixture
def bounds(monkeypatch):
    """Each guest call's (operation, reply deadline), as the guest-control channel gets them."""
    from firm_sandbox import guest_control

    seen = []
    channel = guest_control.control_request

    def bounded(vm, controller_argv, operation, /, *, timeout=120, **options):
        seen.append((operation, timeout))
        return channel(vm, controller_argv, operation, timeout=timeout, **options)

    monkeypatch.setattr(guest_control, "control_request", bounded)
    return seen


@pytest.fixture
def relays(monkeypatch):
    """Each helper relay a station opens, as (binding, recovery only, connection)."""
    opened = []
    real = mac_station.StationConnection

    def recording(argv, binding, seconds, **options):
        connection = real(argv, binding, seconds, **options)
        opened.append((binding, options["recovery_only"], connection))
        return connection

    monkeypatch.setattr(mac_station, "StationConnection", recording)
    return opened


@pytest.fixture
def quick(monkeypatch):
    """A Mac whose sweep and session cleanup give up within a second or two, so work that
    will not stop is reported without the guest's full budget."""
    monkeypatch.setattr(controller, "LEASE_SWEEP_TIMEOUT", 1.0)
    monkeypatch.setattr(controller, "SWEEP_SECONDS", 2)


def operations(vm, start=0):
    return [operation for operation, _ in vm.guest.requests[start:]]


def sent(vm, operation):
    return [payload for name, payload in vm.guest.requests if name == operation]


def drive(station):
    return str(station.vm.guest.home(station.station) / "drive")


def key(station):
    return controller.LEASE_KEYS / station.user


def desktop(station):
    return station.vm.guest.desktops[station.station]


def acquire(station, lease_id=LEASE, role_id="r-e1", **options):
    """The lease alone; ``station.acquire`` also returns a best-effort disk reading
    and what its reclaim removed. With a ``grant`` step, what that step returns."""
    granted = station.acquire(
        lease_id,
        role_id,
        Credentials("firmfile-abc", "secret", 4450),
        KEY,
        address="founder/dev",
        activation_id="a-1",
        **options,
    )
    return granted if options.get("grant") is not None else granted[0]


def lock_is_free(station):
    # The station lock is a firm host lock, not state of the Mac VM, and names its station.
    assert not (station.root / "locks").exists()
    with (station.firm_locks / f"mac-station-{station.station}").open() as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def stays_mounted(station):
    """The station's drive will not unmount."""
    station.vm.guest.stuck_mounts.add(drive(station))


def cleaned_by_hand(station):
    """The owner's own cleanup, which recovery only verifies: the drive that would not
    unmount is unmounted, and the key of a lease never released is gone."""
    station.vm.guest.stuck_mounts.discard(drive(station))
    station.vm.guest.mounts.discard(drive(station))
    key(station).unlink(missing_ok=True)


@contextmanager
def drive_back_for_reclaim(monkeypatch):
    """The drive is mounted again while the station's reclaim looks, and only then."""
    reclaim = controller.reclaim_station_files

    def remounted(info, deadline, publish):
        with monkeypatch.context() as patch:
            patch.setattr(controller, "drive_mounted_at", lambda info, home: True)
            return reclaim(info, deadline, publish)

    with monkeypatch.context() as patch:
        patch.setattr(controller, "reclaim_station_files", remounted)
        yield


def answering(monkeypatch, operation, change):
    """The controller's ``operation`` answers what ``change`` makes of its real answer,
    as a controller other than this host's might."""
    real = getattr(controller, operation)
    monkeypatch.setattr(controller, operation, lambda *args: change(real(*args)))


# ---- the lease ---------------------------------------------------------------------


def test_acquire_takes_baseline_marker_drive_and_key_and_returns_the_endpoint(
    station, bounds
):
    lease = acquire(station)
    assert lease == Lease(
        LEASE, 1, "127.0.0.1", 2222, "firmstation1", "/Users/firmstation1/drive",
        "/Users/firmstation1/drive/org/founder/dev/work", "/Users/firmstation1/scratch",
    )
    # The baseline takes the guest's one lock, so the free space read after it is never
    # a reading taken while a reclaim whose reply was lost is still deleting.
    assert operations(station.vm) == ACQUIRE
    (mount,) = sent(station.vm, "station-mount")
    assert mount["drive"]["password"] == "secret"
    assert 319 < dict(bounds)["station-mount"] <= 320
    assert sent(station.vm, "station-key-install") == [{"station": 1, "public_key": KEY}]
    assert all(
        payload["station"] == 1
        for operation, payload in station.vm.guest.requests
        if operation.startswith("station-")
    )
    # The guest mounted the drive with the holder's credentials and installed its key.
    assert drive(station) in station.vm.guest.mounts
    assert key(station).read_text() == KEY + "\n"
    record = json.loads((station.root / "leases" / f"{LEASE}.json").read_text())
    assert record["role_id"] == "r-e1" and record["activation_id"] == "a-1"
    assert record["baseline"] == BASELINE
    assert record["steps"] == ["drive_mounted", "key_installed"]
    assert record["disk"] == {"acquired": {"free_bytes": 60 * GIB, "total_bytes": 100 * GIB}}
    assert record["disk_reclaimed"] == 0
    assert (station.root / DIRTY_MARKER).read_bytes() == DIRTY_MARKER_CONTENT
    status = station.status()
    assert status == {
        "configured": True, "station": 1, "enrolled": True, "held": True, "lease_id": LEASE,
        "holder": "r-e1", "since": record["acquired_at"], "dirty": False,
    }
    assert station.holds(LEASE) and not station.holds(OTHER)
    with pytest.raises(RequestRefused, match="already leased") as busy:
        acquire(station, OTHER, "r-e2")
    assert busy.value.code == STATION_BUSY


def test_release_verifies_four_checks_and_clears_marker_record_and_lock(
    station, bounds, relays
):
    acquire(station)
    # The lease's shell history of commands, which the guest hands over at release.
    log = controller.COMMAND_LOGS / station.user / "commands.log"
    log.parent.mkdir()
    log.write_bytes(b"2026 cmd\n")
    asked = len(station.vm.guest.requests)
    result = station.release(LEASE)
    assert result["clean"] is True and result["errors"] == []
    assert set(result["checks"]) == {
        "access_revoked", "work_stopped", "drive_detached", "desktop_usable",
    }
    assert all(check["ok"] for check in result["checks"].values())
    assert result["disk"] == {"free_bytes": 60 * GIB, "total_bytes": 100 * GIB}
    assert result["disk_reclaimed"] == 0
    assert operations(station.vm, asked) == RELEASE
    assert sent(station.vm, "station-sweep") == [{"station": 1, "baseline": BASELINE}]
    assert 479 < dict(bounds)["station-sweep"] <= 480
    # The helper is released before the sweep; after the unmount a fresh connection
    # verifies its ledger again, then reports.
    assert desktop(station).requests == ["release", "release", "status", "list_apps"]
    assert len(relays) == 2 and all(recovery for _, recovery, _ in relays)
    assert drive(station) not in station.vm.guest.mounts and not key(station).exists()
    assert not (station.root / DIRTY_MARKER).exists()
    assert not (station.root / "leases" / f"{LEASE}.json").exists()
    assert (station.root / "leases" / f"{LEASE}.log").read_bytes() == b"2026 cmd\n"
    assert log.read_bytes() == b""
    assert station.status()["held"] is False and station.status()["dirty"] is False
    lock_is_free(station)
    assert acquire(station, OTHER, "r-e2").lease_id == OTHER


CLEARINGS = {
    # Every way a station's record and marker come off, each through StationLease.clear:
    # the holder's release, a release from the record, the owner's recovery, a reset.
    "release": lambda station: station.release(LEASE),
    "recorded release": lambda station: station.abandon() or station.release(LEASE),
    "recovery": lambda station: station.abandon() or station.recover(confirm_cleanup=True),
    "session reset": lambda station: station.abandon() or station.session_reset()["cleanup"],
}


@pytest.mark.parametrize("clearing", CLEARINGS)
def test_every_clearing_keeps_an_unclean_station_and_clears_only_a_verified_one(
    station, clearing
):
    clear = CLEARINGS[clearing]
    acquire(station)
    record = station._record_path(LEASE)
    stays_mounted(station)
    result = clear(station)
    assert result["clean"] is False
    assert (station.root / DIRTY_MARKER).read_bytes() == DIRTY_MARKER_CONTENT
    kept = json.loads(record.read_text())
    assert kept["cleanup"]["clean"] is False and kept["baseline"] == BASELINE
    assert station.status()["dirty"] is True
    lock_is_free(station)
    cleaned_by_hand(station)
    # Once the lease is let go, every clearing takes the record path again.
    assert CLEARINGS["recorded release" if clearing == "release" else clearing](
        station
    )["clean"] is True
    assert not (station.root / DIRTY_MARKER).exists() and not record.exists()
    assert station.status()["dirty"] is False
    lock_is_free(station)
    assert acquire(station, OTHER, "r-e2").lease_id == OTHER


@pytest.mark.parametrize("clearing", CLEARINGS)
def test_every_clearing_refuses_an_unsafe_marker_before_asking_the_guest(station, clearing):
    acquire(station)
    marker = station.root / DIRTY_MARKER
    marker.chmod(0o644)
    asked = len(station.vm.guest.requests)
    with pytest.raises(RequestRefused, match="Unsafe Mac dirty marker"):
        CLEARINGS[clearing](station)
    assert operations(station.vm, asked) == []
    assert marker.exists() and station._record_path(LEASE).exists()
    lock_is_free(station)


def test_a_clearing_cut_short_after_the_marker_still_leaves_the_record_to_block(
    station, monkeypatch
):
    acquire(station)
    record = station._record_path(LEASE)
    remove = mac_station._remove

    def crash_at_the_record(path):
        if path == record:
            raise OSError("host stopped")
        remove(path)

    monkeypatch.setattr(mac_station, "_remove", crash_at_the_record)
    # The host's own failure is the release's: it did not finish.
    with pytest.raises(SandboxUnavailable, match="release did not finish: host stopped"):
        station.release(LEASE)
    assert not (station.root / DIRTY_MARKER).exists() and record.exists()
    assert station.status()["dirty"] is True
    with pytest.raises(RequestRefused) as refused:
        acquire(station, OTHER, "r-e2")
    assert refused.value.code == NEEDS_RECOVERY


def test_release_of_a_stale_or_unknown_lease_is_a_no_op(station):
    assert station.release(OTHER) == {"status": "ok", "lease_id": OTHER, "gone": True}
    acquire(station)
    assert station.release(OTHER)["gone"] is True
    assert station.status()["held"] is True
    assert operations(station.vm) == ACQUIRE
    station.release(LEASE)
    assert station.release(LEASE)["gone"] is True


def test_acquire_and_release_each_record_their_own_disk_reading(station, mac):
    lease, disk, reclaimed = station.acquire(
        LEASE, "r-e1", Credentials("firmfile-abc", "secret", 4450), KEY,
        address="founder/dev", activation_id="a-1",
    )
    assert lease.lease_id == LEASE
    assert disk == {"free_bytes": 60 * GIB, "total_bytes": 100 * GIB}
    assert reclaimed == 0
    record = json.loads((station.root / "leases" / f"{LEASE}.json").read_text())
    assert record["disk"] == {"acquired": disk}
    # The station filled between acquire and release; release takes its own reading.
    mac.disk["used_bytes"] = 70 * GIB
    result = station.release(LEASE)
    assert result["clean"] is True
    assert result["disk"] == {"free_bytes": 30 * GIB, "total_bytes": 100 * GIB}
    assert result["disk_reclaimed"] == 0


def test_a_failing_sample_leaves_acquire_and_release_unchanged(station, mac):
    mac.unreachable.add("sample")
    lease, disk, reclaimed = station.acquire(
        LEASE, "r-e1", Credentials("firmfile-abc", "secret", 4450), KEY,
        address="founder/dev", activation_id="a-1",
    )
    assert lease.lease_id == LEASE
    assert disk == {"free_bytes": None, "total_bytes": None}
    # An unknown free-space reading cannot be compared with the floor, so it never
    # refuses on its own account.
    assert reclaimed == 0
    record = json.loads((station.root / "leases" / f"{LEASE}.json").read_text())
    assert record["disk"] == {"acquired": disk}
    assert record["steps"] == ["drive_mounted", "key_installed"]
    result = station.release(LEASE)
    assert result["clean"] is True and result["errors"] == []
    assert result["disk"] == {"free_bytes": None, "total_bytes": None}
    assert result["disk_reclaimed"] == 0
    assert not (station.root / DIRTY_MARKER).exists()


def test_an_unreadable_data_volume_is_an_unknown_reading(station, mac):
    mac.disk = None
    lease, disk, _reclaimed = station.acquire(
        LEASE, "r-e1", Credentials("firmfile-abc", "secret", 4450), KEY,
        address="founder/dev", activation_id="a-1",
    )
    assert lease.lease_id == LEASE and disk == {"free_bytes": None, "total_bytes": None}


def test_a_sample_reply_shaped_wrong_leaves_acquire_and_release_unchanged(
    station, monkeypatch
):
    answering(monkeypatch, "sample", lambda sample: ["not", "a", "mapping"])
    lease, disk, reclaimed = station.acquire(
        LEASE, "r-e1", Credentials("firmfile-abc", "secret", 4450), KEY,
        address="founder/dev", activation_id="a-1",
    )
    assert lease.lease_id == LEASE
    assert disk == {"free_bytes": None, "total_bytes": None}
    assert reclaimed == 0
    record = json.loads((station.root / "leases" / f"{LEASE}.json").read_text())
    assert record["disk"] == {"acquired": disk}
    result = station.release(LEASE)
    assert result["clean"] is True and result["errors"] == []
    assert result["disk"] == {"free_bytes": None, "total_bytes": None}
    assert not (station.root / DIRTY_MARKER).exists()


def test_acquire_refuses_a_mac_without_the_station_account_and_leaves_nothing(station, mac):
    del mac.accounts["firmstation1"]
    with pytest.raises(RequestRefused, match="no station account") as refused:
        acquire(station)
    assert refused.value.code == NOT_ENROLLED
    assert operations(station.vm) == ["station-account"]
    assert not (station.root / DIRTY_MARKER).exists() and station.status()["dirty"] is False
    lock_is_free(station)


def test_acquire_skips_a_station_whose_desktop_cannot_be_made(station, mac):
    # The account no longer takes the password the Mac recorded for it.
    mac.passwords["firmstation1"] = "changed by hand"
    with pytest.raises(RequestRefused, match="session is not ready: login_failed") as excinfo:
        acquire(station)
    assert excinfo.value.code == SESSION_NOT_READY
    assert operations(station.vm) == ACQUIRE[:4]
    assert not (station.root / DIRTY_MARKER).exists()
    assert not (station.root / "leases").exists()
    lock_is_free(station)


def test_ensure_session_reports_transport_failure_as_not_ready(station, mac, bounds):
    mac.unreachable.add("station-session-ensure")
    assert station.ensure_session() == {
        "station": 1,
        "user": "firmstation1",
        "uid": 502,
        "ready": False,
        "created": False,
        "helper": None,
        "failure": "session_not_ready",
        "awake": AWAKE,
        "error": UNREACHABLE,
    }
    assert station.vm.guest.requests == [
        ("station-session-ensure", {"station": 1}),
        ("station-keep-awake", {"station": 1}),
    ]
    assert [operation for operation, _ in bounds] == [
        "station-session-ensure", "station-keep-awake",
    ]
    assert 89 < bounds[0][1] <= 90


@pytest.mark.parametrize("bad", [
    {"power": {"displaysleep": 10}}, {"power": {"sleep": 1}}, {"relock": True},
])
def test_a_desktop_that_would_lock_or_sleep_is_not_ready_whatever_the_setter_said(
    station, mac, bad
):
    # The station's own setter restates its lock and idle time, never the machine's.
    mac.power.update(bad.get("power", {}))
    mac.relock = bad.get("relock", False)
    result = station.ensure_session()
    assert result["ready"] is False and result["failure"] == "session_not_ready"
    assert result["awake"]["screen_lock"] == "screenLock is off"
    assert result["awake"]["power"] == mac.power
    assert result["awake"]["relock_at_login"] is mac.relock


def test_a_blocked_login_is_not_followed_by_the_awake_step(station):
    # It would offer the rejected password once more, one failed login per boot.
    (controller.STATE / "station-1-login-failures").write_text("2")
    result = station.ensure_session()
    assert result["failure"] == "login_blocked" and result["awake"] is None
    assert "station-keep-awake" not in operations(station.vm)


def test_ensure_session_reports_awake_failure_as_not_ready(station, mac):
    mac.log_in(1)
    # The desktop is there; the account refuses the recorded password its lock asks for.
    mac.passwords["firmstation1"] = "changed by hand"
    result = station.ensure_session()
    assert result["ready"] is False
    assert result["failure"] == "session_not_ready"
    assert result["awake"] is None
    # The station's own refusal, which the controller answers, not a controller fault.
    assert result["error"].startswith("The station refused to turn its screen lock off (1)")
    assert result["error"].endswith("Authentication failed")
    with pytest.raises(RequestRefused, match="refused to turn its screen lock off"):
        station.vm._rpc("station-keep-awake", station=1)


def test_session_reset_is_numbered_bounded_and_refused_under_a_lease(station, bounds):
    result = station.session_reset()
    assert result["reset"] is True and result["ready"] is True
    assert station.vm.guest.requests == [
        ("station-key-remove", {"station": 1}),
        ("station-session-reset", {"station": 1}),
    ]
    assert 209 < dict(bounds)["station-session-reset"] <= 210
    acquire(station)
    with pytest.raises(RequestRefused, match="already leased"):
        station.session_reset()


def test_session_reset_attests_and_clears_a_retained_lease_record(station):
    acquire(station)
    # The holder's process is gone: its lock with it, its record and marker left.
    station.abandon()
    result = station.session_reset()
    assert result["ready"] is True
    assert result["cleanup"]["clean"] is True
    assert result["cleanup"]["verify"]["ok"] is True
    operations_sent = operations(station.vm)
    reset = operations_sent.index("station-session-reset")
    assert "station-key-remove" in operations_sent[:reset]
    assert "station-sweep" in operations_sent[reset:]
    assert "station-reclaim" in operations_sent[reset:]
    assert operations_sent[-3:] == ["station-verify", "station-command-log", "sample"]
    assert not (station.root / DIRTY_MARKER).exists()
    assert station._records() == []


def test_session_reset_leaves_a_marker_without_its_baseline_dirty(station):
    station.root.mkdir(mode=0o700, parents=True)
    marker = station.root / DIRTY_MARKER
    marker.write_bytes(DIRTY_MARKER_CONTENT)
    marker.chmod(0o600)
    result = station.session_reset()
    assert result["ready"] is False
    assert result["failure"] == "cleanup_baseline_missing"
    assert result["cleanup"]["clean"] is False
    assert marker.exists()
    assert station.vm.guest.requests == []


def test_whole_machine_station_locks_are_reentrant_for_per_station_calls(station):
    with station_locks(station.firm_locks, (2, 1)):
        assert station.ensure_session()["ready"] is True
        assert station.awake_status() == AWAKE
    lock_is_free(station)


# ---- admission and reclaim -----------------------------------------------------------


def category(evidence, name):
    return next(entry for entry in evidence["categories"] if entry["category"] == name)


def test_acquire_refuses_below_the_disk_floor_and_leaves_nothing(station, mac):
    from firm_sandbox.mac_station import StationDiskFull

    mac.disk["used_bytes"] = 99 * GIB
    for name in ("a", "b", "c"):
        mac.litter(1, f"Library/Caches/{name}", b"x" * 1000)
    with pytest.raises(StationDiskFull) as excinfo:
        acquire(station)
    assert excinfo.value.station == 1
    assert excinfo.value.disk == {"free_bytes": 1 * GIB, "total_bytes": 100 * GIB}
    assert excinfo.value.disk_reclaimed == 3000
    # Why the station is still full after reclaiming travels with the refusal.
    evidence = excinfo.value.evidence()["reclaim"]
    assert (evidence["completed"], evidence["timed_out"], evidence["refused"]) == (
        True, False, None,
    )
    assert category(evidence, "caches") == {
        "category": "caches", "count": 3, "bytes": 3000, "skipped": 0, "skipped_bytes": 0,
        "skipped_reasons": [],
    }
    assert operations(station.vm) == ACQUIRE[:7]
    # Nothing was granted, so there is nothing for a later release or recovery to verify.
    assert not (station.root / DIRTY_MARKER).exists()
    assert not (station.root / "leases").exists()
    assert station.status()["dirty"] is False
    lock_is_free(station)
    # A fresh station may try again right away.
    mac.disk["used_bytes"] = 40 * GIB
    assert acquire(station).lease_id == LEASE


def test_a_reclaim_refusal_is_reported_when_final_state_is_clean(station, monkeypatch):
    """A current clean assessment supersedes an earlier reclaim refusal."""
    acquire(station)
    with drive_back_for_reclaim(monkeypatch):
        result = station.release(LEASE)
    assert result["clean"] is True
    assert result["checks"]["drive_detached"] == {"ok": True, "mounted": False}
    assert result["reclaim"]["refused"] == "drive_mounted"
    assert not (station.root / DIRTY_MARKER).exists()
    assert station.recover(confirm_cleanup=True)["clean"] is True
    # The owner's recovery reclaims after its own verification, so there the refusal is
    # the newest evidence of the drive, and it outranks the clean read before it.
    acquire(station, OTHER)
    station.abandon()
    cleaned_by_hand(station)
    with drive_back_for_reclaim(monkeypatch):
        result = station.recover(confirm_cleanup=True)
    assert result["clean"] is False
    assert result["checks"]["drive_detached"] == {"ok": False, "mounted": True}


def test_a_clean_release_still_says_what_reclaim_left_and_which_simulator_steps_failed(
    station, mac
):
    """Reclaiming less than hoped never dirties, so the release result is where it shows."""
    acquire(station)
    mac.litter(1, "Library/Developer/Xcode/DerivedData/App/build", b"x" * 5000)
    mac.simulators = {
        "default": (None, ""),
        "testing": (149, "Unable to delete devices: CoreSimulatorService connection became "
                         "invalid"),
    }
    result = station.release(LEASE)
    assert result["clean"] is True and result["disk_reclaimed"] == 5000
    assert result["reclaim"]["completed"] is True
    assert category(result["reclaim"], "xcode") == {
        "category": "xcode", "count": 2, "bytes": 5000, "skipped": 0, "skipped_bytes": 0,
        "skipped_reasons": [],
    }
    # Only a step that did not complete says how it ended.
    assert result["simulators"] == [
        {"step": "shutdown", "completed": True, "timed_out": False},
        {"step": "default", "completed": False, "timed_out": True, "returncode": None,
         "said": None},
        {"step": "testing", "completed": False, "timed_out": False, "returncode": 149,
         "said": "Unable to delete devices: CoreSimulatorService connection became invalid"},
    ]


def test_a_failed_steps_output_is_kept_short_and_ascii(station, mac):
    """The release is one journal event with a size cap; escaped output must not overrun it."""
    acquire(station)
    mac.simulators = {"testing": (1, "é" * 1000 + "x" * 200 + "ends here")}
    step = next(step for step in station.release(LEASE)["simulators"]
                if step["step"] == "testing")
    assert len(step["said"]) == SAID_CHARACTERS and step["said"].isascii()
    assert step["said"].endswith("ends here")


def test_acquire_does_not_refuse_when_free_space_is_unknown(station, mac):
    mac.unreachable.add("sample")
    assert acquire(station).lease_id == LEASE


def test_acquire_tolerates_a_failed_reclaim_and_grants_from_measured_free_space(station, mac):
    mac.unreachable.add("station-reclaim")
    lease, disk, reclaimed = station.acquire(
        LEASE, "r-e1", Credentials("firmfile-abc", "secret", 4450), KEY,
        address="founder/dev", activation_id="a-1",
    )
    assert lease.lease_id == LEASE
    assert disk == {"free_bytes": 60 * GIB, "total_bytes": 100 * GIB}
    assert reclaimed is None
    record = json.loads((station.root / "leases" / f"{LEASE}.json").read_text())
    assert record["disk_reclaimed"] is None


def test_lease_scratch_comes_from_the_guest_mount_reply(station, monkeypatch):
    answering(monkeypatch, "station_mount", lambda mount: {
        **mount, "scratch": "/Users/firmstation1/scratch-fresh",
    })
    assert acquire(station).scratch == "/Users/firmstation1/scratch-fresh"


def test_reclaim_failure_leaves_the_station_dirty_though_all_four_checks_pass(station, mac):
    acquire(station)
    mac.unreachable.add("station-reclaim")
    result = station.release(LEASE)
    assert result["clean"] is False
    assert all(check["ok"] for check in result["checks"].values())
    assert result["disk_reclaimed"] is None
    assert result["errors"] == [f"reclaim: {UNREACHABLE}"]
    assert (station.root / DIRTY_MARKER).exists()
    # A later release, once the guest answers again, may still succeed.
    mac.unreachable.clear()
    assert station.release(LEASE)["clean"] is True


def test_reclaiming_less_than_hoped_is_reported_evidence_not_a_failure(
    station, mac, monkeypatch
):
    acquire(station)
    mac.litter(1, "Library/Caches/big", b"x" * 5000)
    # The reclaim ran out of its time before it removed anything.
    monkeypatch.setitem(controller.STATION_WORKERS, "reclaim", lambda info, deadline, publish: (
        controller.reclaim_station_files(info, time.monotonic(), publish)
    ))
    result = station.release(LEASE)
    assert result["clean"] is True
    assert result["reclaim"]["completed"] is False and result["reclaim"]["timed_out"] is True
    assert result["disk_reclaimed"] == 0
    assert not (station.root / DIRTY_MARKER).exists()


def test_the_two_long_guest_calls_use_a_host_timeout_above_the_guests_own_bound(
    station, bounds
):
    acquire(station)
    station.release(LEASE)
    timeouts = {operation: timeout for operation, timeout in bounds
                if operation in {"station-sweep", "station-reclaim"}}
    # Simulator commands + one sweep deadline + two locks + transport allowance.
    assert timeouts["station-sweep"] >= 75 + controller.SWEEP_SECONDS + 20 + 25 - 1
    assert timeouts["station-reclaim"] >= 60 + 20 + 25 - 1


def leave_key_directory(station):
    """The holder left a directory where the station's lease key was."""
    path = key(station)
    path.unlink()
    path.mkdir()


def leave_session(station):
    """The holder's SSH session, which no signal ends."""
    mac = station.vm.guest
    mac.unkillable.add(mac.sign_in(station.station))


def leave_work(station):
    """A process of the lease's that no signal ends, and a LaunchAgent it installed."""
    mac = station.vm.guest
    mac.unkillable.add(mac.work(station.station))
    mac.agent(station.station)


def leave_apps(station):
    """An application the helper cannot close for its release."""
    helper = desktop(station)
    helper.apps.append({"path": "/Applications/TextEdit.app", "pid": 9})
    helper.refusals["release"] = ("operation_failed", "applications are still running")


@pytest.mark.parametrize(
    "leave, failed",
    [
        (leave_key_directory, {"access_revoked"}),
        # A session that will not end is the lease's work, too.
        (leave_session, {"access_revoked", "work_stopped"}),
        (leave_work, {"work_stopped"}),
        (stays_mounted, {"drive_detached"}),
        (lambda station: desktop(station).state.update(clean=False), {"desktop_usable"}),
        (lambda station: desktop(station).state.update(environment="not-a-station"),
         {"desktop_usable"}),
        (leave_apps, {"desktop_usable"}),
    ],
)
def test_each_failed_check_leaves_the_marker_and_blocks_the_next_acquire(
    station, quick, leave, failed
):
    acquire(station)
    leave(station)
    result = station.release(LEASE)
    assert result["clean"] is False
    assert {name for name, check in result["checks"].items() if not check["ok"]} == failed
    assert (station.root / DIRTY_MARKER).exists()
    record = json.loads((station.root / "leases" / f"{LEASE}.json").read_text())
    assert all(record["cleanup"]["checks"][name]["ok"] is False for name in failed)
    lock_is_free(station)
    status = station.status()
    assert status["held"] is False and status["dirty"] is True and status["lease_id"] == LEASE
    with pytest.raises(RuntimeError, match="verified release or owner recovery"):
        acquire(station, OTHER, "r-e2")


def test_failed_guest_step_is_reported_not_raised(station, mac):
    acquire(station)
    mac.unreachable.add("station-sweep")
    result = station.release(LEASE)
    assert result["clean"] is False
    assert result["checks"]["work_stopped"]["ok"] is False
    assert result["errors"] == [f"sweep: {UNREACHABLE}"]
    assert (station.root / DIRTY_MARKER).exists()


def test_new_work_in_final_read_retries_with_remaining_budget_and_no_simulators(
    station, mac, monkeypatch,
):
    acquire(station)
    clock = {"now": 0.0}
    monkeypatch.setattr(mac_station.time, "monotonic", lambda: clock["now"])
    rpc, preflight = station._station_rpc, station._preflight

    def elapsed_assessment(operation, **payload):
        if operation == "station-verify":
            clock["now"] += 40
        return rpc(operation, **payload)

    def work_during_the_desktop_check(record):
        if not mac.processes and not sent(station.vm, "station-verify"):
            mac.work(1)
        return preflight(record)

    monkeypatch.setattr(station, "_station_rpc", elapsed_assessment)
    monkeypatch.setattr(station, "_preflight", work_during_the_desktop_check)
    result = station.release(LEASE)
    sweeps = sent(station.vm, "station-sweep")
    assert result["clean"] is True and len(result["sweeps"]) == 2
    assert len(sweeps) == 2
    assert sweeps[1]["simulators"] is False
    remaining = result["sweeps"][0]["remaining_seconds"]
    assert sweeps[1]["seconds"] == pytest.approx(remaining - 40)
    assert mac.processes == {}


def test_a_release_that_sweeps_twice_reports_what_both_reclaims_removed(
    station, mac, monkeypatch
):
    """The second reclaim finds what the first left, which alone would read as nothing."""
    acquire(station)
    mac.litter(1, "Library/Developer/Xcode/DerivedData/App/build", b"x" * 5000)
    preflight = station._preflight

    def work_during_the_desktop_check(record):
        if not mac.processes and not sent(station.vm, "station-verify"):
            mac.work(1)
        return preflight(record)

    monkeypatch.setattr(station, "_preflight", work_during_the_desktop_check)
    result = station.release(LEASE)
    assert result["clean"] is True and len(result["sweeps"]) == 2
    assert result["disk_reclaimed"] == 5000
    assert category(result["reclaim"], "xcode") == {
        "category": "xcode", "count": 2, "bytes": 5000, "skipped": 0, "skipped_bytes": 0,
        "skipped_reasons": [],
    }


def test_missing_reclaim_ack_blocks_even_when_final_read_is_clean(station, mac):
    acquire(station)
    mac.unreachable.add("station-reclaim")
    result = station.release(LEASE)
    assert result["clean"] is False
    assert result["checks"]["work_stopped"]["ok"] is True
    assert result["reclaim"] is None
    assert len(result["sweeps"]) == 1
    assert station.status()["dirty"] is True


def test_session_cleanup_incomplete_ack_blocks_a_clean_final_read(station, mac, monkeypatch):
    acquire(station)
    mac.sign_in(1)
    kill = controller.STATION_WORKERS["kill"]

    def unacknowledged(info, deadline, publish, entries):
        kill(info, deadline, publish, entries)
        return {"completed": False, "errors": []}

    # The session ends, but the worker's acknowledgement does not come.
    monkeypatch.setitem(controller.STATION_WORKERS, "kill", unacknowledged)
    result = station.release(LEASE)
    assert result["clean"] is False
    assert result["checks"]["access_revoked"]["ok"] is False
    assert result["checks"]["access_revoked"]["cleanup_incomplete"] is True
    assert result["verify"]["sessions"] == []


def test_transient_sweep_diagnostic_is_superseded_by_clean_final_read(
    station, mac, monkeypatch
):
    acquire(station)
    answer, stalled = mac.answer, []

    def stalls_once(uid, command):
        if command[:2] == ["/bin/launchctl", "print"] and not stalled:
            stalled.append(command)
            return 5, "", "temporary launchd read stall\n"
        return answer(uid, command)

    monkeypatch.setattr(mac, "answer", stalls_once)
    result = station.release(LEASE)
    assert result["clean"] is True and result["errors"] == []
    work = result["checks"]["work_stopped"]
    assert work["ok"] is True
    (stall,) = work["services"]["diagnostics"]
    assert stall["error"].startswith("user/502: ") and "exit status 5" in stall["error"]
    assert not (station.root / DIRTY_MARKER).exists()


def test_the_sandbox_revocation_hook_is_part_of_access_revoked(vm):
    revoked = []
    outcome = {"tunnel_closed": True}
    station = MacStation(vm, 1, revoke=lambda lease_id: (
        revoked.append(lease_id) or outcome
    ))
    acquire(station)
    result = station.release(LEASE)
    assert revoked == [LEASE] and result["clean"] is True
    assert result["checks"]["access_revoked"]["tunnel_closed"] is True
    acquire(station, OTHER)
    outcome["tunnel_closed"] = False
    result = station.release(OTHER)
    assert result["clean"] is False and result["checks"]["access_revoked"]["ok"] is False
    assert result["checks"]["access_revoked"]["tunnel_closed"] is False
    assert station.recover(confirm_cleanup=True)["clean"] is False
    outcome["tunnel_closed"] = True
    assert station.recover(confirm_cleanup=True)["clean"] is True
    assert revoked == [LEASE, OTHER, OTHER, OTHER]


def test_failure_after_a_side_effect_releases_the_lease_before_the_lock(station, mac):
    mac.unreachable.add("station-key-install")
    with pytest.raises(RuntimeError, match=re.escape(UNREACHABLE)):
        acquire(station)
    assert "station-key-remove" in operations(station.vm)
    assert drive(station) not in mac.mounts
    assert not (station.root / "leases" / f"{LEASE}.json").exists()
    assert station.status()["held"] is False and station.status()["dirty"] is False
    lock_is_free(station)
    mac.unreachable.clear()
    assert acquire(station, OTHER).lease_id == OTHER


def test_failure_after_a_side_effect_keeps_the_record_and_marker_if_cleanup_fails(
    station, mac
):
    mac.unreachable.update({"station-key-install", "station-key-remove"})
    with pytest.raises(RuntimeError, match=re.escape(UNREACHABLE)) as raised:
        acquire(station)
    # The unclean release is noted on the failure it followed, never raised instead.
    (note,) = raised.value.__notes__
    assert "the lease record" in note and "not verified clean" in note
    record = json.loads((station.root / "leases" / f"{LEASE}.json").read_text())
    assert record["steps"] == ["drive_mounted"]
    assert record["cleanup"]["clean"] is False
    assert (station.root / DIRTY_MARKER).exists()
    assert station.status()["held"] is False and station.status()["dirty"] is True
    lock_is_free(station)
    with pytest.raises(RuntimeError, match="verified release"):
        acquire(station, OTHER)
    # Release by the failed ID runs the cleanup again and reopens the station.
    mac.unreachable.clear()
    assert station.release(LEASE)["clean"] is True
    assert acquire(station, OTHER).lease_id == OTHER


# ---- the station lease: every step unwinds under the lock --------------------------


class StepFailed(Exception):
    """A failure no undo could mistake for its own."""


def fail_at(station, patch, step):
    """Make ``step`` of an acquire fail and return what its error says.

    A ``lost`` guest step does its work and then loses the reply, as a timed-out call can.
    """

    def refuse(said):
        def step_fails(*_args, **_kwargs):
            raise StepFailed(said)

        return step_fails

    mac = station.vm.guest
    if step == "record":
        patch.setattr(mac_station, "save", refuse("record not written"))
        return "record not written"
    if step == "marker":
        patch.setattr(mac_station, "_write_marker", refuse("marker not written"))
        return "marker not written"
    if step == "mount point":
        answering(patch, "station_mount", lambda mount: {**mount, "point": "/Volumes/elsewhere"})
        return "unexpected path"
    if step == "grant":
        return "the caller's grant step failed"
    operation, lost = step.removesuffix(" lost"), step.endswith(" lost")
    if lost:
        mac.lose_reply(operation)
    else:
        mac.unreachable.add(operation)
    return re.escape(UNREACHABLE)


def failing_grant(error):
    def grant(lease, disk, disk_reclaimed):
        raise error

    return grant


STEPS = [
    "record", "marker", "station-mount", "station-mount lost", "mount point",
    "station-key-install", "station-key-install lost", "grant",
]


@pytest.mark.parametrize("step", STEPS)
def test_a_failure_at_any_step_leaves_nothing_behind_and_keeps_its_own_error(
    station, monkeypatch, step
):
    error = StepFailed("the caller's grant step failed")
    with monkeypatch.context() as patch:
        said = fail_at(station, patch, step)
        with pytest.raises(Exception, match=said) as raised:
            acquire(station, grant=failing_grant(error) if step == "grant" else None)
    if step == "grant":
        assert raised.value is error
    # Every undo held, so nothing is noted on the failure.
    assert getattr(raised.value, "__notes__", []) == []
    # The guest holds neither the drive nor the key.
    assert drive(station) not in station.vm.guest.mounts and not key(station).exists()
    assert not (station.root / DIRTY_MARKER).exists()
    assert station._records() == []
    assert station._lease is None and station.status()["held"] is False
    assert station.status()["dirty"] is False
    lock_is_free(station)
    station.vm.guest.unreachable.clear()
    assert acquire(station, OTHER).lease_id == OTHER


def test_a_failed_undo_is_noted_on_the_first_error_and_leaves_the_station_dirty(
    station, monkeypatch
):
    def unreachable(record, **options):
        raise OSError("station unreachable")

    monkeypatch.setattr(station, "_cleanup", unreachable)
    error = StepFailed("the caller's grant step failed")
    with pytest.raises(StepFailed) as raised:
        acquire(station, grant=failing_grant(error))
    assert raised.value is error
    (note,) = raised.value.__notes__
    assert "Undoing the lease record" in note and "station unreachable" in note
    # The release never ran, so the record and marker stay for a verified one.
    assert (station.root / DIRTY_MARKER).exists() and station._records()
    lock_is_free(station)
    assert station.status()["dirty"] is True


def test_a_bug_in_an_undo_is_raised_as_itself_once_every_undo_has_run(station, monkeypatch):
    def broken(record, **options):
        raise TypeError("a bug in the release")

    monkeypatch.setattr(station, "_cleanup", broken)
    error = StepFailed("the caller's grant step failed")
    with pytest.raises(TypeError, match="a bug in the release") as raised:
        station.acquire(
            LEASE, "r-e1", Credentials("firmfile-abc", "secret", 4450), KEY,
            address="founder/dev", activation_id="a-1", grant=failing_grant(error),
        )
    assert raised.value.__context__ is error
    # The station lock's undo still ran after the record's failed.
    lock_is_free(station)


@pytest.mark.parametrize(("failure", "reported"), [
    (SandboxUnavailable("guest controller unreachable"), True),
    (subprocess.TimeoutExpired(["ssh"], 10), True),
    (RuntimeError("a bug in the sample"), False),
])
def test_a_disk_reading_is_evidence_but_a_bug_in_it_is_raised(failure, reported):
    from firm_sandbox.mac_station import _disk_reading

    def sample(operation, **payload):
        raise failure

    vm = SimpleNamespace(_rpc=sample)
    if reported:
        assert _disk_reading(vm) == {"free_bytes": None, "total_bytes": None}
    else:
        with pytest.raises(RuntimeError, match="a bug in the sample"):
            _disk_reading(vm)


def test_a_release_asked_for_during_the_last_step_waits_for_the_grant(station):
    """The runtime may release a lease the moment its row is written, before acquire returns."""
    import threading

    outcome = {}

    def grant(lease, disk, disk_reclaimed):
        def release():
            outcome["release"] = station.release(lease.lease_id)

        releasing = threading.Thread(target=release)
        releasing.start()
        releasing.join(timeout=0.2)
        # Not refused as busy by its own lease's lock: it waits for this step.
        outcome["waited"] = releasing.is_alive()
        outcome["thread"] = releasing
        return lease

    lease = acquire(station, grant=grant)
    assert lease.lease_id == LEASE
    outcome["thread"].join(timeout=10)
    assert outcome["waited"] is True
    assert outcome["release"]["clean"] is True
    assert station._lease is None and not (station.root / DIRTY_MARKER).exists()
    lock_is_free(station)


def test_a_release_waiting_on_a_failed_grant_finds_the_lease_gone(station):
    import threading

    outcome = {}
    error = StepFailed("the caller's grant step failed")

    def grant(lease, disk, disk_reclaimed):
        held = station._lease
        releasing = threading.Thread(target=lambda: outcome.update(release=held.release()))
        releasing.start()
        outcome["thread"] = releasing
        raise error

    with pytest.raises(StepFailed):
        acquire(station, grant=grant)
    outcome["thread"].join(timeout=10)
    assert outcome["release"] == {"status": "ok", "lease_id": LEASE, "gone": True}
    lock_is_free(station)


def test_dirty_marker_alone_blocks_acquire(station):
    marker = station.root / DIRTY_MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)  # a station's records start at first use
    marker.write_bytes(DIRTY_MARKER_CONTENT)
    marker.chmod(0o600)
    with pytest.raises(RuntimeError, match="verified release"):
        acquire(station)
    assert station.vm.guest.requests == []
    assert station.status()["dirty"] is True


def test_recovery_verifies_all_four_and_terminates_nothing(station, mac):
    acquire(station)
    stays_mounted(station)
    work = mac.work(1)
    assert station.release(LEASE)["clean"] is False
    with pytest.raises(ValueError, match="confirm"):
        station.recover()
    # Work the owner then starts on the station is the owner's to stop: recovery only reads.
    owners = mac.work(1)
    before_recovery = len(station.vm.guest.requests)
    result = station.recover(confirm_cleanup=True)
    assert result["recovered"] is False and result["checks"]["drive_detached"]["ok"] is False
    assert result["checks"]["work_stopped"]["ok"] is False
    assert owners in mac.processes and work not in mac.processes
    assert (station.root / DIRTY_MARKER).exists()
    # A station not yet verified stopped is never reclaimed.
    assert "station-reclaim" not in operations(station.vm, before_recovery)
    del mac.processes[owners]
    cleaned_by_hand(station)
    before_second = len(station.vm.guest.requests)
    result = station.recover(confirm_cleanup=True)
    assert result["status"] == "ok" and result["clean"] is True and result["recovered"] is True
    assert result["disk_reclaimed"] == 0
    assert operations(station.vm).count("station-verify") == 3
    # Once verified stopped, this second recovery reclaims before it clears.
    assert "station-reclaim" in operations(station.vm, before_second)
    assert not {"station-sweep", "station-kill-sessions"} & set(
        operations(station.vm, before_recovery)
    )
    assert not (station.root / DIRTY_MARKER).exists()
    assert station.status() == {
        "configured": True, "station": 1, "enrolled": True, "held": False, "lease_id": None,
        "holder": None, "since": None, "dirty": False,
    }
    assert station.recover(confirm_cleanup=True) == {
        "status": "ok", "clean": True, "recovered": False,
    }


def test_recovery_of_a_lease_never_released_says_to_reset_the_session(station):
    """Recovery removes nothing, so the key a lease never released keeps it dirty; the
    session reset gives that retained lease the release's cleanup."""
    acquire(station)
    station.abandon()  # The host process that held it is gone.
    result = station.recover(confirm_cleanup=True)
    assert result["clean"] is False and result["recovered"] is False
    assert result["checks"]["access_revoked"]["key_present"] is True
    assert key(station).exists() and drive(station) in station.vm.guest.mounts
    assert "mac-session-reset --station 1" in result["message"]
    assert station.session_reset()["cleanup"]["clean"] is True
    assert not key(station).exists() and not station._record_path(LEASE).exists()
    assert station.status()["dirty"] is False
    # A recovery that fails for anything else gives no such advice.
    acquire(station, OTHER)
    stays_mounted(station)
    assert station.release(OTHER)["clean"] is False
    result = station.recover(confirm_cleanup=True)
    assert result["clean"] is False and "message" not in result


def test_recovery_lets_the_helper_verify_what_an_earlier_lease_left(station):
    """A helper ledger naming leftover apps clears through its release, never a kill."""
    acquire(station)
    helper = desktop(station)
    left = ["earlier helper lease left applications"]
    helper.state.update(ready=False, clean=False, missing=left)
    helper.refusals["release"] = (
        "operation_failed", "applications are still running: pid 935 TextEdit",
    )
    result = station.release(LEASE)
    checked = result["checks"]["desktop_usable"]
    assert result["clean"] is False and checked["ok"] is False
    assert checked["release"] == "applications are still running: pid 935 TextEdit"
    assert station.recover(confirm_cleanup=True)["recovered"] is False
    assert (station.root / DIRTY_MARKER).exists()
    # The owner stopped the app; recovery's helper release now verifies and clears it.
    del helper.refusals["release"]
    helper.state.update(ready=True, clean=True, missing=[])
    asked = len(station.vm.guest.requests)
    result = station.recover(confirm_cleanup=True)
    assert result["recovered"] is True and result["checks"]["desktop_usable"]["ok"] is True
    assert helper.requests[-3:] == ["release", "status", "list_apps"]
    assert not {"station-sweep", "station-kill-sessions"} & set(operations(station.vm, asked))
    assert not (station.root / DIRTY_MARKER).exists()


def test_recovery_requires_the_running_vm_behind_its_network_boundary(station):
    station.vm.running = False
    with pytest.raises(RuntimeError, match="Start the isolated VM"):
        station.recover(confirm_cleanup=True)
    station.vm.running = True
    station.vm.network.enforced = False
    with pytest.raises(RuntimeError, match="Start the isolated VM"):
        station.recover(confirm_cleanup=True)
    assert station.vm.guest.requests == []


def test_recovery_refuses_while_the_lease_is_held(station):
    acquire(station)
    with pytest.raises(RequestRefused, match="already leased"):
        station.recover(confirm_cleanup=True)


def test_recovery_takes_the_shared_lifecycle_lock(station, monkeypatch):
    from firm_sandbox import guest_control

    acquired = []

    @contextmanager
    def lifecycle_locked(locks, *, exclusive=False):
        acquired.append((locks, exclusive))
        yield

    monkeypatch.setattr(guest_control, "lifecycle_locked", lifecycle_locked)
    assert station.recover(confirm_cleanup=True)["recovered"] is False
    assert acquired == [(station.firm_locks, False)]


def test_connect_requires_the_held_lease_and_binds_it(station, relays):
    with pytest.raises(RequestRefused, match="not held") as refused:
        station.connect(LEASE)
    assert refused.value.code == LEASE_NOT_HELD
    acquire(station)
    helper = desktop(station)
    connection = station.connect(LEASE)
    connection.close()
    assert helper.requests == ["status", "bind_lease"]
    binding, recovery_only, _ = relays[0]
    # The binding names the lease, so a later connection adopts this lease's
    # tracked applications.
    assert binding == {"firm_id": "test-firm", "role_id": "r-e1", "lease_id": LEASE}
    assert helper.binding == binding
    assert recovery_only is False
    # A helper holding another lease's applications refuses the binding, in its words.
    helper.refusals["bind_lease"] = (
        "not_ready", "another lease's applications are still open (pid 9 /Applications/A)",
    )
    with pytest.raises(HelperNotReady, match="another lease's applications"):
        station.connect(LEASE)
    assert relays[-1][2].closed
    del helper.refusals["bind_lease"]
    with pytest.raises(RequestRefused, match="not held"):
        station.connect(OTHER)
    # Relay connections never touch the lease or its lock.
    assert station.status()["held"] is True
    helper.state.update(ready=False, missing=["Accessibility permission is missing"])
    with pytest.raises(HelperNotReady, match="Accessibility"):
        station.connect(LEASE)
    assert relays[-1][2].closed


def test_a_helper_the_relay_cannot_reach_is_not_ready(station):
    acquire(station)
    desktop(station).reachable = False
    with pytest.raises(RelayNotConnected, match="Connection refused"):
        station.connect(LEASE)


def test_station_lock_excludes_another_host_process(station):
    acquire(station)
    other = MacStation(station.vm, 1, revoke=tunnel_closed)
    with pytest.raises(RequestRefused, match="already leased"):
        acquire(other, OTHER)


def test_each_station_locks_and_publishes_its_own_lease_endpoint(vm):
    """Station 2's lock and lease port are its own, so a lease on 1 does not reach it."""
    from firm_sandbox.mac_station import lease_ssh_port, station_lock

    assert (lease_ssh_port(1), lease_ssh_port(2)) == (2222, 2223)
    for invalid in (0, 9, True, "1"):
        with pytest.raises(ValueError):
            lease_ssh_port(invalid)
    second = MacStation(vm, 2, revoke=tunnel_closed)
    held = station_lock(second.firm_locks, 1)
    try:
        lease = acquire(second, OTHER, "r-e2")
    finally:
        held.release()
    assert (lease.station, lease.ssh_port, lease.user, lease.drive, lease.scratch) == (
        2, 2223, "firmstation2", "/Users/firmstation2/drive", "/Users/firmstation2/scratch",
    )
    assert second.root == vm.root.resolve() / "stations" / "2"
    assert second.status()["station"] == 2
    with (second.firm_locks / "mac-station-1").open() as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_station_rejects_symlink_lock(station, tmp_path):
    from firm_sandbox.locking import UnsafeLock

    (station.firm_locks / "mac-station-1").symlink_to(tmp_path / "victim")
    with pytest.raises(UnsafeLock):
        acquire(station)
    assert not (tmp_path / "victim").exists()


@pytest.mark.parametrize("seconds", [0, -1, 3601, True, 1.5])
def test_station_rejects_unbounded_deadline(station, seconds):
    with pytest.raises(ValueError):
        MacStation(station.vm, 1, revoke=tunnel_closed, relay_seconds=seconds)


def test_relay_argv_keeps_control_account_keys_and_sudo_out_of_the_guest(station, monkeypatch):
    captured = []

    class Connected:
        def __init__(self, argv, binding, seconds, **options):
            captured.append((argv, binding, options))

        def wait_connected(self):
            pass

        def request(self, op, **arguments):
            return {"status": "ok", "ready": True, "clean": True, "environment": "vm-session"}

        def close(self):
            pass

    monkeypatch.setattr(mac_station, "StationConnection", Connected)
    station.probe()
    argv, binding, options = captured[0]
    assert "--verify-peer" in argv[-1]
    assert "/usr/local/firm/bin/python3 -I -c" in argv[-1]
    assert argv[-1].endswith(" 1")
    assert "lima-mac" in argv and "sudo" not in " ".join(argv)
    assert argv[argv.index("-F") + 1] == str(station.vm.ssh_config)
    # One persistent connection in the Mac's runtime carries every relay as a channel.
    # An owner probe is often a CLI that exits at once: a master it starts lasts a minute.
    assert "-oControlMaster=auto" in argv and "-oControlPersist=60" in argv
    assert f"-oControlPath={station.vm.socket_root / 'relay.sock'}" in argv
    # The relay's ssh is started as every process that reaches into the guest is.
    assert options == {"recovery_only": True, "popen": station.vm.popen_factory}
    assert binding == {
        "firm_id": "test-firm", "role_id": "owner-probe", "lease_id": "owner-probe",
    }
    # A lease's relays keep the master the runtime shares across every station; nothing
    # a station does closes it (MacVM does, when the guest stops).
    station._relay({"firm_id": "test-firm", "role_id": "r-e1", "lease_id": LEASE})
    lease_argv = captured[1][0]
    assert "-oControlPersist=yes" in lease_argv
    assert not any(argument in ("-O", "exit") for argument in argv + lease_argv)


def test_a_release_racing_another_process_finds_its_lease_gone(station, monkeypatch):
    acquire(station)
    # As another process sees this lease: its record, while that process holds the lock.
    holder, station._lease = station._lease, None
    record = station.root / "leases" / f"{LEASE}.json"
    locked = mac_station.station_lock

    def released_meanwhile(locks, number):
        # The holder's release finished between the check and the lock.
        record.unlink()
        (station.root / DIRTY_MARKER).unlink()
        holder.abandon()
        return locked(locks, number)

    monkeypatch.setattr(mac_station, "station_lock", released_meanwhile)
    assert station.release(LEASE) == {"status": "ok", "lease_id": LEASE, "gone": True}
    lock_is_free(station)


def test_recovery_reads_only_what_the_lock_holder_left(station, monkeypatch):
    acquire(station)
    station.abandon()
    locked = mac_station.station_lock

    def released_meanwhile(locks, number):
        # A release in another process removed the marker and record just before.
        (station.root / DIRTY_MARKER).unlink()
        (station.root / "leases" / f"{LEASE}.json").unlink()
        return locked(locks, number)

    monkeypatch.setattr(mac_station, "station_lock", released_meanwhile)
    assert station.recover(confirm_cleanup=True) == {
        "status": "ok", "clean": True, "recovered": False,
    }
    lock_is_free(station)


def test_status_of_a_record_released_while_it_is_read_is_not_an_error(station, monkeypatch):
    acquire(station)
    station.release(LEASE)
    record = station.root / "leases" / f"{OTHER}.json"
    record.write_text(json.dumps({"lease_id": OTHER, "role_id": "r-e2", "acquired_at": 1.0}))
    record.chmod(0o600)

    def removed(path):
        path.unlink()
        raise FileNotFoundError(path)

    monkeypatch.setattr(mac_station, "read_record", removed)
    status = station.status()
    assert status["lease_id"] is None and status["held"] is False
    assert status["dirty"] is False


def test_no_relay_is_opened_through_a_runtime_the_mac_refuses(station, monkeypatch):
    """ssh.config is in the Mac's runtime; a helper there may be another firm's."""
    opened = []

    def refuse():
        raise SandboxUnavailable("Short VM runtime is owned by another firm")

    monkeypatch.setattr(station.vm.paths, "verify_runtime", refuse)
    monkeypatch.setattr(mac_station, "StationConnection", lambda *a, **k: opened.append(a))
    # Nothing was asked of the helper, so a desktop call never reads it as a lost one.
    with pytest.raises(HelperNotReady, match="owned by another firm"):
        station.probe()
    assert opened == []


# ---- the relay connection -----------------------------------------------------------


def connection(script, *, seconds=30, recovery_only=False):
    binding = {"firm_id": "test-firm", "role_id": "designer", "lease_id": LEASE}
    return StationConnection(
        [sys.executable, "-u", "-c", script], binding, seconds, recovery_only=recovery_only
    )


def test_bounded_authenticated_binding_and_keyboard():
    script = """
import sys,json
for line in sys.stdin:
    data=json.loads(line)
    print(json.dumps({'id':data['id'],'ok':True,'result':{'received':data}}),flush=True)
"""
    client = connection(script)
    try:
        result = client.bind_lease()
        assert result["received"]["op"] == "bind_lease"
        assert result["received"]["duration_seconds"] == 30
        assert result["received"]["firm_id"] == "test-firm"
        # The helper keeps this lease's binding; the deadline is the connection's.
        assert result["received"]["lease_id"] == LEASE
        result = client.request("press_key", pid=12, key_code=0, modifiers=["command"])
        assert result["received"]["op"] == "press_key"
        for changed in ({"firm_id": "other-firm"}, {"lease_id": OTHER}):
            with pytest.raises(ValueError, match="binding"):
                client.request("bind_lease", **{**client.binding, **changed})
        with pytest.raises(ValueError, match="operation"):
            client.request("status", id="forged")
        with pytest.raises(RequestRefused, match="64 KiB"):
            client.request("type_text", pid=12, text="x" * 65536)
        assert client.request("status")["status"] == "ok"
        assert client.usable()
    finally:
        client.close()
    assert client.process.poll() == 0
    assert not client.usable()
    client.close()


@pytest.mark.parametrize(
    "reply",
    [
        "{'id':'wrong','ok':True,'result':{}}",
        "{'id':data['id'],'ok':1,'result':{}}",
        "{'id':data['id'],'ok':True,'result':[]}",
    ],
)
def test_bad_reply_closes_connection(reply):
    client = connection(
        f"""
import sys,json
for line in sys.stdin:
    data=json.loads(line)
    print(json.dumps({reply}),flush=True)
""",
    )
    with pytest.raises(SandboxUnavailable, match="outcome may be unknown") as lost:
        client.request("status")
    # The request was on its way: never reported as one the helper was not asked.
    assert not isinstance(lost.value, HelperNotReady)
    assert client.closed
    assert client.process.poll() is not None
    with pytest.raises(SandboxUnavailable, match="ended"):
        client.request("status")


@pytest.mark.parametrize(
    ("operation", "result"),
    [
        ("status", {"ready": False, "missing": [1]}),
        ("status", {"ready": False, "missing": None}),
        ("status", {"ready": "yes"}),
        ("bind_lease", {"lease_bound": False, "message": 5}),
        ("list_apps", {"apps": [5]}),
        ("release", {"clean": None}),
    ],
)
def test_a_helper_result_not_of_its_operations_shape_closes_the_connection(operation, result):
    """What the host reads of a helper's answer has the type it reads, or the answer is
    no reply at all, as one that is not JSON is."""
    client = connection(
        f"""
import sys,json
for line in sys.stdin:
    data=json.loads(line)
    print(json.dumps({{'id':data['id'],'ok':True,'result':{result!r}}}),flush=True)
""",
    )
    ask = client.bind_lease if operation == "bind_lease" else lambda: client.request(operation)
    with pytest.raises(SandboxUnavailable, match=f"{operation} result is not one"):
        ask()
    assert client.closed


@pytest.mark.parametrize(
    "state",
    [{"ready": False, "missing": [1]}, {"ready": False, "missing": 5}, {"environment": None}],
)
def test_connect_reads_a_helper_status_only_of_its_shape(station, relays, state):
    acquire(station)
    desktop(station).state.update(state)
    with pytest.raises(SandboxUnavailable, match="status result is not one") as lost:
        station.connect(LEASE)
    # The status was asked: the helper is no longer reachable, not merely not ready.
    assert not isinstance(lost.value, HelperNotReady)
    assert relays[-1][2].closed


def test_helper_rejection_is_reported_as_unavailable():
    client = connection(
        """
import sys,json
for line in sys.stdin:
    data=json.loads(line)
    print(json.dumps({'id':data['id'],'ok':False,
      'error':{'code':'not_ready','message':'dirty process ledger'}}),flush=True)
""",
    )
    try:
        assert client.request("status") == {
            "status": "unavailable",
            "reason": "not_ready",
            "message": "dirty process ledger",
        }
    finally:
        client.close()


def test_connection_expires_even_without_requests():
    client = connection("import sys; sys.stdin.read()", seconds=1)
    client.timer.join(timeout=3)
    assert not client.timer.is_alive()
    assert client.closed
    assert client.process.poll() == 0


def test_request_cannot_outlast_the_connection_deadline():
    client = connection("import sys; sys.stdin.read()", seconds=1)
    with pytest.raises(SandboxUnavailable, match="deadline"):
        client.request("launch_app", path="/Applications/Test.app")
    assert client.closed


def test_recovery_connection_accepts_only_status_apps_or_release():
    client = connection("import sys; sys.stdin.read()", recovery_only=True)
    try:
        for op, arguments in (
            ("launch_app", {"path": "/Applications/Test.app"}),
            ("bind_lease", client.binding),
        ):
            with pytest.raises(ValueError, match="Recovery connection"):
                client.request(op, **arguments)
    finally:
        client.close()


def test_connected_relay_answers_after_its_announcement():
    client = connection("""
import sys,json
print(json.dumps({'relay':'connected'}),flush=True)
for line in sys.stdin:
    data=json.loads(line)
    print(json.dumps({'id':data['id'],'ok':True,'result':{}}),flush=True)
""")
    try:
        client.wait_connected()
        assert client.request("status")["status"] == "ok"
    finally:
        client.close()


def test_relay_that_ends_before_connecting_reports_what_it_said():
    client = connection(
        "import sys; print('ssh: connect to host lima-mac: refused', file=sys.stderr); exit(255)"
    )
    with pytest.raises(RelayNotConnected, match="unreachable.*lima-mac: refused"):
        client.wait_connected()
    assert client.closed


def test_relay_answering_before_connecting_is_not_connected():
    client = connection("""
import sys,json
print(json.dumps({'id':'x','ok':True,'result':{}}),flush=True)
sys.stdin.read()
""")
    with pytest.raises(RelayNotConnected, match="did not announce"):
        client.wait_connected()


def test_relay_connection_is_made_again_after_a_connection_failure(station, monkeypatch):
    """Nothing has been asked of the helper before the relay connects."""
    attempts = []

    class Flaky:
        def __init__(self, argv, binding, seconds, **options):
            attempts.append(options)

        def wait_connected(self):
            if len(attempts) < 3:
                raise RelayNotConnected("Station helper unreachable")

        def close(self):
            pass

    monkeypatch.setattr(mac_station, "StationConnection", Flaky)
    monkeypatch.setattr(mac_station.time, "sleep", lambda seconds: None)
    assert isinstance(station.probe(), Flaky)
    assert len(attempts) == 3

    class Down(Flaky):
        def wait_connected(self):
            raise RelayNotConnected("Station helper unreachable")

    attempts.clear()
    monkeypatch.setattr(mac_station, "StationConnection", Down)
    with pytest.raises(RelayNotConnected):
        station.probe()
    assert len(attempts) == 3


def test_station_uses_the_normal_dated_firm_identifier_contract(tmp_path):
    def vm(firm_id):
        return SimpleNamespace(
            root=tmp_path, firm_locks=tmp_path / "locks", settings=SimpleNamespace(firm_id=firm_id),
        )

    assert MacStation(vm("2026-09-14_mac-firm"), 1, revoke=tunnel_closed).firm_id == (
        "2026-09-14_mac-firm"
    )
    with pytest.raises(ValueError):
        MacStation(vm("different__contract"), 1, revoke=tunnel_closed)


def test_generate_key_pair_never_leaves_the_private_key_on_disk(tmp_path, monkeypatch):
    from firm_sandbox import mac_station

    seen = {}

    def keygen(argv, **kwargs):
        path = argv[argv.index("-f") + 1]
        seen["directory"] = os.path.dirname(path)
        assert os.stat(seen["directory"]).st_mode & 0o777 == 0o700
        assert argv[argv.index("-t") + 1] == "ed25519"
        with open(path, "wb") as stream:
            stream.write(b"PRIVATE")
        with open(path + ".pub", "w") as stream:
            stream.write(KEY + "\n")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(mac_station.subprocess, "run", keygen)
    assert mac_station.generate_key_pair() == (b"PRIVATE", KEY)
    assert not os.path.exists(seen["directory"])


@pytest.mark.parametrize("failure", [
    subprocess.CalledProcessError(1, ["ssh-keygen"]),
    subprocess.TimeoutExpired(["ssh-keygen"], 30),
    FileNotFoundError("ssh-keygen"),
])
def test_a_key_pair_that_cannot_be_generated_is_unavailable(monkeypatch, failure):
    from firm_sandbox import mac_station

    def keygen(argv, **kwargs):
        raise failure

    monkeypatch.setattr(mac_station.subprocess, "run", keygen)
    with pytest.raises(SandboxUnavailable, match="key pair was not generated"):
        mac_station.generate_key_pair()


def test_every_station_failure_is_one_of_the_sandbox_kinds():
    """The station names no failure family of its own; a caller catches the three kinds."""
    from firm_sandbox import mac_station
    from firm_sandbox.errors import SandboxError

    defined = [
        value for value in vars(mac_station).values()
        if isinstance(value, type) and issubclass(value, BaseException)
        and value.__module__ == mac_station.__name__
    ]
    assert {kind.__name__ for kind in defined} == {"StationDiskFull", "RelayNotConnected"}
    assert all(issubclass(kind, SandboxError) for kind in defined)
    assert issubclass(mac_station.StationDiskFull, RequestRefused)
    assert issubclass(mac_station.RelayNotConnected, HelperNotReady)
    assert issubclass(HelperNotReady, SandboxUnavailable)


def test_a_drive_mounted_elsewhere_is_unavailable_and_unwinds_the_lease(station, monkeypatch):
    answering(monkeypatch, "station_mount", lambda mount: {
        **mount, "point": "/Users/someone-else/drive",
    })
    with pytest.raises(SandboxUnavailable, match="unexpected path"):
        acquire(station)
    assert "station-key-remove" in operations(station.vm)
    assert station.status()["held"] is False and station.status()["dirty"] is False
    lock_is_free(station)


def test_a_relay_whose_ssh_cannot_start_asked_the_helper_nothing(station, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("/usr/bin/ssh")

    monkeypatch.setattr(mac_station, "StationConnection", missing)
    with pytest.raises(HelperNotReady, match="could not start"):
        station.probe()


@pytest.mark.parametrize("operation", ["station-verify", "station-session-reset"])
def test_owner_failed_reads_are_structured_and_retain_dirty_lease(station, mac, operation):
    acquire(station)
    mac.unreachable.add("station-sweep")
    assert station.release(LEASE)["clean"] is False
    mac.unreachable.clear()
    mac.unreachable.add(operation)
    if operation == "station-verify":
        result = station.recover(confirm_cleanup=True)
        assert result["clean"] is False
        for name in ("processes", "services", "launch_agents", "crontab"):
            assert result["checks"]["work_stopped"][name]["error"] == UNREACHABLE
        result = station.session_reset()
        assert result["cleanup"]["verify"]["services"]["error"] == UNREACHABLE
    else:
        result = station.session_reset()
        assert result["checks"]["session_reset"]["error"] == UNREACHABLE
    assert result["cleanup"]["clean"] is False
    assert (station.root / DIRTY_MARKER).exists()
    assert station._record_path(LEASE).exists()
