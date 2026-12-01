"""Display-only subscription readings; never writes account admission observations."""

import logging
import sqlite3
import threading
import time

from .errors import FirmError
from .provider_subscription import subscription_support

POLL_SECONDS = 300
LOGGER = logging.getLogger(__name__)


class QuotaObserver:
    """A console-owned background poller; HTTP reads only copy its in-memory cache."""

    def __init__(self, accounts, *, fetchers=None, clock=time.time):
        self.accounts, self.clock = accounts, clock
        self.fetchers = fetchers
        self._cache = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, name="firm-quota-observer", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=6)

    def _run(self):
        """The observer thread: one pass every ``POLL_SECONDS`` until stopped.

        A store it cannot read this round is read again the next. A pass that fails
        for any other reason, a defect in reading the accounts, is logged with its
        traceback and the next pass still runs: a thread that ended here would stop
        every reading without a word.
        """
        while not self._stop.is_set():
            try:
                self.refresh()
            except (sqlite3.Error, FirmError):
                pass
            except Exception:
                LOGGER.exception("Subscription reading pass failed; the next pass will run")
            self._stop.wait(POLL_SECONDS)

    def refresh(self):
        """Read every account once; each account's poll is its own boundary.

        A poller answers every failure of its own with an unavailable reading, so
        anything one raises is a defect: it is logged with its traceback, that
        account's reading stays as it was, and the accounts after it are still read.
        """
        accounts = self.accounts()
        for account_id, account in accounts.items():
            if self._stop.is_set():
                return
            try:
                usable = self._refresh_account(account_id, account)
            except Exception:
                LOGGER.exception("Subscription reading for account %s failed", account_id)
                continue
            if not usable:
                # One account's unusable settings never hide every other reading.
                with self._lock:
                    self._cache.pop(account_id, None)
        with self._lock:
            self._cache = {key: value for key, value in self._cache.items() if key in accounts}

    def _refresh_account(self, account_id, account) -> bool:
        """Poll one account; False when its settings name no provider or file to poll."""
        provider = account.get("provider")
        try:
            support = subscription_support(provider)
        except ValueError:  # A provider this runtime does not know.
            return False
        if support.poll is None:
            return True
        fetch = support.poll if self.fetchers is None else self.fetchers.get(provider)
        if fetch is None:
            return True
        auth_file = account.get("auth_file")
        if not isinstance(auth_file, str):
            return False
        checked_at = self.clock()
        reading = fetch(auth_file)
        with self._lock:
            previous = self._cache.get(account_id, {})
            if reading.outcome in ("stream_only", "unsupported_auth"):
                self._cache[account_id] = {
                    "polled": False,
                    "windows": [],
                    "poll_outcome": reading.outcome,
                }
                return True
            error = reading.reason
            self._cache[account_id] = {
                "polled": True,
                "source": support.poll_source,
                "checked_at": checked_at,
                "observed_at": previous.get("observed_at") if error else self.clock(),
                "windows": previous.get("windows", [])
                if error
                else [dict(window) for window in reading.windows],
                "error": error,
                "poll_outcome": reading.outcome,
            }
        return True

    def snapshot(self, account_id, stream=None, *, provider=None):
        """Select display evidence without changing the cache or durable stream.

        A caller that already holds the account's provider passes it, so one
        snapshot neither rereads every account nor fails on another's settings.
        An unknown provider reads as unsupported rather than raising.
        """
        if provider is None:
            provider = self.accounts().get(account_id, {}).get("provider")
        try:
            support = subscription_support(provider)
        except ValueError:
            support = None
        if support is None or (not support.stream and support.poll is None):
            return {
                "state": "unsupported",
                "windows": [],
                "polled": False,
                "capability": {"stream": False, "poll": "unsupported"},
            }
        with self._lock:
            value = self._cache.get(account_id)
            if value is not None:
                value = {**value, "windows": [dict(window) for window in value["windows"]]}
        capability = {
            "stream": support.stream,
            "poll": value.pop("poll_outcome", "pending") if value is not None else "pending",
        }
        if stream is not None and (
            value is None or not value["windows"] or stream["observed_at"] >= value["observed_at"]
        ):
            windows = support.project_windows(stream["windows"])
            if not windows and value is not None and value["windows"]:
                # Only the existing poll cache can supply a last recorded reading.
                # Keep its source, observation and refresh evidence unchanged.
                result = value
                result["unavailable_stream"] = {
                    "source": support.stream_source,
                    "observed_at": stream["observed_at"],
                }
            else:
                result = {
                    "polled": False,
                    "source": support.stream_source,
                    "checked_at": stream["observed_at"],
                    "observed_at": stream["observed_at"],
                    "windows": windows,
                    "error": None,
                }
        elif value is None:
            return {"state": "loading", "windows": [], "capability": capability}
        elif not value["polled"]:
            return {
                "state": "awaiting_stream"
                if capability["poll"] == "stream_only"
                else "unavailable",
                "windows": [],
                "capability": capability,
            }
        else:
            result = value
        result["capability"] = capability
        now = self.clock()
        result["state"] = (
            "unavailable"
            if not result["windows"]
            else "stale"
            if result.get("unavailable_stream")
            or result["error"]
            or now - result["observed_at"] > POLL_SECONDS * 2
            else "current"
        )
        for window in result["windows"]:
            window["expired"] = window["resets_at"] <= now
        return result
