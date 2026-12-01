from __future__ import annotations

import argparse
import json
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from . import mac_enrollment, mac_image
from .commands import CommandError
from .errors import HOST_FAILURES, RequestRefused, SandboxError
from .firm_paths import FirmDirectory
from .models import Config, RunSpec
from .sandbox import NO_MAC, Sandbox

MAC_ACTIONS = {
    "mac-status",
    "mac-recover",
    "mac-install-helper",
    "mac-prepare",
    "mac-image-seal",
    "mac-image-apply",
    "mac-replace",
    "mac-restart",
    "mac-session-reset",
}


def _assignments(values, option):
    """Parse repeatable NAME=VALUE options with an actionable CLI error."""
    result = {}
    for raw in values:
        name, separator, value = raw.partition("=")
        if not separator or not name:
            raise ValueError(f"{option} values must use NAME=VALUE")
        result[name] = value
    return result


def _with_station(parser, *, required=False):
    parser.add_argument(
        "--station",
        type=int,
        metavar="N",
        required=required,
        help="the account number on the firm's Mac",
    )
    return parser


def _station(sandbox, requested):
    """Validate an explicitly selected account against the Mac's recorded inventory."""
    if type(requested) is not int or requested not in sandbox.mac.stations:
        raise ValueError(f"This firm has no Mac station {requested}")
    return requested


def _network(sandbox, mode):
    """``network`` verbs. Granted hosts are the runtime's to write (``firm network``): one
    writer, so no second path can race it."""
    if mode == "status":
        return sandbox.network_status()
    if mode == "hosts":
        return sandbox.allowed_hosts()
    return sandbox.set_network_enabled(mode == "on")


def _load_config(path: Path | None) -> Config:
    """The configuration at ``path``, for the firm in the directory that names it, checked
    before anything is read; without ``path``, the configuration of the firm in the
    working directory. The file may be a link; the firm's records stay in that
    directory wherever the link points."""
    if path is None:
        return Config.load(FirmDirectory(Path.cwd()))
    path = path.expanduser()
    return Config.load(FirmDirectory(path.absolute().parent), path)


