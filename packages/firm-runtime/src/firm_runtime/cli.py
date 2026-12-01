"""Owner commands and the local foreground execution host."""

import argparse
import json
import os
import shlex
import sqlite3
import stat
import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path

from firm_sandbox.firm_paths import FirmDirectory, default_firm_id
from firm_sandbox.host_paths import read_text_file

from . import export as exports
from . import fleet, github_app, guided_start
from .accounts import credentials_path
from .analysis import SECTIONS, AnalysisReader
from .credential_store import CredentialStore
from .errors import FirmError
from .execution_activity import DEFAULT_IDLE_TIMEOUT
from .lifecycle import require_firm_id, validate_config
from .onboarding import login_provider
from .provider_contract import ProviderSetupError
from .provider_definitions import PROVIDER_NAMES
from .runtime import Runtime
from .setup_check import database_initialization_state
from .store import OWNER, Store


def _owner_config(path, runtime=None):
    """Read and validate local configuration without external setup side effects."""
    config = validate_config(tomllib.loads(read_text_file(path)))
    if runtime is not None:
        with runtime.store.read() as db:
            runtime.owner.validate_reconfiguration(db, config)
    return config


def _sandbox(firm, path):
    """The firm's sandbox, for owner commands that read or change its network."""
    from firm_sandbox import Config, Sandbox  # noqa: PLC0415 - tests patch firm_sandbox.Sandbox

    return Sandbox(Config.load(firm, path))


def _run_guided_start(args) -> None:
    """Create or resume one firm, then enter the same host start path."""
    selected, initialized, task_label = guided_start.guided_setup(args)
    if initialized:
        _start_selected(args, selected, guided=True)
        return

    print(f"Starting the first task: {task_label}", file=sys.stderr)
    _initialize_firm(selected, terminal=True)
    _start_selected(args, selected, guided=True)


def _initialize_firm(
    directory: Path,
    *,
    firm_id: str | None = None,
    mandate_path: Path | None = None,
    config_path: Path | None = None,
    terminal: bool = False,
) -> dict:
    """Create the founder account and initial firm state without choosing output format."""
    directory = Path(directory)
    # Reject a bad id before creating the database or running GitHub App setup.
    if firm_id is None:
        try:
            firm_id = default_firm_id(directory)
        except ValueError as exc:
            raise FirmError(f"{exc}; rename the directory or pass --firm-id") from None
    require_firm_id(firm_id)
    mandate = read_text_file(mandate_path or directory / "mandate.md")
    config = _owner_config(config_path or directory / "firm.toml")
    firm = FirmDirectory(directory, create=True)
    database = firm.database
    try:
        database_info = database.lstat()
    except FileNotFoundError:
        database_info = None
    if database_info is not None:
        if not stat.S_ISREG(database_info.st_mode):
            raise FirmError("a non-regular firm database path already exists")
        if database_initialization_state(firm) == "invalid":
            raise FirmError(
                "the database is neither a safely resumable first initialization "
                "nor a valid initialized firm; no database changes were made"
            )
    runtime = Runtime(Store(firm))
    github_app.ensure_app(config, terminal)
    return runtime.lifecycle.initialize(firm_id, mandate, config)


