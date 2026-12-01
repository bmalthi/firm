"""Firm fleet operations across a firms directory: status, list, export and removal."""

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from firm_sandbox import Config, RequestRefused, Sandbox, SandboxError, events, host_paths
from firm_sandbox.firm_paths import (
    HOST_LOCK,
    FirmDirectory,
    config_file,
    holds_durable_entry,
)
from firm_sandbox.locking import lifecycle_locked, locked_if_free

from . import export as exports
from .errors import FirmError
from .runtime import Runtime
from .setup_check import database_initialization_state

# The files a firm's setup writes before its database exists.
SETUP_FILES = ("mandate.md", "firm.toml")  # with the firm's sandbox configuration
NEEDS_ATTENTION = "needs attention"
UNSAFE_DATABASE = "The database is not a safe, resumable Firm state."


def sandbox_status(firm: FirmDirectory) -> tuple[str, str | None]:
    """The firm's sandbox state, or "unknown" and why: its configuration is absent,
    unreadable or invalid, or its sandbox cannot report. A bug still raises."""
    try:
        config = Config.load(firm)
    except (OSError, ValueError) as exc:  # the owner's file, read and checked as TOML
        return "unknown", str(exc)
    try:
        return Sandbox(config).state(), None
    except SandboxError as exc:
        return "unknown", str(exc)


def runtime_owner_lock(firm: FirmDirectory):
    """Exclusively hold the execution host lock so no host can start while held.

    A context manager yielding whether it holds the lock; it never waits.
    """
    return locked_if_free(firm.locks, HOST_LOCK)


def export(firm: FirmDirectory, runtime: Runtime, *, destination=None, homes=False) -> dict:
    """Export a stopped or running firm; a stopped one boots only its Linux VM for the drive."""
    firm_id = runtime.status()["firm_id"]
    with runtime_owner_lock(firm) as acquired:
        # Without an execution host, holding its lock keeps one from starting while the
        # Linux VM runs for the copy; with one, its running Linux VM serves the copy.
        return exports.write(firm, firm_id, destination=destination, homes=homes, boot=acquired)


def _require_settled(runtime: Runtime, action: str) -> None:
    """Under the execution host lock: the firm is stopped with no admitted or running work."""
    status = runtime.status()
    if status["state"] != "stopped":
        raise FirmError(f"stop the firm before {action}")
    if status["active"]:
        raise FirmError(f"cannot {action} while activations are admitted or running")


def delete(firm: FirmDirectory, confirm: str, runtime: Runtime) -> dict:
    """Remove a stopped, idle firm while holding both the execution-host and lifecycle locks."""
    firm_id = runtime.status()["firm_id"]
    if confirm != firm_id:
        raise FirmError("--confirm does not match this firm's id")
    with runtime_owner_lock(firm) as acquired:
        if not acquired:
            raise FirmError("an execution host owns this firm; refusing to delete")
        _require_settled(runtime, "deleting it")
        with lifecycle_locked(firm.locks, exclusive=True):
            state, error = sandbox_status(firm)
            if state not in {"stopped", "discarded"}:
                detail = f": {error}" if error else ""
                raise FirmError(
                    "the firm's VMs must be stopped before deletion; "
                    f"sandbox state is {state}{detail}"
                )
            try:
                # First, while the firm is still there to say whose they are.
                Sandbox(Config.load(firm)).remove_runtimes()
            except SandboxError as exc:
                raise FirmError(str(exc)) from exc
            host_paths.remove_directory(firm.root.parent, firm.root.name)
    return {"directory": str(firm.root), "firm_id": firm_id, "status": "deleted"}


def discard_vms(firm: FirmDirectory, confirm: str, runtime: Runtime, *, homes=True) -> dict:
    """Export a stopped, idle firm and, once the export verifies, discard its VMs for good.

    Role homes are exported by default, since they go with the disks. The firm directory
    stays: its runtime database, host records and ``export/``. A stopped firm is always
    exported afresh, so an earlier export never stands in for this one. A repeated call
    after an interrupted discard verifies the existing export and finishes, unless it
    lacks the homes this call asks for: the discard has already begun, so nothing can be
    exported again.
    """
    firm_id = runtime.status()["firm_id"]
    if confirm != firm_id:
        raise FirmError("--confirm does not match this firm's id")
    with runtime_owner_lock(firm) as acquired:
        if not acquired:
            raise FirmError("an execution host owns this firm; refusing to discard its VMs")
        _require_settled(runtime, "discarding its VMs")
        state, error = sandbox_status(firm)
        if state == "discarded":
            location = firm.root / exports.EXPORT
            manifest = exports.verify(location, expected_firm_id=firm_id)
            if homes and not manifest["homes"]:
                raise FirmError(
                    "the VMs are already being discarded and the kept export has no role "
                    "homes; finish with --no-homes"
                )
            exported = exports.summary(location, manifest)
        elif state == "stopped":
            exported = exports.write(firm, firm_id, homes=homes, boot=True)
        else:
            detail = f": {error}" if error else ""
            raise FirmError(
                "the firm's VMs must be stopped before discarding them; "
                f"sandbox state is {state}{detail}"
            )
        try:
            Sandbox(Config.load(firm)).discard()
        except SandboxError as exc:
            raise FirmError(str(exc)) from exc
    return {
        "directory": str(firm.root),
        "firm_id": firm_id,
        "status": "discarded",
        "export": exported,
    }


