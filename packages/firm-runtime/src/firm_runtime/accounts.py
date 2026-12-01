"""Account admission, retained-session bindings and scoped operational holds."""

import hashlib
import json
import math
import re
import shlex
from pathlib import Path
from uuid import uuid4

from .errors import FirmError
from .prompt_resources import render
from .provider_contract import MAX_RETRY_AFTER_SECONDS, auth_repair, incident_code
from .provider_definitions import (
    PROVIDER_DEFINITIONS,
    effective_model,
    resolve_model,
)
from .store import CONTROL_PRIORITY, OPERATIONS, ORDINARY_PRIORITY, OWNER, encoded
from .telemetry import CONTEXT_POLICY_KEYS

# Owner-private home for firm account credentials; an account without auth_file uses
# <CREDENTIALS_DIR>/<account>.json, written by `firm save-credentials`.
CREDENTIALS_DIR = Path("~/.config/firm-runtime/credentials")
ACCOUNT_NAME = re.compile(r"[A-Za-z0-9_-]+")

SUBSCRIPTION_READING_FRESH_SECONDS = 5 * 60

LLM_DEFAULTS = {
    "enabled": True,
    "max_concurrent": 2,
    "timeout_seconds": 1800,
    "agy": PROVIDER_DEFINITIONS["agy"].llm.as_dict(),
    "codex": PROVIDER_DEFINITIONS["codex"].llm.as_dict(),
    "claude": PROVIDER_DEFINITIONS["claude"].llm.as_dict(),
}


def llm_settings(value):
    """Validate and fill [llm] defaults without changing the supplied mapping."""
    if not isinstance(value, dict) or set(value) - set(LLM_DEFAULTS):
        raise FirmError("llm has unsupported settings")
    result = {}
    for key, default in LLM_DEFAULTS.items():
        setting = value.get(key, default)
        if key == "enabled":
            if type(setting) is not bool:
                raise FirmError("llm.enabled must be a boolean")
        elif key == "timeout_seconds":
            if type(setting) is not int or not 1 <= setting <= 86400:
                raise FirmError("llm.timeout_seconds must be an integer between 1 and 86400")
        elif isinstance(default, dict):
            if not isinstance(setting, dict) or set(setting) - set(default):
                raise FirmError(f"llm.{key} has unsupported settings")
            setting = {**default, **setting}
            if not isinstance(setting["model"], str) or not setting["model"].strip():
                raise FirmError(f"llm.{key}.model must be non-empty")
            if (
                not isinstance(setting["effort"], str)
                or setting["effort"] not in PROVIDER_DEFINITIONS[key].supported_efforts
            ):
                raise FirmError(f"unsupported llm effort for {key}")
        elif type(setting) is not int or setting <= 0:
            raise FirmError(f"llm.{key} must be a positive integer")
        result[key] = setting
    return result


SCHEMA = """
CREATE TABLE IF NOT EXISTS execution_bindings (
    session_id TEXT PRIMARY KEY,
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    profile TEXT NOT NULL,
    account_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    settings_json TEXT NOT NULL,
    account_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS execution_incidents (
    incident_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL CHECK(scope IN ('account','profile')),
    dependency TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('auth','config','quota','outage')),
    until_at REAL,
    created_at REAL NOT NULL,
    resolved_at REAL,
    resolved_by TEXT CHECK(resolved_by IN ('owner','expired','superseded')),
    -- The recognized provider or credential code that opened the hold, when one was reported.
    code TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_dependency_incident
    ON execution_incidents(scope,dependency) WHERE resolved_at IS NULL;
CREATE TABLE IF NOT EXISTS incident_roles (
    incident_id TEXT NOT NULL REFERENCES execution_incidents(incident_id),
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    manager_id TEXT NOT NULL,
    PRIMARY KEY(incident_id,employee_id,manager_id)
);
CREATE TABLE IF NOT EXISTS account_observations (
    account_id TEXT PRIMARY KEY,
    remaining_fraction REAL,
    observed_at REAL NOT NULL,
    valid_for REAL NOT NULL,
    source TEXT NOT NULL
);
-- Latest allowance windows copied from provider streams; admission uses only fresh windows.
CREATE TABLE IF NOT EXISTS subscription_readings (
    account_id TEXT PRIMARY KEY,
    windows_json TEXT NOT NULL,
    observed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS role_dependencies (
    employee_id TEXT PRIMARY KEY REFERENCES roles(employee_id),
    incident_id TEXT NOT NULL REFERENCES execution_incidents(incident_id)
);
"""


def incident_resolution(row, now):
    """Effective first resolution, including expiry not yet materialized by admission."""
    if row["resolved_at"] is not None:
        return {"resolved_at": row["resolved_at"], "resolved_by": row["resolved_by"]}
    if row["until_at"] is not None and row["until_at"] <= now:
        return {"resolved_at": row["until_at"], "resolved_by": "expired"}
    return {"resolved_at": None, "resolved_by": None}