def _start_selected(args, directory: Path, *, guided: bool = False) -> None:
    firm = FirmDirectory(directory)
    sandbox_config = args.sandbox_config or firm.config
    if args.foreground:
        from .foreground import serve  # noqa: PLC0415 - keeps `firm` start-up fast; tests patch it

        serve(
            Runtime(Store(firm)),
            sandbox_config=sandbox_config,
            mcp_port=args.mcp_port,
            console_port=args.console_port,
            timeout=args.timeout,
            wait_for_resume=True,
        )
    else:
        from .foreground import launch_local_host  # noqa: PLC0415 - keeps `firm` start-up fast

        result = launch_local_host(
            directory,
            sandbox_config=sandbox_config,
            mcp_port=args.mcp_port,
            console_port=args.console_port,
            timeout=args.timeout,
            open_browser=not args.no_browser,
        )
        if guided:
            print("Owner console is ready; the firm is starting.")
            print(f"Firm data directory: {directory}")
            print(f"Owner console: {result['unlock_url']}")
            print("Use Stop to stop execution, then Close Firm to close the host.")
            print(f"Resume later with: firm start {shlex.quote(str(directory))}")
        else:
            print(json.dumps(result, indent=2, ensure_ascii=False))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Create a stopped firm containing only its founder")
    init.add_argument("directory", type=Path)
    init.add_argument(
        "--firm-id",
        help="Defaults to the lower-cased directory name; use YYYY-MM-DD_useful-slug",
    )
    init.add_argument("--mandate", type=Path, help="Defaults to DIRECTORY/mandate.md")
    init.add_argument("--config", type=Path, help="Defaults to DIRECTORY/firm.toml")
    check = commands.add_parser(
        "check", help="Check local files, credentials and ports without changing the firm"
    )
    check.add_argument("directory", type=Path)
    check.add_argument("--mcp-port", type=int, default=8765)
    check.add_argument("--console-port", type=int, default=8766)
    status = commands.add_parser(
        "status", help="Report company state, roles and whether infrastructure is running"
    )
    status.add_argument("directory", type=Path)
    status.add_argument("--json", action="store_true", help="Emit JSON (the default)")
    network = commands.add_parser(
        "network",
        help="Inspect firm traffic, switch egress off or on, or allow or revoke a host",
    )
    network.add_argument("directory", type=Path)
    network.add_argument(
        "mode", choices=("status", "on", "off", "allow", "revoke"), nargs="?", default="status"
    )
    network.add_argument("host", nargs="?", help="With allow or revoke: api.example.com")
    network.add_argument("--sandbox-config", type=Path)
    requests = commands.add_parser(
        "requests", help="List what roles asked the owner for, or grant or deny one"
    )
    requests.add_argument("directory", type=Path)
    requests.add_argument("action", choices=("list", "grant", "deny"), nargs="?", default="list")
    requests.add_argument("request_id", nargs="?")
    requests.add_argument("--reason", help="Required with deny; the role reads it")
    requests.add_argument("--sandbox-config", type=Path)
    analyze = commands.add_parser(
        "analyze", help="Read recorded firm behavior without starting execution"
    )
    analyze.add_argument("directory", type=Path, help="A firm directory or a firm export")
    analyze.add_argument("--from", dest="from_at")
    analyze.add_argument("--until")
    analyze.add_argument("--employee-id")
    analyze.add_argument("--section", choices=SECTIONS)
    analyze.add_argument(
        "--row-type", help="With --section, only rows of this type, e.g. lease in the mac section"
    )
    analyze.add_argument(
        "--conversation-id",
        help="One conversation in the conversations section, with the message bodies",
    )
    analyze.add_argument("--cursor")
    analyze.add_argument("--limit", type=int, default=100)
    analyze.add_argument("--json", action="store_true", help="Emit JSON (the default)")
    start = commands.add_parser(
        "start", help="Create, resume, or run a firm with its local console"
    )
    start.add_argument(
        "directory", type=Path, nargs="?", help="Existing firm directory; omit for guided setup"
    )
    start.add_argument("--data-dir", type=Path, help="Owner data directory used by guided setup")
    start.add_argument(
        "--sandbox-config", type=Path, help="Defaults to the sandbox.toml in DIRECTORY"
    )
    start.add_argument("--mcp-port", type=int, default=8765)
    start.add_argument("--console-port", type=int, default=8766)
    start.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_IDLE_TIMEOUT,
        help="Seconds without role tool calls or new provider output (default: 1800)",
    )
    start.add_argument(
        "--foreground",
        action="store_true",
        help=(
            "Keep the host in this terminal for diagnosis; the default opens or reconnects "
            "to the local console"
        ),
    )
    start.add_argument(
        "--no-browser", action="store_true", help="Start or reconnect without opening a browser"
    )
    stop = commands.add_parser("stop", help="Close admission; the foreground host applies shutdown")
    stop.add_argument("directory", type=Path)
    stop.add_argument("--force", action="store_true", help="Terminate active execution")
    send = commands.add_parser(
        "send",
        help="Send a new owner message without starting execution; it answers and marks done "
        "nothing, so use reply to answer a message",
    )
    send.add_argument("directory", type=Path)
    send.add_argument("recipients", nargs="+")
    send.add_argument("--body", required=True)
    send.add_argument("--subject")
    actions = send.add_mutually_exclusive_group()
    actions.add_argument("--action-to", action="append", dest="action_recipients")
    actions.add_argument("--fyi", action="store_true")
    send.add_argument("--request-id", required=True)
    reply = commands.add_parser(
        "reply",
        help="Reply in a message's thread; a message waiting for you is marked done. "
        "Runtime notices take no reply: use done",
    )
    reply.add_argument("directory", type=Path)
    reply.add_argument("message_id", help="From firm analyze --section inbox")
    reply.add_argument("--body", required=True)
    reply_actions = reply.add_mutually_exclusive_group()
    reply_actions.add_argument(
        "--action-to", action="append", dest="action_recipients",
        help="A participant's address or employee ID, asked to act (repeatable). Without "
        "it, a sole other participant is asked to act and a group thread is all FYI",
    )
    reply_actions.add_argument("--fyi", action="store_true", help="Ask nobody to act")
    reply.add_argument("--request-id", required=True)
    done = commands.add_parser(
        "done",
        help="Mark messages to you done (dismissed) without replying, as the console's "
        "Mark done; every message must still be new, or nothing changes",
    )
    done.add_argument("directory", type=Path)
    done.add_argument("message_ids", nargs="+", help="From firm analyze --section inbox")
    done.add_argument("--request-id", required=True)
    configure = commands.add_parser(
        "configure", help="Apply execution settings; retained conversations keep their settings"
    )
    configure.add_argument("directory", type=Path)
    configure.add_argument("--config", type=Path, required=True)
    accounts = commands.add_parser(
        "accounts", help="Inspect account slots, quota headroom and shared incidents"
    )
    accounts.add_argument("directory", type=Path)
    quota = commands.add_parser(
        "quota", help="Record an explicitly sourced, expiring quota observation"
    )
    quota.add_argument("directory", type=Path)
    quota.add_argument("account")
    reading = quota.add_mutually_exclusive_group(required=True)
    reading.add_argument("--remaining-fraction", type=float)
    reading.add_argument("--unknown", action="store_true")
    quota.add_argument("--observed-at", type=float, help="UTC epoch seconds; defaults to now")
    quota.add_argument(
        "--valid-for", type=float, required=True, help="Observation lifetime in seconds"
    )
    quota.add_argument("--source", required=True)
    hold = commands.add_parser("hold", help="Pause an account or execution profile")
    hold.add_argument("directory", type=Path)
    hold.add_argument("scope", choices=["account", "profile"])
    hold.add_argument("dependency")
    hold.add_argument("--kind", choices=["auth", "config", "quota", "outage"], required=True)
    hold.add_argument("--until", type=float, help="UTC epoch seconds; omit for owner intervention")
    clear = commands.add_parser("clear-hold", help="Clear one exact shared incident after repair")
    clear.add_argument("directory", type=Path)
    clear.add_argument("incident_id")
    for name, description in (
        ("stop-role", "Pause admission and request termination of this role"),
        ("resume-role", "Resume a stopped role, retaining its conversation and holds"),
        ("route", "Reopen a stopped role with fresh context on an explicit profile"),
        ("retry", "Release one role-specific refusal/exhaustion episode after review"),
    ):
        command = commands.add_parser(name, help=description)
        command.add_argument("directory", type=Path)
        command.add_argument("employee_id")
        command.add_argument("--request-id", required=True)
        if name == "route":
            command.add_argument("--profile", required=True)
            command.add_argument("--fresh", action="store_true", required=True)
        if name == "retry":
            command.add_argument("--episode", required=True)
            command.add_argument(
                "--immediate", action="store_true",
                help="Skip timed backoff without resetting attempts or shared holds",
            )
    guidance_command = commands.add_parser(
        "guidance", help="Set or automatically choose role guidance"
    )
    guidance_command.add_argument("directory", type=Path)
    guidance_command.add_argument("employee_id")
    guidance_command.add_argument("--request-id", required=True)
    guidance_mode = guidance_command.add_mutually_exclusive_group(required=True)
    guidance_mode.add_argument("--set", action="store_true")
    guidance_mode.add_argument("--automatic", action="store_true")
    guidance_command.add_argument("--scope")
    guidance_command.add_argument("--function", action="append", default=[])
    github_command = commands.add_parser("github", help="Manage the firm's GitHub access")
    github_actions = github_command.add_subparsers(dest="action", required=True)
    for name, description in (
        ("revoke", "Refuse a repository the firm created or you granted until you grant it again"),
        ("grant", "Give write access to a repository of the organization, lifting a revocation"),
    ):
        action = github_actions.add_parser(name, help=description)
        action.add_argument("directory", type=Path)
        action.add_argument("repo", help="organization/repository")
        action.add_argument(
            "--address", help="Only this role address and the roles under it; default every role"
        )
    save = commands.add_parser(
        "save-credentials",
        help="Store credentials read from stdin as the account's default private auth_file",
    )
    save.add_argument("account")
    save.add_argument("--provider", choices=PROVIDER_NAMES, required=True)
    login = commands.add_parser("login", help="Sign in using an isolated provider profile")
    login.add_argument("account")
    login.add_argument("--provider", choices=PROVIDER_NAMES, required=True)
    login.add_argument("--auth-file", type=Path, help="Configured account auth_file")
    listing = commands.add_parser(
        "list", help="List firms under a firms directory with state and durable size"
    )
    listing.add_argument("firms_directory", type=Path)
    export = commands.add_parser(
        "export", help="Save the database, host records and drive to DIRECTORY/export"
    )
    export.add_argument("directory", type=Path)
    export.add_argument("destination", type=Path, nargs="?", help="Write the export here instead")
    export.add_argument(
        "--homes",
        action="store_true",
        help="Include each role's private work and provider sessions",
    )
    discard = commands.add_parser(
        "discard-vms",
        help="Export a stopped, idle firm, then discard its VMs and guest disks for good; "
        "the firm directory and its export remain",
    )
    discard.add_argument("directory", type=Path)
    discard.add_argument("--confirm", required=True, metavar="FIRM_ID")
    discard.add_argument(
        "--no-homes",
        dest="homes",
        action="store_false",
        help="Leave out each role's private work and provider sessions, lost with the disks",
    )
    delete = commands.add_parser(
        "delete", help="Permanently remove a stopped, idle firm directory, its export included"
    )
    delete.add_argument("directory", type=Path)
    delete.add_argument("--confirm", required=True, metavar="FIRM_ID")
    return parser


