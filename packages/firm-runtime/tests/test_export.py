"""Firm export and VM discarding: the export contract, its swap and its guards.

Every command builds the real ``Sandbox`` over the shared Linux VM stand-in
(``tools.test_support.linux_stand_in``): the export is the guest controller's own tar stream of
the guest's shared trees and role homes, unpacked by the host's filter, and discarding
removes the guest's disk. The firm booted once, with a role ``founder`` whose drive and
home hold a little work, and is stopped when each test begins.
"""

import errno
import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from firm_runtime import export as exports
from firm_runtime import fleet
from firm_runtime.cli import main
from firm_runtime.errors import FirmError
from firm_sandbox import Config, RequestRefused, RunSpec, Sandbox, lima_paths
from firm_sandbox import linux_vm_guest as controller
from firm_sandbox.firm_paths import HOST_LOCK, FirmDirectory, config_file
from firm_sandbox.locking import hold
from firm_sandbox.sandbox import DISCARDED, TREE
from tools.test_support.linux_stand_in import SimulatedLinuxVM, booted_guest


@pytest.fixture
def guest(tmp_path, monkeypatch):
    """The firm's Linux guest, run by its real controller; every command's sandbox is
    the real one over it."""
    monkeypatch.setattr(lima_paths, "RUNTIME_PARENT", tmp_path / "runtime" / "lima")
    with booted_guest(tmp_path / "guest", monkeypatch) as machine:

        def stand_in(config):
            return Sandbox(config, linux_vm_factory=lambda s: SimulatedLinuxVM(s, machine))

        monkeypatch.setattr(exports, "Sandbox", stand_in)
        monkeypatch.setattr(fleet, "Sandbox", stand_in)
        machine.sandbox = stand_in
        yield machine


def drive(guest):
    """The guest's shared trees, which the export copies as ``drive/``."""
    return guest.tree / TREE.lstrip("/")


def asked(guest):
    """What the commands asked of the guest, in order: a boot, or an export and whether
    it took the homes."""
    return [
        ("boot",) if operation == "initialize" else ("export", payload["homes"])
        for operation, payload in guest.requests
        if operation in ("initialize", "export")
    ]


def running(guest, firm):
    return guest.sandbox(Config.load(FirmDirectory(firm))).state() == "running"


def discarded(firm):
    return (firm / "durable" / DISCARDED).exists()


@pytest.fixture
def firm(tmp_path, monkeypatch, capsys, guest):
    mandate, config = tmp_path / "mandate.md", tmp_path / "firm.toml"
    mandate.write_text("Build a useful firm.")
    config.write_text('max_active = 2\nstaffing = false\nfounder_profile = "p"\n[profiles.p]\n')
    directory = tmp_path / "demo"
    invoke(
        monkeypatch,
        capsys,
        "init",
        directory,
        "--firm-id",
        "demo",
        "--mandate",
        mandate,
        "--config",
        config,
    )
    config_file(directory).write_text('[firm]\nid = "demo"\n')
    durable = directory / "durable"
    (durable / "inputs" / "activations" / "a1").mkdir(parents=True)
    (durable / "inputs" / "activations" / "a1" / "activation.txt").write_text("wake")
    (durable / "events.jsonl").write_text('{"kind": "firm.started"}\n')
    for station in (1, 2):
        leases = durable / "mac" / "stations" / str(station) / "leases"
        leases.mkdir(parents=True)
        (leases / "lease.log").write_text("$ xcodebuild\n")
    # The firm's one boot: the founder's run leaves a draft in its home and work on the
    # drive, then the firm stops.
    box = guest.sandbox(Config.load(FirmDirectory(directory)))
    box.linux.up()
    run = box.start(RunSpec("founder", ("work",)))
    guest.role_process(run.run_id).exit()
    guest.supervisors[run.run_id].join(10)
    home = controller.database()["roles"]["founder"]["home"]
    (Path(home) / "work").mkdir(exist_ok=True)
    (Path(home) / "work" / "draft.md").write_text("draft")
    work = drive(guest) / "org" / "founder" / "work"
    work.mkdir(parents=True)
    (work / "hello.md").write_text("hello")
    (work / "latest").symlink_to("hello.md")
    box.linux.down()
    guest.requests.clear()
    return directory


def invoke(monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["firm", *map(str, args)])
    main()
    return json.loads(capsys.readouterr().out)


