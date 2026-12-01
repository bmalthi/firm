"""The sandbox's failure contract: three named kinds, the one place host failures
become an operation's outage, and the one way a stop attempts every step."""

import subprocess

import pytest

from firm_sandbox.errors import (
    HOST_FAILURES,
    Attempts,
    RequestRefused,
    RunUnsettled,
    SandboxError,
    SandboxUnavailable,
    failing_as_unavailable,
)
from firm_sandbox.guest_control import read_record, save


@pytest.mark.parametrize("failure", [
    OSError("volume full"),
    TimeoutError("no answer"),
    subprocess.TimeoutExpired(["limactl"], 30),
    subprocess.CalledProcessError(1, ["ssh"]),
])
def test_a_host_failure_is_the_operations_outage(failure):
    with pytest.raises(SandboxUnavailable, match="The VMs did not start") as raised:
        with failing_as_unavailable("The VMs did not start"):
            raise failure
    assert raised.value.__cause__ is failure


@pytest.mark.parametrize("named", [
    RequestRefused("refused", code="busy"), RunUnsettled("still running"),
    SandboxUnavailable("no reply"),
])
def test_a_named_error_passes_as_itself(named):
    with pytest.raises(type(named)) as raised:
        with failing_as_unavailable("The VMs did not start"):
            raise named
    assert raised.value is named


@pytest.mark.parametrize("bug", [
    ValueError("bad argument"), KeyError("forward"), TypeError("not iterable"),
    AttributeError("no such field"), RuntimeError("plain"), RecursionError("deep"),
])
def test_a_bug_is_never_reported_as_an_outage(bug):
    with pytest.raises(type(bug)) as raised:
        with failing_as_unavailable("The VMs did not start"):
            raise bug
    assert raised.value is bug
    assert not isinstance(raised.value, SandboxError)


def test_the_host_failures_are_only_what_the_host_reports():
    assert HOST_FAILURES == (OSError, subprocess.SubprocessError)


def attempted(*raised):
    """Each of ``raised`` (None for a step that succeeds) as one step, and the steps run."""
    attempts, ran = Attempts("The VMs did not stop"), []
    for number, exc in enumerate(raised):
        with attempts.step():
            ran.append(number)
            if exc is not None:
                raise exc
    return attempts, ran


def test_every_step_is_attempted_and_nothing_left_finishes_quietly():
    attempts, ran = attempted(None, None)
    assert ran == [0, 1]
    assert attempts.finish() is None


def test_the_failures_of_every_step_are_one_outage_naming_each():
    first = SandboxUnavailable("macOS did not stop")
    attempts, ran = attempted(
        first, None, OSError("the socket is gone"), subprocess.TimeoutExpired(["lima"], 30),
        RequestRefused("unsafe directory"),
    )
    assert ran == [0, 1, 2, 3, 4]
    with pytest.raises(SandboxUnavailable) as raised:
        attempts.finish()
    message = str(raised.value)
    assert message.startswith("The VMs did not stop: macOS did not stop; ")
    for named in ("the socket is gone", "timed out after 30 seconds", "unsafe directory"):
        assert named in message
    assert raised.value.__cause__ is first


def test_a_labelled_step_is_named_by_its_label_in_the_outage():
    attempts = Attempts("The acquire was not undone")
    with attempts.step("Undoing the lease record"):
        raise OSError("station unreachable")
    with attempts.step():
        raise SandboxUnavailable("lock not released")
    with pytest.raises(SandboxUnavailable) as raised:
        attempts.finish()
    assert str(raised.value) == (
        "The acquire was not undone: Undoing the lease record: station unreachable; "
        "lock not released"
    )


@pytest.mark.parametrize("defect", [
    TypeError("a bug"), KeyError("forward"), RuntimeError("plain"), KeyboardInterrupt(),
    SystemExit(1),
])
def test_a_defect_is_raised_as_itself_once_every_step_has_run(defect):
    """Not a failure, whatever its kind: Ctrl-C during a step is not an outage either."""
    attempts, ran = attempted(SandboxUnavailable("the forward did not close"), defect, None,
                              ValueError("a second bug"))
    assert ran == [0, 1, 2, 3]
    with pytest.raises(type(defect)) as raised:
        attempts.finish()
    assert raised.value is defect
    assert not isinstance(raised.value, SandboxError)
    notes = "\n".join(raised.value.__notes__)
    assert "a second bug" in notes and "the forward did not close" in notes
    assert len(attempts.failures) == 1 and len(attempts.defects) == 2


def test_steps_cleaning_up_after_a_failure_leave_it_the_failure_reported():
    """Their failures are a note on it; a defect among them still raises as itself."""
    boot = SandboxUnavailable("the NIC never attached")
    attempts, _ = attempted(OSError("the filter would not stop"), None)
    assert attempts.finish(after=boot) is None
    assert boot.__notes__ == ["The VMs did not stop: the filter would not stop"]
    attempts, _ = attempted(None)
    attempts.finish(after=boot)
    assert len(boot.__notes__) == 1
    defect = TypeError("a bug")
    attempts, _ = attempted(SandboxUnavailable("lost"), defect)
    with pytest.raises(TypeError) as raised:
        attempts.finish(after=boot)
    assert raised.value is defect and len(boot.__notes__) == 1


def test_a_record_that_is_not_one_is_unavailable_and_a_missing_one_stays_missing(tmp_path):
    record = tmp_path / "vm.json"
    save(record, {"generation": "a"})
    assert read_record(record) == {"generation": "a"}
    record.write_text("{not json")
    with pytest.raises(SandboxUnavailable, match="Unreadable VM record"):
        read_record(record)
    record.write_bytes(b"\xff\xfe")
    with pytest.raises(SandboxUnavailable, match="Unreadable VM record"):
        read_record(record)
    with pytest.raises(FileNotFoundError):
        read_record(tmp_path / "gone.json")