# A command that has written its own output, or wants none, returns this instead of a
# result for `main` to print as JSON.
_PRINTED = object()


def _existing_firm(args) -> tuple[FirmDirectory, Path]:
    """The firm a command acts on and the database it reads, its directories checked
    before anything in them is looked at.

    `analyze` also reads a firm export, which carries its own copy of the database.
    """
    initialize = f"initialize the firm with `firm init {shlex.quote(str(args.directory))}`"
    if not os.path.lexists(args.directory):
        raise FirmError(f"firm directory {args.directory} does not exist; {initialize}")
    firm = FirmDirectory(args.directory)
    database = firm.database
    if args.command == "analyze" and (firm.root / exports.MANIFEST).is_file():
        database = firm.root / exports.DATABASE
    if not database.is_file():
        raise FirmError(f"firm database {database} does not exist; {initialize}")
    return firm, database


def _analysis_timestamp(value):
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("analysis timestamps require a timezone, e.g. 2026-09-10T00:00:00Z")
    return parsed.timestamp()


def _cmd_list(args):
    return fleet.inventory(args.firms_directory)


def _cmd_start(args):
    if args.directory is None:
        if args.sandbox_config is not None:
            raise FirmError("--sandbox-config requires an explicit firm directory")
        _run_guided_start(args)
        return _PRINTED
    if args.data_dir is not None:
        raise FirmError("--data-dir is only used by guided `firm start` without a directory")
    _existing_firm(args)
    _start_selected(args, args.directory)
    return _PRINTED


