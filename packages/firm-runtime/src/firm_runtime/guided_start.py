"""Guided `firm start`: choose or create a firm, check it, and repair its accounts."""

import shlex
import sys
import tomllib
from importlib import resources
from pathlib import Path

from firm_sandbox.firm_paths import FirmDirectory, config_file
from firm_sandbox.host_paths import UnsafeDirectory, private_directory, read_text_file

from .errors import FirmError
from .fleet import NEEDS_ATTENTION, list_firms
from .levels import founder_execution
from .lifecycle import validate_config
from .onboarding import (
    choose_directory,
    create_firm_files,
    create_missing_files,
    default_data_directory,
    login_provider,
)
from .provider_contract import ProviderSetupError
from .provider_definitions import PROVIDER_DEFINITIONS
from .providers import validate_account_credentials
from .runtime import Runtime
from .setup_check import configured_account_profiles
from .store import OWNER, Store


def _ask(prompt: str, *, input_fn=None) -> str:
    input_fn = input if input_fn is None else input_fn
    try:
        return input_fn(prompt).strip()
    except EOFError:
        raise FirmError(
            "guided start needs an interactive terminal; use `firm start DIRECTORY` otherwise"
        ) from None


def _choose_provider(*, input_fn=None) -> str:
    print("Choose the model provider for this firm:\n  1) Codex\n  2) Claude Code"
          "\n  3) AGY (experimental subscription)", file=sys.stderr)
    while True:
        choice = _ask("Provider [1/2/3]: ", input_fn=input_fn).lower()
        if choice in {"1", "codex"}:
            return "codex"
        if choice in {"2", "claude", "claude code"}:
            return "claude"
        if choice in {"3", "agy"}:
            return "agy"
        print("Enter 1 for Codex, 2 for Claude Code or 3 for experimental AGY.", file=sys.stderr)


def _choose_task(*, input_fn=None) -> tuple[str, str]:
    print(
        "Choose what the founder should do first:\n  1) Build a weekly planner\n  2) My own task",
        file=sys.stderr,
    )
    while True:
        choice = _ask("First task [1/2]: ", input_fn=input_fn).lower()
        if choice in {"1", "starter", "weekly planner"}:
            try:
                mandate = (
                    resources.files("firm_runtime")
                    .joinpath("resources/starter_mandate.md")
                    .read_text(encoding="utf-8")
                )
            except (FileNotFoundError, ModuleNotFoundError, OSError) as exc:
                raise FirmError(
                    f"the packaged weekly planner starter is unavailable: {exc}"
                ) from None
            return "starter", mandate
        if choice in {"2", "custom", "my own task"}:
            task = _ask("Describe the task in one or two sentences: ", input_fn=input_fn)
            if task:
                return "custom", task
            print("Enter a short task, or choose the weekly planner.", file=sys.stderr)
        else:
            print("Enter 1 for the weekly planner or 2 for your own task.", file=sys.stderr)


def _provider_for_directory(directory: Path) -> str:
    try:
        config = validate_config(tomllib.loads(read_text_file(directory / "firm.toml")))
        # The founder's profile as initialization resolves it, including staffing's default.
        provider = config["profiles"][founder_execution(config)[0]]["provider"]
    except (OSError, ValueError, KeyError, TypeError, tomllib.TOMLDecodeError):
        raise FirmError(
            f"{directory} has incomplete or invalid firm.toml; run `firm check {directory}` "
            "and repair the reported files."
        ) from None
    return provider


def _show_check(report: dict) -> bool:
    for item in report["checks"]:
        print(f"{item['status']}: {item['check']} — {item['message']}", file=sys.stderr)
        if item.get("action"):
            print(f"  Next: {item['action']}", file=sys.stderr)
    return bool(report["ok"])


