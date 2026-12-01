"""The shapes a guest's answers are checked against as they enter the host.

A member the host reads with a default may be absent, never of another type and never
null; the few members a guest reports as null when it could not read them say so. The
end-to-end readers are fuzzed in the runtime suite (test_untrusted_logs.py).
"""

import pytest

from firm_sandbox import SandboxUnavailable, guest_results
from firm_sandbox.guest_results import HELPER, LINUX, MAC, checked
from firm_sandbox.mac_station import OPERATIONS

PART = {"ok": True, "verified": True}
SWEEP = {
    **{name: dict(PART) for name in guest_results.WORK_PARTS},
    "ok": True, "cleanup_incomplete": False, "remaining_seconds": 3.0, "simulators": {},
}
VERIFY = {
    **{name: dict(PART) for name in guest_results.WORK_PARTS},
    "ok": True, "key_present": False, "drive_mounted": False, "sessions": [],
    "status_errors": {},
}
SESSION = {"ready": False, "failure": "helper_not_ready", "helper": {"ready": False}}
AWAKE = {"power": {"displaysleep": 0, "sleep": 0, "disksleep": 0}}


def with_member(document, path, value):
    document = {**document, **({path[0]: dict(document[path[0]])} if len(path) > 1 else {})}
    holder = document[path[0]] if len(path) > 1 else document
    holder[path[-1]] = value
    return document


def without_member(document, path):
    document = {**document, **({path[0]: dict(document[path[0]])} if len(path) > 1 else {})}
    holder = document[path[0]] if len(path) > 1 else document
    del holder[path[-1]]
    return document


# Members read with a default: absent or typed.
DEFAULTED = [
    ("station-sweep", SWEEP, ("remaining_seconds",)),
    ("station-sweep", SWEEP, ("cleanup_incomplete",)),
    ("station-sweep", SWEEP, ("simulators",)),
    ("station-sweep", {**SWEEP, "crontab": {"ok": False, "error": "busy"}}, ("crontab", "error")),
    ("station-sweep", SWEEP, ("crontab", "verified")),
    ("station-verify", {**VERIFY, "crontab": {"ok": False, "error": "busy"}}, ("crontab", "error")),
    ("station-session-ensure", SESSION, ("ready",)),
    ("station-session-ensure", SESSION, ("failure",)),
    ("station-keep-awake", AWAKE, ("power",)),
    ("station-awake-status", AWAKE, ("power",)),
    ("sample", {"boot": "b", "cpus": 4}, ("boot",)),
]


@pytest.mark.parametrize(("operation", "result", "path"), DEFAULTED)
def test_a_member_read_with_a_default_is_absent_or_typed_never_null(operation, result, path):
    assert checked(MAC, operation, result, {}) == result
    absent = without_member(result, path)
    assert checked(MAC, operation, absent, {}) == absent
    with pytest.raises(SandboxUnavailable, match=f"{operation} result is not one"):
        checked(MAC, operation, with_member(result, path, None), {})
    with pytest.raises(SandboxUnavailable):
        checked(MAC, operation, with_member(result, path, [5]), {})


@pytest.mark.parametrize(
    ("shapes", "operation", "result", "payload"),
    [
        # The helper did not answer the session's check.
        (MAC, "station-session-ensure", {**SESSION, "helper": None}, {}),
        # A verification step that could not read its state.
        (MAC, "station-verify", {**VERIFY, "key_present": None, "drive_mounted": None}, {}),
        # What is not a file has no size.
        (LINUX, "files", [{"commands": [], "truncated": False, "entries": [
            {"name": "notes", "type": "directory", "size": None}]}],
         {"steps": [{"action": "browse-list"}]}),
    ],
)
def test_a_member_the_guest_could_not_read_may_be_null(shapes, operation, result, payload):
    assert checked(shapes, operation, result, payload) == result


def test_the_helper_has_one_shape_for_each_operation_it_serves():
    assert OPERATIONS == frozenset(HELPER)
    assert checked(HELPER, "status", {"ready": True, "missing": []}, {})
    for result in ({"missing": ["a", 1]}, {"missing": "a"}, {"lease_bound": None}):
        with pytest.raises(SandboxUnavailable):
            checked(HELPER, "status", result, {})