@contextmanager
def _terminate_interrupts():
    """Unwind SIGTERM like Ctrl-C, so an image verb's cleanup runs before the process exits."""

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Operate one firm's execution infrastructure: its Linux VM, where every "
        "role lives, and its optional Mac stations."
    )
    parser.add_argument(
        "--config", type=Path, help="the firm's sandbox.toml; by default the working directory's"
    )
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser(
        "init", help="Prepare a sandbox-only firm without starting VMs"
    )
    for name, description in (
        ("up", "boot the Linux VM, file server and optional Mac; disks are retained"),
        ("down", "stop the VMs, keeping every guest disk"),
        ("force-down", "power off the VMs without waiting for guest runs to exit"),
        ("status", "report whether the VMs are running; not company state"),
        ("data-status", "report where the shared trees live and how the owner mounts them"),
        ("ps", "list recorded guest runs"),
        ("resources", "report what each machine is using: memory, CPU and disk"),
        ("events", "print the sandbox event log"),
        ("state", "print the one-word infrastructure state"),
        ("network-status", "report the host packet filters, egress proxies and egress policy"),
    ):
        sub.add_parser(name, help=description)
    _with_station(
        sub.add_parser(
            "mac-status",
            help="report each Mac station: configured, enrolled, held, holder, since, dirty",
        )
    )
    for name, description in (
        ("stop", "terminate a role's current guest run"),
        ("logs", "print a role's retained run output"),
        ("wait", "wait for a role's current run to exit"),
        ("remove", "remove a role's settled run record"),
    ):
        command = sub.add_parser(name, help=description)
        command.add_argument("role")
        if name == "logs":
            command.add_argument("--run-id", help="Read a specific retained run of this role")
    sub.add_parser(
        "retire", help="revoke a stopped role's access; its data is retained"
    ).add_argument("role")
    purge = sub.add_parser(
        "purge",
        help="permanently purge a retired role's workspace and private home/Docker data",
        description=(
            "Permanently purge a retired role's drive workspace and/or private Linux home "
            "(work, .firm) and unused Docker assets. Defaults to purging both."
        ),
    )
    purge.add_argument("role")
    purge_target = purge.add_mutually_exclusive_group()
    purge_target.add_argument(
        "--home",
        action="store_true",
        help="purge only the retired role's Linux home (work, .firm) and all unused Docker assets",
    )
    purge_target.add_argument(
        "--workspace",
        action="store_true",
        help="purge only the retired or archived role's drive workspace directory tree",
    )
    sub.add_parser(
        "dispose",
        help="empty a stopped role's scratch and remove its stopped containers, "
        "dangling images and build cache (tagged images, volumes, work and .firm stay)",
        description=(
            "Empty a stopped role's scratch and remove its stopped containers, "
            "dangling images and build cache (tagged images, volumes, work and .firm stay)."
        ),
    ).add_argument("role")
    sub.add_parser(
        "storage", help="measure scratch, docker, work and .firm usage per role, read-only: "
        "du estimates share a 60s request budget",
        description="Read-only du estimates. Both forms share 60s across sorted roles "
        "and categories. "
        "Rerun roles with unknown measurements individually.",
    ).add_argument("role", nargs="?")
    for name in ("run", "start"):
        cmd = sub.add_parser(
            name,
            help="launch a command on the Linux VM as ROLE's account"
            + (" and follow its output" if name == "run" else ""),
        )
        cmd.add_argument("--env", action="append", default=[], metavar="NAME=VALUE")
        cmd.add_argument("--secret", action="append", default=[], metavar="NAME=HOST_FILE")
        cmd.add_argument("--secret-env", action="append", default=[], metavar="ENV_VAR=SECRET_NAME")
        cmd.add_argument(
            "--stdin", action="store_true", help="read initial command input from stdin"
        )
        cmd.add_argument("role")
        cmd.add_argument("command", nargs=argparse.REMAINDER)
    build = sub.add_parser("mac-image-build", help="build a Mac base image at DESTINATION")
    build.add_argument("destination", type=Path)
    build.add_argument(
        "--recipe", type=Path, required=True, help="the image recipe (see images/ios.toml)"
    )
    sub.add_parser(
        "mac-restart",
        help="restart the shared Mac and restore station sessions, keeping Linux running",
    )
    _with_station(
        sub.add_parser("mac-session-reset", help="reset only the named station account's desktop"),
        required=True,
    )
    sub.add_parser(
        "replace",
        help="discard every guest disk and start a fresh Linux VM; with [mac], also clone "
        "mac.image again",
    )
    sub.add_parser(
        "mac-replace",
        help="adopt sandbox.toml's configured image onto the Mac VM; the firm must "
        "already be stopped, and the Linux VM and its disk are untouched",
    )
    network = sub.add_parser(
        "network",
        help="inspect or control egress: status, the on/off cutoff, or the allowed hosts",
    )
    network.add_argument(
        "mode",
        choices=("status", "on", "off", "hosts"),
        default="status",
        nargs="?",
    )
    recovery = _with_station(
        sub.add_parser(
            "mac-recover",
            help="clear a stale Mac lease marker after the owner has inspected the station",
        ),
        required=True,
    )
    recovery.add_argument(
        "--confirm-cleanup",
        action="store_true",
        required=True,
        help="confirm you inspected the station and ended lease activity; "
        "the four release checks must still hold against the last lease baseline",
    )
    install = sub.add_parser(
        "mac-install-helper", help="install or update the signed station helper on a Mac VM"
    )
    install.add_argument("app", type=Path)
    install.add_argument(
        "--mode",
        choices=("update", "enroll", "development"),
        default="update",
        help="update the installed helper, enroll prepared accounts, or use an unsigned build",
    )
    prepare = sub.add_parser(
        "mac-prepare", help="prepare recipe accounts and advance their enrollment console turns"
    )
    prepare.add_argument("app", type=Path)
    prepare.add_argument("--recipe", type=Path, required=True)

    seal = sub.add_parser(
        "mac-image-seal",
        help="seal the enrollment Mac VM into an enrolled Mac image at DESTINATION",
    )
    seal.add_argument("destination", type=Path)
    seal.add_argument(
        "--recipe", type=Path, required=True, help="the image recipe (see images/ios.toml)"
    )
    sub.add_parser(
        "mac-image-apply",
        help="install every simulator runtime RECIPE names that the enrollment firm's Mac VM lacks",
    ).add_argument("recipe", type=Path)
    return parser


