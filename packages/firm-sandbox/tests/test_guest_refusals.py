"""Where each guest controller, and the seal script, refuses as opposed to failing: a
pinned, reasoned table.

A guest controller replies ``ok: false`` only with its own ``Refused`` (or a subclass):
the request does not apply to the guest as it stands, and the host reports it as
``GuestRefused``, a ``RequestRefused``. Anything else it raises is its own fault: the
process exits non-zero and the host reports ``SandboxUnavailable``. Which one a raise
site is gets decided where it is written, so this reads each controller's source and
holds every construction of a refusal against the table below, function by function. A
new refusal, or a refusal class, is then a choice made here with its reason.

Linux's settlement failures are ``Unsettled`` (coded ``UNSETTLED``) wherever they
happen, not only under stop. That is the right kind outside stop too: the guest
answered, and what it says is that the role's processes are not confirmed gone, so the
start, retirement or disposal did not happen and the role is as it was; asking again
once they are gone is the remedy. It is not ``SandboxUnavailable`` (the guest did answer
and its state is known), and ``RunUnsettled`` is the host's reading for the one caller
that names a run and acts on the code: stop.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

import firm_sandbox

SOURCE = Path(firm_sandbox.__file__).parent

# function: (refusals constructed there, why each is a refusal and not a fault)
LINUX = {
    "allocate_identity": (1, "every role UID is taken: a new role does not fit this guest"),
    "role_record": (1, "the request names a role this guest has never provisioned"),
    "initialize": (1, "the guest is bound to another firm and serves only that one"),
    "known_run": (1, "the request names a run this guest has no journal of"),
    "settle": (3, "the role's processes did not stop, or were not confirmed gone, within "
                  "the settlement budget: its run or role stays as it was (UNSETTLED)"),
    "provision": (7, "the role's recorded profile, retirement or pending provisioning, or "
                     "an unrelated account on its reserved UID or name, does not let the "
                     "request apply to the role as it stands"),
    "clean_run_state": (2, "a stateless slot still has processes, or its run state was "
                           "not confirmed cleared: the slot is not free (UNSETTLED)"),
    "clean_stateless_home": (3, "a stateless slot still has processes, or its home was "
                                "not confirmed empty and its own: the slot is not free "
                                "(UNSETTLED)"),
    "start": (3, "the run ID's journal is incomplete or names another request, or the "
                 "role already has an active or unresolved run"),
    "unmount_drive": (1, "the role's drive mount point is not a directory, so its drive "
                         "is not confirmed unmounted and the run not settled (UNSETTLED)"),
    "write_credential": (1, "the role has no active run to hold the credential"),
    "remove_run": (1, "the run is still running or unresolved"),
    "retire_role": (1, "the role still has running or unresolved runs"),
    "dispose_role": (1, "the role still has running or unresolved runs"),
    "ensure_account": (1, "an account of that name exists with another UID"),
    "end_smb_sessions": (1, "the role's file server sessions outlived its retirement"),
    "write_new_file": (2, "the write names no valid file, or one more of a name than the "
                          "shared tree takes"),
    "file_step": (5, "the step does not apply to the shared trees as they stand: an "
                     "inconsistent archive, or a browse path that is invalid or outside "
                     "what may be browsed"),
    "files": (1, "a filesystem call a file step makes failed: the roles write the shared "
                 "trees, so what it met there is their state"),
}

MAC = {
    "acquire": (1, "another call held the controller's lock past LOCK_WAIT; the same "
                   "request may succeed later (BUSY, which the host retries)"),
    "initialize": (1, "the guest is bound to another firm and serves only that one"),
    "mount_drive": (1, "the shared drive did not mount for the station: the station's "
                       "mount failed, not the controller"),
    "station_worker": (3, "a station worker's output ran past its limit, was not "
                          "progress, or reported failure: the station's account shapes it"),
    "worker_result": (1, "a station worker's result is not of its shape"),
    "station_reclaim": (1, "the station's reclaim worker left no evidence"),
    "station_processes": (1, "the station's process listing is not of the shape ps writes"),
    "domain_services": (3, "a station's launchd domain listing is malformed"),
    "station_crontab": (1, "the station's crontab could not be read"),
    "station_baseline": (1, "the station's services could not be verified for its baseline"),
    "station_platform_install": (2, "the platform install lock is not the controller's "
                                    "own, or names no installer"),
    "station_mount": (1, "a station directory is still mounted"),
    "has_acl": (1, "a file's access control list in a station's tree could not be read"),
    "has_write_acl": (2, "a file's access control list in a station's tree could not be "
                         "read"),
    "station_keep_awake": (2, "the station rejects its recorded password, once it was "
                              "rejected at login or when its screen lock change asks for "
                              "it, or has no SecureToken for that change: the station's "
                              "account refuses, not the controller"),
    "screen_sharing_ready": (7, "the Mac's Screen Sharing is not as a station needs it: "
                                "Remote Management off, Screen Sharing on, only the "
                                "station group admitted, through a trusted listener"),
    "station_session_reset": (4, "the station's lease key, SSH sessions, drive or desktop "
                                 "session are still there: a reset waits until they are gone"),
}

# The owner's seal script refuses the same way through another channel: its ``Refused``
# exits ``REFUSED`` (``mac_vm.root_script`` reads it as ``RequestRefused``), anything else
# exits 1. Every refusal here is the Mac not being an image to publish as it stands.
SEAL = {
    "account": (1, "an account the recipe names is missing from the image"),
    "verify_accounts": (4, "the accounts or the private station inventory are not exactly "
                           "the recipe's: another identity, or an account besides them"),
    "verify_lease_access": (7, "the lease sshd block, its wrapper, its keys or a command "
                               "log is not as the installer leaves it, or a key is installed"),
    "verify_lease_shell_startup": (3, "the station shells' startup files are not the "
                                      "root-owned ones the installer writes"),
    "verify_access_scope": (8, "Screen Sharing, Remote Management, the station group, "
                               "automatic login or the helper's keys are not as sealing needs"),
    "verify_su_closed": (2, "su is not closed to the station group: enrollment is unfinished"),
    "verify_credentials_settled": (4, "a password change is unfinished, or one is still "
                                      "the typeable form of a console turn"),
    "verify_system_paths": (2, "a system PATH source names the station-writable Homebrew"),
    "verify_homebrew": (6, "Homebrew is not the shared, idle prefix mac-prepare leaves"),
    "exclude_platform_installs": (1, "a platform install is running; it is over later"),
    "machine_lock": (1, "another operation holds the Mac's lock; the same seal may go later"),
    "verify_platform_installer": (4, "the platform installer or its sudo rule is not the "
                                     "installer's, or a station may sudo something else"),
    "verify_interpreter_tree": (4, "root's interpreter tree is not root's alone"),
    "verify_xcode_permissions": (1, "an Xcode entry is writable by a group or other"),
    "verify_station_awake": (4, "a station locks, sleeps or starts its screen saver; "
                                "mac-restart puts that right"),
    "read_application": (2, "a recipe application is missing or states no identity"),
    "read_xcode": (2, "the selected Xcode states no version and build"),
    "main": (4, "a station's helper ledger or first login is unfinished, the helper is "
                "not installed root-owned, or it has no persistent signing identity"),
}

CONTROLLERS = {
    "linux_vm_guest.py": ({"Refused", "Unsettled"}, LINUX),
    "mac_vm_guest.py": ({"Refused", "Busy", "Unreadable", "DriveMountError"}, MAC),
    "assets/mac-station-seal.py": ({"Refused"}, SEAL),
}


def _refusal_classes(tree):
    """``Refused`` and every class the module derives from it."""
    found, grew = {"Refused"}, True
    while grew:
        grew = False
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name not in found and any(
                getattr(base, "id", None) in found for base in node.bases
            ):
                found.add(node.name)
                grew = True
    return found


def _functions(tree):
    """``(qualified function name, node)`` for every node, ``<module>`` outside one."""

    def walk(node, scope):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                yield from walk(child, child.name if scope == "<module>" else
                                f"{scope}.{child.name}")
            else:
                yield scope, child
                yield from walk(child, scope)

    yield from walk(tree, "<module>")


def refusal_sites(source: Path):
    """The refusal classes a controller defines, and how many refusals each function
    constructs (``Refused(...)``, or a bare ``raise Busy``)."""
    tree = ast.parse(source.read_text(encoding="utf-8"))
    classes = _refusal_classes(tree)
    sites = Counter()
    for scope, node in _functions(tree):
        made = node.func if isinstance(node, ast.Call) else (
            node.exc if isinstance(node, ast.Raise) else None
        )
        if isinstance(made, ast.Name) and made.id in classes:
            sites[scope] += 1
    return classes, sites


@pytest.mark.parametrize("controller", sorted(CONTROLLERS))
def test_every_refusal_a_controller_gives_is_one_the_table_reasons_for(controller):
    expected_classes, table = CONTROLLERS[controller]
    classes, sites = refusal_sites(SOURCE / controller)
    assert classes == expected_classes, "a new refusal class is a choice made in the table"
    assert dict(sites) == {function: count for function, (count, _) in table.items()}, (
        "a refusal is the request not applying to the guest as it stands; anything else "
        "is the controller's fault and must exit non-zero. Reason each one in the table."
    )
    assert all(reason for _, reason in table.values())


def test_the_table_reading_sees_each_way_a_refusal_is_made(tmp_path):
    source = tmp_path / "controller.py"
    source.write_text(
        "class Refused(Exception):\n    pass\n"
        "class Busy(Refused):\n    pass\n"
        "def lock():\n    raise Busy\n"
        "def step():\n    error = Refused('no')\n    raise error\n"
        "def nested():\n    def inner():\n        raise Busy('held')\n    return inner\n"
        "def fault():\n    raise RuntimeError('a bug')\n"
    )
    classes, sites = refusal_sites(source)
    assert classes == {"Refused", "Busy"}
    assert sites == {"lock": 1, "step": 1, "nested.inner": 1}