def refused(monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["firm", *map(str, args)])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    return capsys.readouterr().err


def refused_usage(monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["firm", *map(str, args)])
    with pytest.raises(SystemExit):
        main()
    return capsys.readouterr().err


def test_export_writes_database_host_records_drive_and_a_verifiable_manifest(
    firm, guest, monkeypatch, capsys
):
    result = invoke(monkeypatch, capsys, "export", firm)
    export = firm / "export"
    assert result["directory"] == str(export)
    # The stopped Linux VM booted for the copy and stopped again.
    assert asked(guest) == [("boot",), ("export", False)] and not running(guest, firm)
    manifest = exports.verify(export)
    assert set(manifest["entries"]) == {
        "firm.sqlite3",
        "events.jsonl",
        "inputs/activations/a1/activation.txt",
        "mac/stations/1/leases/lease.log",
        "mac/stations/2/leases/lease.log",
        "drive/org/founder/work/hello.md",
        "drive/org/founder/work/latest",
    }
    assert manifest["entries"]["drive/org/founder/work/latest"] == {"link": "hello.md"}
    assert manifest["firm_id"] == result["firm_id"] == "demo"
    assert (result["files"], manifest["homes"], manifest["refused"]) == (7, False, [])
    assert result["totals"]["drive"]["files"] == 2 and "entries" not in result
    db = sqlite3.connect(export / "firm.sqlite3")
    try:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        db.close()
    analysis = invoke(monkeypatch, capsys, "analyze", export, "--section", "overview")
    assert analysis["firm_id"] == "demo"
    assert sorted(path.name for path in export.iterdir()) == [
        "drive",
        "events.jsonl",
        "firm.sqlite3",
        "inputs",
        "mac",
        "manifest.json",
    ]


def test_export_copies_the_event_log_as_kept_and_refuses_one_replaced_by_a_link(
    firm, monkeypatch, capsys, tmp_path
):
    """The log is read through the sandbox's one reader: its bytes are exported as they
    are, and a log that is a link to another file is refused, never followed."""
    log = firm / "durable" / "events.jsonl"
    log.write_bytes(b'{"kind": "firm.started"}\n\xff torn\n')
    invoke(monkeypatch, capsys, "export", firm)
    assert (firm / "export" / "events.jsonl").read_bytes() == log.read_bytes()
    outside = tmp_path / "outside.txt"
    outside.write_text("not the firm's")
    log.unlink()
    log.symlink_to(outside)
    error = refused(monkeypatch, capsys, "export", firm)
    assert "must not be a link" in error
    assert (firm / "export" / "events.jsonl").read_bytes() != b"not the firm's"


def test_export_unpacks_the_guest_apart_from_host_records_and_keeps_its_refusals(
    firm, guest, monkeypatch, capsys
):
    original = SimulatedLinuxVM.export
    # A role's link out of the shared trees, which the host's filter refuses to unpack.
    (drive(guest) / "org" / "escape").symlink_to("/etc/passwd")
    refusal = {"name": "drive/org/escape", "reason": "link may point outside the export"}

    def export(self, destination, **kwargs):
        # A directory of its own, empty, beside nothing the host copies in.
        assert destination.name == exports.GUEST and os.listdir(destination) == []
        assert os.listdir(destination.parent) == [exports.GUEST]
        return original(self, destination, **kwargs)

    monkeypatch.setattr(SimulatedLinuxVM, "export", export)
    result = invoke(monkeypatch, capsys, "export", firm, "--homes")
    assert result["refused"] == [refusal]
    manifest = exports.verify(firm / "export")
    assert manifest["refused"] == [refusal]
    assert not any(path.startswith(exports.GUEST) for path in manifest["entries"])
    assert sorted(path.name for path in (firm / "export").iterdir()) == [
        "drive", "events.jsonl", "firm.sqlite3", "homes", "inputs", "mac", "manifest.json",
    ]