def _cmd_init(args):
    config = _load_config(args.config)
    return {"directory": str(config.root), "status": "initialized"}


def _cmd_mac_image_build(args):
    with _terminate_interrupts():
        return mac_image.build_base_image(args.destination, mac_image.Recipe.load(args.recipe))


def _sandbox_method(name):
    """A verb that is one argument-free call on the sandbox."""
    return lambda sandbox, args: getattr(sandbox, name)()


def _cmd_mac_session_reset(sandbox, args):
    return sandbox.mac_session_reset(_station(sandbox, args.station))


def _cmd_network(sandbox, args):
    return _network(sandbox, args.mode)


def _cmd_mac_status(sandbox, args):
    # Without --station every station is reported, each with its own probes.
    result = sandbox.mac_status()
    if args.station is not None:
        chosen = _station(sandbox, args.station)
        result["stations"] = [row for row in result["stations"] if row["station"] == chosen]
    for row in result["stations"]:
        station = sandbox.mac_station(row["station"])
        for name, probe in (
            ("helper", station.helper_status),
            ("awake", station.awake_status),
        ):
            # A stopped Mac has already answered for both; nothing is asked of it.
            if name in row:
                continue
            try:
                row[name] = probe()
            except (SandboxError, *HOST_FAILURES) as exc:
                row[name] = {"error": str(exc)}
    return result


def _cmd_mac_recover(sandbox, args):
    result = sandbox.mac_station(_station(sandbox, args.station)).recover(
        confirm_cleanup=args.confirm_cleanup
    )
    if result.get("clean") is not True or result.get("status") != "ok":
        print(json.dumps(result, indent=2))
        raise SystemExit(2)
    return result


def _cmd_mac_install_helper(sandbox, args):
    return mac_enrollment.install_helper(sandbox.mac, args.app, mode=args.mode)


def _cmd_mac_prepare(sandbox, args):
    try:
        result = mac_enrollment.prepare(sandbox.mac, args.app, mac_image.Recipe.load(args.recipe))
    except BaseException as exc:
        # A turn reboots the Mac, which drops the file server's forward into it,
        # and can fail afterwards (a station that does not come back ready): the
        # next thing the owner runs is the drive handoff, which needs the forward.
        # The turn's own failure is what is reported, a failed reconnect noted on it.
        try:
            if sandbox.mac._running():
                sandbox.file_server.reconnect()
        except (SandboxError, *HOST_FAILURES) as failed:
            exc.add_note(f"The file server's forward into the Mac was not reopened: {failed}")
        raise
    sandbox.file_server.reconnect()
    return result


def _cmd_mac_image_seal(sandbox, args):
    with _terminate_interrupts():
        return mac_image.seal_enrolled_image(
            sandbox, args.destination, mac_image.Recipe.load(args.recipe)
        )


def _cmd_mac_image_apply(sandbox, args):
    with _terminate_interrupts():
        return mac_image.apply_recipe(sandbox.mac, mac_image.Recipe.load(args.recipe))


def _cmd_storage(sandbox, args):
    return sandbox.storage(args.role)


def _cmd_dispose(sandbox, args):
    return sandbox.dispose(args.role)


def _cmd_retire(sandbox, args):
    sandbox.retire(args.role)


def _cmd_purge(sandbox, args):
    home = args.home or not args.workspace
    workspace = args.workspace or not args.home
    return sandbox.purge(args.role, home=home, workspace=workspace)


def _cmd_role_run(sandbox, args):
    """``stop``, ``logs``, ``wait`` and ``remove``: one of a role's runs, the current one
    unless ``logs --run-id`` names a retained one."""
    if args.action == "logs" and args.run_id:
        selected = next((run for run in sandbox.runs()
                         if run.role_id == args.role and run.run_id == args.run_id), None)
        if selected is None:
            raise ValueError("No retained run matches that role and run ID")
    else:
        selected = sandbox.current(args.role)
    return getattr(sandbox, args.action)(selected)