def _announce_first_run(provider: str, *, directory: Path | None = None) -> None:
    model = PROVIDER_DEFINITIONS[provider].onboarding.model
    allocation = "8 GiB of RAM and a 60 GiB maximum virtual disk"
    if directory is not None and config_file(directory).is_file():
        try:
            firm = tomllib.loads(read_text_file(config_file(directory)))["firm"]
            memory, disk = firm["memory_gib"], firm["disk_gib"]
            if type(memory) is int and type(disk) is int and memory > 0 and disk > 0:
                allocation = f"{memory} GiB of RAM and a {disk} GiB maximum virtual disk"
            else:
                allocation = "the allocations configured in sandbox.toml"
        except (OSError, ValueError, KeyError, TypeError, tomllib.TOMLDecodeError):
            allocation = "the allocations configured in sandbox.toml"
    extra = (
        " If your account or workspace does not offer it, change profiles.codex.model in "
        "firm.toml and apply it with `firm configure DIRECTORY --config DIRECTORY/firm.toml`."
        if provider == "codex"
        else " Experimental AGY uses subscription login; credit overages are disabled. "
        "Subscription quota is not reported. Workspace instructions can be read; "
        "implicit native tools are not fully isolated."
        if provider == "agy"
        else " Claude Code sign-in uses its one-year setup token, saved owner-only for this firm."
    )
    print(
        "This firm will create a local Linux VM: Firm will download its guest image, "
        f"allocate {allocation}, then run the selected "
        f"provider ({model}) under your provider account. Submitting the first task starts "
        "the VM; choosing a saved setup to resume starts that task." + extra,
        file=sys.stderr,
    )


def _confirm(question: str, *, default: bool) -> bool:
    while True:
        answer = _ask(f"{question} {'[Y/n]' if default else '[y/N]'}: ").lower()
        if not answer:
            return default
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("Answer y or n.", file=sys.stderr)


def _account_hold(runtime, account_id: str) -> dict | None:
    """The open hold on one account, as `firm accounts` reports it. There is at most one."""
    if runtime is None:
        return None
    return next(
        (
            incident
            for incident in runtime.accounts.status()["incidents"]
            if incident["scope"] == "account" and incident["dependency"] == account_id
        ),
        None,
    )


def _auth_hold(runtime, account_id: str) -> dict | None:
    hold = _account_hold(runtime, account_id)
    return hold if hold is not None and hold["kind"] == "auth" else None


def _explain_auth_hold(account_id: str, hold: dict) -> None:
    code = f" ({hold['code']})" if hold["code"] else ""
    print(f"Account {account_id} is paused{code}. {hold['guidance']}", file=sys.stderr)


def _repair_accounts(directory: Path, config: dict, runtime) -> None:
    """Sign in where a saved login is unusable or held, then offer to resume held accounts.

    Every account work can run on is covered, not only the founder's: those a profile
    routes work to, and those only the `llm` CLIs use. Signing
    in is asked for, not forced, when the hold's cause says it cannot help. Resuming is
    the owner's decision: nothing here proves remote access, the next work period does.
    """
    for account_id in configured_account_profiles(config):
        account = config["accounts"][account_id]
        provider = account["provider"]
        hold = _auth_hold(runtime, account_id)
        if hold is None:
            try:
                validate_account_credentials(provider, account["auth_file"])
                continue
            except ProviderSetupError:
                print(
                    f"Account {account_id} needs a {provider.title()} sign-in before the firm "
                    "can start.",
                    file=sys.stderr,
                )
            sign_in = True
        else:
            _explain_auth_hold(account_id, hold)
            sign_in = _confirm(
                f"Sign in to {account_id} now?"
                if hold["repair"] == "sign_in"
                else f"Sign in to {account_id} with a different account now?",
                default=hold["repair"] == "sign_in",
            )
        explained = (hold["incident_id"], hold["code"]) if hold is not None else None
        if sign_in:
            login_provider(
                provider,
                account_id,
                state_directory=directory / ".setup-login" / account_id,
                target_credentials_path=Path(account["auth_file"]).expanduser(),
                force_login=hold is not None,
            )
        # Sign-in can take minutes: act on the hold as it stands now, by its exact ID.
        hold = _auth_hold(runtime, account_id)
        if hold is None:
            continue
        resume_by_default = sign_in
        if (hold["incident_id"], hold["code"]) != explained:
            # A newer failure replaced the hold meanwhile, or gave it a cause it lacked:
            # show that cause before asking, and do not assume the sign-in above answered it.
            _explain_auth_hold(account_id, hold)
            resume_by_default = False
        if _confirm(f"Resume work on {account_id} now?", default=resume_by_default):
            runtime.accounts.clear(OWNER, hold["incident_id"])
            # Any hold left on the account, of any kind, means it is not running.
            hold = _account_hold(runtime, account_id)
            if hold is None:
                print(
                    f"Resumed {account_id}. Its next work period shows whether the provider "
                    "accepts the account; if the same failure returns, so does the pause.",
                    file=sys.stderr,
                )
                continue
        print(
            f"Account {account_id} stays paused. Resume it from the console, or run "
            f"`firm clear-hold {shlex.quote(str(directory))} {hold['incident_id']}`.",
            file=sys.stderr,
        )


