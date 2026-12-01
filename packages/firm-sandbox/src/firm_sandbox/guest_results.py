"""What each guest controller operation answers: one checked shape per operation.

The guest is untrusted. ``guest_control.control_request`` decodes its reply and passes
on only the refusals its protocol defines; what an answered operation returns is checked
here as it enters the host, against the shape the host reads (``GuestControl._rpc``
applies ``checked`` to every call). A result of any other shape is
``SandboxUnavailable``: the guest answered, but not with a reply to that operation. Its
callers then read the members named here as they are. The Mac controller's
``WORKER_RESULTS`` is the same pattern one level down, for what a station worker reports
to the controller, and its reclaim report is checked here by that same function. A Mac
station's desktop helper answers the same way, through its relay: ``HELPER``, applied by
``mac_station.StationConnection.request``.

A shape is ``shape(result, payload)``, ``payload`` being the request's own members. It
requires what the host reads by key and types what it reads with a default, so a member
the host may go without may be absent, but never of another type: null included, since a
default stands in only for a member that is absent. The few members a guest reports as
null when it could not read them are named so (``_nullable``), and their readers take
null as that.

The owner's Mac tools (``mac_enrollment``, ``mac_image``) also read what the guest prints
outside the controller: their root scripts' replies and the control account's own
commands. Each is checked the same way where it enters, against its shape in
``MAC_COMMANDS``, JSON decoded by ``decoded``.
"""

from __future__ import annotations

import base64

from .errors import SandboxUnavailable
from .mac_vm_guest import reclaim_result
from .models import identifier
from .strict_json import flag, integer, json_value, mapping, number, text

# No count or size a guest reports exceeds a file offset's largest.
COUNT = 2**63 - 1
# The inventory parts of a Mac station's sweep and verification.
WORK_PARTS = ("processes", "services", "launch_agents", "crontab")


def checked(shapes, operation, result, payload):
    """``result`` of ``operation``, once it has the shape ``shapes`` names for it."""
    if shapes[operation](result, payload):
        return result
    raise SandboxUnavailable(f"The guest's {operation} result is not one")


def decoded(shapes, operation, output, payload=None):
    """``output``, what a guest command printed, decoded as untrusted JSON and ``checked``.

    Output that is not JSON is no reply, as a result of another shape is not one.
    """
    try:
        result = json_value(output)
    except ValueError:
        raise SandboxUnavailable(f"The guest's {operation} result is not JSON") from None
    return checked(shapes, operation, result, payload or {})


def _optional(value, key, accessor, *bound):
    """``value[key]`` is absent, or what ``accessor`` reads."""
    return key not in value or accessor(value, key, *bound) is not None


def _nullable(value, key, accessor, *bound):
    """``value[key]`` is absent, null (the guest could not read it), or what ``accessor``
    reads."""
    return value.get(key) is None or accessor(value, key, *bound) is not None


def _named(value, key):
    try:
        identifier(text(value, key))
    except ValueError:
        return False
    return True


def _base64(value, key):
    data = text(value, key)
    if data is None:
        return False
    try:
        base64.b64decode(data, validate=True)
    except ValueError:  # binascii.Error, or text that is not ASCII
        return False
    return True


def _mapping(result, payload=None):
    return isinstance(result, dict)


def _counters(value):
    """Counters a guest measured: each a count, or null when it could not be read."""
    return isinstance(value, dict) and all(
        integer(value, key, COUNT) is not None or value[key] is None for key in value
    )


def sample(result, payload=None):
    """A machine-wide sample (either VM's ``sample``): its boot and its counters."""
    return (
        isinstance(result, dict)
        and _optional(result, "boot", text)
        and _counters({key: value for key, value in result.items() if key != "boot"})
    )


# ---- Linux -------------------------------------------------------------------------------


def run_status(row, payload=None):
    """One run as the guest's journal reports it (``status``, ``stop``, each of ``runs``).

    A run that is not running has its exit code; a request naming a run is answered
    about that run.
    """
    return (
        _named(row, "role_id") and _named(row, "run_id")
        and flag(row, "running") is not None
        and integer(row, "log_bytes", COUNT) is not None
        and (row["running"] or type(row.get("exit_code")) is int)
        and all(_optional(row, key, flag) for key in ("unresolved", "interrupted"))
        and all(_optional(row, key, number) for key in ("started", "ended"))
        and (row.get("usage") is None or _counters(row["usage"]))
        and row["run_id"] == (payload or {}).get("run_id", row["run_id"])
    )


def runs(result, payload=None):
    return (
        isinstance(result, list)
        and all(run_status(row) for row in result)
        and len({row["run_id"] for row in result}) == len(result)
    )


def _entry(entry):
    return (
        text(entry, "name") is not None
        and text(entry, "type") in {"directory", "file", "unsupported"}
        and _nullable(entry, "size", integer, COUNT)  # null for what is not a file
    )


