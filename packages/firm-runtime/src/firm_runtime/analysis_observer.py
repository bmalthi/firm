"""Host-side analysis sampling: resource samples, owner disk notices and readiness."""

import json
import logging
import math
import shlex
from uuid import uuid4

from .analysis_history import RESOURCE_FIELDS, record
from .analysis_readiness import readiness
from .disk_policy import (
    DISK_RECOVERY_FRACTION,
    LOW_DISK_FRACTION,
    RESOURCE_INTERVAL,
    disk_state,
)
from .messaging import Messaging
from .prompt_resources import render
from .store import OWNER

LOGGER = logging.getLogger(__name__)


def _linux_disk_alerted(db):
    # resource_samples_by_machine(machine, observed_at) scans newest readings first.
    outside_band = db.execute(
        "SELECT 1.0*disk_used_bytes/disk_total_bytes AS fraction FROM resource_samples "
        "WHERE machine='linux' AND disk_used_bytes IS NOT NULL AND disk_total_bytes>0 "
        "AND (1.0*disk_used_bytes/disk_total_bytes>=? "
        "OR 1.0*disk_used_bytes/disk_total_bytes<?) "
        "ORDER BY observed_at DESC,sequence DESC LIMIT 1",
        (LOW_DISK_FRACTION, DISK_RECOVERY_FRACTION),
    ).fetchone()
    return outside_band is not None and outside_band["fraction"] >= LOW_DISK_FRACTION


def record_resources(db, now, machine, sample, *, notice=None, sandbox_toml=None):
    state = disk_state({**sample, "observed_at": now, "machine": machine,
                        "disk_used_bytes": sample.get("disk_used_bytes"),
                        "disk_total_bytes": sample.get("disk_total_bytes")}, now)
    notify = (machine == "linux" and notice is not None
              and not state["unknown"])
    before = _linux_disk_alerted(db) if notify else None
    columns = ",".join(RESOURCE_FIELDS)
    marks = ",".join("?" for _ in RESOURCE_FIELDS)
    db.execute(
        f"INSERT INTO resource_samples(observed_at,machine,{columns}) VALUES(?,?,{marks})",
        (now, machine, *(sample.get(field) for field in RESOURCE_FIELDS)),
    )
    if not notify:
        return
    after = _linux_disk_alerted(db)
    if before == after:
        return
    used_percent = state["used_bytes"] / sample["disk_total_bytes"] * 100
    free = state["free_bytes"] / (1024**3)
    if after:
        config = shlex.quote(str(sandbox_toml)) if sandbox_toml is not None else "PATH"
        body = render("notices", "linux_disk_low_body", config=config,
                      used_percent=f"{used_percent:.0f}", free=f"{free:.1f}")
        if sandbox_toml is None:
            body += render("notices", "sandbox_config_path_suffix")
        subject = render("notices", "linux_disk_low_subject")
    else:
        subject = render("notices", "linux_disk_recovered_subject")
        body = render("notices", "linux_disk_recovered_body",
                      used_percent=math.floor(used_percent), free=f"{free:.1f}")
    notice(db, [OWNER], body, subject=subject)


class AnalysisObserver:
    """Post-tick samples in separate transactions; errors never alter host control flow."""

    def __init__(self, store, sandbox, *, messaging=None, sandbox_toml=None):
        self.messaging = messaging if messaging is not None else Messaging(store)
        self.sandbox_toml = sandbox_toml
        self.store = store
        self.sandbox = sandbox
        self.epoch = uuid4().hex
        self.previous = {}
        self.failed = False
        self.sampled_resources_at = None

    def event(self, kind):
        try:
            with self.store.transaction() as db:
                record(db, self.store.clock(), kind, epoch=self.epoch)
        except Exception:
            self.failed = True
            LOGGER.exception("Analysis host observation failed")

    def start(self):
        self.event("analysis.started")

    def stop(self):
        self.event("analysis.stopped")

    def resources(self):
        """A machine-wide sample a minute while a VM runs; counters are cumulative.

        Nothing is recorded while both VMs are stopped: the host's own counters say
        nothing about a firm that is not running. Like every observation here, a read
        that fails, whatever raised it, is logged with its traceback and the host goes
        on: the loop calls this outside its step guards, and a missing sample must
        never end the host while the firm's VMs run.
        """
        now = self.store.clock()
        if (
            self.sampled_resources_at is not None
            and now - self.sampled_resources_at < RESOURCE_INTERVAL
        ):
            return
        self.sampled_resources_at = now
        try:
            samples = self.sandbox.resources()
            running = any(sample for machine, sample in samples.items() if machine != "host")
        except Exception:
            LOGGER.exception("Resource sample failed; observation coverage is incomplete")
            return
        if not running:
            return
        try:
            with self.store.transaction() as db:
                for machine, sample in samples.items():
                    if sample is not None:
                        record_resources(
                            db, now, machine, sample, notice=self.messaging.notice,
                            sandbox_toml=self.sandbox_toml,
                        )
        except Exception:
            LOGGER.exception("Resource sample failed; observation coverage is incomplete")

    def sample(self):
        try:
            # Internal sampling visits all roles; public responses are paged.
            with self.store.read() as db:
                # Establish the SQLite snapshot before capturing its observation time.
                db.execute("SELECT firm_id FROM firm").fetchone()
                now = self.store.clock()
                rows = readiness(db, now)
            changed = []
            for row in rows:
                if row["activity"] == "retired":
                    continue
                key = json.dumps(
                    [
                        row["activity"],
                        row["reasons"],
                        row["next_check_at"],
                        row["stable_evidence"],
                    ],
                    sort_keys=True,
                )
                if self.previous.get(row["employee_id"]) != key:
                    changed.append((row, key))
            # Nothing to write: skip the write transaction and its lock.
            if not changed and not self.failed:
                return
            with self.store.transaction() as db:
                if self.failed:
                    record(db, now, "analysis.gap", epoch=self.epoch)
                for row, _ in changed:
                    saved = record(
                        db,
                        now,
                        "readiness.observed",
                        row["employee_id"],
                        epoch=self.epoch,
                        activity=row["activity"],
                        reasons=row["reasons"],
                        next_check_at=row["next_check_at"],
                        evidence=row["stable_evidence"],
                    )
                    if saved is None:
                        raise RuntimeError("readiness observation was not recorded")
            self.previous.update({row["employee_id"]: key for row, key in changed})
            self.failed = False
        except Exception:
            self.failed = True
            LOGGER.exception("Analysis sample failed; observation coverage is incomplete")