def login_command(account_id, account):
    """The owner command that signs in again and saves to the account's configured file."""
    command = f"firm login {account_id} --provider {account['provider']}"
    auth_file = Path(account["auth_file"]).expanduser()
    if auth_file != credentials_path(account_id, account["provider"]):
        command += f" --auth-file {shlex.quote(str(auth_file))}"
    return command


def incident_recovery(row, accounts):
    """How the owner repairs an authentication hold; other kinds carry no sign-in advice.

    ``repair`` says whether signing in again can help, ``guidance`` is the sentence every
    owner surface shows, and ``login_command`` signs in to the held account.
    """
    if row["kind"] != "auth":
        return {"repair": None}
    repair = auth_repair(row["code"])
    recovery = {"repair": repair, "guidance": render("notices", f"auth_repair_{repair}")}
    account = accounts.get(row["dependency"]) if row["scope"] == "account" else None
    if account is not None:
        recovery["login_command"] = login_command(row["dependency"], account)
    return recovery


def _positive(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FirmError(f"{label} must be a positive finite number")
    if not math.isfinite(value) or value <= 0:
        raise FirmError(f"{label} must be a positive finite number")


def credentials_path(account, provider=None):
    if not isinstance(account, str) or ACCOUNT_NAME.fullmatch(account) is None:
        raise FirmError("account names must use letters, digits, '-' and '_'")
    if provider == "agy":
        from .agy_auth import TOKEN_PATH

        return CREDENTIALS_DIR.expanduser() / f"{account}-agy" / "home" / TOKEN_PATH
    return CREDENTIALS_DIR.expanduser() / f"{account}.json"


def validate_accounts(config):
    """Controlled execution need not configure external providers or accounts."""
    if "task" in config:
        raise FirmError("[task] has been replaced by [llm]")
    if "google_cloud" in config:
        raise FirmError("[google_cloud] has been removed; use Codex or AGY image generation")
    config["llm"] = llm_settings(config.get("llm", {}))
    summary = config.get("summary")
    if summary is not None:
        if not isinstance(summary, dict) or set(summary) - set(PROVIDER_DEFINITIONS):
            raise FirmError("summary must contain only codex, claude and agy settings")
        for provider, definition in PROVIDER_DEFINITIONS.items():
            defaults = definition.summary.as_dict()
            setting = summary.get(provider, defaults)
            if not isinstance(setting, dict) or set(setting) - set(defaults):
                raise FirmError(f"summary.{provider} has unsupported settings")
            if not isinstance(setting.get("model"), str) or not setting["model"].strip():
                raise FirmError(f"summary.{provider}.model must be non-empty")
            effort = setting.get("effort")
            if (
                not isinstance(effort, str)
                or effort not in PROVIDER_DEFINITIONS[provider].supported_efforts
            ):
                raise FirmError(f"unsupported summary effort for {provider}")
    if "accounts" not in config:
        return
    accounts, profiles = config["accounts"], config["profiles"]
    if not isinstance(accounts, dict) or not accounts:
        raise FirmError("accounts must be a nonempty mapping")
    for name, account in accounts.items():
        if not isinstance(name, str) or not name or not isinstance(account, dict):
            raise FirmError("each account needs a name and settings")
        if ACCOUNT_NAME.fullmatch(name) is None:
            raise FirmError("account names must use letters, digits, '-' and '_'")
        if set(account) - {
            "provider", "auth_file", "max_active", "min_fresh_fraction", "stop_admitting_at"
        }:
            raise FirmError(f"unknown account setting for {name}")
        provider = account.get("provider")
        if not isinstance(provider, str) or provider not in PROVIDER_DEFINITIONS:
            raise FirmError(f"invalid account provider for {name}")
        if "auth_file" not in account:
            account["auth_file"] = str(credentials_path(name, provider))
        auth = account["auth_file"]
        try:
            auth_path = Path(auth).expanduser() if isinstance(auth, str) else None
        except RuntimeError as exc:
            raise FirmError(f"account {name} requires an absolute auth_file") from exc
        if auth_path is None or not auth_path.is_absolute():
            raise FirmError(f"account {name} requires an absolute auth_file")
        if type(account.get("max_active")) is not int or account["max_active"] <= 0:
            raise FirmError(f"account {name} requires positive integer max_active")
        threshold = account.get("min_fresh_fraction", 0.1)
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, (int, float))
            or not math.isfinite(threshold)
            or not 0 <= threshold <= 1
        ):
            raise FirmError("min_fresh_fraction must be between zero and one")
        stop_at = account.get("stop_admitting_at")
        if stop_at is not None and (
            isinstance(stop_at, bool)
            or not isinstance(stop_at, (int, float))
            or not math.isfinite(stop_at)
            or not 0 <= stop_at <= 1
        ):
            raise FirmError("stop_admitting_at must be between zero and one")
    for name, profile in profiles.items():
        if not isinstance(profile, dict):
            raise FirmError(f"invalid execution profile {name}")
        if set(profile) - {
            "provider",
            "model",
            "effort",
            "accounts",
            "alternates",
            *CONTEXT_POLICY_KEYS,
        }:
            raise FirmError(f"unsupported execution setting in {name}")
        provider = profile.get("provider")
        if not isinstance(provider, str) or provider not in PROVIDER_DEFINITIONS:
            raise FirmError(f"invalid profile provider for {name}")
        if not isinstance(profile.get("model"), str) or not profile["model"].strip():
            raise FirmError(f"profile {name} requires a model")
        effort = profile.get("effort")
        if (
            not isinstance(effort, str)
            or effort not in PROVIDER_DEFINITIONS[provider].supported_efforts
        ):
            raise FirmError(f"unsupported effort for {name}")
        names = profile.get("accounts")
        if not isinstance(names, list) or not names or any(not isinstance(n, str) for n in names):
            raise FirmError(f"profile {name} requires named accounts")
        if len(set(names)) != len(names) or any(
            n not in accounts or accounts[n]["provider"] != provider for n in names
        ):
            raise FirmError(f"profile {name} references invalid accounts")
        alternates = profile.get("alternates", [])
        if (
            not isinstance(alternates, list)
            or any(not isinstance(n, str) for n in alternates)
            or len(set(alternates)) != len(alternates)
            or any(n not in profiles or n == name for n in alternates)
        ):
            raise FirmError(f"invalid alternate profiles for {name}")


