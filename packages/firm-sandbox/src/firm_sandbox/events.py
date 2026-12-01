"""Host observations of the sandbox, stored outside guest mounts.

The event log is ``durable/events.jsonl``, appended under the ``events`` lock in the
firm's lock directory. Both names are spelled only here: the sandbox appends through
``Events.write``, and every reader, the runtime's included, goes through ``read_log``.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime

from .errors import RequestRefused
from .firm_paths import FirmDirectory
from .host_paths import private_directory, read_private_bytes
from .locking import locked
from .models import Config, Run

LOGGER = logging.getLogger(__name__)
LOG = "events.jsonl"  # in the firm's durable directory
LOCK = "events"  # in the firm's lock directory


def read_log(firm: FirmDirectory | Config) -> bytes | None:
    """The whole event log of the firm in ``firm`` as kept, or None when it has none.

    Read under a shared hold of the lock every append takes, so it never ends in half
    a record. The log only grows, so it is read whole rather than capped. A log that is
    a link, not a regular file or not owner-controlled raises ``UnsafePrivateFile`` (a
    ``RequestRefused``); a log that cannot be read raises ``OSError``.
    """
    with locked(firm.locks, LOCK, shared=True):
        try:
            return read_private_bytes(firm.durable / LOG, limit=None)
        except FileNotFoundError:
            return None


class Events:
    def __init__(self, config: Config):
        self.config = config

    def write(self, kind: str, run: Run | None = None, **fields) -> dict:
        """Append one record of what happened; the record, whether or not it was kept.

        A record describes an operation, it is never a step of one: a log that cannot be
        appended (a full volume, the file replaced by a link, its directory, the lock
        directory or the lock's name refused) is logged and the record dropped. The
        operation it describes has already happened, so this never fails it or unwinds it.
        """
        record = {
            "time": datetime.now(UTC).isoformat(),
            "firm_id": self.config.firm_id,
            "kind": kind,
            **fields,
        }
        if run:
            record.update(role_id=run.role_id, run_id=run.run_id)
        # One append write per small event; raw command, output, env and secrets are omitted.
        encoded = (json.dumps(record) + "\n").encode()
        try:
            private_directory(self.config.durable)
            with locked(self.config.locks, LOCK):
                fd = os.open(
                    self.config.durable / LOG,
                    os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                )
                with os.fdopen(fd, "wb") as handle:
                    handle.write(encoded)
        # The host's failures, and the path owners' refusals: an unsafe directory
        # (``UnsafeDirectory``) or lock name (``UnsafeLock``), both a ``RequestRefused``.
        except (OSError, RequestRefused) as exc:
            LOGGER.warning("The %s event was not recorded in the event log: %s", kind, exc)
        return record

    def read(self) -> list[dict]:
        data = read_log(self.config)
        return [] if data is None else [json.loads(line) for line in data.splitlines()]