def firm_id(database: Path) -> str | None:
    if not database.is_file():
        return None
    try:
        db = sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            row = db.execute("SELECT firm_id FROM firm WHERE singleton=1").fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def durable_size(durable: Path) -> int:
    """The disk space allocated to durable/'s files, without following symlinks.

    Allocated blocks, not apparent sizes: a VM's disk is a sparse file whose apparent size
    is its whole virtual disk, many times what it holds. Each name is counted, so a hard
    link counts twice, and blocks a clone still shares with its source count in full.
    """
    total = 0
    stack = [durable]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
            elif entry.is_file(follow_symlinks=False):
                try:
                    # st_blocks counts 512-byte units on every platform Firm runs on.
                    total += entry.stat(follow_symlinks=False).st_blocks * 512
                except OSError:
                    continue
    return total


def newest_event_time(firm: FirmDirectory) -> datetime | None:
    """The newest sandbox event time, in UTC; unreadable events and lines say nothing."""
    try:
        data = events.read_log(firm)
    except (OSError, RequestRefused):
        return None
    if data is None:
        return None
    newest = None
    for line in data.decode(errors="replace").splitlines():
        if not line:
            continue
        try:
            when = datetime.fromisoformat(json.loads(line)["time"])
            # Events are written in UTC; an offset-free time is read as UTC too.
            when = (when if when.tzinfo else when.replace(tzinfo=UTC)).astimezone(UTC)
            if newest is None or when > newest:
                newest = when
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, OverflowError):
            continue
    return newest


def _has_setup_files(child: Path) -> bool:
    try:
        return config_file(child).is_file() or any(
            (child / name).is_file() for name in SETUP_FILES
        )
    except OSError:
        return False


def _listed(firms_directory: Path):
    """``(row, firm)`` for each firm ``list_firms`` lists; ``firm`` is None when refused."""
    if not firms_directory.is_dir():
        raise FirmError(f"{firms_directory} is not a directory")
    for child in sorted(firms_directory.iterdir(), key=lambda path: path.name):
        if child.name.startswith(".") or not child.is_dir():
            continue
        row = {"directory": child.name, "state": NEEDS_ATTENTION, "needs_attention": None}
        try:
            firm = FirmDirectory(child)
        except (RequestRefused, OSError) as exc:
            # A directory that cannot be inspected at all may be a firm: it is shown.
            if (isinstance(exc, OSError) or holds_durable_entry(child)
                    or _has_setup_files(child)):
                yield {**row, "needs_attention": str(exc)}, None
            continue
        database = database_initialization_state(firm)
        if database == "initialized":
            yield {**row, "state": "initialized"}, firm
        elif database == "invalid":
            yield {**row, "needs_attention": UNSAFE_DATABASE}, firm
        elif database == "partial" or _has_setup_files(child) or not any(child.iterdir()):
            yield {**row, "state": "incomplete"}, firm


def list_firms(firms_directory: Path) -> list[dict]:
    """Each immediate, undotted subdirectory that is a firm or a firm's setup, by name.

    A child is held to the firm directory rule every command is held to: one Firm
    refuses (open to others, or with a ``durable`` or ``locks`` that is a link) or
    cannot inspect is neither read nor written. It is listed as needing attention, with
    what to do, when it holds a ``durable`` entry or setup files or cannot be inspected
    at all, since Firm never changes a directory it did not create. Every other child
    is listed by its database: ``initialized``, ``incomplete`` for a setup not yet
    initialized (or an empty directory a setup left), or needing attention for a
    database Firm would not resume.
    Each row is ``directory`` (the name), ``state`` and ``needs_attention`` (what to do,
    or None).
    """
    return [row for row, _ in _listed(firms_directory)]


def inventory(firms_directory: Path) -> list[dict]:
    """``firm list``: each of ``list_firms``' rows with its firm's ID, sandbox state,
    durable size and newest event, read only from a firm whose directory was accepted and
    that has a database."""
    rows = []
    for row, firm in _listed(firms_directory):
        found = firm is not None and firm.database.is_file()
        newest = newest_event_time(firm) if found else None
        rows.append({
            **row,
            "firm_id": firm_id(firm.database) if found else None,
            "sandbox_state": sandbox_status(firm)[0] if found else "unknown",
            "durable_bytes": durable_size(firm.durable) if found else None,
            "newest_event_at": newest.isoformat() if newest is not None else None,
        })
    return rows