def guided_setup(args) -> tuple[Path, bool, str]:
    """Create or resume one firm's setup until it checks clean.

    Returns the firm directory, whether it is already initialized, and the label of the
    task it will start with.
    """
    if not sys.stdin.isatty():
        raise FirmError(
            "guided start needs an interactive terminal; use `firm start DIRECTORY` otherwise"
        )
    data_root = Path(args.data_dir or default_data_directory()).expanduser().absolute()
    # Each firm in it is private; the folder itself need only be the owner's to change.
    try:
        private_directory(data_root, others_may_read=True)
    except (UnsafeDirectory, FileExistsError):
        raise FirmError(
            f"The firm data directory {data_root} must be a real directory owned by the "
            "current user that no one else can write to; fix it with "
            f"`chmod go-w {shlex.quote(str(data_root))}`."
        ) from None

    firms = list_firms(data_root)
    if firms:
        print(f"Firm data directory: {data_root}", file=sys.stderr)
        print("  1) Create a new firm", file=sys.stderr)
        for index, firm in enumerate(firms, start=2):
            print(f"  {index}) Resume {firm['directory']} ({firm['state']})", file=sys.stderr)
        while True:
            choice = _ask("Choose [1]: ") or "1"
            if choice == "1":
                selected = None
                break
            if choice.isdigit() and 2 <= int(choice) <= len(firms) + 1:
                selected = data_root / firms[int(choice) - 2]["directory"]
                break
            print("Choose one of the listed numbers.", file=sys.stderr)
    else:
        selected = None

    initialized = False
    runtime = None
    if selected is None:
        provider = _choose_provider()
        _announce_first_run(provider)
        task_kind, mandate = _choose_task()
        selected = choose_directory(data_root, mandate)
        create_firm_files(selected, provider, mandate)
        task_label = "weekly planner" if task_kind == "starter" else mandate.strip().splitlines()[0]
        print(f"Prepared {selected.name} in {selected}.", file=sys.stderr)
    else:
        selected_info = next(firm for firm in firms if firm["directory"] == selected.name)
        if selected_info["state"] == NEEDS_ATTENTION:
            reason = selected_info["needs_attention"]
            raise FirmError(
                f"{reason} No data was changed; inspect {selected} with `firm check` or "
                "export it with its original runtime."
            )
        initialized = selected_info["state"] == "initialized"
        if initialized:
            _provider_for_directory(selected)
            runtime = Runtime(Store(FirmDirectory(selected)))
            print(
                f"Resuming {selected.name}; Firm will check its provider accounts and local VM, "
                "then reconnect to its console.",
                file=sys.stderr,
            )
            task_label = "resume existing firm"
        else:
            if (selected / "firm.toml").is_file():
                provider = _provider_for_directory(selected)
            else:
                provider = _choose_provider()
            _announce_first_run(provider, directory=selected)
            if (selected / "mandate.md").is_file():
                mandate = read_text_file(selected / "mandate.md")
            else:
                _task_kind, mandate = _choose_task()
            create_missing_files(selected, provider, mandate)
            task_label = mandate.strip().splitlines()[0]
            print(f"Resuming setup for {selected.name}.", file=sys.stderr)

    config = validate_config(tomllib.loads(read_text_file(selected / "firm.toml")))

    from .setup_check import check_setup  # noqa: PLC0415 - tests patch setup_check.check_setup

    preflight = check_setup(selected, mcp_port=args.mcp_port, console_port=args.console_port)
    hard_failures = [
        item
        for item in preflight["checks"]
        if item["status"] == "failure" and not item["check"].startswith("credential:")
    ]
    if hard_failures:
        _show_check(preflight)
        raise FirmError(
            f"setup is saved at {selected}; fix the listed prerequisites and rerun `firm start`."
        )
    _repair_accounts(selected, config, runtime)

    report = check_setup(selected, mcp_port=args.mcp_port, console_port=args.console_port)
    if not _show_check(report):
        raise FirmError(
            f"setup is saved at {selected}; fix the listed items and rerun `firm start` to resume."
        )
    return selected, initialized, task_label