def test_export_carries_work_period_tallies_and_leaves_ledger_payloads_behind(
    firm, monkeypatch, capsys
):
    db = sqlite3.connect(firm / "durable" / "firm.sqlite3")
    try:
        db.execute(
            "INSERT INTO activations(activation_id,employee_id,session_id,state,wake_snapshot,"
            "context_json,created_at,started_at,finished_at) VALUES('a1','founder','s1',"
            "'completed',?,'{}',1000,1001,1005)",
            (json.dumps([{"reason": "message", "priority": 0, "ready_at": 1000}]),),
        )
        db.execute("INSERT INTO activation_tool_calls VALUES('a1','Bash',7)")
        db.execute(
            "INSERT INTO requests VALUES('founder','r1','send',?,'{}','a1',1002)",
            (json.dumps({"body": "confidential draft"}),),
        )
        db.commit()
    finally:
        db.close()
    invoke(monkeypatch, capsys, "export", firm)
    data = invoke(
        monkeypatch,
        capsys,
        "analyze",
        firm / "export",
        "--section",
        "timeline",
        "--row-type",
        "activation",
        "--from",
        "1970-01-01T00:00:00Z",
        "--until",
        "2100-01-01T00:00:00Z",
    )
    row = next(r for r in data["rows"] if r["activation_id"] == "a1")
    assert row["tool_calls"] == {"Bash": 7}
    assert row["operations"] == {"send": 1}
    assert [w["reason"] for w in row["wake_reasons"]] == ["message"]
    assert "confidential draft" not in json.dumps(data)


def test_reexport_replaces_the_previous_export_whole(firm, monkeypatch, capsys):
    invoke(monkeypatch, capsys, "export", firm)
    (firm / "export" / "drive" / "stale.md").write_text("from an earlier export")
    with pytest.raises(FirmError, match="does not match its manifest at drive/stale.md"):
        exports.verify(firm / "export")
    result = invoke(monkeypatch, capsys, "export", firm, "--homes")
    assert not (firm / "export" / "drive" / "stale.md").exists()
    assert (firm / "export" / "homes" / "founder" / "work" / "draft.md").read_text() == "draft"
    assert result["homes"] is True and exports.verify(firm / "export")["files"] == 8
    assert not list(firm.glob(".export.new-*"))


def test_failed_export_keeps_the_previous_export(firm, monkeypatch, capsys):
    invoke(monkeypatch, capsys, "export", firm)
    before = exports.verify(firm / "export")

    def full(request, stream):
        raise OSError(errno.ENOSPC, "No space left on device")

    # The guest's own copy fails; its controller exits saying why.
    monkeypatch.setattr(controller, "export", full)
    error = refused(monkeypatch, capsys, "export", firm)
    assert "Guest export failed" in error and "No space left" in error
    assert exports.verify(firm / "export") == before
    assert not list(firm.glob(".export.new-*"))


def test_export_preserves_neighbors_and_uses_its_own_staging(firm, monkeypatch, capsys):
    neighbor = firm / ".export.new"
    neighbor.mkdir()
    (neighbor / "precious").write_text("owner data")
    original = SimulatedLinuxVM.export
    destinations = []

    def overlapping(self, destination, **kwargs):
        destinations.append(destination)
        if len(destinations) == 1:
            exports.write(FirmDirectory(firm), "demo")
        return original(self, destination, **kwargs)

    monkeypatch.setattr(SimulatedLinuxVM, "export", overlapping)
    invoke(monkeypatch, capsys, "export", firm)
    assert len(set(destinations)) == 2
    assert exports.verify(firm / "export")["firm_id"] == "demo"
    assert (neighbor / "precious").read_text() == "owner data"
    assert not any(path.exists() for path in destinations)


def test_export_refuses_a_symlink_destination(firm, monkeypatch, capsys, tmp_path):
    invoke(monkeypatch, capsys, "export", firm)
    alias = tmp_path / "alias"
    alias.symlink_to(firm / "export", target_is_directory=True)
    assert "refusing to replace" in refused(monkeypatch, capsys, "export", firm, alias)
    assert alias.is_symlink()
    assert exports.verify(firm / "export")["firm_id"] == "demo"


def test_export_to_a_named_destination_refuses_to_replace_other_data(
    firm, guest, monkeypatch, capsys, tmp_path
):
    elsewhere = tmp_path / "kept"
    elsewhere.mkdir()
    (elsewhere / "photo.jpg").write_text("mine")
    assert "not a firm export" in refused(monkeypatch, capsys, "export", firm, elsewhere)
    assert (elsewhere / "photo.jpg").exists() and asked(guest) == []
    result = invoke(monkeypatch, capsys, "export", firm, tmp_path / "archive")
    assert result["directory"] == str(tmp_path / "archive")
    assert not (firm / "export").exists()