def _profile(profile):
    return text(profile, "status") is not None and (
        profile["status"] != "available"
        or (text(profile, "text") is not None and text(profile, "sha256") is not None)
    )


# What the host reads of each file step's reply; the others it only counts.
FILE_REPLIES = {
    "write": lambda reply: text(reply, "name") is not None,
    "browse-list": lambda reply: (
        flag(reply, "truncated") is not None
        and isinstance(reply.get("entries"), list)
        and all(_entry(entry) for entry in reply["entries"])
    ),
    "browse-read": lambda reply: text(reply, "status") is not None and (
        reply["status"] != "available"
        or (text(reply, "data") is not None and integer(reply, "size", COUNT) is not None)
    ),
    "profiles": lambda reply: all(
        _profile(profile) for role, profile in reply.items() if role != "commands"
    ),
    "purge": lambda reply: (
        flag(reply, "purged") is not None and flag(reply, "removed_directory") is not None
    ),
}


def files(result, payload):
    """One reply per file step, in order, each with the commands it ran."""
    steps = payload["steps"]
    return (
        isinstance(result, list)
        and len(result) == len(steps)
        and all(
            isinstance(reply, dict)
            and isinstance(reply.get("commands"), list)
            and FILE_REPLIES.get(step["action"], _mapping)(reply)
            for step, reply in zip(steps, result, strict=True)
        )
    )


LINUX = {
    "initialize": _mapping,
    "info": lambda result, payload: mapping(result, "roles") is not None,
    "start": _mapping,
    "runs": runs,
    "status": run_status,
    "stop": run_status,
    "remove": _mapping,
    "logs": lambda result, payload: _base64(result, "data"),
    "storage": lambda result, payload: mapping(result, "roles") is not None,
    "dispose": _mapping,
    "purge": _mapping,
    "retire": _mapping,
    "files": files,
    "write-credential": lambda result, payload: text(result, "path") is not None,
    "sample": sample,
}


# ---- Mac --------------------------------------------------------------------------------


def session(result, payload=None):
    """A station's desktop session: ready or not, why not, and the helper's status."""
    return (
        isinstance(result, dict)
        and _optional(result, "ready", flag)
        and _optional(result, "failure", text)
        and _nullable(result, "helper", mapping)  # null when the helper did not answer
    )


def awake(result, payload=None):
    """A station's lock, sleep and screen-saver settings as it reads them back."""
    return isinstance(result, dict) and _optional(result, "power", mapping)


def _part(part):
    """One inventory part of a sweep or a verification, and what reading it met."""
    return (
        isinstance(part, dict)
        and all(_optional(part, key, flag) for key in ("ok", "verified"))
        and all(_optional(part, key, text) for key in ("error", "cleanup_error"))
    )


def _inventory(result):
    """The parts a station's sweep and its verification both report, and their verdict."""
    return (
        isinstance(result, dict)
        and all(_part(result.get(name)) for name in WORK_PARTS)
        and flag(result, "ok") is not None
    )


def sweep(result, payload=None):
    return (
        _inventory(result)
        and _optional(result, "cleanup_incomplete", flag)
        and _optional(result, "remaining_seconds", number)
        and _optional(result, "simulators", mapping)
        and all(isinstance(outcome, dict) for outcome in result.get("simulators", {}).values())
    )


def verify(result, payload=None):
    sessions = result.get("sessions") if isinstance(result, dict) else ()
    errors = result.get("status_errors", {}) if isinstance(result, dict) else None
    return (
        _inventory(result)
        and all(key in result and _nullable(result, key, flag)
                for key in ("key_present", "drive_mounted"))
        and (sessions is None or (
            isinstance(sessions, list) and all(type(pid) is int for pid in sessions)))
        and isinstance(errors, dict)
        and all(text(errors, key) is not None for key in errors)
    )


MAC = {
    "sample": sample,
    "info": _mapping,
    "initialize": _mapping,
    "settle-credentials": _mapping,
    "rotate-control-password": _mapping,
    "keep-awake": _mapping,
    "step-clock": lambda result, payload: flag(result, "stepped") is not None,
    "station-account": lambda result, payload: flag(result, "present") is not None,
    "station-baseline": _mapping,
    "station-sweep": sweep,
    "station-verify": verify,
    "station-kill-sessions": lambda result, payload: (
        isinstance(result, dict) and _optional(result, "cleanup_incomplete", flag)
    ),
    "station-key-install": _mapping,
    "station-key-remove": _mapping,
    "station-mount": lambda result, payload: (
        text(result, "scratch") is not None and _optional(result, "point", text)
    ),
    "station-reclaim": lambda result, payload: isinstance(result, dict) and reclaim_result(result),
    "station-unmount": lambda result, payload: flag(result, "mounted") is not None,
    "station-command-log": lambda result, payload: (
        isinstance(result, dict) and (not result.get("data") or _base64(result, "data"))
    ),
    "station-keep-awake": awake,
    "station-awake-status": awake,
    "station-password": _mapping,
    "station-session-ensure": session,
    "station-session-reset": session,
}