def _cmd_run(sandbox, args):
    """``run`` and ``start``: launch a command; ``run`` follows it and exits with its code."""
    command = args.command
    if command and command[0] == "--":
        command = command[1:]
    spec = RunSpec(
        role_id=args.role,
        argv=tuple(command),
        env=_assignments(args.env, "--env"),
        secrets={
            name: Path(path).read_bytes()
            for name, path in _assignments(args.secret, "--secret").items()
        },
        stdin=sys.stdin.buffer.read() if args.stdin else b"",
        secret_env=_assignments(args.secret_env, "--secret-env"),
    )
    run = sandbox.start(spec)
    if args.action == "start":
        return sandbox.status(run)
    try:
        for chunk in sandbox.follow(run):
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
        result = sandbox.wait(run)
    except (KeyboardInterrupt, CommandError, OSError):
        sandbox.stop(run)
        raise
    sys.exit(result["exit_code"])


# Verbs that run before, or without, a sandbox.
_COMMANDS = {
    "init": _cmd_init,
    "mac-image-build": _cmd_mac_image_build,
}

# Verbs on the firm's sandbox.
_SANDBOX_COMMANDS = {
    "up": _sandbox_method("up"),
    "down": _sandbox_method("down"),
    "force-down": _sandbox_method("force_down"),
    "status": _sandbox_method("infrastructure_status"),
    "data-status": _sandbox_method("data_status"),
    "ps": _sandbox_method("states"),
    "resources": _sandbox_method("resources"),
    "events": _sandbox_method("events"),
    "state": _sandbox_method("state"),
    "network-status": _sandbox_method("network_status"),
    "mac-restart": _sandbox_method("mac_restart"),
    "replace": _sandbox_method("replace"),
    "mac-replace": _sandbox_method("mac_replace"),
    "mac-session-reset": _cmd_mac_session_reset,
    "network": _cmd_network,
    "mac-status": _cmd_mac_status,
    "mac-recover": _cmd_mac_recover,
    "mac-install-helper": _cmd_mac_install_helper,
    "mac-prepare": _cmd_mac_prepare,
    "mac-image-seal": _cmd_mac_image_seal,
    "mac-image-apply": _cmd_mac_image_apply,
    "storage": _cmd_storage,
    "dispose": _cmd_dispose,
    "retire": _cmd_retire,
    "purge": _cmd_purge,
    "stop": _cmd_role_run,
    "logs": _cmd_role_run,
    "wait": _cmd_role_run,
    "remove": _cmd_role_run,
    "run": _cmd_run,
    "start": _cmd_run,
}


def _run_command(args):
    command = _COMMANDS.get(args.action)
    if command is not None:
        return command(args)
    sandbox = Sandbox(_load_config(args.config))
    if args.action in MAC_ACTIONS and sandbox.mac is None:
        raise RequestRefused(NO_MAC)
    return _SANDBOX_COMMANDS[args.action](sandbox, args)


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    try:
        result = _run_command(args)
        if isinstance(result, bytes):
            sys.stdout.buffer.write(result)
        elif result is not None:
            print(json.dumps(result, indent=2))
    except subprocess.TimeoutExpired:
        parser.exit(1, "error: sandbox operation timed out\n")
    except KeyboardInterrupt:
        parser.exit(130, "interrupted\n")
    except RequestRefused as exc:
        # The refusal's code, when it has one, is what a script decides by.
        parser.exit(1, f"refused{f' [{exc.code}]' if exc.code else ''}: {_said(exc)}\n")
    except (ValueError, SandboxError, *HOST_FAILURES) as exc:
        # An argument of the owner's refused as malformed, or a failure the sandbox named
        # or the host reported. Anything else is a bug and keeps its traceback.
        parser.exit(1, f"error: {_said(exc)}\n")


def _said(exc):
    """What the owner reads of an error: its message, then what was noted on it (where a
    failed boot left its logs, what a cleanup could not finish)."""
    return "\n".join((str(exc), *getattr(exc, "__notes__", ())))


if __name__ == "__main__":
    main()