class Accounts:
    def __init__(self, runtime):
        self.runtime, self.store = runtime, runtime.store

    def config(self, db):
        return json.loads(self.store.firm(db)["config_json"])

    def enabled(self, db):
        return "accounts" in self.config(db)

    def binding(self, db, session_id):
        row = db.execute(
            "SELECT * FROM execution_bindings WHERE session_id=?", (session_id,)
        ).fetchone()
        return dict(row) if row else None

    def active_incident(self, db, scope, dependency):
        """The dependency's open hold, resolving one that has already expired."""
        return self._incident(db, scope, dependency)

    def refresh_quota_threshold(self, db, account_id, account):
        """Store a freshly crossed subscription threshold as its timed account hold."""
        return self._refresh_quota_threshold(db, account_id, account)

    def account_usage(self, db, account_id):
        """Configured slots the account's live roles and guest LLM CLI runs now take."""
        return self._usage(db, account_id)

    def is_low_quota(self, db, account_id, account) -> bool:
        """Whether a current reading puts the account below its fresh-work threshold."""
        return self._low_quota(db, account_id, account)

    def _incident(self, db, scope, dependency, *, write=True, now=None):
        """The dependency's open hold; with ``write`` an expired one is also resolved."""
        row = db.execute(
            "SELECT * FROM execution_incidents WHERE scope=? AND dependency=? "
            "AND resolved_at IS NULL",
            (scope, dependency),
        ).fetchone()
        now = self.store.clock() if now is None else now
        if row and row["until_at"] is not None and row["until_at"] <= now:
            if not write:
                return None
            db.execute(
                "UPDATE execution_incidents SET resolved_at=?,resolved_by='expired' "
                "WHERE incident_id=?",
                (row["until_at"], row["incident_id"]),
            )
            db.execute("DELETE FROM role_dependencies WHERE incident_id=?", (row["incident_id"],))
            return None
        return dict(row) if row else None

    def _notify_block(self, db, role, incident):
        created = db.execute(
            "INSERT OR IGNORE INTO incident_roles VALUES(?,?,?)",
            (
                incident["incident_id"],
                role["employee_id"],
                role["manager_id"],
            ),
        ).rowcount
        if created:
            timed = incident["until_at"] is not None
            instruction = render(
                "notices",
                "shared_capacity_wait_instruction_timed"
                if timed
                else "shared_capacity_wait_instruction_owner",
            )
            self.runtime.messaging.notice(
                db,
                [role["manager_id"]],
                render(
                    "notices",
                    "shared_capacity_wait_body",
                    address=role["address"],
                    instruction=instruction,
                ),
                subject=render("notices", "shared_capacity_wait_subject"),
                # A shared incident may require owner repair, but this manager copy is
                # informational and must not inherit control priority from Operations.
                priority=ORDINARY_PRIORITY,
                regarding={"kind": "incident", "id": incident["incident_id"]},
            )

    def _pin_role(self, db, role, incident_id):
        db.execute(
            "INSERT INTO role_dependencies VALUES(?,?) ON CONFLICT(employee_id) "
            "DO UPDATE SET incident_id=excluded.incident_id",
            (role["employee_id"], incident_id),
        )
        incident = dict(
            db.execute(
                "SELECT * FROM execution_incidents WHERE incident_id=?", (incident_id,)
            ).fetchone()
        )
        self._notify_block(db, role, incident)

    def _usage(self, db, account_id, *, now=None):
        """Live roles plus guest LLM CLIs, borrowing one slot per same-account caller.

        After caller exit every unresolved CLI run holds a slot. A cross-account
        CLI call never borrows the caller's slot on another account. Summary and
        staffing retain their deliberate exemption from configured slots.
        """
        roles = db.execute(
            "SELECT COUNT(*) FROM activations a JOIN execution_bindings b USING(session_id) "
            "WHERE b.account_id=? AND a.state IN ('admitted','running')",
            (account_id,),
        ).fetchone()[0]
        now = self.store.clock() if now is None else now
        llm_runs = db.execute(
            "SELECT COALESCE(SUM(n-borrowed),0) FROM ("
            "SELECT COUNT(*) AS n, CASE WHEN a.state IN ('admitted','running') "
            "AND b.account_id=t.account_id "
            "AND COUNT(CASE WHEN t.reason IS NULL THEN 1 END)>0 "
            "THEN 1 ELSE 0 END AS borrowed FROM summary_runs t "
            "JOIN activations a ON a.activation_id=t.caller_activation_id "
            "LEFT JOIN execution_bindings b ON b.session_id=a.session_id "
            "WHERE t.kind='llm' AND t.state='running' AND t.account_id=? "
            "AND (t.deadline IS NULL OR t.deadline>?) "
            "AND (t.lease_until IS NULL OR t.lease_until>?) "
            "GROUP BY t.caller_activation_id)",
            (account_id, now, now),
        ).fetchone()[0]
        return roles + llm_runs

    def _conversations(self, db, account_id):
        """Roles whose current conversation is bound to the account, running or waiting."""
        return db.execute(
            "SELECT COUNT(*) FROM roles r JOIN execution_bindings b USING(session_id) "
            "WHERE b.account_id=? AND r.employment!='retired'",
            (account_id,),
        ).fetchone()[0]

    def _isolated(self, db, account_id):
        """Isolated summary and staffing runs on the account, outside its slots."""
        return db.execute(
            "SELECT COUNT(*) FROM summary_runs WHERE account_id=? AND state='running' "
            "AND kind!='llm'",
            (account_id,),
        ).fetchone()[0]

    def reserve_summary(
        self, db, run_id: str, *, caller_session_id: str | None = None
    ) -> dict | None:
        """Bind an isolated summary turn to the caller's account.

        The run takes no configured slot, so a full account does not hold back a
        role's correspondence context; SummaryService bounds isolated runs on its
        own.  Account holds still apply.  A firm
        without named provider accounts uses an injected provider-free test
        runner and needs no account binding.
        """
        if not isinstance(run_id, str) or not run_id:
            raise FirmError("summary run_id must be a non-empty string")
        if self.store.firm(db)["state"] in {"draining", "stopping"}:
            return None
        config = self.config(db)
        if "accounts" not in config:
            return {}
        if self.store.firm(db)["state"] != "running":
            return None
        binding = self.binding(db, caller_session_id) if caller_session_id else None
        if binding is None:
            return None
        profile_name = binding["profile"]
        profile = config["profiles"].get(profile_name)
        if profile is None or profile.get("provider") != binding["provider"]:
            return None
        provider = binding["provider"]
        account_ids = [binding["account_id"]]
        setting = config.get("summary", {}).get(
            provider, PROVIDER_DEFINITIONS[provider].summary.as_dict()
        )
        candidates = []
        for account_id in account_ids:
            account = config["accounts"].get(account_id)
            if account is None or account.get("provider") != provider:
                continue
            if not self._eligible(db, profile_name, account_id, account, capacity=False):
                continue
            candidates.append((self._isolated(db, account_id), account_id))
        if not candidates:
            return None
        _, account_id = min(candidates)
        return {
            "account_id": account_id,
            "profile": profile_name,
            "provider": provider,
            "model": resolve_model(provider, setting["model"]),
            "effort": setting["effort"],
        }

    def reserve_staffing(self, db, run_id: str) -> dict | None:
        """Select a fresh staffing route; the caller records its reservation in this transaction.

        Like a summary, the assessment takes no configured slot, so hiring is not
        held up by a full roster.
        """
        if not isinstance(run_id, str) or not run_id:
            raise FirmError("staffing run_id must be a non-empty string")
        if self.store.firm(db)["state"] in {"draining", "stopping"}:
            return None
        config = self.config(db)
        staffing = config.get("staffing")
        if not staffing:
            return None
        if "accounts" not in config:
            return {}
        if self.store.firm(db)["state"] != "running":
            return None
        selected = self._select_fresh(db, config, staffing["profile"], capacity=False)
        if selected is None:
            return None
        settings = json.loads(selected["settings_json"])
        return {
            "account_id": selected["account_id"],
            "profile": selected["profile"],
            "provider": selected["provider"],
            "model": settings["model"],
            "effort": settings["effort"],
        }

    def _eligible(
        self, db, profile_name, account_id, account, *, capacity=True, write=True, now=None
    ):
        # Both holds are looked up so admission resolves expiry on each, as before.
        account_held = self._account_held(db, account_id, account, write=write, now=now)
        profile_held = (
            self._incident(db, "profile", profile_name, write=write, now=now) is not None
        )
        if account_held or profile_held:
            return False
        return not (
            capacity and self._usage(db, account_id, now=now) >= account["max_active"]
        )

    def _account_held(self, db, account_id, account, *, write=True, now=None):
        """Whether the account has an open hold, counting a freshly crossed threshold.

        With ``write`` the crossed threshold is first stored as its timed hold; without
        it nothing is stored and the hold admission would open counts as open.
        """
        if write:
            self._refresh_quota_threshold(db, account_id, account, now=now)
        elif self._crossed_threshold_reset(db, account_id, account, now=now) is not None:
            return True
        return self._incident(db, "account", account_id, write=write, now=now) is not None

    def _refresh_quota_threshold(self, db, account_id, account, *, now=None):
        """Materialize a fresh crossed subscription threshold as a timed account hold."""
        if account.get("stop_admitting_at") is None:
            return None
        current = self._incident(db, "account", account_id, now=now)
        if current and (current["kind"] != "quota" or current["until_at"] is None):
            # Unknown provider refusals and non-quota holds require owner intervention.
            return current
        reset = self._crossed_threshold_reset(db, account_id, account, now=now)
        if reset is None:
            return current
        return self.hold(db, "account", account_id, "quota", reset)

    def _crossed_threshold_reset(self, db, account_id, account, *, now=None):
        """The latest reset among fresh subscription windows past ``stop_admitting_at``."""
        threshold = account.get("stop_admitting_at")
        if threshold is None:
            return None
        row = db.execute(
            "SELECT windows_json,observed_at FROM subscription_readings WHERE account_id=?",
            (account_id,),
        ).fetchone()
        now = self.store.clock() if now is None else now
        if row is None or row["observed_at"] + SUBSCRIPTION_READING_FRESH_SECONDS <= now:
            return None
        try:
            windows = json.loads(row["windows_json"])
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(windows, list):
            return None
        crossed = []
        for window in windows:
            if not isinstance(window, dict):
                continue
            used, reset = window.get("used_percent"), window.get("resets_at")
            if type(used) not in (int, float) or type(reset) not in (int, float):
                continue
            try:
                used, reset = float(used), float(reset)
            except OverflowError:
                continue
            if (
                math.isfinite(used)
                and used / 100 >= threshold
                and math.isfinite(reset)
                and reset > now
            ):
                # A forged far-future reset still holds the account no longer than
                # a provider's own retry-after may.
                crossed.append(min(reset, now + MAX_RETRY_AFTER_SECONDS))
        return max(crossed) if crossed else None

    def _low_quota(self, db, account_id, account, *, now=None) -> bool:
        """A recent reading below the account's threshold. Fresh work takes such an
        account only when it has nowhere else to go, so a sole option runs to empty."""
        reading = db.execute(
            "SELECT * FROM account_observations WHERE account_id=?", (account_id,)
        ).fetchone()
        now = self.store.clock() if now is None else now
        return bool(
            reading
            and reading["remaining_fraction"] is not None
            and reading["observed_at"] + reading["valid_for"] > now
            and reading["remaining_fraction"] < account.get("min_fresh_fraction", 0.1)
        )

    def select(self, db, role):
        return self._route(db, role, write=True)

    def is_role_blocked(self, db, role) -> bool:
        """Whether admission would find no route for the role now, without changing state.

        This answers what ``select`` would, by the same path, but stores nothing: no
        selection, hold, expiry, pin or notice. It works inside a read snapshot. A firm
        without named accounts never blocks a role on them.
        """
        return self.enabled(db) and self._route(db, role, write=False) is None

    def _route(self, db, role, *, write):
        """The route admission would use, or None. Only ``write`` records holds and notices."""
        config = self.config(db)
        accounts, profiles = config["accounts"], config["profiles"]
        dependency = db.execute(
            "SELECT i.* FROM role_dependencies d JOIN execution_incidents i "
            "USING(incident_id) WHERE d.employee_id=? AND i.resolved_at IS NULL",
            (role["employee_id"],),
        ).fetchone()
        if dependency:
            incident = self._incident(
                db, dependency["scope"], dependency["dependency"], write=write
            )
            if incident and incident["incident_id"] == dependency["incident_id"]:
                if write:
                    self._notify_block(db, role, incident)
                return None
        retained = self.binding(db, role["session_id"]) if role["session_id"] else None
        if retained:
            account = accounts.get(retained["account_id"])
            if not account or account["provider"] != retained["provider"]:
                if write:
                    incident_id = self.hold(db, "account", retained["account_id"], "config")
                    self._pin_role(db, role, incident_id)
                return None
            # A retained conversation keeps its account whatever that account's slot
            # limit now says; only holds stop it. Limits steer fresh conversations.
            if self._eligible(
                db,
                retained["profile"],
                retained["account_id"],
                account,
                capacity=False,
                write=write,
            ):
                return retained
            if write:
                for scope, key in (
                    ("profile", retained["profile"]),
                    ("account", retained["account_id"]),
                ):
                    incident = self._incident(db, scope, key)
                    if incident:
                        self._notify_block(db, role, incident)
            return None
        primary = role["execution_profile"]
        if primary not in profiles:
            if write:
                incident_id = self.hold(db, "profile", primary, "config")
                self._pin_role(db, role, incident_id)
            return None
        selected = self._select_fresh(db, config, primary, effort=role["effort"], write=write)
        if selected is not None or not write:
            return selected
        for name in [primary, *profiles[primary].get("alternates", [])]:
            for scope, key in [
                ("profile", name),
                *(("account", a) for a in profiles[name]["accounts"]),
            ]:
                incident = self._incident(db, scope, key)
                if incident:
                    self._notify_block(db, role, incident)
        return None

    def _select_fresh(self, db, config, primary, *, effort=None, capacity=True, write=True):
        """Send a fresh conversation where there is most room.

        Only explicitly configured routes participate. An account whose recent quota
        reading is below its threshold ranks after every other candidate, so it is
        chosen only when nothing else can take the work. Candidates then rank by their
        provider's load across its accounts that are not held, then the account's
        own load, then route order, so the primary wins ties. Load is the conversations
        bound to the account, running or waiting, plus isolated runs, against configured
        slots: retained conversations run whatever the limit, so an account the owner
        lowered keeps drawing no new work until its own conversations end. It is read
        inside the reserving transaction so concurrent admissions see each other.
        Eligibility still needs a free slot now.
        `capacity=False` selects for an isolated run, which takes no slot.
        `write=False` stores nothing and treats a crossed threshold as its hold.
        Both passes read one clock value, so a hold that expires between them cannot
        make an account eligible whose provider the load pass gave no slots.
        """
        accounts, profiles = config["accounts"], config["profiles"]
        now = self.store.clock()
        held = {
            account_id
            for account_id, account in accounts.items()
            if self._account_held(db, account_id, account, write=write, now=now)
        }
        load = {
            account_id: self._conversations(db, account_id) + self._isolated(db, account_id)
            for account_id in accounts
        }
        provider_load, provider_slots = {}, {}
        for account_id, account in accounts.items():
            if account_id in held:
                continue  # a held account offers its provider no room
            provider = account["provider"]
            provider_load[provider] = provider_load.get(provider, 0) + load[account_id]
            provider_slots[provider] = provider_slots.get(provider, 0) + account["max_active"]
        candidates = []
        for index, name in enumerate([primary, *profiles[primary].get("alternates", [])]):
            profile = profiles[name]
            for account_id in profile["accounts"]:
                account = accounts[account_id]
                if self._eligible(
                    db, name, account_id, account, capacity=capacity, write=write, now=now
                ):
                    provider = profile["provider"]
                    candidates.append(
                        (
                            self._low_quota(db, account_id, account, now=now),
                            provider_load[provider] / provider_slots[provider],
                            load[account_id] / account["max_active"],
                            index,
                            account_id,
                            name,
                        )
                    )
        if not candidates:
            return None
        *_, account_id, name = min(candidates)
        profile = profiles[name]
        return {
            "profile": name,
            "account_id": account_id,
            "provider": profile["provider"],
            "settings_json": encoded({
                **profile,
                "model": resolve_model(profile["provider"], profile["model"]),
                "effort": effort or profile["effort"],
            }),
            "account_json": encoded(accounts[account_id]),
        }

    def bind(self, db, role, session_id, selected):
        if self.binding(db, session_id):
            return
        db.execute(
            "INSERT INTO execution_bindings("
            "session_id,employee_id,profile,account_id,provider,settings_json,account_json,"
            "created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                session_id,
                role["employee_id"],
                selected["profile"],
                selected["account_id"],
                selected["provider"],
                selected["settings_json"],
                selected["account_json"],
                self.store.clock(),
            ),
        )

    def hold(self, db, scope, dependency, kind, until=None, *, code=None):
        code = incident_code(code)
        if scope not in {"account", "profile"} or kind not in {"auth", "config", "quota", "outage"}:
            raise FirmError("invalid shared hold")
        if kind == "auth" and scope != "account":
            raise FirmError("auth holds must be scoped to an account")
        if kind in {"auth", "config"} and until is not None:
            raise FirmError(f"{kind} holds require explicit clearance")
        if until is not None:
            _positive(until, "hold time")
        old = self._incident(db, scope, dependency)
        if old and old["kind"] == kind:
            if old["until_at"] is None or until is None:
                until = None
            else:
                until = max(old["until_at"], until)
            # The first reported cause stays; a later one only fills a missing cause.
            db.execute(
                "UPDATE execution_incidents SET until_at=?,code=COALESCE(code,?) "
                "WHERE incident_id=?",
                (until, code, old["incident_id"]),
            )
            return old["incident_id"]
        if old and old["until_at"] is None and until is not None:
            # A timed pause ends by itself; it never replaces a hold that waits for the owner.
            return old["incident_id"]
        if old and old["until_at"] is not None and until is not None:
            # Of two timed pauses the later end stands: a short one cannot cut a long one.
            until = max(old["until_at"], until)
        if old:
            db.execute(
                "UPDATE execution_incidents SET resolved_at=?,resolved_by='superseded' "
                "WHERE incident_id=?",
                (self.store.clock(), old["incident_id"]),
            )
            db.execute("DELETE FROM role_dependencies WHERE incident_id=?", (old["incident_id"],))
        incident_id = str(uuid4())
        db.execute(
            "INSERT INTO execution_incidents"
            "(incident_id,scope,dependency,kind,until_at,created_at,code) "
            "VALUES(?,?,?,?,?,?,?)",
            (incident_id, scope, dependency, kind, until, self.store.clock(), code),
        )
        recovery = incident_recovery(
            {"kind": kind, "code": code, "scope": scope, "dependency": dependency},
            self.config(db).get("accounts", {}),
        )
        repair = recovery.get("guidance") or render("notices", "provider_repair_default")
        if "login_command" in recovery:
            repair += " " + render(
                "notices", "auth_repair_command", command=recovery["login_command"]
            )
        self.runtime.messaging.notice(
            db,
            [OWNER],
            render(
                "notices",
                "shared_dependency_paused_body_timed"
                if until
                else "shared_dependency_paused_body_owner",
                scope=scope,
                dependency=dependency,
                kind=kind,
                incident_id=incident_id,
                until=until,
                repair=repair,
                code=code or "not reported",
            ),
            subject=render("notices", "shared_dependency_paused_subject"),
            priority=0 if until else CONTROL_PRIORITY,
            regarding={"kind": "incident", "id": incident_id},
        )
        return incident_id

    def record_failure(self, db, session_id, category, until=None, *, code=None):
        binding = self.binding(db, session_id)
        if not binding or category not in {"auth", "config", "quota"}:
            return None
        if code == "model_quota_reached":
            # The profile stands for the refused model only when the session really ran
            # that model. A role's effort override can select another one, and then no
            # shared dependency names what was refused.
            settings = json.loads(binding["settings_json"])
            profile = self.config(db).get("profiles", {}).get(binding["profile"])
            ran = effective_model(
                binding["provider"], settings.get("model"), settings.get("effort")
            )
            if not profile or ran != effective_model(
                profile.get("provider"), profile.get("model"), profile.get("effort")
            ):
                return None
        # A model's own allowance belongs to the profile that names the model, as its
        # configuration does: the account's other models still run.
        scope = (
            "profile" if category == "config" or code == "model_quota_reached" else "account"
        )
        key = binding["profile"] if scope == "profile" else binding["account_id"]
        incident_id = self.hold(
            db, scope, key, category, until if category == "quota" else None, code=code
        )
        role = self.store.role(db, binding["employee_id"])
        if category in {"auth", "config"}:
            self._pin_role(db, role, incident_id)
        else:
            incident = dict(
                db.execute(
                    "SELECT * FROM execution_incidents WHERE incident_id=?", (incident_id,)
                ).fetchone()
            )
            self._notify_block(db, role, incident)
        return incident_id

    def report_llm_setup(self, db, provider, model, code):
        """Tell the owner once that a guest LLM CLI on a provider cannot be set up.

        A CLI call takes its model and default effort from ``[llm]``, not from an
        account or profile, so a failure of those settings holds nothing shared:
        roles keep working and only calls to that CLI are refused. ``code`` is
        Firm's own setup code or an already recognized provider code. The notice
        repeats only when the model or the code changes.
        """
        payload = {"provider": provider, "model": model, "code": code}
        request_id = "llm-setup-rejected:" + hashlib.sha256(
            encoded(payload).encode("utf-8")
        ).hexdigest()

        def notify():
            return self.runtime.messaging.notice(
                db,
                [OWNER],
                render(
                    "notices",
                    "llm_setup_rejected_body",
                    provider=provider,
                    model=model,
                    code=code or "not reported",
                ),
                subject=render("notices", "llm_setup_rejected_subject", provider=provider),
                priority=ORDINARY_PRIORITY,
            )

        self.store.request(db, OPERATIONS, request_id, "llm_setup_rejected", payload, notify)

    def observe(self, actor_id, account_id, remaining_fraction, *, observed_at, valid_for, source):
        if actor_id != OWNER:
            raise FirmError("only the owner may supply quota observations")
        _positive(valid_for, "observation lifetime")
        _positive(observed_at, "observation time")
        if observed_at > self.store.clock() + 5:
            raise FirmError("quota observation is in the future")
        if remaining_fraction is not None and (
            isinstance(remaining_fraction, bool)
            or not isinstance(remaining_fraction, (int, float))
            or not math.isfinite(remaining_fraction)
            or not 0 <= remaining_fraction <= 1
        ):
            raise FirmError("remaining fraction must be between zero and one, or unknown")
        if not isinstance(source, str) or not source.strip() or len(source) > 200:
            raise FirmError("quota observation needs a bounded source description")
        with self.store.transaction() as db:
            if account_id not in self.config(db).get("accounts", {}):
                raise FirmError("unknown account")
            db.execute(
                "INSERT INTO account_observations VALUES(?,?,?,?,?) ON CONFLICT(account_id) "
                "DO UPDATE SET remaining_fraction=excluded.remaining_fraction,"
                "observed_at=excluded.observed_at,"
                "valid_for=excluded.valid_for,source=excluded.source "
                "WHERE excluded.observed_at>=account_observations.observed_at",
                (account_id, remaining_fraction, observed_at, valid_for, source),
            )
        return {"status": "recorded", "account_id": account_id}

    def record_subscription(self, account_id, windows, *, status=None, warning=None):
        """Keep the newest streamed allowance and notify once per warning window."""
        with self.store.transaction() as db:
            config = self.config(db)
            account = config.get("accounts", {}).get(account_id)
            if account is None:
                return
            now = self.store.clock()
            if isinstance(windows, list):
                db.execute(
                    "INSERT INTO subscription_readings VALUES(?,?,?) ON CONFLICT(account_id) "
                    "DO UPDATE SET windows_json=excluded.windows_json,"
                    "observed_at=excluded.observed_at",
                    (account_id, encoded(windows), now),
                )
                self._refresh_quota_threshold(db, account_id, account)
            if not isinstance(warning, dict):
                return
            name, resets_at = warning.get("window"), warning.get("resets_at")
            warning_status = warning.get("status")
            if type(resets_at) not in (int, float):
                return
            try:
                resets_at = float(resets_at)
            except OverflowError:
                return
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[a-z0-9_]{1,40}", name)
                or status not in ("allowed", "allowed_warning")
                or warning_status != "allowed_warning"
                or not math.isfinite(resets_at)
                or resets_at <= now
            ):
                return
            payload = {
                "account_id": account_id,
                "window": name,
                "resets_at": float(resets_at),
            }
            request_id = "subscription-limit-warning:" + hashlib.sha256(
                encoded(payload).encode("utf-8")
            ).hexdigest()

            def notify():
                return self.runtime.messaging.notice(
                    db,
                    [OWNER],
                    render(
                        "notices",
                        "subscription_limit_warning_body",
                        account_id=account_id,
                        window=name,
                        status=warning_status,
                        resets_at=resets_at,
                    ),
                    subject=render(
                        "notices", "subscription_limit_warning_subject", account_id=account_id
                    ),
                    priority=CONTROL_PRIORITY,
                )

            self.store.request(
                db,
                OPERATIONS,
                request_id,
                "subscription_limit_warning",
                payload,
                notify,
            )

    def subscription_reading(self, db, account_id):
        row = db.execute(
            "SELECT * FROM subscription_readings WHERE account_id=?", (account_id,)
        ).fetchone()
        if row is None:
            return None
        return {"observed_at": row["observed_at"], "windows": json.loads(row["windows_json"])}

    def pause(self, actor_id, scope, dependency, kind, until=None, *, code=None):
        if actor_id != OWNER:
            raise FirmError("only the owner may pause shared execution dependencies")
        with self.store.transaction() as db:
            config = self.config(db)
            key = {"account": "accounts", "profile": "profiles"}.get(scope)
            if key is None or dependency not in config.get(key, {}):
                raise FirmError("unknown execution dependency")
            incident_id = self.hold(db, scope, dependency, kind, until, code=code)
        return {"status": "paused", "incident_id": incident_id}

    def clear(self, actor_id, incident_id):
        if actor_id != OWNER:
            raise FirmError("only the owner may clear shared execution holds")
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT * FROM execution_incidents WHERE incident_id=?", (incident_id,)
            ).fetchone()
            if not row:
                raise FirmError("unknown incident")
            if row["resolved_at"] is None:
                now = self.store.clock()
                resolution = incident_resolution(row, now)
                db.execute(
                    "UPDATE execution_incidents SET resolved_at=?,resolved_by=? "
                    "WHERE incident_id=? AND resolved_at IS NULL",
                    (
                        resolution["resolved_at"] if resolution["resolved_at"] is not None else now,
                        resolution["resolved_by"] or "owner",
                        incident_id,
                    ),
                )
                db.execute("DELETE FROM role_dependencies WHERE incident_id=?", (incident_id,))
        return {"status": "cleared", "incident_id": incident_id}

    def status(self):
        with self.store.read() as db:
            config = self.config(db)
            accounts = []
            for name, account in config.get("accounts", {}).items():
                observation = db.execute(
                    "SELECT * FROM account_observations WHERE account_id=?", (name,)
                ).fetchone()
                current = (
                    observation
                    and observation["observed_at"] + observation["valid_for"] > self.store.clock()
                )
                accounts.append(
                    {
                        "account_id": name,
                        "provider": account["provider"],
                        "active": self._usage(db, name),
                        "max_active": account["max_active"],
                        "isolated": self._isolated(db, name),
                        "remaining_fraction": observation["remaining_fraction"]
                        if current
                        else None,
                        "headroom": "known"
                        if current and observation["remaining_fraction"] is not None
                        else "unknown",
                    }
                )
            incidents = [
                {**dict(r), **incident_recovery(r, config.get("accounts", {}))}
                for r in db.execute(
                    "SELECT * FROM execution_incidents WHERE resolved_at IS NULL "
                    "AND (until_at IS NULL OR until_at>?) ORDER BY created_at",
                    (self.store.clock(),),
                )
            ]
        from .claude_auth import setup_token_warning

        warnings = [
            warning
            for name, account in config.get("accounts", {}).items()
            if (warning := setup_token_warning(name, account)) is not None
        ]
        return {"accounts": accounts, "incidents": incidents, "warnings": warnings}