# ---- a Mac station's desktop helper ------------------------------------------------------
#
# What the helper in a station's desktop answers through its relay: the session is the
# role's, so its replies are as untrusted as a guest controller's. Every operation the
# helper serves is here (``mac_station.OPERATIONS`` is this list), and
# ``StationConnection.request`` applies its shape to every answered one. The host reads
# the members of the status, binding, application list and release; what the role's own
# operations return is the role's, read by the runtime's lease as it hands it on.


def _texts(value, key):
    """``value[key]`` when it is a list of well-formed text."""
    items = value.get(key)
    if not isinstance(items, list):
        return None
    indexed = dict(enumerate(items))
    return items if all(text(indexed, index) is not None for index in indexed) else None


def _helper_status(result, payload=None):
    """The helper's readiness, its lease and what its desktop lacks."""
    return (
        isinstance(result, dict)
        and all(_optional(result, key, flag) for key in ("ready", "clean", "lease_bound"))
        and _optional(result, "environment", text)
        and _optional(result, "missing", _texts)
    )


def _apps(result, payload=None):
    """The applications the helper tracks for its lease, each an object."""
    apps = result.get("apps", []) if isinstance(result, dict) else None
    return isinstance(apps, list) and all(isinstance(app, dict) for app in apps)


HELPER = {
    "status": _helper_status,
    "bind_lease": lambda result, payload: (
        isinstance(result, dict)
        and _optional(result, "lease_bound", flag)
        and _optional(result, "message", text)
    ),
    "list_apps": _apps,
    "release": lambda result, payload: (
        isinstance(result, dict) and _optional(result, "clean", flag)
    ),
    **dict.fromkeys(
        (
            "list_windows", "inspect_ax", "launch_app", "action", "focus", "type_text",
            "press_key", "capture_window", "click", "drag", "scroll", "tap_sequence",
        ),
        _mapping,
    ),
}


# ---- the owner's Mac tools ---------------------------------------------------------------


def _lines(value, *keys):
    """Each of ``value[key]`` is text of one line."""
    return all(
        text(value, key) is not None and "\n" not in value[key] and "\r" not in value[key]
        for key in keys
    )


def _prepared(result, payload):
    """mac-station-prepare.py's report: exactly the station accounts asked for, in order."""
    entries = result.get("stations") if isinstance(result, dict) else None
    return (
        isinstance(entries, list)
        and len(entries) == payload["stations"]
        and all(
            isinstance(entry, dict) and set(entry) == {"station", "user", "uid"}
            and integer(entry, "station", 8) == station
            and text(entry, "user") == f"firmstation{station}"
            and integer(entry, "uid", COUNT) == 501 + station
            for station, entry in enumerate(entries, 1)
        )
        and _optional(result, "next", text)
    )


def _sealed(result, payload):
    """mac-station-seal.py's report: what the sealed manifest records of the guest."""
    enrollment = mapping(result, "enrollment")
    applications = result.get("applications") if isinstance(result, dict) else None
    names = payload["applications"]
    return (
        _lines(result, "os_build")
        and enrollment is not None
        and integer(enrollment, "stations", 8) == payload["stations"]
        and integer(enrollment, "control_uid", COUNT) is not None
        and _lines(enrollment, "environment", "designated_requirement")
        and isinstance(applications, list)
        and len(applications) == len(names)
        and all(
            text(entry, "name") == name and _lines(entry, "bundle_id", "version")
            for entry, name in zip(applications, names, strict=True)
        )
        and all(key in result for key in ("xcode", "homebrew"))
        and (result["xcode"] is None or _lines(result["xcode"], "version", "build"))
        and (result["homebrew"] is None or _lines(result["homebrew"], "prefix", "version"))
    )


def _console_users(result, payload=None):
    """ioreg's root entry: the window server's sessions, when it lists any."""
    sessions = result.get("IOConsoleUsers") if isinstance(result, dict) else None
    return isinstance(result, dict) and (
        sessions is None or (
            isinstance(sessions, list) and all(isinstance(entry, dict) for entry in sessions)
        )
    )


MAC_COMMANDS = {
    # The root scripts mac_vm.root_script runs.
    "station-prepare": _prepared,
    "seal": _sealed,
    "close-su": lambda result, payload: (
        flag(result, "su_closed") is not None
        and "reason" in result and _nullable(result, "reason", text)
    ),
    "automatic-login": lambda result, payload: result == {"automatic_login": payload["user"]},
    "console-credentials": lambda result, payload: (
        _lines(result, "administrator")
        and (payload["station"] is None or _lines(result, "station"))
    ),
    # The control account's own commands.
    "simctl-runtimes": lambda result, payload: (
        isinstance(result, dict) and isinstance(result.get("runtimes"), list)
    ),
    "console-users": _console_users,
}
