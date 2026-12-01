"""Role guidance catalog, effective selections and guarded chooser state."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import cache
from importlib.resources import files

from . import analysis_history
from .errors import FirmError
from .prompt_resources import prompt, render
from .store import OWNER
from .store import encoded as encode_json

ORG_CHART_SCOPES = ("firm-leader", "team-leader")
_ID = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
_UNSET = object()

# Shared with levels: both decisions retry and bound their reasons the same way.
MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 60.0
MAX_CHOICE_REASON_CHARS = 1000
TRUNCATION_MARKER = " [truncated]"


def clip_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(TRUNCATION_MARKER))] + TRUNCATION_MARKER

SCHEMA = """
CREATE TABLE IF NOT EXISTS role_guidance (
    employee_id TEXT PRIMARY KEY REFERENCES roles(employee_id),
    state TEXT NOT NULL CHECK(state IN ('pending','chosen','defaulted','owner')),
    revision INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at REAL,
    reason TEXT
);
"""


def record(db, employee_id: str) -> dict | None:
    row = db.execute(
        "SELECT * FROM role_guidance WHERE employee_id=?", (employee_id,)
    ).fetchone()
    return dict(row) if row else None


def catalog() -> list[dict]:
    """The validated, ordered catalog; each call returns its own copy to change freely."""
    return [dict(entry) for entry in _load_catalog()]


@cache
def _load_catalog() -> tuple[tuple[tuple[str, str], ...], ...]:
    """Validate every packaged entry and body once; cache it in a form no caller can edit."""
    directory = files("firm_runtime").joinpath("prompts", "guidance")
    try:
        entries = json.loads(directory.joinpath("catalog.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FirmError(f"guidance catalog: {exc}") from exc
    if not isinstance(entries, list):
        raise FirmError("guidance catalog must be a list")
    seen = set()
    for entry in entries:
        label = entry.get("id", repr(entry)) if isinstance(entry, dict) else repr(entry)
        if (
            not isinstance(entry, dict)
            or set(entry) != {"id", "dimension", "title", "applies"}
            or not isinstance(entry["id"], str)
            or not _ID.fullmatch(entry["id"])
            or entry["id"] in seen
            or entry["dimension"] not in ("scope", "function")
            or any(
                not isinstance(entry[k], str) or not entry[k].strip() for k in ("title", "applies")
            )
        ):
            raise FirmError(f"invalid guidance entry: {label}")
        seen.add(entry["id"])
        try:
            text = directory.joinpath(entry["id"] + ".md").read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise FirmError(f"guidance {label}: cannot read body") from exc
        if not text.strip() or not text.startswith("### "):
            raise FirmError(f"guidance {label}: body must start with ### ")
    for guide_id in ORG_CHART_SCOPES:
        if not any(e["id"] == guide_id and e["dimension"] == "scope" for e in entries):
            raise FirmError(f"guidance {guide_id}: missing org-chart scope")
    expected = {"catalog.json", *(guide_id + ".md" for guide_id in seen)}
    for resource in directory.iterdir():
        if resource.name.startswith("."):
            continue  # Finder and editors leave dotfiles (.DS_Store) beside the bodies.
        if resource.name not in expected or not resource.is_file():
            raise FirmError(f"guidance {resource.name}: orphan body or unexpected resource")
    return tuple(tuple(entry.items()) for entry in entries)


catalog.cache_clear = _load_catalog.cache_clear


def chooser_entries() -> list[dict]:
    return [entry for entry in catalog() if entry["id"] not in ORG_CHART_SCOPES]


def body(guide_id: str) -> str:
    if guide_id not in {e["id"] for e in catalog()}:
        raise FirmError(f"unknown guidance ID: {guide_id}")
    return prompt(f"guidance/{guide_id}.md")


def parse_selection(value: dict, entries: list[dict]) -> dict:
    """Validate dimensions and normalize function IDs to catalog order."""
    if not isinstance(value, dict) or not {"scope_guidance", "functional_guidance"} <= value.keys():
        raise ValueError("guidance reply requires scope_guidance and functional_guidance")
    scope, functions = value["scope_guidance"], value["functional_guidance"]
    scopes = {e["id"] for e in entries if e["dimension"] == "scope"}
    ordered = [e["id"] for e in entries if e["dimension"] == "function"]
    if scope is not None and (not isinstance(scope, str) or scope not in scopes):
        raise ValueError("guidance reply has an unknown or wrong-dimension scope_guidance")
    if not isinstance(functions, list) or any(
        not isinstance(f, str) or f not in ordered for f in functions
    ):
        raise ValueError("guidance reply has unknown or wrong-dimension functional_guidance")
    return {"scope": scope, "functions": [f for f in ordered if f in functions]}


def effective(db, role, config: dict, decision: dict | None = _UNSET) -> dict:
    """Compute delivery from the current org chart, staffing and owner override."""
    if decision is _UNSET:
        decision = record(db, role["employee_id"])
    if decision and decision["state"] == "owner":
        return {
            "scope": role["scope_guidance"],
            "functions": json.loads(role["functional_guidance"]),
        }
    scope = None
    if role["manager_id"] == OWNER:
        scope = "firm-leader"
    elif db.execute(
        "SELECT 1 FROM roles WHERE manager_id=? AND employment!='retired' LIMIT 1",
        (role["employee_id"],),
    ).fetchone():
        scope = "team-leader"
    if config.get("staffing") is False:
        return {"scope": scope, "functions": []}
    stored = role["scope_guidance"]
    scopes = {e["id"] for e in chooser_entries() if e["dimension"] == "scope"}
    return {
        "scope": scope or (stored if stored in scopes else None),
        "functions": json.loads(role["functional_guidance"]),
    }


def encoded(selection: dict | None) -> str:
    return encode_json(selection or {"scope": None, "functions": []})


def view(db, role, config: dict, decision: dict | None = _UNSET) -> dict:
    if decision is _UNSET:
        decision = record(db, role["employee_id"])
    selection = effective(db, role, config, decision)
    scope = selection["scope"]
    state = decision["state"] if decision else None
    return {
        "state": state,
        **selection,
        "source": "owner"
        if state == "owner"
        else "org_chart"
        if scope in ORG_CHART_SCOPES
        else "chooser"
        if scope
        else None,
        "reason": decision["reason"] if decision else None,
    }


def describe(selection: dict) -> str:
    ids = ([selection["scope"]] if selection["scope"] else []) + selection["functions"]
    titles = {e["id"]: e["title"] for e in catalog()}
    return ", ".join(titles[i] for i in ids) or "none"


def register(db, employee_id: str, revision: int = 0) -> None:
    db.execute(
        "INSERT INTO role_guidance(employee_id,state,revision,attempts,retry_at,reason) "
        "VALUES(?,'pending',?,0,NULL,NULL) "
        "ON CONFLICT(employee_id) DO UPDATE SET "
        "state='pending',revision=excluded.revision,attempts=0,retry_at=NULL,reason=NULL",
        (employee_id, revision),
    )


def request_reassessment(db, employee_id: str, revision: int) -> None:
    current = record(db, employee_id)
    if current is None or current["state"] != "owner":
        register(db, employee_id, revision)


def _current(db, employee_id, request):
    role = db.execute("SELECT * FROM roles WHERE employee_id=?", (employee_id,)).fetchone()
    current = record(db, employee_id)
    if (
        role
        and role["employment"] == "active"
        and current
        and current["state"] == "pending"
        and current["revision"] == request["revision"]
        and current["attempts"] == request["attempts"]
    ):
        return dict(role), current
    return None


@dataclass(frozen=True)
class DefaultedGuidance:
    """A guidance decision that fell back: the role as it stands and the settled record."""

    role: dict
    decision: dict

    @property
    def attempts(self) -> int:
        return self.decision["attempts"]

    @property
    def reason(self) -> str:
        return self.decision["reason"]


def apply(runtime, employee_id, request, selection, reason, *, db=None) -> bool:
    if db is None:
        with runtime.store.transaction() as tx:
            return apply(runtime, employee_id, request, selection, reason, db=tx)
    current = _current(db, employee_id, request)
    if not current:
        return False
    db.execute(
        "UPDATE roles SET scope_guidance=?,functional_guidance=? WHERE employee_id=?",
        (selection["scope"], encode_json(selection["functions"]), employee_id),
    )
    db.execute(
        "UPDATE role_guidance SET state='chosen',attempts=attempts+1,retry_at=NULL,"
        "reason=? WHERE employee_id=?",
        (reason, employee_id),
    )
    analysis_history.record(
        db,
        runtime.store.clock(),
        "guidance.chosen",
        employee_id,
        **selection,
        reason=clip_text(reason, 500),
        attempts=request["attempts"] + 1,
    )
    return True


def failed(
    runtime, employee_id, request, reason, *, retry=True, notice=True, db=None
) -> DefaultedGuidance | None:
    """Charge only the pending request captured before the call; return defaulted state."""
    if db is None:
        with runtime.store.transaction() as tx:
            return failed(
                runtime, employee_id, request, reason, retry=retry, notice=notice, db=tx
            )
    current = _current(db, employee_id, request)
    if current is None:
        return None
    role, decision = current
    attempts = decision["attempts"] + 1
    pending = retry and attempts < MAX_ATTEMPTS
    db.execute(
        "UPDATE role_guidance SET state=?,attempts=?,retry_at=?,reason=? "
        "WHERE employee_id=?",
        (
            "pending" if pending else "defaulted",
            attempts,
            runtime.store.clock() + RETRY_DELAY_SECONDS * attempts if pending else None,
            reason,
            employee_id,
        ),
    )
    if pending:
        return None
    analysis_history.record(
        db,
        runtime.store.clock(),
        "guidance.defaulted",
        employee_id,
        attempts=attempts,
        reason=clip_text(reason, 500),
    )
    settled = DefaultedGuidance(
        role, {**decision, "state": "defaulted", "attempts": attempts, "reason": reason}
    )
    if notice:
        default_notice(runtime, db, settled)
    return settled


def default_notice(runtime, db, guide: DefaultedGuidance, level: dict | None = None):
    """One owner notice for a guidance fallback, and the level's when both fell back."""
    selection = describe(effective(db, guide.role, runtime.accounts.config(db), guide.decision))
    reason = guide.reason
    if level and level["reason"] != guide.reason:
        reason = f"level: {level['reason']}; guidance: {guide.reason}"
    runtime.messaging.notice(
        db,
        [OWNER],
        render(
            "notices",
            "level_and_guidance_default" if level else "guidance_default",
            address=guide.role["address"],
            attempts=guide.attempts,
            reason=reason,
            selection=selection,
            model_class=level["model_class"] if level else "",
            effort=level["effort"] if level else "",
        ),
        subject=render("notices", "level_default_subject" if level else "guidance_default_subject"),
    )