def _cmd_login(args):
    path = login_provider(args.provider, args.account,
                          target_credentials_path=args.auth_file, force_login=True)
    print(
        "Saved. A firm that paused this account stays paused until you resume it from "
        "its console or with `firm clear-hold DIRECTORY INCIDENT_ID`; "
        "`firm accounts DIRECTORY` lists the incident.",
        file=sys.stderr,
    )
    return {"account": args.account, "provider": args.provider, "auth_file": str(path)}


def _cmd_save_credentials(args):
    path = credentials_path(args.account, args.provider)
    if sys.stdin.isatty():
        print("Paste the credentials, then press Ctrl-D.", file=sys.stderr)
    try:
        CredentialStore(args.provider, path).save(sys.stdin.buffer.read())
    except ProviderSetupError as exc:
        raise FirmError(
            f"stdin is not usable {args.provider} credentials ({exc.code})"
        ) from None
    return {"account": args.account, "provider": args.provider, "auth_file": str(path)}


def _cmd_check(args):
    from .setup_check import check_setup  # noqa: PLC0415 - tests patch setup_check.check_setup

    result = check_setup(args.directory, mcp_port=args.mcp_port, console_port=args.console_port)
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    for check in result["checks"]:
        if check["status"] == "warning":
            print(f"warning: {check['action']}", file=sys.stderr)
    if not result["ok"]:
        raise SystemExit(2)
    return _PRINTED


