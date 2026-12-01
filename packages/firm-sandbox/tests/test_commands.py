"""Host command helpers: one Lima client call, Lima's list output and a stopped VM's resize."""

import os

import pytest
import yaml

from firm_sandbox.commands import (
    CommandError,
    Commands,
    VMStateError,
    lima_status,
    parse_lima_list,
    resize_instance,
)
from firm_sandbox.errors import SandboxUnavailable
from firm_sandbox.host_paths import UnsafePrivateFile

FAIL = ["/bin/sh", "-c", "echo progress; echo the-reason >&2; exit 3"]


@pytest.mark.parametrize("merge_output", [False, True])
def test_a_failed_command_reports_its_diagnostics_whether_or_not_output_is_merged(merge_output):
    with pytest.raises(CommandError, match=r"(?s)/bin/sh failed \(3\): .*the-reason"):
        Commands(dict(os.environ)).run(FAIL, merge_output=merge_output)


def test_merged_output_keeps_both_streams_in_stdout():
    result = Commands(dict(os.environ)).run(FAIL, check=False, merge_output=True)
    assert result.returncode == 3 and result.stderr is None
    assert result.stdout.split() == [b"progress", b"the-reason"]


def test_a_failure_never_echoes_the_command_line_or_its_input():
    with pytest.raises(CommandError) as raised:
        Commands(dict(os.environ)).run(
            ["/bin/sh", "-c", "exit 1", "sh", "credential-argument"], input=b"credential-input"
        )
    assert "credential" not in str(raised.value)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"name": "linux", "status": "Running"}',
        b'[{"name": "linux", "status": "Running"}]',
        b'{"name": "linux", "status": "Running"}\n\n',
    ],
)
def test_lima_lists_decode_as_records(raw):
    assert parse_lima_list(raw) == [{"name": "linux", "status": "Running"}]


@pytest.mark.parametrize("raw", [b"", b"[]", b"[1]", b"not json", b"\xff", b"{}\nnot json"])
def test_lima_lists_without_records_are_the_hosts_lima_not_answering(raw):
    """Never a builtin: ``up`` and status pass only named failures and host failures."""
    with pytest.raises(SandboxUnavailable, match="limactl list --json"):
        parse_lima_list(raw)


def test_lima_status_normalizes_only_the_two_known_states():
    assert lima_status({"status": "Running"}) == "running"
    assert lima_status({"status": "STOPPED"}) == "stopped"
    assert lima_status({"status": "Broken"}) == "Broken"
    assert lima_status({}) == ""


def test_a_resize_changes_only_cpus_and_memory_and_stays_private(tmp_path):
    definition = tmp_path / "lima.yaml"
    definition.write_text(yaml.safe_dump({"vmType": "vz", "cpus": 2, "memory": "4GiB"}))
    resize_instance(tmp_path, 8, 24)
    assert yaml.safe_load(definition.read_text()) == {
        "vmType": "vz", "cpus": 8, "memory": "24GiB",
    }
    assert definition.stat().st_mode & 0o777 == 0o600
    assert [entry.name for entry in tmp_path.iterdir()] == ["lima.yaml"]


def test_a_resize_never_follows_a_linked_definition(tmp_path):
    elsewhere = tmp_path / "elsewhere.yaml"
    elsewhere.write_text("cpus: 2\n")
    instance = tmp_path / "instance"
    instance.mkdir()
    (instance / "lima.yaml").symlink_to(elsewhere)
    with pytest.raises(UnsafePrivateFile, match="must not be a link"):
        resize_instance(instance, 8, 24)
    assert elsewhere.read_text() == "cpus: 2\n"


def test_a_failed_host_command_and_a_vm_needing_recovery_are_unavailable():
    # Both are facts about a dependency the sandbox runs, so every operation reports
    # them as SandboxUnavailable without translating a builtin.
    assert issubclass(CommandError, SandboxUnavailable)
    assert issubclass(VMStateError, SandboxUnavailable)


def test_an_unreadable_definition_is_unavailable(tmp_path):
    (tmp_path / "lima.yaml").write_text("cpus: [\n")
    (tmp_path / "lima.yaml").chmod(0o600)
    with pytest.raises(SandboxUnavailable, match="Unreadable Lima instance definition"):
        resize_instance(tmp_path, 8, 24)