def reconcile(db, runtime) -> None:
    known = {e["id"] for e in catalog()}
    config = runtime.accounts.config(db)
    for row in db.execute("SELECT * FROM roles WHERE employment!='retired'").fetchall():
        role = dict(row)
        functions = json.loads(role["functional_guidance"])
        removed = [i for i in [role["scope_guidance"], *functions] if i and i not in known]
        if not removed:
            continue
        db.execute(
            "UPDATE roles SET scope_guidance=?,functional_guidance=? WHERE employee_id=?",
            (
                role["scope_guidance"] if role["scope_guidance"] in known else None,
                encode_json([i for i in functions if i in known]),
                role["employee_id"],
            ),
        )
        decision = record(db, role["employee_id"])
        owner = decision is not None and decision["state"] == "owner"
        staffing = config.get("staffing") is not False
        if not owner and staffing:
            revision = db.execute(
                "SELECT MAX(revision) FROM mandates WHERE employee_id=?", (role["employee_id"],)
            ).fetchone()[0]
            register(db, role["employee_id"], revision)
        analysis_history.record(
            db, runtime.store.clock(), "guidance.removed", role["employee_id"], removed=removed
        )
        if not owner and not staffing:
            # Staffing off delivers no stored automatic selection, so nothing the role
            # receives changed and there is nothing to tell the owner.
            continue
        runtime.messaging.notice(
            db,
            [OWNER],
            render(
                "notices",
                "guidance_removed",
                removed=", ".join(removed),
                address=role["address"],
                next=render(
                    "notices", "guidance_removed_owner" if owner else "guidance_removed_automatic"
                ),
            ),
            subject=render("notices", "guidance_removed_subject"),
        )
