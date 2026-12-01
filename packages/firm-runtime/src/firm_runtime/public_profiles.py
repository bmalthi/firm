"""Ingest role-authored public profiles from the firm's file server."""

from __future__ import annotations

from .discovery import identity
from .errors import FirmError
from .store import Store
from .workspaces import sandbox_role_id


def ingest_public_profiles(store: Store, *, files) -> dict:
    """Refresh public profile state only; this intentionally creates no wake requests."""
    with store.read() as db:
        current = {
            row["employee_id"]: dict(row)
            for row in db.execute("SELECT * FROM roles WHERE employment!='retired'")
        }
    employee_ids = list(current)

    profiles = files.profiles()
    if not isinstance(profiles, dict):
        raise FirmError("profile scan returned invalid results")
    observed = {}
    for employee_id in employee_ids:
        result = profiles.get(sandbox_role_id(employee_id), {"status": "missing"})
        if not isinstance(result, dict) or result.get("status") not in (
            "available",
            "missing",
            "unreadable",
        ):
            raise FirmError("profile scan returned an invalid status")
        status = result["status"]
        profile = result.get("text", "")
        digest = result.get("sha256")
        if not isinstance(profile, str) or (digest is not None and not isinstance(digest, str)):
            raise FirmError("profile scan returned invalid content")
        if status == "available" and digest is None:
            raise FirmError("available profile scan is missing its digest")
        if status != "available":
            profile, digest = "", None
        observed[employee_id] = status, profile, digest
    changed = 0
    # Most scans change nothing; only a difference takes the firm's write lock.
    if any(
        _differs(current[employee_id], *values) for employee_id, values in observed.items()
    ):
        with store.transaction() as db:
            for employee_id, (status, profile, digest) in observed.items():
                changed += _update(db, store.role(db, employee_id), status, profile, digest)
    counts = {"available": 0, "missing": 0, "unreadable": 0}
    for status, _, _ in observed.values():
        counts[status] += 1
    return {"scanned": len(observed), "changed": changed, "statuses": counts}


def _display_identity(role: dict, status: str, profile: str) -> str:
    return identity({**role, "public_profile": profile if status == "available" else ""})


def _differs(role: dict, status: str, profile: str, digest: str | None) -> bool:
    return (
        role["public_profile_status"],
        role["public_profile"],
        role["public_profile_digest"],
        role["identity"],
    ) != (status, profile, digest, _display_identity(role, status, profile))


def _update(db, role: dict, status: str, profile: str, digest: str | None) -> int:
    """Write one role's scanned profile unless it was retired or already matches."""
    if role["employment"] == "retired":
        return 0
    display_identity = _display_identity(role, status, profile)
    return db.execute(
        "UPDATE roles SET public_profile_status=?,public_profile=?,"
        "public_profile_digest=?,identity=? "
        "WHERE employee_id=? AND employment!='retired' "
        "AND (public_profile_status!=? OR public_profile!=? "
        "OR public_profile_digest IS NOT ? OR identity!=?)",
        (
            status, profile, digest, display_identity, role["employee_id"],
            status, profile, digest, display_identity,
        ),
    ).rowcount
