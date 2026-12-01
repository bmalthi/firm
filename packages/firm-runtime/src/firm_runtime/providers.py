"""Construct execution adapters from durable session bindings."""

import json
from pathlib import Path

from .accounts import validate_accounts
from .errors import FirmError
from .prompt_records import record_inputs
from .provider_contract import ExecutionProvider, ProviderSetupError
from .provider_registry import provider_implementation
from .provider_support import activation_url
from .store import OWNER
from .summaries import summary_role_id
from .summary_runner import SandboxSummaryRunner


def provider_adapter(profile, account) -> ExecutionProvider:
    """Construct a provider adapter from already-validated local settings."""
    implementation = provider_implementation(profile["provider"])
    return implementation.constructor(
        model=profile["model"],
        effort=profile["effort"],
        auth_file=Path(account["auth_file"]).expanduser(),
    )


def validate_account_credentials(provider: str, auth_file: str | Path) -> None:
    """Check one account's local credentials, whether or not any profile names it.

    This is the same check each adapter's ``validate_credentials`` makes, without
    needing a model or effort, so ``[llm]``-only accounts are covered too. Failures
    raise ProviderSetupError; nothing here contacts the provider.
    """
    path = Path(auth_file).expanduser()
    if provider == "claude":
        from .claude_auth import validate_credentials  # noqa: PLC0415 - lazy provider selection

        validate_credentials(path)
    elif provider == "codex":
        from .codex_auth import validate_credentials  # noqa: PLC0415 - lazy provider selection

        validate_credentials(path)
    elif provider == "agy":
        from .credential_store import CredentialStore  # noqa: PLC0415 - lazy provider selection

        CredentialStore(provider, path).snapshot(margin=None)
    else:
        raise ProviderSetupError(
            category="config",
            code="credential_provider_invalid",
            message="account provider must be claude, codex or agy",
        )


class Providers:
    def __init__(self, runtime):
        self.runtime = runtime
        with runtime.store.read() as db:
            config = runtime.store.config(db)
            validate_accounts(config)
            if "accounts" not in config:
                raise FirmError("sandbox execution requires named accounts in firm configuration")

    def preflight(self):
        """Check local provider settings/credentials before reserving role execution.

        Remote access and model availability still come from structured provider
        responses. A local repair never implicitly clears a shared incident.
        """
        with self.runtime.store.read() as db:
            config = self.runtime.store.config(db)
        checked = set()
        result = []
        for name, profile in config["profiles"].items():
            for account_id in profile["accounts"]:
                account = config["accounts"][account_id]
                try:
                    adapter = provider_adapter(profile, account)
                    if account_id not in checked:
                        adapter.validate_credentials()
                        checked.add(account_id)
                except ProviderSetupError as exc:
                    scope = "account" if exc.category == "auth" else "profile"
                    dependency = account_id if scope == "account" else name
                    if exc.category in {"auth", "config"}:
                        self.runtime.accounts.pause(
                            OWNER, scope, dependency, exc.category, code=exc.code
                        )
                    result.append({"scope": scope, "dependency": dependency, "code": exc.code})
        # Accounts only [llm] uses have no profile, but guest CLI calls still draw on them.
        profiled = {
            account_id
            for profile in config["profiles"].values()
            for account_id in profile["accounts"]
        }
        for account_id, account in config["accounts"].items():
            if account_id in profiled:
                continue
            try:
                validate_account_credentials(account["provider"], account["auth_file"])
                checked.add(account_id)
            except ProviderSetupError as exc:
                if exc.category == "auth":
                    self.runtime.accounts.pause(
                        OWNER, "account", account_id, "auth", code=exc.code
                    )
                result.append({"scope": "account", "dependency": account_id, "code": exc.code})
        return {"checked_accounts": sorted(checked), "failures": result}

    def for_session(self, session_id) -> ExecutionProvider:
        with self.runtime.store.read() as db:
            binding = self.runtime.accounts.binding(db, session_id)
            if not binding:
                raise FirmError("execution has no durable provider/account binding")
            profile = json.loads(binding["settings_json"])
            current = (
                self.runtime.store.config(db).get("accounts", {}).get(binding["account_id"])
            )
            account = (
                current
                if current and current["provider"] == binding["provider"]
                else json.loads(binding["account_json"])
            )
        return provider_adapter(profile, account)

    def summary_runner(self, sandbox, *, mcp_url):
        """Return the foreground runner for no-authority summary and staffing turns."""
        summary_url = activation_url(mcp_url).replace("/activation/start", "/summary/start")

        def build(request):
            # SummaryLaunch carries the authenticated account reservation, while the
            # runner deliberately receives no role token, shares, or MCP URL.
            with self.runtime.store.read() as db:
                config = self.runtime.store.config(db)
                account = config.get("accounts", {}).get(request.account_id)
            if not account or account.get("provider") != request.provider:
                raise FirmError("summary account/provider binding changed")
            adapter = provider_adapter(
                {"provider": request.provider, "model": request.model, "effort": request.effort},
                account,
            )
            spec = adapter.build_summary_spec(
                request, sandbox.layout(summary_role_id(request.run_id, request.stateless_slot))
            )
            record_inputs(
                self.runtime.store.path.parent / "inputs",
                request.run_id,
                spec,
                kind="summaries" if request.kind == "summary" else request.kind,
                metadata={
                    "run_id": request.run_id,
                    "provider": request.provider,
                    "model": request.model,
                    "offered_role_tools": [],
                },
            )
            return spec

        def parse(request, logs, exit_code):
            if request is None:
                raise FirmError("summary request was not retained")
            # A later configuration edit cannot change how an already-started
            # provider's output and usage are interpreted.
            parser = provider_implementation(request.provider)
            output = parser.parse_summary(logs, exit_code)
            reading = parser.parse_subscription(logs)
            if reading is not None and request.account_id:
                self.runtime.accounts.record_subscription(
                    request.account_id,
                    list(reading.windows),
                    status=reading.status,
                    warning=reading.warning,
                )
            return output

        return SandboxSummaryRunner(
            sandbox,
            build,
            parse,
            start_url=summary_url,
            start_allowed=lambda: self.runtime.status()["state"] == "running",
        )