def test_export_under_a_running_execution_host_does_not_boot(firm, guest, monkeypatch, capsys):
    # The execution host's firm is running; its Linux VM serves the copy as it is.
    guest.sandbox(Config.load(FirmDirectory(firm))).linux.up()
    guest.requests.clear()
    with hold(FirmDirectory(firm).locks, HOST_LOCK, timeout=0):
        invoke(monkeypatch, capsys, "export", firm)
    assert asked(guest) == [("export", False)] and running(guest, firm)


def test_discard_vms_exports_first_and_keeps_the_firm_directory(
    firm, guest, monkeypatch, capsys
):
    assert "does not match" in refused(
        monkeypatch, capsys, "discard-vms", firm, "--confirm", "other"
    )
    with hold(FirmDirectory(firm).locks, HOST_LOCK, timeout=0):
        assert "execution host owns" in refused(
            monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo"
        )
    assert asked(guest) == []
    # An earlier export without homes never stands in for the discard's own.
    invoke(monkeypatch, capsys, "export", firm)
    guest.requests.clear()
    result = invoke(monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo")
    assert asked(guest) == [("boot",), ("export", True)]
    # Exported before the disk went: the export holds what the guest held, and the
    # guest holds nothing of it any more.
    assert result["status"] == "discarded" and result["export"]["homes"] is True
    assert discarded(firm) and not drive(guest).exists()
    assert (firm / "export" / "homes" / "founder" / "work" / "draft.md").exists()
    assert (firm / "export" / "drive" / "org" / "founder" / "work" / "hello.md").exists()
    assert (firm / "durable" / "firm.sqlite3").exists()
    assert invoke(monkeypatch, capsys, "status", firm)["sandbox_state"] == "discarded"
    # A repeated discard verifies the kept export instead of exporting an empty drive.
    guest.requests.clear()
    result = invoke(monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo")
    assert asked(guest) == [] and result["status"] == "discarded"
    assert exports.verify(firm / "export")["homes"] is True
    (firm / "export" / "firm.sqlite3").write_bytes(b"damaged")
    assert "does not match" in refused(
        monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo"
    )
    assert asked(guest) == []


def test_discard_vms_does_not_discard_when_the_export_fails(firm, guest, monkeypatch, capsys):
    # The Linux VM boots for the export, and its guest never answers.
    guest.lost = True
    assert "closed by remote host" in refused(
        monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo"
    )
    guest.lost = False
    assert asked(guest) == [("boot",)]
    assert not (firm / "export").exists() and not discarded(firm)
    assert (drive(guest) / "org" / "founder" / "work" / "hello.md").exists()


@pytest.mark.parametrize("present", [False, True])
def test_discard_vms_verifies_a_missing_or_empty_drive(firm, guest, monkeypatch, capsys, present):
    # The shared trees were never made, or hold nothing.
    shutil.rmtree(drive(guest))
    if present:
        drive(guest).mkdir()
    result = invoke(monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo")
    assert asked(guest) == [("boot",), ("export", True)] and discarded(firm)
    assert result["status"] == "discarded"
    export = firm / "export"
    manifest = exports.verify(export)
    assert manifest["drive_missing"] is (not present)
    assert result["export"]["drive_missing"] is (not present)
    assert not any(path.startswith("drive/") for path in manifest["entries"])
    # A repeated discard must accept the recorded empty export, too.
    guest.requests.clear()
    assert invoke(monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo")["status"] == (
        "discarded"
    )
    assert asked(guest) == []
    # Empty directories have no file entries, so verify their presence separately.
    if present:
        (export / "drive").rmdir()
    else:
        (export / "drive").mkdir()
    with pytest.raises(FirmError, match="drive presence does not match"):
        exports.verify(export)


@pytest.mark.parametrize("drive_missing", [None, 0, "false"])
def test_export_manifest_requires_a_boolean_drive_field(firm, monkeypatch, capsys, drive_missing):
    invoke(monkeypatch, capsys, "export", firm)
    path = firm / "export" / exports.MANIFEST
    manifest = json.loads(path.read_text())
    assert manifest.pop("drive_missing") is False
    if drive_missing is not None:
        manifest["drive_missing"] = drive_missing
    path.write_text(json.dumps(manifest))
    with pytest.raises(FirmError, match="no readable export manifest"):
        exports.verify(firm / "export")


def test_discard_rerun_refuses_an_export_from_another_firm(firm, guest, monkeypatch, capsys):
    invoke(monkeypatch, capsys, "export", firm, "--homes")
    # The discard began, and the export it kept was then replaced by another firm's.
    guest.sandbox(Config.load(FirmDirectory(firm))).discard()
    export = firm / "export"
    with closing(sqlite3.connect(export / "firm.sqlite3")) as db, db:
        db.execute("UPDATE firm SET firm_id='other'")
    manifest_path = export / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["firm_id"] = "other"
    manifest["entries"] = exports._entries(export)
    manifest_path.write_text(json.dumps(manifest))
    assert exports.verify(export)["firm_id"] == "other"
    guest.requests.clear()
    assert "different firm" in refused(
        monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo"
    )
    assert asked(guest) == []


@pytest.mark.parametrize("entries", [None, [], "not an index"])
def test_export_verify_reports_malformed_manifest(firm, monkeypatch, capsys, entries):
    invoke(monkeypatch, capsys, "export", firm)
    path = firm / "export" / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["entries"] = entries
    path.write_text(json.dumps(manifest))
    with pytest.raises(FirmError, match="manifest"):
        exports.verify(path.parent)


def test_rerun_discard_refuses_a_kept_export_without_the_homes_it_asks_for(
    firm, guest, monkeypatch, capsys
):
    result = invoke(monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo", "--no-homes")
    assert asked(guest) == [("boot",), ("export", False)] and discarded(firm)
    assert result["export"]["homes"] is False
    guest.requests.clear()
    assert "finish with --no-homes" in refused(
        monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo"
    )
    assert asked(guest) == []
    result = invoke(monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo", "--no-homes")
    assert result["status"] == "discarded" and asked(guest) == []
    assert "unrecognized arguments: --homes" in refused_usage(
        monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo", "--homes"
    )


def test_discard_vms_and_delete_require_a_stopped_firm(firm, monkeypatch, capsys):
    db = sqlite3.connect(firm / "durable" / "firm.sqlite3")
    db.execute("UPDATE firm SET state='running'")
    db.commit()
    assert "stop the firm" in refused(monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo")
    db.execute("UPDATE firm SET state='stopped'")
    db.commit()
    db.close()
    invoke(monkeypatch, capsys, "discard-vms", firm, "--confirm", "demo")
    assert invoke(monkeypatch, capsys, "delete", firm, "--confirm", "demo")["status"] == "deleted"
    assert not firm.exists()


def test_export_refuses_durable_symlink_before_staging(tmp_path, monkeypatch):
    config_file(tmp_path).write_text('[firm]\nid = "test-firm"\n')
    external = tmp_path / "external"
    external.mkdir()
    (tmp_path / "durable").symlink_to(external)
    monkeypatch.setattr(exports, "Sandbox", lambda _: pytest.fail("Sandbox constructed"))
    with pytest.raises(RequestRefused, match="owner-only"):
        exports.write(FirmDirectory(tmp_path), "test-firm")
    assert not list(external.iterdir())
    assert not (tmp_path / "export").exists()


def test_export_includes_employee_sequence_and_egress_summary_when_present(
    firm, monkeypatch, capsys
):
    durable = firm / "durable"
    (durable / "firm.sqlite3.employee-sequence").write_text("5\n")
    for vm_name in ("linux", "mac"):
        (durable / vm_name / "scratch").mkdir(parents=True)
        (durable / vm_name / "scratch" / "egress-summary.json").write_text('{"entries":[]}')
    invoke(monkeypatch, capsys, "export", firm)
    export = firm / "export"
    manifest = exports.verify(export)
    assert "firm.sqlite3.employee-sequence" in manifest["entries"]
    assert "linux/scratch/egress-summary.json" in manifest["entries"]
    assert "mac/scratch/egress-summary.json" in manifest["entries"]
    assert (export / "firm.sqlite3.employee-sequence").read_text() == "5\n"
    assert (export / "linux" / "scratch" / "egress-summary.json").read_text() == '{"entries":[]}'
    assert (export / "mac" / "scratch" / "egress-summary.json").read_text() == '{"entries":[]}'