def _cmd_init(args):
    result = _initialize_firm(
        args.directory,
        firm_id=args.firm_id,
        mandate_path=args.mandate,
        config_path=args.config,
        terminal=sys.stdin.isatty(),
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return _PRINTED


def _cmd_analyze(args):
    firm, database = _existing_firm(args)

    def network_status():
        # An export has no sandbox; the network section then says so.
        if database != firm.database:
            raise FirmError("an export carries no live sandbox")
        try:
            sandbox = _sandbox(firm, None)
        except (OSError, ValueError) as exc:
            # sandbox.toml is missing or unreadable: the firm has no sandbox to ask.
            raise FirmError(f"no readable sandbox configuration: {exc}") from exc
        return sandbox.network_status()

    result = AnalysisReader(database, network_status=network_status).read(
        args.section,
        from_at=_analysis_timestamp(args.from_at),
        until=_analysis_timestamp(args.until),
        employee_id=args.employee_id,
        row_type=args.row_type,
        conversation_id=args.conversation_id,
        limit=args.limit,
        cursor=args.cursor,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    return _PRINTED


def _cmd_network(args, runtime):
    if (args.host is None) != (args.mode in {"status", "on", "off"}):
        raise FirmError("allow and revoke take one host; status, on and off take none")
    sandbox = _sandbox(runtime.store.directory, args.sandbox_config)
    runtime.hosts.sandbox = sandbox
    if args.mode == "status":
        return sandbox.network_status()
    if args.mode in {"on", "off"}:
        return sandbox.set_network_enabled(args.mode == "on")
    if args.mode == "allow":
        return runtime.hosts.allow(OWNER, args.host)
    return runtime.hosts.revoke(OWNER, args.host)


def _cmd_requests(args, runtime):
    if (args.request_id is None) != (args.action == "list"):
        raise FirmError("grant and deny take one request id; list takes none")
    if args.action == "list":
        return runtime.requests.listing(OWNER)
    # A host decision rewrites the recorded grants to the sandbox.
    runtime.hosts.sandbox = _sandbox(runtime.store.directory, args.sandbox_config)
    if args.action == "deny":
        return runtime.requests.deny(OWNER, args.request_id, args.reason)
    return runtime.requests.grant(OWNER, args.request_id)


def _cmd_send(args, runtime):
    return runtime.owner.send_mail(
        OWNER,
        args.recipients,
        args.body,
        subject=args.subject,
        action_recipients=[] if args.fyi else args.action_recipients,
        request_id=args.request_id,
    )


def _cmd_reply(args, runtime):
    return runtime.owner.reply_mail(
        OWNER,
        args.message_id,
        args.body,
        action_recipients=[] if args.fyi else args.action_recipients,
        request_id=args.request_id,
    )


def _cmd_done(args, runtime):
    return runtime.messaging.dismiss_exact(OWNER, args.message_ids, request_id=args.request_id)


def _cmd_stop(args, runtime):
    return runtime.stop(args.force)


def _cmd_configure(args, runtime):
    config = _owner_config(args.config, runtime)
    github_app.ensure_app(config, sys.stdin.isatty())
    return runtime.owner.configure(OWNER, config)


def _cmd_github(args, runtime):
    operation = (
        runtime.owner.revoke_github if args.action == "revoke" else runtime.owner.grant_github
    )
    return operation(OWNER, args.repo, args.address)


def _cmd_accounts(args, runtime):
    result = runtime.accounts.status()
    for warning in result["warnings"]:
        print(f"warning: {warning}", file=sys.stderr)
    return result


def _cmd_quota(args, runtime):
    return runtime.accounts.observe(
        OWNER,
        args.account,
        args.remaining_fraction,
        observed_at=args.observed_at if args.observed_at is not None else runtime.store.clock(),
        valid_for=args.valid_for,
        source=args.source,
    )


def _cmd_hold(args, runtime):
    return runtime.accounts.pause(OWNER, args.scope, args.dependency, args.kind, args.until)


def _cmd_clear_hold(args, runtime):
    return runtime.accounts.clear(OWNER, args.incident_id)


def _cmd_stop_role(args, runtime):
    return runtime.owner.stop_role(OWNER, args.employee_id, args.request_id)


def _cmd_resume_role(args, runtime):
    return runtime.owner.resume_role(OWNER, args.employee_id, args.request_id)


def _cmd_route(args, runtime):
    return runtime.owner.route(OWNER, args.employee_id, args.profile, args.request_id)


def _cmd_guidance(args, runtime):
    if args.automatic:
        if args.scope or args.function:
            raise FirmError("--scope and --function require --set")
        return runtime.owner.automatic_guidance(OWNER, args.employee_id, args.request_id)
    return runtime.owner.set_guidance(
        OWNER, args.employee_id, args.scope, args.function, args.request_id
    )


def _cmd_retry(args, runtime):
    return runtime.retry(
        OWNER, args.employee_id, args.episode, args.request_id, immediate=args.immediate
    )


def _cmd_export(args, runtime):
    return fleet.export(
        runtime.store.directory, runtime, destination=args.destination, homes=args.homes
    )


def _cmd_discard_vms(args, runtime):
    return fleet.discard_vms(runtime.store.directory, args.confirm, runtime, homes=args.homes)


def _cmd_delete(args, runtime):
    return fleet.delete(runtime.store.directory, args.confirm, runtime)


def _cmd_status(args, runtime):
    from .foreground import startup_error  # noqa: PLC0415 - keeps `firm` start-up fast

    result = runtime.status()
    error = startup_error(args.directory)
    if error is not None:
        result["startup_error"] = error
    if runtime.store.directory.config.is_file():
        state, error = fleet.sandbox_status(runtime.store.directory)
        result["sandbox_state"] = state
        if error is not None:
            result["sandbox_error"] = error
    return result


# Commands that need no firm database, or find and check it themselves.
_COMMANDS = {
    "list": _cmd_list,
    "start": _cmd_start,
    "login": _cmd_login,
    "save-credentials": _cmd_save_credentials,
    "check": _cmd_check,
    "init": _cmd_init,
    "analyze": _cmd_analyze,
}

# Commands on an existing firm, through a runtime over its checked database.
_RUNTIME_COMMANDS = {
    "network": _cmd_network,
    "requests": _cmd_requests,
    "send": _cmd_send,
    "reply": _cmd_reply,
    "done": _cmd_done,
    "stop": _cmd_stop,
    "configure": _cmd_configure,
    "github": _cmd_github,
    "accounts": _cmd_accounts,
    "quota": _cmd_quota,
    "hold": _cmd_hold,
    "clear-hold": _cmd_clear_hold,
    "stop-role": _cmd_stop_role,
    "resume-role": _cmd_resume_role,
    "route": _cmd_route,
    "guidance": _cmd_guidance,
    "retry": _cmd_retry,
    "export": _cmd_export,
    "discard-vms": _cmd_discard_vms,
    "delete": _cmd_delete,
    "status": _cmd_status,
}


def _run_command(args):
    command = _COMMANDS.get(args.command)
    if command is not None:
        return command(args)
    firm, _database = _existing_firm(args)
    runtime = Runtime(Store(firm))
    return _RUNTIME_COMMANDS[args.command](args, runtime)


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        result = _run_command(args)
    except (
        FirmError,
        OSError,
        ValueError,
        RuntimeError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as exc:
        parser.exit(2, f"firm: {exc}\n")
    if result is not _PRINTED:
        print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
